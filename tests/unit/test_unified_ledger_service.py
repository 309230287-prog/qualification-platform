from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.unified_ledger_service import (
    UnifiedLedger,
    create_change_package,
    merge_change_packages,
    merge_repository_change_packages,
    migrate_legacy_databases,
    publish_versioned_snapshot,
    refresh_local_mirror,
    unified_ledger_path,
)


def _legacy_catalog(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE catalog_documents (
                id INTEGER PRIMARY KEY, source_type TEXT, stamp_name TEXT,
                batch_name TEXT, file_name TEXT, display_name TEXT,
                normalized_name TEXT, product_code TEXT, file_path TEXT,
                indexed_at TEXT
            )"""
        )
        connection.execute(
            "INSERT INTO catalog_documents VALUES (1, 'merged', NULL, ?, ?, ?, ?, ?, ?, ?)",
            (
                "20260720_批次",
                "001白菜.pdf",
                "白菜",
                "白菜",
                "001",
                r"D:\archive\001白菜.pdf",
                "2026-07-20T10:00:00",
            ),
        )


def _legacy_monitor(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE monitor_merged_documents (
                id INTEGER PRIMARY KEY, batch_name TEXT, file_name TEXT,
                display_name TEXT, normalized_name TEXT, product_code TEXT,
                file_path TEXT, certificate_type TEXT, key_date TEXT,
                expiry_date TEXT, status TEXT, days_until_expiry INTEGER,
                rule_code TEXT, evidence_page INTEGER, evidence_label TEXT,
                evidence_text TEXT, evidence_source TEXT, indexed_at TEXT
            )"""
        )
        connection.execute(
            """INSERT INTO monitor_merged_documents VALUES (
                1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )""",
            (
                "20260720_批次",
                "001白菜.pdf",
                "白菜",
                "白菜",
                "001",
                r"D:\archive\001白菜.pdf",
                "检测报告",
                "2026-07-01",
                "2027-07-01",
                "normal",
                346,
                "REPORT_ONE_YEAR",
                1,
                "检测日期",
                "2026-07-01",
                "ocr",
                "2026-07-20T10:00:00",
            ),
        )
        connection.execute(
            """CREATE TABLE monitor_record_overrides (
                file_path TEXT PRIMARY KEY, isolation_state TEXT,
                isolated_at TEXT, clear_after TEXT, cleared_at TEXT,
                confirmed_at TEXT, note TEXT, updated_at TEXT
            )"""
        )


def test_unified_ledger_path_uses_project_local_active_pointer(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    default_path = paths.system_data / "ledger" / "qualification_ledger.sqlite3"

    assert unified_ledger_path(paths) == default_path

    pointer = paths.system_data / "ledger" / "active-ledger.json"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "database_path": "系统数据/0.1.19换核/影子库.sqlite3",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert (
        unified_ledger_path(paths)
        == (paths.system_data / "0.1.19换核" / "影子库.sqlite3").resolve()
    )


def test_unified_ledger_path_rejects_pointer_outside_project(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pointer = paths.system_data / "ledger" / "active-ledger.json"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps({"schema_version": 1, "database_path": "../../outside.sqlite3"}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="正式台账指针"):
        unified_ledger_path(paths)


def test_migrate_legacy_catalog_and_monitor_into_unified_schema(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    catalog = paths.system_data / "catalog" / "qualification_catalog.sqlite3"
    monitor = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    _legacy_catalog(catalog)
    _legacy_monitor(monitor)

    result = migrate_legacy_databases(paths)

    assert result.document_count == 1
    assert result.certificate_count == 1
    ledger = UnifiedLedger(result.database_path)
    assert ledger.table_names() >= {
        "repositories",
        "archive_batches",
        "documents",
        "document_relations",
        "certificate_dates",
        "isolation_records",
        "stamps",
        "sync_packages",
        "operation_events",
        "schema_migrations",
        "ledger_conflicts",
    }
    document = ledger.fetch_documents()[0]
    assert document["display_name"] == "白菜"
    assert document["product_code"] == "001"
    certificate = ledger.fetch_certificate_dates()[0]
    assert certificate["certificate_type"] == "检测报告"
    assert certificate["expiry_date"] == "2027-07-01"
    assert result.backup_paths == (
        catalog.with_suffix(".sqlite3.p4-backup"),
        monitor.with_suffix(".sqlite3.p4-backup"),
    )
    report = json.loads(result.migration_report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["migration_mode"] == "independent_v2_database"
    assert report["status"] == "completed"
    assert report["destination"]["path"] == str(result.database_path)
    assert report["destination"]["document_count"] == 1
    assert report["destination"]["certificate_count"] == 1
    assert report["destination"]["database_schema_version"] == 14
    assert report["sources"]["catalog"]["path"] == str(catalog)
    assert report["sources"]["catalog"]["sha256"]
    assert report["sources"]["catalog"]["record_counts"]["catalog_documents"] == 1
    assert report["sources"]["monitor"]["path"] == str(monitor)
    assert report["sources"]["monitor"]["record_counts"]["monitor_merged_documents"] == 1
    assert report["sources"]["monitor"]["record_counts"]["monitor_record_overrides"] == 0
    assert report["backups"] == [str(path) for path in result.backup_paths]


def test_failed_migration_keeps_previous_ledger_and_backups(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    catalog = paths.system_data / "catalog" / "qualification_catalog.sqlite3"
    monitor = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    _legacy_catalog(catalog)
    monitor.parent.mkdir(parents=True, exist_ok=True)
    monitor.write_bytes(b"not sqlite")
    ledger_path = paths.system_data / "ledger" / "qualification_ledger.sqlite3"
    ledger_path.parent.mkdir(parents=True)
    ledger_path.write_bytes(b"existing-ledger")

    with pytest.raises(sqlite3.DatabaseError):
        migrate_legacy_databases(paths)

    assert ledger_path.read_bytes() == b"existing-ledger"
    assert catalog.with_suffix(".sqlite3.p4-backup").is_file()
    assert monitor.with_suffix(".sqlite3.p4-backup").read_bytes() == b"not sqlite"


def test_migration_preflight_rejects_when_disk_space_is_insufficient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    catalog = paths.system_data / "catalog" / "qualification_catalog.sqlite3"
    monitor = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    _legacy_catalog(catalog)
    _legacy_monitor(monitor)
    ledger_path = paths.system_data / "ledger" / "qualification_ledger.sqlite3"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_bytes(b"existing-v2-ledger")

    class _LowDiskUsage:
        total = 1024
        used = 1023
        free = 1

    monkeypatch.setattr(
        "app.services.unified_ledger_service.shutil.disk_usage",
        lambda _path: _LowDiskUsage(),
    )

    with pytest.raises(OSError, match="磁盘空间不足"):
        migrate_legacy_databases(paths)

    assert ledger_path.read_bytes() == b"existing-v2-ledger"
    assert not catalog.with_suffix(".sqlite3.p4-backup").exists()
    assert not monitor.with_suffix(".sqlite3.p4-backup").exists()


def _document_event(event_id: str, entity_version: int, sha256: str, *, name: str = "白菜") -> dict:
    return {
        "schema_version": 1,
        "event_id": event_id,
        "repository_id": "lan-main",
        "terminal_id": "TERM-A",
        "entity_type": "document",
        "entity_id": "DOC-001",
        "entity_version": entity_version,
        "operation": "upsert",
        "occurred_at": "2026-07-20T12:00:00+08:00",
        "payload": {
            "batch_id": "BATCH-001",
            "archive_kind": "merged",
            "batch_name": "20260720_批次",
            "file_name": "001白菜.pdf",
            "display_name": name,
            "normalized_name": name,
            "product_code": "001",
            "file_path": "合并完成/20260720_批次/001白菜.pdf",
            "file_size": 10,
            "sha256": sha256,
        },
    }


def test_change_package_is_immutable_and_duplicate_event_is_idempotent(tmp_path: Path) -> None:
    package_dir = tmp_path / "packages"
    event = _document_event("EVT-001", 1, "a" * 64)
    package = create_change_package(package_dir, [event], package_id="PKG-001")

    same = create_change_package(package_dir, [event], package_id="PKG-001")
    assert same == package
    with pytest.raises(FileExistsError):
        create_change_package(
            package_dir,
            [_document_event("EVT-002", 1, "b" * 64)],
            package_id="PKG-001",
        )

    ledger_path = tmp_path / "ledger.sqlite3"
    first = merge_change_packages(ledger_path, [package])
    second = merge_change_packages(ledger_path, [package])
    assert first.applied_count == 1
    assert second.applied_count == 0
    assert second.duplicate_count == 1
    assert len(UnifiedLedger(ledger_path).fetch_documents()) == 1


def test_two_terminals_out_of_order_and_conflicting_events(tmp_path: Path) -> None:
    package_dir = tmp_path / "packages"
    newer = _document_event("EVT-NEW", 2, "b" * 64, name="大白菜")
    newer["terminal_id"] = "TERM-B"
    older = _document_event("EVT-OLD", 1, "a" * 64)
    conflict = _document_event("EVT-CONFLICT", 2, "c" * 64, name="白菜冲突")
    conflict["terminal_id"] = "TERM-C"
    p_new = create_change_package(package_dir, [newer], package_id="PKG-NEW")
    p_old = create_change_package(package_dir, [older], package_id="PKG-OLD")
    p_conflict = create_change_package(package_dir, [conflict], package_id="PKG-CONFLICT")

    result = merge_change_packages(tmp_path / "ledger.sqlite3", [p_new, p_old, p_conflict])

    assert result.applied_count == 1
    assert result.stale_count == 1
    assert result.conflict_count == 1
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    assert ledger.fetch_documents()[0]["display_name"] == "大白菜"
    assert ledger.fetch_conflicts()[0]["event_id"] == "EVT-CONFLICT"


def test_snapshot_publish_is_versioned_and_failure_keeps_current_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(ledger_path)
    ledger.ensure_schema()
    remote_database = tmp_path / "remote" / "数据库"
    first = publish_versioned_snapshot(ledger_path, remote_database, version="20260720T120000")
    current_path = remote_database / "current.json"
    original_pointer = current_path.read_bytes()

    def fail_replace(source: Path, target: Path) -> None:
        raise OSError("network interrupted")

    monkeypatch.setattr("app.services.unified_ledger_service._atomic_replace", fail_replace)
    with pytest.raises(OSError, match="network interrupted"):
        publish_versioned_snapshot(ledger_path, remote_database, version="20260720T130000")

    assert current_path.read_bytes() == original_pointer
    assert json.loads(original_pointer)["version"] == first.version


def test_refresh_local_mirror_is_atomic_and_keeps_last_valid_copy_when_offline(
    tmp_path: Path,
) -> None:
    remote_database = tmp_path / "remote" / "数据库"
    ledger_path = tmp_path / "source.sqlite3"
    UnifiedLedger(ledger_path).ensure_schema()
    published = publish_versioned_snapshot(ledger_path, remote_database, version="20260720T120000")
    mirror = tmp_path / "cache" / "ledger.sqlite3"

    first = refresh_local_mirror(remote_database, mirror)
    assert first.version == published.version
    original = mirror.read_bytes()
    (remote_database / "current.json").unlink()

    offline = refresh_local_mirror(remote_database, mirror, allow_offline=True)
    assert offline.offline is True
    assert mirror.read_bytes() == original
    with pytest.raises(FileNotFoundError):
        refresh_local_mirror(remote_database, mirror, allow_offline=False)


def test_same_version_same_payload_from_another_event_is_stale_not_conflict(
    tmp_path: Path,
) -> None:
    package_dir = tmp_path / "packages"
    first_event = _document_event("EVT-SAME-1", 1, "a" * 64)
    second_event = _document_event("EVT-SAME-2", 1, "a" * 64)
    first = create_change_package(package_dir, [first_event], package_id="PKG-SAME-1")
    second = create_change_package(package_dir, [second_event], package_id="PKG-SAME-2")
    ledger_path = tmp_path / "ledger.sqlite3"

    result = merge_change_packages(ledger_path, [first, second])

    assert result.applied_count == 1
    assert result.stale_count == 1
    assert result.conflict_count == 0
    assert UnifiedLedger(ledger_path).fetch_conflicts() == []


def test_repository_package_merge_uses_local_working_copy_and_is_idempotent(
    tmp_path: Path,
) -> None:
    remote_database = tmp_path / "remote" / "数据库"
    package_dir = remote_database / "台账变更包"
    first = _document_event("EVT-REMOTE-1", 1, "a" * 64)
    second = _document_event("EVT-REMOTE-2", 1, "b" * 64, name="萝卜")
    second["entity_id"] = "DOC-002"
    second["payload"]["file_name"] = "002萝卜.pdf"
    second["payload"]["file_path"] = "合并完成/20260720_批次/002萝卜.pdf"
    create_change_package(package_dir, [first], package_id="PKG-REMOTE-1")
    create_change_package(package_dir, [second], package_id="PKG-REMOTE-2")

    merged = merge_repository_change_packages(
        remote_database, tmp_path / "local-work", version="20260720T140000"
    )

    assert merged.merge_result.applied_count == 2
    assert merged.snapshot is not None
    assert merged.snapshot.version == "20260720T140000"
    mirror = tmp_path / "mirror" / "ledger.sqlite3"
    refresh_local_mirror(remote_database, mirror)
    assert len(UnifiedLedger(mirror).fetch_documents()) == 2
    current_before = (remote_database / "current.json").read_bytes()

    repeated = merge_repository_change_packages(
        remote_database, tmp_path / "local-work", version="20260720T150000"
    )

    assert repeated.merge_result.duplicate_count == 2
    assert repeated.snapshot is None
    assert (remote_database / "current.json").read_bytes() == current_before


def test_mirror_rejects_pointer_escape_and_bad_hash_without_replacing_cache(
    tmp_path: Path,
) -> None:
    remote_database = tmp_path / "remote" / "数据库"
    source = tmp_path / "source.sqlite3"
    UnifiedLedger(source).ensure_schema()
    publish_versioned_snapshot(source, remote_database, version="20260720T160000")
    mirror = tmp_path / "cache" / "ledger.sqlite3"
    refresh_local_mirror(remote_database, mirror)
    original = mirror.read_bytes()
    pointer_path = remote_database / "current.json"
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))

    pointer["snapshot"] = "../../outside.sqlite3"
    pointer_path.write_text(json.dumps(pointer, ensure_ascii=False), encoding="utf-8")
    escaped = refresh_local_mirror(remote_database, mirror, allow_offline=True)
    assert escaped.offline is True
    assert mirror.read_bytes() == original

    pointer["snapshot"] = "台账快照/qualification-ledger-20260720T160000.sqlite3"
    pointer["sha256"] = "0" * 64
    pointer_path.write_text(json.dumps(pointer, ensure_ascii=False), encoding="utf-8")
    bad_hash = refresh_local_mirror(remote_database, mirror, allow_offline=True)
    assert bad_hash.offline is True
    assert mirror.read_bytes() == original


def test_company_match_includes_food_operation_license(tmp_path: Path) -> None:
    """T5.2: 食品经营许可证槽位纳入厂商比对配置。"""
    from app.services.unified_ledger_service import _COMPANY_MATCH_SLOT_LABELS

    assert "food_operation_license" in _COMPANY_MATCH_SLOT_LABELS
    assert _COMPANY_MATCH_SLOT_LABELS["food_operation_license"] == "食品经营许可证公司名称"
