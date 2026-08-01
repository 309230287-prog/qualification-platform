from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.archive_sync_service import register_and_sync_archives
from app.services.repository_config_store import save_repository_config
from app.services.sync_state_service import (
    ArchiveKind,
    SyncStatus,
    SyncTarget,
    load_archive_sync_records,
    load_sync_tasks,
)


def _write(path: Path, data: bytes = b"pdf") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _connected_payload(lan_root: Path, wecom_root: Path | None = None) -> dict:
    return {
        "schema_version": 1,
        "config_version": 1,
        "lan": {"enabled": True, "display_name": "局域网资料库", "archive_root": str(lan_root)},
        "wecom": {
            "enabled": wecom_root is not None,
            "display_name": "企业微信微盘",
            "archive_root": str(wecom_root) if wecom_root else None,
            "source_root": str(wecom_root / "源文件") if wecom_root else None,
        },
        "default_upload_targets": ["lan"] + (["wecom"] if wecom_root else []),
        "default_read_scope": "all_remote" if wecom_root else "lan",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }


def test_standalone_archive_creates_no_sync_state(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    merged = paths.completed_archives / "合并完成" / "20260720_批次"
    _write(merged / "产品A.pdf")

    result = register_and_sync_archives(
        paths, batch_name="20260720_批次", merged_archive_dir=merged
    )

    assert result.records == ()
    assert result.tasks == ()
    assert load_archive_sync_records(paths) == {}
    assert load_sync_tasks(paths) == {}


def test_connected_archive_registers_and_auto_uploads_both_archive_kinds(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    save_repository_config(paths, _connected_payload(lan_root))
    merged = paths.completed_archives / "合并完成" / "20260720_批次"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "20260720_批次"
    _write(merged / "产品A.pdf", b"merged")
    _write(stamped / "产品A.pdf", b"stamped")

    result = register_and_sync_archives(
        paths,
        batch_name="20260720_批次",
        merged_archive_dir=merged,
        stamped_archive_dir=stamped,
        stamp_name="广供检测章",
    )

    assert {record.archive_kind for record in result.records} == {
        ArchiveKind.MERGED,
        ArchiveKind.STAMPED,
    }
    assert all(task.status is SyncStatus.UPLOADED for task in result.tasks)
    assert (lan_root / "合并完成" / "20260720_批次" / "产品A.pdf").read_bytes() == b"merged"
    assert (
        lan_root / "已盖章的" / "广供检测章" / "20260720_批次" / "产品A.pdf"
    ).read_bytes() == b"stamped"


def test_archive_registration_is_idempotent_and_reuses_existing_state(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    save_repository_config(paths, _connected_payload(lan_root))
    merged = paths.completed_archives / "合并完成" / "20260720_批次"
    _write(merged / "产品A.pdf")

    first = register_and_sync_archives(paths, batch_name="20260720_批次", merged_archive_dir=merged)
    second = register_and_sync_archives(
        paths, batch_name="20260720_批次", merged_archive_dir=merged
    )

    assert first.records[0].archive_id == second.records[0].archive_id
    assert len(load_archive_sync_records(paths)) == 1
    assert len(load_sync_tasks(paths)) == 1


def test_manual_sync_policy_queues_without_uploading(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    payload = _connected_payload(lan_root)
    payload["sync_policy"]["mode"] = "manual"
    save_repository_config(paths, payload)
    merged = paths.completed_archives / "合并完成" / "20260720_批次"
    _write(merged / "产品A.pdf")

    result = register_and_sync_archives(
        paths, batch_name="20260720_批次", merged_archive_dir=merged
    )

    assert result.tasks[0].status is SyncStatus.PENDING
    assert not (lan_root / "合并完成" / "20260720_批次" / "产品A.pdf").exists()
    state = result.records[0].targets[SyncTarget.LAN]
    assert state.status is SyncStatus.PENDING
