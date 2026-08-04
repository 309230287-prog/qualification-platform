from __future__ import annotations

from pathlib import Path

import pytest
from reportlab.pdfgen import canvas

from app.core.paths import ProjectPaths
from app.services.monitor_ingestion_service import (
    consume_monitor_archive_outbox,
    enqueue_archive_batch_for_monitor,
    list_monitor_ingestion_events,
    monitor_archive_outbox_path,
    process_monitor_ingestion_events,
    reconcile_monitor_archive_registrations,
    register_monitor_source,
    resolve_monitor_ingestion_event_identity,
)
from app.services.operation_log_service import operation_log_service
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _write_pdf(path: Path, *, label: str = "archive-pdf") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = canvas.Canvas(str(path), pagesize=(595.28, 841.89))
    document.setFont("Helvetica", 12)
    document.drawString(72, 760, label)
    document.showPage()
    document.save()


def _event_by_key(paths: ProjectPaths, idempotency_key: str):
    for event in list_monitor_ingestion_events(paths):
        if event.idempotency_key == idempotency_key:
            return event
    raise AssertionError(f"未找到事件：{idempotency_key}")


def test_enqueue_archive_batch_writes_independent_outbox_and_consumes_into_ingestion_events(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    batch_dir = paths.completed_archives / "合并完成" / "20260730_测试批次"
    pdf_path = batch_dir / "白菜.pdf"
    _write_pdf(pdf_path, label="白菜")

    queued = enqueue_archive_batch_for_monitor(paths, merged_archive_dir=batch_dir)
    delivered = consume_monitor_archive_outbox(paths, worker_id="worker-test")

    assert queued.queued_count == 1
    assert queued.warning is None
    assert delivered.registered_count == 1
    assert monitor_archive_outbox_path(paths).is_file()
    events = list_monitor_ingestion_events(paths)
    assert len(events) == 1
    assert events[0].status == "completed"
    assert events[0].file_name == "白菜.pdf"
    assert events[0].document_version_id
    assert events[0].product_id
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM document_versions").fetchone()[0] == 1


def test_reconcile_archives_backfills_missing_outbox_events(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    batch_dir = paths.completed_archives / "合并完成" / "20260730_补偿批次"
    _write_pdf(batch_dir / "萝卜.pdf", label="萝卜")

    result = reconcile_monitor_archive_registrations(paths)

    assert result.scanned_pdf_count == 1
    assert result.enqueued_count == 1
    events = list_monitor_ingestion_events(paths)
    assert events == []


def test_register_monitor_source_rejects_pdf_outside_completed_archives(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    external_pdf = tmp_path / "outside.pdf"
    _write_pdf(external_pdf, label="outside")

    with pytest.raises(ValueError, match="必须位于"):
        register_monitor_source(paths, pdf_path=external_pdf, idempotency_key="manual-test")


def test_process_monitor_ingestion_events_same_code_different_name_stays_separate(
    tmp_path: Path,
) -> None:
    """数字前缀只是文件名的一部分：同码（001）但不同名（白菜/小白菜）不得归并。

    回归场景：9红酒（长城干红葡萄酒）被错误绑定到 9港洋冻虾仁（同码 9）。
    """
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    batch_a = paths.completed_archives / "合并完成" / "20260730_批次A"
    pdf_a = batch_a / "001白菜.pdf"
    _write_pdf(pdf_a, label="001白菜")
    register_monitor_source(paths, pdf_path=pdf_a, idempotency_key="rename-a")
    assert process_monitor_ingestion_events(paths, worker_id="worker-a") == 1
    event_a = _event_by_key(paths, "rename-a")

    batch_b = paths.completed_archives / "合并完成" / "20260731_批次B"
    pdf_b = batch_b / "001小白菜.pdf"
    _write_pdf(pdf_b, label="001小白菜")
    register_monitor_source(paths, pdf_path=pdf_b, idempotency_key="rename-b")
    assert process_monitor_ingestion_events(paths, worker_id="worker-b") == 1
    event_b = _event_by_key(paths, "rename-b")

    assert event_a.product_id
    assert event_b.product_id != event_a.product_id
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        for product_id, expected_name in (
            (event_a.product_id, "001白菜"),
            (event_b.product_id, "001小白菜"),
        ):
            history_names = connection.execute(
                """SELECT display_name
                FROM product_name_history
                WHERE product_id=?
                ORDER BY changed_at, display_name""",
                (product_id,),
            ).fetchall()
            relation_count = connection.execute(
                """SELECT COUNT(*)
                FROM product_document_relations
                WHERE product_id=? AND relation_type='merged_archive'""",
                (product_id,),
            ).fetchone()[0]
            assert {str(row["display_name"]) for row in history_names} == {expected_name}
            assert relation_count == 1


def test_process_monitor_ingestion_events_merges_same_name_ignoring_code_prefix(
    tmp_path: Path,
) -> None:
    """数字前缀只是文件名的一部分：不同代码但同名（001白菜/002白菜）应归并。"""
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    for batch_name, file_name, key in (
        ("20260730_批次A", "001白菜.pdf", "merge-a"),
        ("20260731_批次B", "002白菜.pdf", "merge-b"),
    ):
        batch_dir = paths.completed_archives / "合并完成" / batch_name
        pdf_path = batch_dir / file_name
        _write_pdf(pdf_path, label=file_name)
        register_monitor_source(paths, pdf_path=pdf_path, idempotency_key=key)
        assert process_monitor_ingestion_events(paths, worker_id=f"worker-{key}") == 1

    event_a = _event_by_key(paths, "merge-a")
    event_b = _event_by_key(paths, "merge-b")
    assert event_a.product_id
    assert event_b.product_id == event_a.product_id

    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        history_names = connection.execute(
            """SELECT display_name
            FROM product_name_history
            WHERE product_id=?
            ORDER BY changed_at, display_name""",
            (event_a.product_id,),
        ).fetchall()
        relation_count = connection.execute(
            """SELECT COUNT(*)
            FROM product_document_relations
            WHERE product_id=? AND relation_type='merged_archive' AND is_active=1""",
            (event_a.product_id,),
        ).fetchone()[0]

    # 归并不改名：产品保留首个名字（001白菜），历史只记录一次；
    # 002白菜 的文档版本挂在该产品下（关系 2 条）。
    assert {str(row["display_name"]) for row in history_names} == {"001白菜"}
    assert relation_count == 2


def test_resolve_monitor_ingestion_event_identity_can_bind_existing_product(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    for batch_name, file_name, key in (
        ("20260730_批次A", "001白菜.pdf", "bind-a"),
        ("20260731_批次B", "002白菜.pdf", "bind-b"),
    ):
        batch_dir = paths.completed_archives / "合并完成" / batch_name
        pdf_path = batch_dir / file_name
        _write_pdf(pdf_path, label=file_name)
        register_monitor_source(paths, pdf_path=pdf_path, idempotency_key=key)
        assert process_monitor_ingestion_events(paths, worker_id=f"worker-{key}") == 1

    target_product_id = _event_by_key(paths, "bind-a").product_id
    # 002白菜 已按同名归并到 A；取消归并拆出第二个同名产品（构造真实冲突场景）
    merged_event = _event_by_key(paths, "bind-b")
    resolve_monitor_ingestion_event_identity(
        paths,
        event_id=merged_event.registration_event_id,
        action="cancel_wrong_merge",
    )
    conflict_dir = paths.completed_archives / "合并完成" / "20260731_绑定批次"
    conflict_pdf = conflict_dir / "白菜.pdf"
    _write_pdf(conflict_pdf, label="白菜")
    register_monitor_source(paths, pdf_path=conflict_pdf, idempotency_key="bind-c")
    assert process_monitor_ingestion_events(paths, worker_id="worker-bind") == 0
    conflict_event = _event_by_key(paths, "bind-c")

    resolved = resolve_monitor_ingestion_event_identity(
        paths,
        event_id=conflict_event.registration_event_id,
        action="bind_existing_product",
        target_product_id=target_product_id,
    )

    assert resolved.status == "completed"
    assert resolved.product_id == target_product_id
    assert resolved.document_version_id


def test_resolve_monitor_ingestion_event_identity_can_create_new_product(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    for batch_name, file_name, key in (
        ("20260730_批次A", "001白菜.pdf", "new-a"),
        ("20260731_批次B", "002白菜.pdf", "new-b"),
    ):
        batch_dir = paths.completed_archives / "合并完成" / batch_name
        pdf_path = batch_dir / file_name
        _write_pdf(pdf_path, label=file_name)
        register_monitor_source(paths, pdf_path=pdf_path, idempotency_key=key)
        assert process_monitor_ingestion_events(paths, worker_id=f"worker-{key}") == 1

    existing_ids = {_event_by_key(paths, key).product_id for key in ("new-a", "new-b")}
    # 取消归并拆出第二个同名产品（构造真实冲突场景）
    merged_event = _event_by_key(paths, "new-b")
    resolve_monitor_ingestion_event_identity(
        paths,
        event_id=merged_event.registration_event_id,
        action="cancel_wrong_merge",
    )
    conflict_dir = paths.completed_archives / "合并完成" / "20260731_新建批次"
    conflict_pdf = conflict_dir / "白菜.pdf"
    _write_pdf(conflict_pdf, label="白菜")
    register_monitor_source(paths, pdf_path=conflict_pdf, idempotency_key="new-c")
    assert process_monitor_ingestion_events(paths, worker_id="worker-new") == 0
    conflict_event = _event_by_key(paths, "new-c")

    resolved = resolve_monitor_ingestion_event_identity(
        paths,
        event_id=conflict_event.registration_event_id,
        action="create_new_product",
    )

    assert resolved.status == "completed"
    assert resolved.product_id not in existing_ids
    assert resolved.document_version_id


def test_resolve_monitor_ingestion_event_identity_can_cancel_wrong_merge(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    batch_a = paths.completed_archives / "合并完成" / "20260730_批次A"
    pdf_a = batch_a / "001白菜.pdf"
    _write_pdf(pdf_a, label="001白菜")
    register_monitor_source(paths, pdf_path=pdf_a, idempotency_key="split-a")
    assert process_monitor_ingestion_events(paths, worker_id="worker-split-a") == 1
    original_event = _event_by_key(paths, "split-a")

    batch_b = paths.completed_archives / "合并完成" / "20260731_批次B"
    pdf_b = batch_b / "002白菜.pdf"
    _write_pdf(pdf_b, label="002白菜")
    register_monitor_source(paths, pdf_path=pdf_b, idempotency_key="split-b")
    assert process_monitor_ingestion_events(paths, worker_id="worker-split-b") == 1
    merged_event = _event_by_key(paths, "split-b")

    resolved = resolve_monitor_ingestion_event_identity(
        paths,
        event_id=merged_event.registration_event_id,
        action="cancel_wrong_merge",
    )

    assert resolved.status == "completed"
    assert resolved.product_id
    assert resolved.product_id != original_event.product_id
    assert resolved.document_version_id == merged_event.document_version_id

    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT product_id, is_active
            FROM product_document_relations
            WHERE document_version_id=?
              AND relation_type='merged_archive'
            ORDER BY created_at, product_id""",
            (resolved.document_version_id,),
        ).fetchall()

    by_product = {str(row["product_id"]): int(row["is_active"]) for row in rows}
    assert by_product[original_event.product_id] == 0
    assert by_product[resolved.product_id] == 1


def test_ingestion_manual_actions_persist_resolution_audit_and_operation_log(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    for batch_name, file_name, key in (
        ("20260730_批次A", "001白菜.pdf", "audit-a"),
        ("20260731_批次B", "002白菜.pdf", "audit-b"),
    ):
        batch_dir = paths.completed_archives / "合并完成" / batch_name
        pdf_path = batch_dir / file_name
        _write_pdf(pdf_path, label=file_name)
        register_monitor_source(paths, pdf_path=pdf_path, idempotency_key=key)
        assert process_monitor_ingestion_events(paths, worker_id=f"worker-{key}") == 1

    target_product_id = _event_by_key(paths, "audit-a").product_id
    # 取消归并拆出第二个同名产品（构造真实冲突场景）
    merged_event = _event_by_key(paths, "audit-b")
    resolve_monitor_ingestion_event_identity(
        paths,
        event_id=merged_event.registration_event_id,
        action="cancel_wrong_merge",
    )
    conflict_pdf = paths.completed_archives / "合并完成" / "20260731_审计批次" / "白菜.pdf"
    _write_pdf(conflict_pdf, label="白菜")
    register_monitor_source(paths, pdf_path=conflict_pdf, idempotency_key="audit-c")
    assert process_monitor_ingestion_events(paths, worker_id="worker-audit") == 0
    conflict_event = _event_by_key(paths, "audit-c")

    resolved = resolve_monitor_ingestion_event_identity(
        paths,
        event_id=conflict_event.registration_event_id,
        action="bind_existing_product",
        target_product_id=target_product_id,
    )

    retry_pdf = paths.completed_archives / "合并完成" / "20260731_审计重试批次" / "菠菜.pdf"
    _write_pdf(retry_pdf, label="菠菜")
    register_monitor_source(
        paths,
        pdf_path=retry_pdf,
        idempotency_key="audit-retry",
    )
    retry_event = _event_by_key(paths, "audit-retry")
    from app.services.monitor_ingestion_service import (
        cancel_monitor_ingestion_event,
        retry_monitor_ingestion_event,
    )

    retry_monitor_ingestion_event(paths, event_id=retry_event.registration_event_id)
    cancel_monitor_ingestion_event(paths, event_id=retry_event.registration_event_id)

    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        resolved_row = connection.execute(
            """SELECT resolution_action, resolution_payload_json
            FROM monitor_ingestion_events
            WHERE registration_event_id=?""",
            (resolved.registration_event_id,),
        ).fetchone()
        retried_row = connection.execute(
            """SELECT resolution_action, resolution_payload_json, status
            FROM monitor_ingestion_events
            WHERE registration_event_id=?""",
            (retry_event.registration_event_id,),
        ).fetchone()

    assert resolved_row is not None
    assert str(resolved_row["resolution_action"]) == "bind_existing_product"
    assert target_product_id in str(resolved_row["resolution_payload_json"])
    assert retried_row is not None
    assert str(retried_row["resolution_action"]) == "cancel"
    assert str(retried_row["status"]) == "cancelled"
    assert "manual_cancel" in str(retried_row["resolution_payload_json"])

    _path, log_text = operation_log_service.read(paths.root)
    assert "处理监控登记事件身份冲突" in log_text
    assert "bind_existing_product" in log_text
    assert "取消监控登记事件" in log_text


def test_failed_ingestion_event_exposes_retry_and_dead_letter_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "20260731_失败批次" / "苦瓜.pdf"
    _write_pdf(pdf_path, label="苦瓜")
    register_monitor_source(paths, pdf_path=pdf_path, idempotency_key="failed-a")

    def _always_fail(*_args, **_kwargs):
        raise RuntimeError("mock ingest failure")

    monkeypatch.setattr(
        "app.services.unified_ledger_service.UnifiedLedger.register_archived_document",
        _always_fail,
    )

    assert process_monitor_ingestion_events(paths, worker_id="worker-failed-1") == 0
    first_failed = _event_by_key(paths, "failed-a")
    assert first_failed.status == "failed"
    assert first_failed.retry_count == 1
    assert first_failed.next_retry_at is not None
    assert first_failed.is_dead_letter is False

    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_ingestion_events
            SET next_retry_at='2000-01-01T00:00:00'
            WHERE registration_event_id=?""",
            (first_failed.registration_event_id,),
        )
    assert process_monitor_ingestion_events(paths, worker_id="worker-failed-2") == 0
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_ingestion_events
            SET next_retry_at='2000-01-01T00:00:00'
            WHERE registration_event_id=?""",
            (first_failed.registration_event_id,),
        )
    assert process_monitor_ingestion_events(paths, worker_id="worker-failed-3") == 0

    final_failed = _event_by_key(paths, "failed-a")
    assert final_failed.status == "failed"
    assert final_failed.retry_count == 3
    assert final_failed.next_retry_at is None
    assert final_failed.is_dead_letter is True
    assert final_failed.last_error == "mock ingest failure"
