from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.core.paths import ProjectPaths
from app.services.ledger_excel_export_service import (
    LEDGER_HEADERS,
    LedgerExportRow,
    _current_product_bag_fields,
    _select_certificate,
    create_ledger_excel_export,
)
from app.services.monitor_repository import MonitorCertificateRecord
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _row(**overrides: object) -> LedgerExportRow:
    values: dict[str, object] = {
        "name": "842白芷",
        "business_company_name": "广州示例食品有限公司",
        "report_party_names": "广州示例食品有限公司",
        "company_match_status": "一致",
        "company_match_detail": "营业执照公司名称与委托单位匹配",
        "number": "SC123456",
        "archive_batch": "20260720_120000",
        "archive_date": "2026-07-20",
        "food_license_expiry_date": "2026-07-30",
        "food_license_days": 10,
        "report_date": "2025-07-20",
        "report_expiry_days": 0,
        "food_category": "调味品",
        "repository_source": "局域网资料库",
        "file_type": "合并完成",
        "stamp_name": "",
        "validity_status": "临期",
        "isolation_status": "正常",
        "file_name": "842白芷.pdf",
        "sha256": "a" * 64,
        "archive_path": r"归档\已完成文件\合并完成\20260720_120000\842白芷.pdf",
        "master_document_id": "DOC-001",
        "terminal_id": "TERM-001",
        "last_updated_at": "2026-07-20 12:00:00",
        "evidence_source": "OCR",
        "note": "",
    }
    values.update(overrides)
    return LedgerExportRow(**values)


def _certificate(**overrides: object) -> MonitorCertificateRecord:
    values: dict[str, object] = {
        "detail_id": 1,
        "sequence": 1,
        "certificate_type": "食品经营许可证",
        "key_date": None,
        "expiry_date": None,
        "status": "pending",
        "days_until_expiry": None,
        "rule_code": "manual",
        "evidence_page": 1,
        "evidence_label": "人工确认",
        "evidence_text": "",
        "evidence_source": "manual",
    }
    values.update(overrides)
    return MonitorCertificateRecord(**values)


@pytest.mark.parametrize(
    ("kind", "dated_certificate", "empty_pending", "expected_date_field"),
    [
        (
            "food",
            _certificate(expiry_date="2027-07-20", status="normal"),
            _certificate(detail_id=2, sequence=2),
            "expiry_date",
        ),
        (
            "report",
            _certificate(
                certificate_type="检测报告",
                key_date="2026-07-20",
                status="normal",
            ),
            _certificate(
                detail_id=2,
                sequence=2,
                certificate_type="检测报告",
            ),
            "key_date",
        ),
    ],
)
def test_select_certificate_keeps_trusted_export_date_over_empty_pending_candidate(
    kind: str,
    dated_certificate: MonitorCertificateRecord,
    empty_pending: MonitorCertificateRecord,
    expected_date_field: str,
) -> None:
    selected = _select_certificate([dated_certificate, empty_pending], kind)

    assert selected is dated_certificate
    assert getattr(selected, expected_date_field)


def test_create_ledger_excel_export_writes_required_columns_and_status_colors(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    export = create_ledger_excel_export(
        paths,
        [
            _row(),
            _row(
                name="过期检测报告",
                file_name="过期检测报告.pdf",
                validity_status="过期",
                food_license_expiry_date="",
                food_license_days=None,
            ),
            _row(
                name="隔离资质",
                file_name="隔离资质.pdf",
                validity_status="正常",
                isolation_status="隔离",
            ),
        ],
        repository_name="局域网资料库",
        exported_on=date(2026, 7, 20),
    )

    workbook = load_workbook(export.path)
    sheet = workbook.active
    assert [cell.value for cell in sheet[1]] == list(LEDGER_HEADERS)
    assert set(sheet.column_dimensions) == {
        cell.column_letter for cell in sheet[1]
    }
    assert "检测报告单位名称" in LEDGER_HEADERS
    assert "公司名称匹配状态" in LEDGER_HEADERS
    assert "公司名称匹配说明" in LEDGER_HEADERS
    report_party_column = list(LEDGER_HEADERS).index("检测报告单位名称") + 1
    company_match_column = list(LEDGER_HEADERS).index("公司名称匹配状态") + 1
    assert sheet.cell(2, report_party_column).value == "广州示例食品有限公司"
    assert sheet.cell(2, company_match_column).value == "一致"
    food_category_column = list(LEDGER_HEADERS).index("生产类别") + 1
    assert sheet.cell(2, food_category_column).value == "调味品"
    assert sheet.max_row == 4
    status_column = list(LEDGER_HEADERS).index("有效期状态") + 1
    assert sheet.cell(2, status_column).fill.fgColor.rgb == "FFFFE699"
    assert sheet.cell(3, status_column).fill.fgColor.rgb == "FFF4CCCC"
    assert sheet.cell(4, status_column).fill.fgColor.rgb == "FFD9D9D9"
    assert export.download_name.startswith("资料台账_局域网资料库_20260720_")


def test_create_ledger_excel_export_handles_ten_thousand_rows(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    rows = [_row(name=f"产品{i}", file_name=f"产品{i}.pdf") for i in range(10_000)]

    export = create_ledger_excel_export(
        paths,
        rows,
        repository_name="全部远端资料库",
        exported_on=date(2026, 7, 20),
    )

    workbook = load_workbook(export.path, read_only=True)
    assert workbook.active.max_row == 10_001
    assert export.record_count == 10_000


def test_current_product_bag_fields_are_the_export_source_for_current_slots(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    document_version_id = _seed_current_product_bag(ledger, paths)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO certificate_instances (
                certificate_id, document_version_id, sequence, certificate_type,
                processing_status, recognition_status, review_status, validity_status,
                usage_status, sync_status, company_match_status, created_at, updated_at
            ) VALUES ('CERT-BIZ', ?, 1, 'business_license', 'completed', 'recognized',
                      'auto_approved', 'valid', 'usable', 'local_only', 'not_applicable',
                      CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                     ('CERT-FOOD', ?, 2, 'food_production_license', 'completed', 'recognized',
                      'auto_approved', 'valid', 'usable', 'local_only', 'not_applicable',
                      CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                     ('CERT-REPORT', ?, 3, 'inspection_report', 'completed', 'recognized',
                      'auto_approved', 'valid', 'usable', 'local_only', 'not_applicable',
                      CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (document_version_id, document_version_id, document_version_id),
        )
        for slot_type, certificate_id in (
            ("business_license", "CERT-BIZ"),
            ("food_production_license", "CERT-FOOD"),
            ("inspection_report", "CERT-REPORT"),
        ):
            connection.execute(
                """UPDATE product_certificate_slots SET current_occurrence_id=?
                WHERE slot_type=?""",
                (f"OCC-{slot_type}", slot_type),
            )
            connection.execute(
                """INSERT INTO product_certificate_occurrences (
                    occurrence_id, product_id, slot_id, certificate_id, is_current,
                    selection_status, source_status, created_at, updated_at
                ) SELECT ?, product_id, slot_id, ?, 1, 'selected', 'recognized',
                         CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                  FROM product_certificate_slots WHERE slot_type=?""",
                (f"OCC-{slot_type}", certificate_id, slot_type),
            )
        for candidate_id, certificate_id, field_type, value in (
            ("F1", "CERT-BIZ", "company_name", "广州示例食品有限公司"),
            ("F2", "CERT-FOOD", "expiry_date", "2030-09-29"),
            ("F3", "CERT-FOOD", "production_category", "调味品"),
            ("F4", "CERT-REPORT", "company_name", "广州示例食品有限公司"),
            ("F5", "CERT-REPORT", "key_date", "2026-07-20"),
        ):
            connection.execute(
                """INSERT INTO field_candidates (
                    candidate_id, certificate_id, field_type, normalized_value,
                    decision_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'selected', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                (candidate_id, certificate_id, field_type, value),
            )

    fields = _current_product_bag_fields(paths)
    item = fields[str((paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf").resolve())]

    assert item["business_company_name"] == "广州示例食品有限公司"
    assert item["food_license_expiry_date"] == "2030-09-29"
    assert item["report_date"] == "2026-07-20"
    assert item["food_category"] == "调味品"


def test_current_product_bag_fields_fall_back_to_historical_food_fields(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project-history")
    paths.initialize()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    document_version_id = _seed_current_product_bag(ledger, paths)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO certificate_instances (
                certificate_id, document_version_id, sequence, certificate_type,
                processing_status, recognition_status, review_status, validity_status,
                usage_status, sync_status, company_match_status, created_at, updated_at
            ) VALUES ('CERT-FOOD', ?, 1, 'food_production_license',
                      'completed', 'recognized', 'auto_approved', 'valid', 'usable',
                      'local_only', 'not_applicable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (document_version_id,),
        )
        connection.execute(
            """UPDATE product_certificate_slots
                  SET current_occurrence_id='OCC-food_production_license'
                WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO product_certificate_occurrences (
                occurrence_id, product_id, slot_id, certificate_id, is_current,
                selection_status, source_status, created_at, updated_at
            ) SELECT 'OCC-food_production_license', product_id, slot_id, 'CERT-FOOD',
                    1, 'selected', 'recognized', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
              FROM product_certificate_slots
             WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO certificate_instances (
                certificate_id, document_version_id, sequence, certificate_type,
                processing_status, recognition_status, review_status, validity_status,
                usage_status, sync_status, company_match_status, created_at, updated_at
            ) VALUES ('CERT-FOOD-HISTORY', ?, 2, 'food_production_license',
                      'completed', 'recognized', 'auto_approved', 'valid', 'usable',
                      'local_only', 'not_applicable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (document_version_id,),
        )
        connection.execute(
            """INSERT INTO product_certificate_occurrences (
                occurrence_id, product_id, slot_id, certificate_id, is_current,
                selection_status, source_status, created_at, updated_at
            ) SELECT 'OCC-FOOD-HISTORY', product_id, slot_id, 'CERT-FOOD-HISTORY',
                    0, 'selected', 'recognized', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
              FROM product_certificate_slots
             WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO field_candidates (
                candidate_id, certificate_id, field_type, normalized_value,
                decision_status, created_at, updated_at
            ) VALUES ('F-HISTORY-EXPIRY', 'CERT-FOOD-HISTORY', 'expiry_date',
                      '2030-09-29', 'selected', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                     ('F-HISTORY-CATEGORY', 'CERT-FOOD-HISTORY', 'food_category',
                      '调味品', 'selected', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
        )

    fields = _current_product_bag_fields(paths)
    item = fields[str((paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf").resolve())]

    assert item["food_license_expiry_date"] == "2030-09-29"
    assert item["food_category"] == "调味品"


def test_current_product_bag_fields_prefer_current_food_value_over_history(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project-current")
    paths.initialize()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    document_version_id = _seed_current_product_bag(ledger, paths)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO certificate_instances (
                certificate_id, document_version_id, sequence, certificate_type,
                processing_status, recognition_status, review_status, validity_status,
                usage_status, sync_status, company_match_status, created_at, updated_at
            ) VALUES ('CERT-FOOD', ?, 1, 'food_production_license',
                      'completed', 'recognized', 'auto_approved', 'valid', 'usable',
                      'local_only', 'not_applicable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (document_version_id,),
        )
        connection.execute(
            """UPDATE product_certificate_slots
                  SET current_occurrence_id='OCC-food_production_license'
                WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO product_certificate_occurrences (
                occurrence_id, product_id, slot_id, certificate_id, is_current,
                selection_status, source_status, created_at, updated_at
            ) SELECT 'OCC-food_production_license', product_id, slot_id, 'CERT-FOOD',
                    1, 'selected', 'recognized', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
              FROM product_certificate_slots
             WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO certificate_instances (
                certificate_id, document_version_id, sequence, certificate_type,
                processing_status, recognition_status, review_status, validity_status,
                usage_status, sync_status, company_match_status, created_at, updated_at
            ) VALUES ('CERT-FOOD-HISTORY', ?, 2, 'food_production_license',
                      'completed', 'recognized', 'auto_approved', 'valid', 'usable',
                      'local_only', 'not_applicable', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (document_version_id,),
        )
        connection.execute(
            """INSERT INTO product_certificate_occurrences (
                occurrence_id, product_id, slot_id, certificate_id, is_current,
                selection_status, source_status, created_at, updated_at
            ) SELECT 'OCC-FOOD-HISTORY', product_id, slot_id, 'CERT-FOOD-HISTORY',
                    0, 'selected', 'recognized', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
              FROM product_certificate_slots
             WHERE slot_type='food_production_license'"""
        )
        connection.execute(
            """INSERT INTO field_candidates (
                candidate_id, certificate_id, field_type, normalized_value,
                decision_status, created_at, updated_at
            ) VALUES ('F-HISTORY-EXPIRY', 'CERT-FOOD-HISTORY', 'expiry_date',
                      '2029-09-29', 'selected', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
        )
        connection.execute(
            """INSERT INTO field_candidates (
                candidate_id, certificate_id, field_type, normalized_value,
                decision_status, created_at, updated_at
            ) SELECT 'F-CURRENT-EXPIRY', certificate_id, 'expiry_date',
                    '2030-09-29', 'selected', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
              FROM product_certificate_occurrences
             WHERE occurrence_id='OCC-food_production_license'"""
        )

    fields = _current_product_bag_fields(paths)
    item = fields[str((paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf").resolve())]

    assert item["food_license_expiry_date"] == "2030-09-29"


def _seed_current_product_bag(ledger: UnifiedLedger, paths: ProjectPaths) -> str:
    file_path = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(b"pdf")
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地', 'local', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind,
                entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '批次A', 'merged', 1, CURRENT_TIMESTAMP)"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (
                'DOC-1', 'BATCH-1', 'merged', '白菜.pdf', '白菜', '白菜',
                ?, ?, 1, CURRENT_TIMESTAMP
            )""",
            (str(file_path.resolve()), "a" * 64),
        )
    document_version_id = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=3, page_count=1
    )
    ledger.register_product_bag_for_document_version(document_version_id)
    return document_version_id


@pytest.mark.parametrize("row_count", [100, 1000])
def test_create_ledger_excel_export_handles_common_capacity_levels(
    tmp_path: Path, row_count: int
) -> None:
    paths = ProjectPaths(tmp_path / f"project-{row_count}")
    paths.initialize()
    rows = [
        _row(name=f"产品{i}", file_name=f"产品{i}.pdf")
        for i in range(row_count)
    ]

    export = create_ledger_excel_export(
        paths,
        rows,
        repository_name="局域网资料库",
        exported_on=date(2026, 7, 20),
    )

    workbook = load_workbook(export.path, read_only=True)
    assert workbook.active.max_row == row_count + 1
    assert export.record_count == row_count
