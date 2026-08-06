import sqlite3
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.monitor_index_service import (
    MonitorMergedDocument,
    MonitorSnapshot,
    MonitorStampedLink,
    monitor_database_path,
)
from app.services.monitor_repository import MonitorRepository
from app.services.qualification_access_service import (
    QualificationAccessError,
    assert_qualification_paths_usable,
    evaluate_qualification_paths,
)
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _expired_snapshot(merged: Path, stamped: Path) -> MonitorSnapshot:
    return MonitorSnapshot(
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
                days_until_expiry=-1,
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
    )


def _write_archived_pair(paths: ProjectPaths) -> tuple[Path, Path]:
    merged = paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / merged.name
    merged.parent.mkdir(parents=True, exist_ok=True)
    stamped.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"%PDF-1.4\n")
    stamped.write_bytes(b"%PDF-1.4\n")
    return merged, stamped


def test_expired_but_not_isolated_paths_remain_selectable(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, stamped = _write_archived_pair(paths)
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        _expired_snapshot(merged, stamped)
    )

    decisions = evaluate_qualification_paths(paths, [merged, stamped])

    # 过期不自动隔离：只要未手动隔离，选择/导出/盖章不被阻断
    assert [decision.selectable for decision in decisions] == [True, True]
    assert {decision.status for decision in decisions} == {"expired"}
    assert {decision.isolation_state for decision in decisions} == {"active"}
    assert all(decision.restriction_message == "" for decision in decisions)


def test_manually_isolated_expired_paths_are_not_selectable(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, stamped = _write_archived_pair(paths)
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        _expired_snapshot(merged, stamped)
    )
    with sqlite3.connect(monitor_database_path(paths)) as connection:
        connection.execute(
            """INSERT OR REPLACE INTO monitor_record_overrides (
                   file_path, status, expiry_date, isolation_state, isolated_at,
                   clear_after, updated_at
               ) VALUES (?, 'expired', '2026-01-01', 'isolated',
                         '2026-08-01T12:00:00', '2027-08-01T12:00:00',
                         '2026-08-01T12:00:00')""",
            (str(merged.resolve()),),
        )

    decisions = evaluate_qualification_paths(paths, [merged, stamped])

    # 手动隔离后才搜不到（用户约定）
    assert [decision.selectable for decision in decisions] == [False, False]
    assert {decision.isolation_state for decision in decisions} == {"isolated"}
    assert all("手动隔离" in decision.restriction_message for decision in decisions)


def test_assert_usable_allows_expired_but_not_isolated(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, stamped = _write_archived_pair(paths)
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        _expired_snapshot(merged, stamped)
    )

    # 过期未隔离不阻断使用；手动隔离后才报错
    assert_qualification_paths_usable(paths, [stamped])
    with sqlite3.connect(monitor_database_path(paths)) as connection:
        connection.execute(
            """INSERT OR REPLACE INTO monitor_record_overrides (
                   file_path, status, expiry_date, isolation_state, isolated_at,
                   clear_after, updated_at
               ) VALUES (?, 'expired', '2026-01-01', 'isolated',
                         '2026-08-01T12:00:00', '2027-08-01T12:00:00',
                         '2026-08-01T12:00:00')""",
            (str(merged.resolve()),),
        )
    with pytest.raises(QualificationAccessError, match="842白芷.pdf"):
        assert_qualification_paths_usable(paths, [stamped])


def test_unmonitored_external_pdf_remains_usable(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    external = tmp_path / "external" / "new.pdf"
    external.parent.mkdir()
    external.write_bytes(b"%PDF-1.4\n")

    decision = evaluate_qualification_paths(paths, [external])[0]

    assert decision.selectable is True
    assert decision.status == "unmonitored"


def test_missing_catalog_file_is_not_selectable(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    missing = tmp_path / "missing.pdf"

    decision = evaluate_qualification_paths(paths, [missing])[0]

    assert decision.selectable is False
    assert decision.status == "missing"
    assert "不存在" in decision.restriction_message


def test_access_check_repairs_legacy_usable_cleared_record(tmp_path: Path) -> None:
    import sqlite3

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, stamped = _write_archived_pair(paths)
    repository = MonitorRepository(monitor_database_path(paths))
    repository.replace_snapshot(_expired_snapshot(merged, stamped))
    # 直接创建 override 行模拟历史遗留状态（文件保留在归档目录）
    with sqlite3.connect(repository.database_path) as connection:
        connection.execute(
            """INSERT OR REPLACE INTO monitor_record_overrides (
                   file_path, status, expiry_date, isolation_state, cleared_at, updated_at
               ) VALUES (?, 'normal', '2030-01-01', 'cleared', '2026-07-23T12:00:00',
                         '2026-07-23T12:00:00')""",
            (str(merged.resolve()),),
        )

    decision = evaluate_qualification_paths(paths, [merged])[0]

    assert decision.selectable is True
    assert decision.status == "normal"
    assert decision.isolation_state == "active"


def test_assert_process_input_usable_uses_remote_archive_reference_for_workspace_inputs(
    tmp_path: Path,
) -> None:
    from app.services.input_source_state_service import (
        InputSourceState,
        MergedSourceType,
        save_current_input_source,
    )
    from app.services.qualification_access_service import assert_process_input_usable

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    workspace_pdf = paths.merged_documents / "842白芷.pdf"
    workspace_pdf.write_bytes(b"%PDF-1.4\n")
    reference_dir = (
        paths.system_data
        / "repository-cache"
        / "wecom"
        / "merged-rework"
        / "snapshot-1"
        / "合并完成"
        / "批次A"
    )
    reference_dir.mkdir(parents=True)
    reference_pdf = reference_dir / workspace_pdf.name
    reference_pdf.write_bytes(b"%PDF-1.4\n")
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / workspace_pdf.name
    stamped.parent.mkdir(parents=True, exist_ok=True)
    stamped.write_bytes(b"%PDF-1.4\n")
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        _expired_snapshot(reference_pdf, stamped)
    )
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.REMOTE_ARCHIVE,
            source_reference=reference_dir,
            workspace_directory=paths.merged_documents,
        ),
    )

    # 过期未隔离不阻断处理输入（过期不自动隔离）
    assert_process_input_usable(paths, paths.merged_documents)


def test_unified_ledger_blocked_current_certificate_prevents_use(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, _stamped = _write_archived_pair(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name=merged.name,
        display_name=merged.stem,
        normalized_name=merged.stem,
        product_code=None,
        file_path=str(merged.resolve()),
        relative_path=merged.relative_to(paths.completed_archives).as_posix(),
        sha256="d" * 64,
        file_size=merged.stat().st_size,
        page_count=1,
    )
    certificate_id = ledger.add_certificate_instance(
        registration.document_version_id,
        certificate_type="inspection_report",
        validity_status="expired",
        usage_status="blocked",
    )
    ledger.link_certificate_to_product_slot(
        registration.product_bag.product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=True,
    )

    decision = evaluate_qualification_paths(paths, [merged])[0]

    assert decision.selectable is False
    assert decision.status == "expired"
    assert "统一台账" in decision.restriction_message


def test_unified_ledger_expired_but_not_blocked_certificate_remains_usable(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, _stamped = _write_archived_pair(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name=merged.name,
        display_name=merged.stem,
        normalized_name=merged.stem,
        product_code=None,
        file_path=str(merged.resolve()),
        relative_path=merged.relative_to(paths.completed_archives).as_posix(),
        sha256="f" * 64,
        file_size=merged.stat().st_size,
        page_count=1,
    )
    certificate_id = ledger.add_certificate_instance(
        registration.document_version_id,
        certificate_type="inspection_report",
        validity_status="expired",
        usage_status="usable",
    )
    ledger.link_certificate_to_product_slot(
        registration.product_bag.product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=True,
    )

    decision = evaluate_qualification_paths(paths, [merged])[0]

    # 证书过期但未业务禁用：不阻断使用（过期不自动隔离）
    assert decision.selectable is True


def test_unified_ledger_missing_required_certificate_issue_prevents_backend_use(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, _stamped = _write_archived_pair(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name=merged.name,
        display_name=merged.stem,
        normalized_name=merged.stem,
        product_code=None,
        file_path=str(merged.resolve()),
        relative_path=merged.relative_to(paths.completed_archives).as_posix(),
        sha256="e" * 64,
        file_size=merged.stat().st_size,
        page_count=1,
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO product_issue_records (
                issue_id, product_id, document_version_id, issue_type,
                issue_status, severity, message, evidence_json,
                rule_version, created_at
            ) VALUES ('ISSUE-MISSING', ?, ?, 'required_certificate_missing',
                      'open', 'blocking', '缺少当前检测报告。', '{}',
                      'status-v1', '2026-07-27')""",
            (
                registration.product_bag.product_id,
                registration.document_version_id,
            ),
        )

    decision = evaluate_qualification_paths(paths, [merged])[0]

    assert decision.selectable is False
    assert decision.status == "blocked"
    assert decision.restriction_message == "缺少当前检测报告。"
