import json
import os
import subprocess
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.sync_state_service import (
    ArchiveKind,
    SyncStateError,
    SyncStatus,
    SyncTarget,
    create_archive_sync_record,
    enqueue_sync_tasks,
    load_archive_sync_records,
    load_sync_tasks,
    update_sync_task,
)


def _write_pdf(path: Path, content: bytes = b"pdf") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_archive_sync_record_keeps_lan_and_wecom_states_independent(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archive_dir = paths.completed_archives / "已盖章的" / "广供检测章" / "20260720_批次"
    _write_pdf(archive_dir / "产品A.pdf")

    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.STAMPED,
        batch_name="20260720_批次",
        archive_directory=archive_dir,
        stamp_name="广供检测章",
        selected_targets=(SyncTarget.LAN,),
    )

    reloaded = load_archive_sync_records(paths)[record.archive_id]
    assert reloaded.stamp_name == "广供检测章"
    assert reloaded.targets[SyncTarget.LAN].status is SyncStatus.PENDING
    assert reloaded.targets[SyncTarget.WECOM].status is SyncStatus.NOT_SELECTED
    assert (archive_dir / "产品A.pdf").read_bytes() == b"pdf"


def test_sync_queue_survives_reload_and_updates_only_one_target(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archive_dir = paths.completed_archives / "合并完成" / "20260720_批次"
    _write_pdf(archive_dir / "产品A.pdf", b"merged")
    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.MERGED,
        batch_name="20260720_批次",
        archive_directory=archive_dir,
        selected_targets=(SyncTarget.LAN, SyncTarget.WECOM),
    )

    tasks = enqueue_sync_tasks(paths, record)
    lan_task = next(task for task in tasks if task.target is SyncTarget.LAN)
    wecom_task = next(task for task in tasks if task.target is SyncTarget.WECOM)
    update_sync_task(
        paths,
        lan_task.sync_id,
        status=SyncStatus.FAILED,
        error="network down",
        increment_retry=True,
    )

    reloaded = load_sync_tasks(paths)
    assert reloaded[lan_task.sync_id].status is SyncStatus.FAILED
    assert reloaded[lan_task.sync_id].retry_count == 1
    assert reloaded[lan_task.sync_id].error == "network down"
    assert reloaded[wecom_task.sync_id].status is SyncStatus.PENDING
    assert reloaded[wecom_task.sync_id].files[0].size == len(b"merged")
    assert len(reloaded[wecom_task.sync_id].files[0].sha256) == 64


def test_corrupt_sync_queue_is_rejected_without_overwrite(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    queue_path = paths.system_data / "sync" / "sync-tasks.json"
    queue_path.parent.mkdir(parents=True)
    queue_path.write_text("{broken", encoding="utf-8")

    with pytest.raises(SyncStateError, match="损坏"):
        load_sync_tasks(paths)

    assert queue_path.read_text(encoding="utf-8") == "{broken"


def test_archive_state_rejects_unknown_schema(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    state_path = paths.system_data / "sync" / "archive-sync-state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({"schema_version": 999, "records": []}), encoding="utf-8")

    with pytest.raises(SyncStateError, match="版本"):
        load_archive_sync_records(paths)


def test_update_sync_task_rolls_back_both_stores_when_second_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.sync_state_service as service

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archive_dir = paths.completed_archives / "合并完成" / "20260720_批次"
    _write_pdf(archive_dir / "产品A.pdf", b"merged")
    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.MERGED,
        batch_name="20260720_批次",
        archive_directory=archive_dir,
        selected_targets=(SyncTarget.LAN,),
    )
    task = enqueue_sync_tasks(paths, record)[0]
    archive_before = (paths.system_data / "sync" / "archive-sync-state.json").read_bytes()
    tasks_before = (paths.system_data / "sync" / "sync-tasks.json").read_bytes()
    real_write = service._atomic_write_json
    calls = 0

    def fail_second_write(path: Path, payload: dict) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        real_write(path, payload)

    monkeypatch.setattr(service, "_atomic_write_json", fail_second_write)
    with pytest.raises(OSError, match="disk full"):
        update_sync_task(paths, task.sync_id, status=SyncStatus.UPLOADED)

    assert (paths.system_data / "sync" / "archive-sync-state.json").read_bytes() == archive_before
    assert (paths.system_data / "sync" / "sync-tasks.json").read_bytes() == tasks_before


def test_sync_manifest_rejects_directory_link_escaping_local_archive(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    archive_dir = paths.completed_archives / "合并完成" / "20260720_批次"
    archive_dir.mkdir(parents=True)
    external_dir = tmp_path / "outside"
    external_dir.mkdir()
    external_file = external_dir / "outside-secret.pdf"
    external_file.write_bytes(b"outside")
    linked_dir = archive_dir / "链接目录"
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked_dir), str(external_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            pytest.skip(f"当前环境无法创建目录联接: {completed.stderr}")
    else:
        try:
            linked_dir.symlink_to(external_dir, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"当前环境无法创建目录链接: {exc}")

    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.MERGED,
        batch_name="20260720_批次",
        archive_directory=archive_dir,
        selected_targets=(SyncTarget.LAN,),
    )

    with pytest.raises(SyncStateError, match="链接|越界"):
        enqueue_sync_tasks(paths, record)

    assert external_file.read_bytes() == b"outside"
