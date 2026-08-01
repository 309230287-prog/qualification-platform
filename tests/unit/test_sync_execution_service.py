import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.local_settings import LocalSettingsStore, MachineSettings
from app.core.paths import ProjectPaths
from app.core.repository_adapter import LanFileRepositoryAdapter, WeComDriveRepositoryAdapter
from app.services.data_scope_service import resolve_data_scope
from app.services.operation_log_service import operation_log_service
from app.services.remote_ledger_query_service import RemoteLedgerCatalogRepository
from app.services.repository_config_store import save_repository_config
from app.services.sync_execution_service import execute_ready_sync_tasks, retry_sync_task
from app.services.sync_state_service import (
    ArchiveKind,
    SyncStatus,
    SyncTarget,
    create_archive_sync_record,
    enqueue_sync_tasks,
    load_archive_sync_records,
    load_sync_tasks,
)
from app.services.unified_ledger_service import (
    UnifiedLedger,
    create_archive_change_package,
    merge_repository_change_packages,
    refresh_local_mirror,
)


def _write(path: Path, data: bytes = b"pdf") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _queued_batch(
    paths: ProjectPaths,
    targets: tuple[SyncTarget, ...],
    *,
    batch_name: str = "20260720_批次",
    product_name: str = "产品A",
    data: bytes = b"qualification",
):
    archive_dir = paths.completed_archives / "已盖章的" / "广供检测章" / batch_name
    _write(archive_dir / f"{product_name}.pdf", data)
    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.STAMPED,
        batch_name=batch_name,
        archive_directory=archive_dir,
        stamp_name="广供检测章",
        selected_targets=targets,
    )
    return record, enqueue_sync_tasks(paths, record)


def test_two_targets_upload_independently_and_report_real_progress(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    record, tasks = _queued_batch(paths, (SyncTarget.LAN, SyncTarget.WECOM))
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    events = []

    results = execute_ready_sync_tasks(
        paths,
        {
            SyncTarget.LAN: LanFileRepositoryAdapter(lan_root),
            SyncTarget.WECOM: WeComDriveRepositoryAdapter(None),
        },
        on_progress=events.append,
    )

    assert results[SyncTarget.LAN].status is SyncStatus.UPLOADED
    assert results[SyncTarget.WECOM].status is SyncStatus.FAILED
    assert (
        lan_root / "已盖章的" / "广供检测章" / "20260720_批次" / "产品A.pdf"
    ).read_bytes() == b"qualification"
    assert (record.archive_directory / "产品A.pdf").read_bytes() == b"qualification"
    states = load_archive_sync_records(paths)[record.archive_id].targets
    assert states[SyncTarget.LAN].status is SyncStatus.UPLOADED
    assert states[SyncTarget.WECOM].status is SyncStatus.FAILED
    assert any(
        event.stage == "published" and event.bytes_completed == event.bytes_total
        for event in events
    )
    _, log_text = operation_log_service.read(paths.root)
    assert "目标=lan" in log_text
    assert "目标=wecom" in log_text
    assert "批次=20260720_批次" in log_text


def test_retry_only_failed_target_and_does_not_repeat_uploaded_target(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN, SyncTarget.WECOM))
    lan_root = tmp_path / "lan"
    wecom_root = tmp_path / "wecom"
    lan_root.mkdir()
    execute_ready_sync_tasks(
        paths,
        {
            SyncTarget.LAN: LanFileRepositoryAdapter(lan_root),
            SyncTarget.WECOM: WeComDriveRepositoryAdapter(None),
        },
    )
    wecom_root.mkdir()
    failed_task = next(
        task for task in load_sync_tasks(paths).values() if task.target is SyncTarget.WECOM
    )

    retried = retry_sync_task(paths, failed_task.sync_id, WeComDriveRepositoryAdapter(wecom_root))

    assert retried.status is SyncStatus.UPLOADED
    lan_task = next(
        task for task in load_sync_tasks(paths).values() if task.target is SyncTarget.LAN
    )
    assert lan_task.status is SyncStatus.UPLOADED
    assert lan_task.retry_count == 0
    assert (wecom_root / "已盖章的" / "广供检测章" / "20260720_批次" / "产品A.pdf").is_file()


def test_same_content_is_idempotent_but_different_content_conflicts(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    task = tasks[0]
    lan_root = tmp_path / "lan"
    existing = lan_root / "已盖章的" / "广供检测章" / "20260720_批次" / "产品A.pdf"
    _write(existing, b"qualification")

    first = retry_sync_task(paths, task.sync_id, LanFileRepositoryAdapter(lan_root))
    assert first.status is SyncStatus.UPLOADED

    paths2 = ProjectPaths(tmp_path / "workspace2")
    paths2.initialize()
    _record2, tasks2 = _queued_batch(paths2, (SyncTarget.LAN,))
    existing.write_bytes(b"different")
    second = retry_sync_task(paths2, tasks2[0].sync_id, LanFileRepositoryAdapter(lan_root))
    assert second.status is SyncStatus.FAILED
    assert "冲突" in second.error
    assert existing.read_bytes() == b"different"


def test_retry_rejects_uploaded_task(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    uploaded = retry_sync_task(paths, tasks[0].sync_id, LanFileRepositoryAdapter(lan_root))
    repeated = retry_sync_task(paths, uploaded.sync_id, LanFileRepositoryAdapter(lan_root))
    assert repeated.status is SyncStatus.UPLOADED
    assert repeated.retry_count == uploaded.retry_count


def test_sync_log_masks_sensitive_values(tmp_path: Path) -> None:
    from app.services import sync_execution_service

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    sync_execution_service._log(
        paths,
        tasks[0],
        "connecting",
        "failed",
        "Password=abc123 token:xyz 密码=中文口令 恢复码:778899",
    )

    _, log_text = operation_log_service.read(paths.root)
    assert "abc123" not in log_text
    assert "xyz" not in log_text
    assert "中文口令" not in log_text
    assert "778899" not in log_text
    assert log_text.count("[敏感字段]") == 4


def _terminal_store(path: Path) -> LocalSettingsStore:
    store = LocalSettingsStore(path)
    store.save(MachineSettings(terminal_id="QP-TEST001", terminal_name="测试终端"))
    return store


def test_successful_archive_publish_also_publishes_immutable_ledger_package(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    lan_root = tmp_path / "lan"
    lan_root.mkdir()

    uploaded = retry_sync_task(
        paths,
        tasks[0].sync_id,
        LanFileRepositoryAdapter(lan_root),
        terminal_settings_store=_terminal_store(tmp_path / "machine.json"),
    )

    assert uploaded.status is SyncStatus.UPLOADED
    packages = list((lan_root / "数据库" / "台账变更包").glob("*.json"))
    assert len(packages) == 1
    payload = __import__("json").loads(packages[0].read_text(encoding="utf-8"))
    assert payload["event_count"] == 2
    event = next(item for item in payload["events"] if item["entity_type"] == "document")
    assert event["terminal_id"] == "QP-TEST001"
    assert event["payload"]["archive_kind"] == "stamped"
    assert event["payload"]["stamp_name"] == "广供检测章"
    assert event["payload"]["file_path"].startswith("已盖章的/广供检测章/")

    assert (lan_root / "数据库" / "current.json").is_file()
    merged = merge_repository_change_packages(
        lan_root / "数据库", tmp_path / "ledger-work", version="20260720T170000"
    )
    assert merged.merge_result.duplicate_count == 2
    assert merged.snapshot is None
    mirror = tmp_path / "mirror.sqlite3"
    refresh_local_mirror(lan_root / "数据库", mirror)
    assert UnifiedLedger(mirror).fetch_documents()[0]["stamp_name"] == "广供检测章"


def test_failed_archive_publish_does_not_create_ledger_package(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))

    failed = retry_sync_task(
        paths,
        tasks[0].sync_id,
        LanFileRepositoryAdapter(tmp_path / "missing-lan"),
        terminal_settings_store=_terminal_store(tmp_path / "machine.json"),
    )

    assert failed.status is SyncStatus.FAILED
    assert not (tmp_path / "数据库" / "台账变更包").exists()


def test_archive_change_package_is_stable_across_retry_and_carries_monitor_dates(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    task = tasks[0]
    monitor = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    monitor.parent.mkdir(parents=True, exist_ok=True)
    merged_path = str(paths.completed_archives / "合并完成" / task.batch_name / "产品A.pdf")
    with sqlite3.connect(monitor) as connection:
        connection.execute(
            "CREATE TABLE monitor_stamped_links (merged_file_path TEXT, file_path TEXT)"
        )
        connection.execute(
            """CREATE TABLE monitor_certificate_details (
                merged_file_path TEXT, sequence INTEGER, certificate_type TEXT,
                key_date TEXT, expiry_date TEXT, status TEXT,
                days_until_expiry INTEGER, rule_code TEXT, evidence_page INTEGER,
                evidence_label TEXT, evidence_text TEXT, evidence_source TEXT,
                indexed_at TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE monitor_record_overrides (
                file_path TEXT, isolation_state TEXT, isolated_at TEXT, clear_after TEXT,
                cleared_at TEXT, confirmed_at TEXT, note TEXT, updated_at TEXT
            )"""
        )
        connection.execute(
            "INSERT INTO monitor_stamped_links VALUES (?, ?)",
            (merged_path, str(task.files[0].local_path)),
        )
        connection.execute(
            """INSERT INTO monitor_certificate_details VALUES (
                ?, 0, '检测报告', '2026-07-01', '2027-07-01', 'normal', 346,
                'REPORT_ONE_YEAR', 1, '检测日期', '2026-07-01', 'ocr',
                '2026-07-20T10:00:00'
            )""",
            (merged_path,),
        )
        connection.execute(
            """INSERT INTO monitor_record_overrides VALUES (
                ?, 'active', NULL, NULL, NULL, NULL, '正常',
                '2026-07-20T10:00:00'
            )""",
            (merged_path,),
        )

    first = create_archive_change_package(paths, task, terminal_id="QP-TEST001")
    repeated = create_archive_change_package(
        paths, replace(task, updated_at="2026-07-20T23:59:59"), terminal_id="QP-TEST001"
    )

    assert repeated == first
    payload = __import__("json").loads(first.read_text(encoding="utf-8"))
    entity_types = {event["entity_type"] for event in payload["events"]}
    assert entity_types >= {"document", "certificate_date", "isolation_record", "stamp"}


def test_interrupted_sync_keeps_local_archive_and_can_resume_by_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    record, tasks = _queued_batch(paths, (SyncTarget.LAN,))
    task = tasks[0]
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    interrupted_adapter = LanFileRepositoryAdapter(lan_root)

    def interrupt_upload(_package):
        raise OSError("simulated network interruption")

    monkeypatch.setattr(interrupted_adapter, "stage_upload", interrupt_upload)

    interrupted = retry_sync_task(paths, task.sync_id, interrupted_adapter)

    assert interrupted.status is SyncStatus.FAILED
    assert "network interruption" in interrupted.error
    assert (record.archive_directory / "产品A.pdf").read_bytes() == b"qualification"
    assert not (lan_root / "已盖章的").exists()

    events = []
    resumed = retry_sync_task(
        paths,
        task.sync_id,
        LanFileRepositoryAdapter(lan_root),
        on_progress=events.append,
    )

    assert resumed.status is SyncStatus.UPLOADED
    assert resumed.retry_count == 1
    assert (record.archive_directory / "产品A.pdf").read_bytes() == b"qualification"
    assert (
        lan_root / "已盖章的" / "广供检测章" / "20260720_批次" / "产品A.pdf"
    ).read_bytes() == b"qualification"
    assert [event.bytes_completed for event in events] == sorted(
        event.bytes_completed for event in events
    )
    assert events[-1].stage == "published"
    assert events[-1].bytes_completed == events[-1].bytes_total


def test_uploaded_archive_becomes_searchable_on_second_terminal(tmp_path: Path) -> None:
    terminal_a = ProjectPaths(tmp_path / "terminal-a")
    terminal_b = ProjectPaths(tmp_path / "terminal-b")
    terminal_a.initialize()
    terminal_b.initialize()
    shared_lan = tmp_path / "shared-lan"
    shared_lan.mkdir()
    _record, _tasks = _queued_batch(terminal_a, (SyncTarget.LAN,))
    save_repository_config(
        terminal_b,
        {
            "schema_version": 1,
            "config_version": 1,
            "mode": "connected",
            "lan": {
                "enabled": True,
                "display_name": "局域网资料库",
                "archive_root": str(shared_lan),
            },
            "wecom": {"enabled": False, "display_name": "企业微信微盘"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )
    settings_a = LocalSettingsStore(tmp_path / "terminal-a-settings.json")
    settings_a.save(MachineSettings(last_project_root=terminal_a.root))

    results = execute_ready_sync_tasks(
        terminal_a,
        {SyncTarget.LAN: LanFileRepositoryAdapter(shared_lan)},
        terminal_settings_store=settings_a,
    )

    assert results[SyncTarget.LAN].status is SyncStatus.UPLOADED
    scope = resolve_data_scope(terminal_b, "lan")
    documents = RemoteLedgerCatalogRepository(scope).list_documents("stamped")
    assert len(documents) == 1
    assert documents[0].display_name == "产品A"
    assert documents[0].stamp_name == "广供检测章"
    assert Path(documents[0].file_path).read_bytes() == b"qualification"


def test_pending_local_archive_is_not_visible_to_second_terminal(tmp_path: Path) -> None:
    terminal_a = ProjectPaths(tmp_path / "terminal-a")
    terminal_b = ProjectPaths(tmp_path / "terminal-b")
    terminal_a.initialize()
    terminal_b.initialize()
    shared_lan = tmp_path / "shared-lan"
    shared_lan.mkdir()
    empty_ledger = tmp_path / "empty.sqlite3"
    UnifiedLedger(empty_ledger).ensure_schema()
    from app.services.unified_ledger_service import publish_versioned_snapshot

    publish_versioned_snapshot(empty_ledger, shared_lan / "数据库", version="initial")
    _queued_batch(terminal_a, (SyncTarget.LAN,))
    save_repository_config(
        terminal_b,
        {
            "schema_version": 1,
            "config_version": 1,
            "mode": "connected",
            "lan": {
                "enabled": True,
                "display_name": "局域网资料库",
                "archive_root": str(shared_lan),
            },
            "wecom": {"enabled": False, "display_name": "企业微信微盘"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )

    scope = resolve_data_scope(terminal_b, "lan")

    assert RemoteLedgerCatalogRepository(scope).list_documents("stamped") == []


def test_two_terminals_publish_distinct_batches_into_one_shared_ledger(tmp_path: Path) -> None:
    terminal_a = ProjectPaths(tmp_path / "terminal-a")
    terminal_b = ProjectPaths(tmp_path / "terminal-b")
    terminal_c = ProjectPaths(tmp_path / "terminal-c")
    for terminal in (terminal_a, terminal_b, terminal_c):
        terminal.initialize()
    shared_lan = tmp_path / "shared-lan"
    shared_lan.mkdir()
    _queued_batch(terminal_a, (SyncTarget.LAN,), batch_name="批次A", product_name="白菜")
    _queued_batch(terminal_b, (SyncTarget.LAN,), batch_name="批次B", product_name="萝卜")
    adapter = LanFileRepositoryAdapter(shared_lan)

    result_a = execute_ready_sync_tasks(terminal_a, {SyncTarget.LAN: adapter})
    result_b = execute_ready_sync_tasks(terminal_b, {SyncTarget.LAN: adapter})
    save_repository_config(
        terminal_c,
        {
            "schema_version": 1,
            "config_version": 1,
            "mode": "connected",
            "lan": {
                "enabled": True,
                "display_name": "局域网资料库",
                "archive_root": str(shared_lan),
            },
            "wecom": {"enabled": False, "display_name": "企业微信微盘"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )

    documents = RemoteLedgerCatalogRepository(resolve_data_scope(terminal_c, "lan")).list_documents(
        "stamped"
    )

    assert result_a[SyncTarget.LAN].status is SyncStatus.UPLOADED
    assert result_b[SyncTarget.LAN].status is SyncStatus.UPLOADED
    assert {item.display_name for item in documents} == {"白菜", "萝卜"}


def test_second_terminal_keeps_last_valid_search_view_offline_and_refreshes_after_recovery(
    tmp_path: Path,
) -> None:
    terminal_a = ProjectPaths(tmp_path / "terminal-a")
    terminal_b = ProjectPaths(tmp_path / "terminal-b")
    terminal_a.initialize()
    terminal_b.initialize()
    shared_lan = tmp_path / "shared-lan"
    shared_lan.mkdir()
    _queued_batch(terminal_a, (SyncTarget.LAN,), batch_name="批次A", product_name="白菜")
    execute_ready_sync_tasks(terminal_a, {SyncTarget.LAN: LanFileRepositoryAdapter(shared_lan)})
    save_repository_config(
        terminal_b,
        {
            "schema_version": 1,
            "config_version": 1,
            "mode": "connected",
            "lan": {
                "enabled": True,
                "display_name": "局域网资料库",
                "archive_root": str(shared_lan),
            },
            "wecom": {"enabled": False, "display_name": "企业微信微盘"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )
    online_scope = resolve_data_scope(terminal_b, "lan")
    assert {
        item.display_name
        for item in RemoteLedgerCatalogRepository(online_scope).list_documents("stamped")
    } == {"白菜"}

    pointer = shared_lan / "数据库" / "current.json"
    saved_pointer = pointer.read_bytes()
    pointer.unlink()
    offline_scope = resolve_data_scope(terminal_b, "lan")
    offline_documents = RemoteLedgerCatalogRepository(offline_scope).list_documents("stamped")

    assert offline_scope.offline is True
    assert {item.display_name for item in offline_documents} == {"白菜"}

    pointer.write_bytes(saved_pointer)
    recovered_scope = resolve_data_scope(terminal_b, "lan")
    assert recovered_scope.offline is False
    assert {
        item.display_name
        for item in RemoteLedgerCatalogRepository(recovered_scope).list_documents("stamped")
    } == {"白菜"}
