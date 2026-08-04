import json
import sqlite3
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.monitor_hotfix_service import repair_empty_ocr_degradation
from app.services.monitor_index_service import (
    MonitorMergedDocument,
    MonitorSnapshot,
    monitor_database_path,
)
from app.services.monitor_repository import MonitorRepository


def _document(path: Path, *, status: str, rule_code: str) -> MonitorMergedDocument:
    return MonitorMergedDocument(
        batch_name="批次A",
        file_name=path.name,
        display_name=path.stem,
        normalized_name=path.stem,
        product_code=None,
        file_path=str(path),
        certificate_type="检测报告" if status != "pending" else "待确认",
        key_date="2025-01-01" if status != "pending" else None,
        expiry_date="2027-01-01" if status != "pending" else None,
        status=status,
        days_until_expiry=100 if status != "pending" else None,
        rule_code=rule_code,
        evidence_page=1 if status != "pending" else None,
        evidence_label="签发日期" if status != "pending" else None,
        evidence_text="签发日期 2025年01月01日" if status != "pending" else "未识别到日期",
        evidence_source="ocr",
    )


def test_hotfix_restores_only_empty_ocr_degradation_and_is_idempotent(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    database = monitor_database_path(paths)
    repository = MonitorRepository(database)
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "产品.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"same")
    trusted = _document(pdf_path, status="normal", rule_code="REPORT_SIGN_DATE_PLUS_ONE_YEAR")
    repository.replace_snapshot(MonitorSnapshot(merged_documents=[trusted]))
    repository.save_page_text_cache(
        file_path=str(pdf_path),
        file_size=4,
        modified_ns=1,
        sha256="same-sha",
        extractor_version="old",
        page_text_json=json.dumps([{"page_number": 1, "text": "检测报告 签发日期 2025年01月01日"}]),
    )
    repository.create_online_backup("before-refresh")
    pending = _document(pdf_path, status="pending", rule_code="DATE_CONFIRMATION_REQUIRED")
    repository.apply_archive_update(MonitorSnapshot(merged_documents=[pending]))
    repository.save_page_text_cache(
        file_path=str(pdf_path),
        file_size=4,
        modified_ns=1,
        sha256="same-sha",
        extractor_version="new",
        page_text_json=json.dumps([{"page_number": 1, "text": ""}]),
    )

    first = repair_empty_ocr_degradation(paths)
    second = repair_empty_ocr_degradation(paths)

    assert first.applied is True
    assert first.restored_count == 1
    assert first.safety_backup is not None and first.safety_backup.is_file()
    assert repository.list_merged_documents()[0].status == "normal"
    assert second.applied is False
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM monitor_record_events WHERE action='修复空OCR退化结果'"
            ).fetchone()[0]
            == 1
        )
