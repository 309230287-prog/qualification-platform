import json
import shutil
from datetime import date
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.isolation_cleanup_service import (
    clear_isolated_record,
    clear_isolations_due,
    isolate_expired_archives,
)
from app.services.monitor_index_service import (
    MonitorMergedDocument,
    MonitorSnapshot,
    MonitorSourceLink,
    MonitorStampedLink,
    monitor_database_path,
)
from app.services.monitor_repository import MonitorRepository


def _create_isolated_record(paths: ProjectPaths, *, clear_after: str = "2026-07-01") -> int:
    merged = paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / merged.name
    source = paths.completed_archives / "20260701_资质整理" / "源文件" / "842白芷"
    merged.parent.mkdir(parents=True, exist_ok=True)
    stamped.parent.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"merged")
    stamped.write_bytes(b"stamped")
    (source / "report.pdf").write_bytes(b"source")
    snapshot = MonitorSnapshot(
        merged_documents=[
            MonitorMergedDocument(
                batch_name="批次A",
                file_name=merged.name,
                display_name=merged.stem,
                normalized_name=merged.stem,
                product_code=None,
                file_path=str(merged.resolve()),
                certificate_type="检测报告",
                key_date="2025-01-01",
                expiry_date="2026-01-01",
                status="expired",
                days_until_expiry=-180,
                rule_code="TEST_REPORT_ONE_YEAR",
                evidence_page=1,
                evidence_label="签发日期",
                evidence_text="签发日期 2025-01-01",
                evidence_source="text",
            )
        ],
        stamped_links=[
            MonitorStampedLink(
                merged_file_path=str(merged.resolve()),
                stamp_name="广供检测章",
                batch_name="批次A",
                file_path=str(stamped.resolve()),
            )
        ],
        source_links=[
            MonitorSourceLink(
                merged_file_path=str(merged.resolve()),
                batch_name="20260701_资质整理",
                file_path=str(source.resolve()),
            )
        ],
    )
    repository = MonitorRepository(monitor_database_path(paths))
    repository.replace_snapshot(snapshot)
    record = repository.list_merged_documents()[0]
    if clear_after != record.clear_after:
        import sqlite3

        with sqlite3.connect(repository.database_path) as connection:
            connection.execute(
                "UPDATE monitor_record_overrides SET clear_after = ? WHERE file_path = ?",
                (clear_after, record.file_path),
            )
    return record.record_id


def _fake_recycle(recycled: list[Path]):
    def recycle(path: Path) -> None:
        recycled.append(path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    return recycle


def test_clear_isolation_recycles_all_linked_paths_and_writes_manifest(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    recycled: list[Path] = []
    isolate_expired_archives(paths)

    result = clear_isolated_record(
        paths,
        record_id,
        note="人工确认清除",
        recycle_path=_fake_recycle(recycled),
    )

    assert result.record.isolation_state == "cleared"
    assert len(recycled) == 2
    assert all(not path.exists() for path in recycled)
    source = paths.completed_archives / "20260701_资质整理" / "源文件" / "842白芷"
    assert (source / "report.pdf").read_bytes() == b"source"
    payload = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert payload["state"] == "completed"
    assert payload["record_id"] == record_id
    assert len(payload["targets"]) == 2
    assert all(item["sha256"] for item in payload["targets"])


def test_cleared_expired_record_is_not_reisolated(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)

    clear_isolated_record
    isolate_expired_archives(paths)

    clear_isolated_record(paths, record_id, recycle_path=_fake_recycle([]))
    refreshed = MonitorRepository(monitor_database_path(paths)).list_merged_documents()[0]

    assert refreshed.status == "expired"
    assert refreshed.isolation_state == "cleared"


def test_due_cleanup_only_clears_records_whose_date_has_arrived(tmp_path: Path) -> None:
    first_paths = ProjectPaths(tmp_path / "first")
    first_paths.initialize()
    due_id = _create_isolated_record(first_paths)
    isolate_expired_archives(first_paths)
    _set_clear_after(first_paths, due_id, "2026-07-18")
    recycled: list[Path] = []
    isolate_expired_archives(first_paths)

    results = clear_isolations_due(
        first_paths,
        today=date(2026, 7, 18),
        recycle_path=_fake_recycle(recycled),
    )

    assert [result.record.record_id for result in results] == [due_id]

    future_paths = ProjectPaths(tmp_path / "future")
    future_paths.initialize()
    future_id = _create_isolated_record(future_paths)
    isolate_expired_archives(future_paths)
    _set_clear_after(future_paths, future_id, "2026-07-19")
    assert (
        clear_isolations_due(
            future_paths,
            today=date(2026, 7, 18),
            recycle_path=_fake_recycle([]),
        )
        == []
    )


def _set_clear_after(paths: ProjectPaths, record_id: int, clear_after: str) -> None:
    import sqlite3

    repository = MonitorRepository(monitor_database_path(paths))
    record = repository.get_record_detail(record_id)
    assert record is not None
    with sqlite3.connect(repository.database_path) as connection:
        connection.execute(
            "UPDATE monitor_record_overrides SET clear_after=? WHERE file_path=?",
            (clear_after, record.record.file_path),
        )


def test_expired_isolation_moves_all_linked_archive_entities_and_updates_paths(
    tmp_path: Path,
) -> None:
    from app.services import isolation_cleanup_service

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    merged = paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / merged.name
    source = paths.completed_archives / "20260701_资质整理" / "源文件" / "842白芷"
    expired_root = paths.root / "隔离区"

    results = isolation_cleanup_service.isolate_expired_archives(paths)

    assert [result.record.record_id for result in results] == [record_id]
    assert not merged.exists()
    assert not stamped.exists()
    assert source.exists()
    assert (expired_root / "合并完成" / "批次A" / merged.name).read_bytes() == b"merged"
    assert (
        expired_root / "已盖章的" / "广供检测章" / "批次A" / merged.name
    ).read_bytes() == b"stamped"
    assert (source / "report.pdf").read_bytes() == b"source"

    refreshed = MonitorRepository(monitor_database_path(paths)).get_record_detail(record_id)
    assert refreshed is not None
    assert refreshed.record.isolation_state == "isolated"
    assert refreshed.record.file_path == str(expired_root / "合并完成" / "批次A" / merged.name)
    assert refreshed.record.primary_stamped_file_path == str(
        expired_root / "已盖章的" / "广供检测章" / "批次A" / merged.name
    )
    assert refreshed.record.primary_source_path == str(source)
    payload = json.loads(results[0].manifest_path.read_text(encoding="utf-8"))
    assert payload["state"] == "completed"
    assert len(payload["targets"]) == 2


def test_corrected_quarantined_record_is_restored_to_completed_archive(
    tmp_path: Path,
) -> None:
    from app.services.isolation_cleanup_service import restore_corrected_archive_record

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    isolate_expired_archives(paths)
    repository = MonitorRepository(monitor_database_path(paths))
    corrected = repository.confirm_record(record_id, expiry_date="2030-01-01")

    assert corrected is not None
    result = restore_corrected_archive_record(paths, record_id)

    merged = paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / merged.name
    assert merged.read_bytes() == b"merged"
    assert stamped.read_bytes() == b"stamped"
    assert result.record.status == "normal"
    assert result.record.isolation_state == "active"
    payload = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert payload["state"] == "completed"
    assert len(payload["targets"]) == 2


def test_corrected_restore_rolls_back_files_and_database_paths_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from app.services.isolation_cleanup_service import (
        ExpiredArchiveIsolationError,
        restore_corrected_archive_record,
    )

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    isolate_expired_archives(paths)
    repository = MonitorRepository(monitor_database_path(paths))
    corrected = repository.confirm_record(record_id, expiry_date="2030-01-01")
    assert corrected is not None
    quarantine_path = Path(corrected.file_path)
    monkeypatch.setattr(MonitorRepository, "activate_record", lambda *_args, **_kwargs: None)

    try:
        restore_corrected_archive_record(paths, record_id)
    except ExpiredArchiveIsolationError:
        pass
    else:
        raise AssertionError("恢复失败时必须抛出异常")

    refreshed = repository.get_record_detail(record_id)
    assert refreshed is not None
    assert refreshed.record.file_path == str(quarantine_path)
    assert quarantine_path.is_file()
    assert not (paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf").exists()


def test_legacy_usable_cleared_record_in_archive_is_reactivated(tmp_path: Path) -> None:
    import sqlite3

    from app.services.isolation_cleanup_service import repair_legacy_usable_archive_states

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    record_id = _create_isolated_record(paths)
    repository = MonitorRepository(monitor_database_path(paths))
    record = repository.get_record_detail(record_id)
    assert record is not None
    # 直接创建 override 行模拟历史遗留状态（文件保留在归档目录）
    with sqlite3.connect(repository.database_path) as connection:
        connection.execute(
            """INSERT OR REPLACE INTO monitor_record_overrides (
                   file_path, status, expiry_date, isolation_state, cleared_at, updated_at
               ) VALUES (?, 'normal', '2030-01-01', 'cleared', '2026-07-23T12:00:00',
                         '2026-07-23T12:00:00')""",
            (record.record.file_path,),
        )

    repaired = repair_legacy_usable_archive_states(paths)
    refreshed = repository.get_record_detail(record_id)

    assert repaired == 1
    assert refreshed is not None
    assert refreshed.record.status == "normal"
    assert refreshed.record.isolation_state == "active"
    assert refreshed.record.cleared_at is None


def test_safe_isolation_batch_continues_after_one_record_fails(tmp_path: Path) -> None:
    from app.services.isolation_cleanup_service import sync_expired_archives

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    first_id = _create_isolated_record(paths)
    first = MonitorRepository(monitor_database_path(paths)).get_record_detail(first_id)
    assert first is not None
    first_target = paths.expired_archives / Path(first.record.file_path).relative_to(
        paths.completed_archives
    )
    first_target.parent.mkdir(parents=True, exist_ok=True)
    first_target.write_bytes(b"conflict")

    second_merged = paths.completed_archives / "合并完成" / "批次B" / "第二份.pdf"
    second_merged.parent.mkdir(parents=True, exist_ok=True)
    second_merged.write_bytes(b"second")
    repository = MonitorRepository(monitor_database_path(paths))
    snapshot = MonitorSnapshot(
        merged_documents=[
            MonitorMergedDocument(
                batch_name="批次B",
                file_name=second_merged.name,
                display_name=second_merged.stem,
                normalized_name=second_merged.stem,
                product_code=None,
                file_path=str(second_merged.resolve()),
                certificate_type="检测报告",
                key_date="2025-01-01",
                expiry_date="2026-01-01",
                status="expired",
                days_until_expiry=-180,
                rule_code="TEST_REPORT_ONE_YEAR",
                evidence_page=1,
                evidence_label="签发日期",
                evidence_text="签发日期 2025-01-01",
                evidence_source="text",
            )
        ]
    )
    repository.apply_archive_update(snapshot)

    result = sync_expired_archives(paths)

    assert len(result.isolated) == 1
    assert result.isolated[0].record.file_name == "第二份.pdf"
    assert len(result.failures) == 1
    assert result.failures[0].record_id == first_id
    assert "同名目标" in result.failures[0].message
