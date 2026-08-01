import json
from pathlib import Path

from reportlab.pdfgen import canvas

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText
from app.services.monitor_index_service import build_monitor_snapshot, monitor_database_path
from app.services.monitor_repository import MonitorRepository
from app.services.ocr_rescan_recovery_service import (
    find_cancelled_rescan_task_ids,
    load_saved_ocr_results,
    recover_cancelled_ocr_rescans,
)
from app.services.operation_log_service import operation_log_service


def _write_result(path: Path, *, task_id: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "task_id": task_id,
                "source_path": "D:/workspace/product.pdf",
                "page_number": 1,
                "status": "passed",
                "elapsed_seconds": 1.0,
                "text": text,
                "coordinate_line_count": 1,
                "evidences": [],
                "source_hash_unchanged": True,
                "error_code": None,
                "error_message": None,
            }
        ),
        encoding="utf-8",
    )


def test_load_saved_ocr_results_prefers_later_stage_for_same_page(tmp_path: Path) -> None:
    task_dir = tmp_path / "TASK-1"
    _write_result(
        task_dir / "first-pass" / "pages" / "000001.json",
        task_id="1-1",
        text="初扫文字",
    )
    _write_result(
        task_dir / "followup" / "pages" / "000001.json",
        task_id="RECOVERY-1-1",
        text="纠偏文字",
    )

    results = load_saved_ocr_results(task_dir)

    assert len(results) == 1
    assert results[0].text == "纠偏文字"


def test_find_cancelled_rescan_task_ids_ignores_other_cancelled_tasks() -> None:
    log_text = "\n".join(
        (
            "[2026-07-27 16:55:55] [cancelled] 按最新规则重新扫描 task_id=TASK-1; total=430",
            "[2026-07-27 17:00:06] [cancelled] 增量刷新有效期监控台账 task_id=TASK-2",
            "[2026-07-27 17:01:00] [success] 按最新规则重新扫描 task_id=TASK-3",
        )
    )

    assert find_cancelled_rescan_task_ids(log_text) == ("TASK-1",)


def test_recover_cancelled_rescan_writes_saved_results_once(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "示例产品.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(pdf_path))
    pdf.drawString(72, 720, "scan")
    pdf.save()
    repository = MonitorRepository(monitor_database_path(paths))
    repository.replace_snapshot(
        build_monitor_snapshot(
            paths,
            page_text_provider=lambda _path: [MonitorPageText(1, "", "replay")],
        )
    )
    before = repository.list_merged_documents()[0]
    assert before.status == "pending"

    task_id = "TASK-RECOVERY-1"
    task_dir = paths.system_data / "monitor" / "ocr-rescan" / task_id
    result_path = task_dir / "first-pass" / "pages" / "000001.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(
            {
                "task_id": "PAGE-1",
                "source_path": str(pdf_path.resolve()),
                "page_number": 1,
                "status": "passed",
                "elapsed_seconds": 1.0,
                "text": "食品生产许可证\n许可证编号 SC12345678901234\n有效期至 2030年07月27日",
                "coordinate_line_count": 1,
                "evidences": [],
                "source_hash_unchanged": True,
                "error_code": None,
                "error_message": None,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    operation_log_service.append(
        paths.root,
        action="按最新规则重新扫描",
        outcome="cancelled",
        detail=f"task_id={task_id}; total=1",
    )

    first = recover_cancelled_ocr_rescans(paths)
    after = repository.list_merged_documents()[0]
    second = recover_cancelled_ocr_rescans(paths)

    assert first.task_count == 1
    assert first.result_page_count == 1
    assert first.matched_record_count == 1
    assert first.updated_record_count == 1
    assert first.failed_record_count == 0
    assert after.certificate_type == "食品生产许可证"
    assert after.expiry_date == "2030-07-27"
    assert (task_dir / "writeback-recovery.json").is_file()
    assert list((monitor_database_path(paths).parent / "备份").glob("*.sqlite3"))
    assert second.task_count == 0
