from __future__ import annotations

from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.monitor_incremental_processing_service import (
    process_incremental_archive_changes,
)
from app.services.monitor_product_bag_ingestion_service import (
    ingest_completed_archives_as_product_bags,
)
from app.services.monitor_scan_snapshot_service import (
    complete_scan_task_item,
    create_product_bag_scan_snapshot,
    fetch_scan_task_progress,
    request_scan_task_stop,
    resume_scan_task,
    run_product_bag_scan_task,
    start_scan_task_item,
)
from app.services.unified_ledger_service import UnifiedLedger
from app.services.unified_ledger_service import unified_ledger_path


def _write_pdf(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_scan_snapshot_freezes_completed_archive_scope(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf", b"second")
    _write_pdf(paths.completed_archives / "已盖章的" / "测试章" / "批次A" / "白菜.pdf", b"stamped")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    result = create_product_bag_scan_snapshot(
        paths,
        ledger,
        terminal_id="TERM-1",
        operator_name="tester",
        rule_version="rules-v1",
        ocr_version="ocr-v1",
        app_version="0.1.17",
    )

    assert result.total_items == 2
    assert result.snapshot_count == 2
    assert result.ingestion.product_count == 2
    with ledger.connect() as connection:
        task = connection.execute(
            "SELECT task_type, total_items, rule_version, ocr_version, app_version "
            "FROM monitor_tasks WHERE task_id=?",
            (result.task_id,),
        ).fetchone()
        snapshots = connection.execute(
            """SELECT relative_path, snapshot_status
            FROM monitor_task_snapshots
            WHERE task_id=?
            ORDER BY relative_path""",
            (result.task_id,),
        ).fetchall()
        items = connection.execute(
            "SELECT COUNT(*) FROM monitor_task_items WHERE task_id=?",
            (result.task_id,),
        ).fetchone()[0]

    assert tuple(task) == ("full_rescan", 2, "rules-v1", "ocr-v1", "0.1.17")
    assert [tuple(row) for row in snapshots] == [
        ("合并完成/批次A/白菜.pdf", "queued"),
        ("合并完成/批次A/萝卜.pdf", "queued"),
    ]
    assert items == 2


def test_scan_snapshot_uses_latest_document_version_after_file_changes(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    _write_pdf(pdf, b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    create_product_bag_scan_snapshot(paths, ledger)
    _write_pdf(pdf, b"changed")
    result = create_product_bag_scan_snapshot(paths, ledger)

    assert result.total_items == 1
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM document_versions").fetchone()[0] == 2
        snapshot_version = connection.execute(
            "SELECT document_version_id FROM monitor_task_snapshots WHERE task_id=?",
            (result.task_id,),
        ).fetchone()[0]
        latest_version = connection.execute(
            """SELECT document_version_id
            FROM document_versions
            ORDER BY version_number DESC
            LIMIT 1"""
        ).fetchone()[0]

    assert snapshot_version == latest_version


def test_scan_snapshot_can_limit_to_selected_product_ids(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf", b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    ingest_completed_archives_as_product_bags(paths, ledger)
    rows = ledger.fetch_current_product_archive_versions(repository_id="local")
    selected_product_id = str(rows[0]["product_id"])

    result = create_product_bag_scan_snapshot(
        paths,
        ledger,
        product_ids=[selected_product_id],
    )

    assert result.total_items == 1
    assert result.snapshot_count == 1
    with ledger.connect() as connection:
        snapshots = connection.execute(
            """SELECT product_id FROM monitor_task_snapshots
            WHERE task_id=?""",
            (result.task_id,),
        ).fetchall()
    assert [row[0] for row in snapshots] == [selected_product_id]


def test_retry_failed_snapshot_only_enqueues_failed_documents(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf", b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger)

    first = start_scan_task_item(ledger, task_id=snapshot.task_id)
    second = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert first is not None
    assert second is not None
    complete_scan_task_item(
        ledger,
        task_id=snapshot.task_id,
        task_item_id=first.task_item_id,
        outcome="failed",
        failure_code="OCR_TIMEOUT",
        failure_message="第一页超时",
    )
    complete_scan_task_item(
        ledger,
        task_id=snapshot.task_id,
        task_item_id=second.task_item_id,
        outcome="completed",
    )

    retry_snapshot = create_product_bag_scan_snapshot(paths, ledger, mode="retry_failed")

    assert retry_snapshot.total_items == 1
    with ledger.connect() as connection:
        failed_docs = {
            row[0]
            for row in connection.execute(
                """SELECT document_version_id FROM monitor_task_snapshots
                WHERE task_id=?""",
                (retry_snapshot.task_id,),
            ).fetchall()
        }
        original_failed = {
            row[0]
            for row in connection.execute(
                """SELECT document_version_id FROM monitor_task_items
                WHERE task_id=? AND item_status='failed'""",
                (snapshot.task_id,),
            ).fetchall()
        }
    assert failed_docs == original_failed


def test_overlapping_active_snapshot_reuses_existing_task(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf", b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    full = create_product_bag_scan_snapshot(paths, ledger)
    rows = ledger.fetch_current_product_archive_versions(repository_id="local")
    selected_product_id = str(rows[0]["product_id"])

    overlapping = create_product_bag_scan_snapshot(
        paths,
        ledger,
        product_ids=[selected_product_id],
    )

    assert overlapping.task_id == full.task_id
    assert overlapping.reused_existing_task is True
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitor_tasks").fetchone()[0] == 1


def test_scan_task_stop_and_resume_preserve_real_progress(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf", b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger)

    first_item = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert first_item is not None
    running = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    assert running.task_status == "running"
    assert running.current_item == first_item.document_version_id
    assert running.current_stage == "ocr"
    assert running.lease_owner is not None
    assert running.lease_expires_at is not None
    assert running.heartbeat_at is not None
    complete_scan_task_item(
        ledger,
        task_id=snapshot.task_id,
        task_item_id=first_item.task_item_id,
        outcome="completed",
        duration_ms=180,
    )
    waiting = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    assert waiting.task_status == "running"
    assert waiting.completed_items == 1
    assert waiting.remaining_items == 1
    assert waiting.current_item is None
    assert waiting.current_stage == "waiting"
    assert waiting.lease_owner is None
    assert waiting.lease_expires_at is None
    request_scan_task_stop(ledger, task_id=snapshot.task_id)

    stopped = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    assert stopped.task_status == "stopped"
    assert stopped.completed_items == 1
    assert stopped.remaining_items == 1
    assert stopped.percent == 50
    assert stopped.current_item is None
    assert stopped.current_stage == "stopped"
    assert stopped.lease_owner is None
    assert stopped.lease_expires_at is None
    assert start_scan_task_item(ledger, task_id=snapshot.task_id) is None

    resumed = resume_scan_task(ledger, task_id=snapshot.task_id)
    assert resumed.task_status == "running"
    assert resumed.completed_items == 1
    assert resumed.remaining_items == 1
    assert resumed.current_item is None
    assert resumed.current_stage == "waiting"
    assert resumed.lease_owner is None
    assert resumed.lease_expires_at is None
    second_item = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert second_item is not None
    assert second_item.task_item_id != first_item.task_item_id
    complete_scan_task_item(
        ledger,
        task_id=snapshot.task_id,
        task_item_id=second_item.task_item_id,
        outcome="failed",
        failure_code="OCR_TIMEOUT",
        failure_message="单页识别超时",
    )

    finished = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    assert finished.task_status == "completed_with_failures"
    assert finished.completed_items == 1
    assert finished.failed_items == 1
    assert finished.remaining_items == 0
    assert finished.percent == 100


def test_interrupted_processing_item_returns_to_queue_on_resume(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger)

    item = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert item is not None
    request_scan_task_stop(ledger, task_id=snapshot.task_id)
    resumed = resume_scan_task(ledger, task_id=snapshot.task_id)

    assert resumed.remaining_items == 1
    retried = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert retried is not None
    assert retried.task_item_id == item.task_item_id
    assert retried.attempt_count == 2


def test_expired_lease_marks_task_interrupted_until_resume(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger)

    item = start_scan_task_item(ledger, task_id=snapshot.task_id, worker_id="worker-a")
    assert item is not None
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_tasks
            SET lease_expires_at='2000-01-01T00:00:00', heartbeat_at='2000-01-01T00:00:00'
            WHERE task_id=?""",
            (snapshot.task_id,),
        )

    interrupted = fetch_scan_task_progress(ledger, task_id=snapshot.task_id)
    assert interrupted.task_status == "interrupted"
    assert interrupted.current_stage == "interrupted"
    assert interrupted.lease_owner is None
    assert interrupted.lease_expires_at is None
    assert start_scan_task_item(ledger, task_id=snapshot.task_id) is None

    resumed = resume_scan_task(ledger, task_id=snapshot.task_id)
    assert resumed.task_status == "running"
    retried = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert retried is not None
    assert retried.task_item_id == item.task_item_id
    assert retried.attempt_count == 2


def test_incremental_scan_task_skips_unchanged_current_document_without_ocr(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    _write_pdf(pdf, b"first")
    seeded = process_incremental_archive_changes(
        paths,
        page_text_provider=lambda _path: [
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州示例食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="检测报告\n委托单位 广州示例食品有限公司\n检测日期 2026-07-20",
            ),
        ],
    )
    assert seeded.activated_count == 1
    ledger = UnifiedLedger(unified_ledger_path(paths))

    snapshot = create_product_bag_scan_snapshot(paths, ledger, mode="incremental")
    result = run_product_bag_scan_task(
        paths,
        ledger,
        task_id=snapshot.task_id,
        page_text_provider=lambda _path: (_ for _ in ()).throw(
            AssertionError("未变化文档不应再次OCR")
        ),
    )

    assert result.task_status == "completed"
    assert result.skipped_items == 1
    assert result.completed_items == 0
    assert result.failed_items == 0


def test_scan_executor_processes_snapshot_and_persists_evidence(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    _write_pdf(pdf, b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger, rule_version="rules-v4")

    result = run_product_bag_scan_task(
        paths,
        ledger,
        task_id=snapshot.task_id,
        page_text_provider=lambda _path: [
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            )
        ],
    )

    assert result.task_status == "completed"
    assert result.completed_items == 1
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM page_extractions").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM certificate_instances").fetchone()[0] == 1


def test_scan_executor_marks_item_failed_when_required_ocr_crashes(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    _write_pdf(pdf, b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger, rule_version="rules-v4")

    result = run_product_bag_scan_task(
        paths,
        ledger,
        task_id=snapshot.task_id,
        page_text_provider=lambda _path: [
            MonitorPageText(
                page_number=1,
                text="",
                evidences=(
                    MonitorTextEvidence(
                        source_type="rapidocr",
                        raw_text="",
                        source_version="PaddleOcrV5Engine",
                        error_message="OCR运行依赖加载失败",
                    ),
                ),
            )
        ],
    )

    assert result.task_status == "completed_with_failures"
    assert result.completed_items == 0
    assert result.failed_items == 1
    with ledger.connect() as connection:
        failure = connection.execute(
            "SELECT failure_code, failure_message FROM monitor_task_items"
        ).fetchone()
        extraction = connection.execute(
            "SELECT error_message FROM page_extractions"
        ).fetchone()
    assert failure[0] == "OCR_RUNTIME_FAILED"
    assert "第1页" in failure[1]
    assert extraction[0] == "OCR运行依赖加载失败"


def test_scan_executor_rejects_changed_snapshot_source_and_continues(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    first = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    second = paths.completed_archives / "合并完成" / "批次A" / "萝卜.pdf"
    _write_pdf(first, b"first")
    _write_pdf(second, b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger)
    _write_pdf(first, b"changed-after-snapshot")

    result = run_product_bag_scan_task(
        paths,
        ledger,
        task_id=snapshot.task_id,
        page_text_provider=lambda _path: [MonitorPageText(page_number=1, text="检测报告")],
    )

    assert result.task_status == "completed_with_failures"
    assert result.completed_items == 1
    assert result.failed_items == 1
    with ledger.connect() as connection:
        failure = connection.execute(
            """SELECT failure_code, failure_message FROM monitor_task_items
            WHERE item_status='failed'"""
        ).fetchone()
    assert failure[0] == "SOURCE_CHANGED"
    assert "快照后发生变化" in failure[1]


def test_scan_executor_rejects_blank_page_without_ocr_attempt(tmp_path: Path) -> None:
    """T3.4: 页面既无文字也无 OCR 证据时，任务标记 PAGE_TEXT_INCOMPLETE 而非静默成功。"""
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    _write_pdf(pdf, b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    snapshot = create_product_bag_scan_snapshot(paths, ledger, rule_version="rules-v4")

    result = run_product_bag_scan_task(
        paths,
        ledger,
        task_id=snapshot.task_id,
        page_text_provider=lambda _path: [
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="",
                evidences=(),
            ),
        ],
    )

    assert result.task_status == "completed_with_failures"
    assert result.failed_items == 1
    with ledger.connect() as connection:
        failure = connection.execute(
            "SELECT failure_code FROM monitor_task_items"
        ).fetchone()
    assert failure[0] == "PAGE_TEXT_INCOMPLETE"
