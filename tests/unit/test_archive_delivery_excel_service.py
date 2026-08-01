from __future__ import annotations

from datetime import date
from pathlib import Path

from openpyxl import load_workbook

from app.core.paths import ProjectPaths
from app.services.archive_delivery_excel_service import (
    DELIVERY_HEADERS,
    create_archive_delivery_excel,
)
from app.services.monitor_date_rule_service import MonitorPageText
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def test_create_archive_delivery_excel_uses_unified_ledger_batch_data(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "20260724_资质整理" / "白菜.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake-pdf-payload")
    normalized = normalize_product_name(pdf_path.name)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="20260724_资质整理",
        archive_kind="merged",
        file_name=pdf_path.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=str(pdf_path),
        relative_path="合并完成/20260724_资质整理/白菜.pdf",
        sha256="a" * 64,
        file_size=100,
        page_count=3,
        document_role="merged_archive",
    )
    persist_monitor_document_evidence(
        ledger,
        document_version_id=registration.document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 广州市测试食品有限公司\n报告签发日期 2026年07月01日",
            ),
        ],
        rule_version="monitor-rules-v5",
        today=date(2026, 7, 24),
    )

    result = create_archive_delivery_excel(
        paths,
        batch_name="20260724_资质整理",
        output_dir=paths.completed_archives / "已盖章的" / "测试章" / "20260724_资质整理",
    )

    assert result.record_count == 1
    assert result.path.name == "客户资料清单_20260724_资质整理.xlsx"
    workbook = load_workbook(result.path)
    sheet = workbook.active
    assert [cell.value for cell in sheet[1]] == list(DELIVERY_HEADERS)
    assert [cell.value for cell in sheet[2]] == [
        "白菜",
        "广州市测试食品有限公司",
        "广州市测试食品有限公司",
        "广州市测试食品有限公司",
        "长期",
        "2028-06-30",
        "2027-07-01",
    ]


def test_delivery_excel_uses_historical_merged_source_when_stamp_batch_name_is_new(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    merged_dir = paths.completed_archives / "合并完成" / "20260101_历史归档"
    pdf_path = merged_dir / "白菜.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake-pdf-payload")
    normalized = normalize_product_name(pdf_path.name)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name=merged_dir.name,
        archive_kind="merged",
        file_name=pdf_path.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=str(pdf_path.resolve()),
        relative_path=f"合并完成/{merged_dir.name}/{pdf_path.name}",
        sha256="b" * 64,
        file_size=100,
        page_count=1,
        document_role="merged_archive",
    )
    persist_monitor_document_evidence(
        ledger,
        document_version_id=registration.document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            )
        ],
        rule_version="monitor-rules-v5",
        today=date(2026, 7, 24),
    )
    stamped_dir = paths.completed_archives / "已盖章的" / "客户章" / "20260724_新批次"

    result = create_archive_delivery_excel(
        paths,
        batch_name="20260724_新批次",
        output_dir=stamped_dir,
        source_merged_dir=merged_dir,
    )

    assert result.record_count == 1
    workbook = load_workbook(result.path)
    assert workbook.active["A2"].value == "白菜"
    assert workbook.active["B2"].value == "广州市测试食品有限公司"


def test_delivery_excel_can_build_current_batch_rows_before_formal_ingestion_finishes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import app.services.archive_delivery_excel_service as service

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    merged_dir = paths.completed_archives / "合并完成" / "20260730_当前批次"
    pdf_path = merged_dir / "白菜.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"fake-pdf-payload")

    monkeypatch.setattr(
        service,
        "extract_pdf_text_layer",
        lambda _path: [
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 广州市测试食品有限公司\n报告签发日期 2026年07月01日",
            ),
        ],
    )

    result = create_archive_delivery_excel(
        paths,
        batch_name="20260730_当前批次",
        output_dir=paths.completed_archives / "已盖章的" / "测试章" / "20260730_当前批次",
        source_merged_dir=merged_dir,
    )

    assert result.record_count == 1
    workbook = load_workbook(result.path)
    assert workbook.active["A2"].value == "白菜"
    assert workbook.active["B2"].value == "广州市测试食品有限公司"
    assert workbook.active["F2"].value == "2028-06-30"
