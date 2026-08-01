from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import (
    analyze_document_certificates,
    extract_certificate_company_candidates,
    segment_document_certificates,
)
from app.services.monitor_index_service import extract_pdf_text_layer
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

DELIVERY_HEADERS = (
    "商品名称",
    "营业执照公司名称",
    "检测报告公司名称",
    "食品生产许可证公司名称",
    "营业执照到期日",
    "食品生产许可证到期日",
    "检测报告到期日",
)

_SLOT_TYPES = (
    "business_license",
    "food_production_license",
    "inspection_report",
)


@dataclass(frozen=True)
class ArchiveDeliveryExcelResult:
    path: Path
    record_count: int


def create_archive_delivery_excel(
    paths: ProjectPaths,
    *,
    batch_name: str,
    output_dir: Path,
    source_merged_dir: Path | None = None,
) -> ArchiveDeliveryExcelResult:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    rows = (
        _collect_source_rows(ledger, source_merged_dir=source_merged_dir)
        if source_merged_dir is not None
        else _collect_batch_rows(ledger, batch_name=batch_name)
    )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "本批次资质清单"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(DELIVERY_HEADERS))}1"
    sheet.append(DELIVERY_HEADERS)
    header_fill = PatternFill("solid", fgColor="D9EAD3")
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row in rows:
        sheet.append(tuple(row.get(header, "") for header in DELIVERY_HEADERS))
        for cell in sheet[sheet.max_row]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    widths = (22, 30, 30, 30, 18, 20, 18)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[1].height = 24

    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_batch_name = _safe_file_name(batch_name)
    export_path = target_dir / f"客户资料清单_{safe_batch_name}.xlsx"
    workbook.save(export_path)
    return ArchiveDeliveryExcelResult(path=export_path, record_count=len(rows))


def _collect_batch_rows(ledger: UnifiedLedger, *, batch_name: str) -> list[dict[str, str]]:
    with ledger.connect() as connection:
        product_rows = connection.execute(
            """SELECT DISTINCT p.product_id, p.display_name
            FROM products p
            JOIN product_document_relations r ON r.product_id=p.product_id
            JOIN archive_batches b ON b.batch_id=r.batch_id
            WHERE b.batch_name=? AND b.archive_kind='merged'
                  AND r.relation_type='merged_archive' AND r.is_active=1
            ORDER BY p.display_name""",
            (batch_name,),
        ).fetchall()
        results: list[dict[str, str]] = []
        for product in product_rows:
            slot_values = _slot_values(connection, str(product["product_id"]))
            results.append(
                {
                    "商品名称": str(product["display_name"]),
                    "营业执照公司名称": slot_values["business_license"].get(
                        "company_name", ""
                    ),
                    "检测报告公司名称": slot_values["inspection_report"].get(
                        "company_name", ""
                    ),
                    "食品生产许可证公司名称": slot_values[
                        "food_production_license"
                    ].get("company_name", ""),
                    "营业执照到期日": slot_values["business_license"].get(
                        "expiry_date", ""
                    ),
                    "食品生产许可证到期日": slot_values[
                        "food_production_license"
                    ].get("expiry_date", ""),
                    "检测报告到期日": slot_values["inspection_report"].get(
                        "expiry_date", ""
                    ),
                }
            )
        return results


def _collect_source_rows(
    ledger: UnifiedLedger,
    *,
    source_merged_dir: Path,
) -> list[dict[str, str]]:
    source_dir = Path(source_merged_dir).resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"本批次合并完成目录不存在：{source_dir}")
    pdf_paths = sorted(
        path.resolve()
        for path in source_dir.glob("*.pdf")
        if path.is_file()
    )
    results: list[dict[str, str]] = []
    with ledger.connect() as connection:
        for pdf_path in pdf_paths:
            product = connection.execute(
                """SELECT p.product_id, p.display_name
                FROM products p
                JOIN product_document_relations r ON r.product_id=p.product_id
                JOIN document_versions dv
                  ON dv.document_version_id=r.document_version_id
                JOIN documents d ON d.document_id=dv.document_id
                WHERE r.relation_type='merged_archive' AND r.is_active=1
                      AND d.file_path=?
                ORDER BY r.created_at DESC
                LIMIT 1""",
                (str(pdf_path),),
            ).fetchone()
            if product is None:
                results.append(_fallback_delivery_row(pdf_path))
                continue
            slot_values = _slot_values(connection, str(product["product_id"]))
            results.append(_delivery_row(str(product["display_name"]), slot_values))
    return results


def _delivery_row(
    display_name: str,
    slot_values: dict[str, dict[str, str]],
) -> dict[str, str]:
    return {
        "商品名称": display_name,
        "营业执照公司名称": slot_values["business_license"].get(
            "company_name", ""
        ),
        "检测报告公司名称": slot_values["inspection_report"].get(
            "company_name", ""
        ),
        "食品生产许可证公司名称": slot_values["food_production_license"].get(
            "company_name", ""
        ),
        "营业执照到期日": slot_values["business_license"].get("expiry_date", ""),
        "食品生产许可证到期日": slot_values["food_production_license"].get(
            "expiry_date", ""
        ),
        "检测报告到期日": slot_values["inspection_report"].get("expiry_date", ""),
    }


def _slot_values(connection, product_id: str) -> dict[str, dict[str, str]]:
    result = {slot_type: {} for slot_type in _SLOT_TYPES}
    rows = connection.execute(
        """SELECT s.slot_type, c.certificate_id
        FROM product_certificate_slots s
        LEFT JOIN product_certificate_occurrences o
            ON o.occurrence_id=s.current_occurrence_id AND o.is_current=1
        LEFT JOIN certificate_instances c ON c.certificate_id=o.certificate_id
        WHERE s.product_id=?""",
        (product_id,),
    ).fetchall()
    for row in rows:
        slot_type = str(row["slot_type"])
        if slot_type not in result or row["certificate_id"] is None:
            continue
        result[slot_type] = _certificate_fields(
            connection,
            certificate_id=str(row["certificate_id"]),
            slot_type=slot_type,
        )
    return result


def _certificate_fields(
    connection, *, certificate_id: str, slot_type: str
) -> dict[str, str]:
    fields = _selected_fields(connection, certificate_id)
    if not fields.get("expiry_date"):
        fallback_expiry = _latest_candidate_field(
            connection,
            certificate_id=certificate_id,
            field_type="expiry_date",
        )
        if fallback_expiry:
            fields["expiry_date"] = fallback_expiry
    if slot_type == "business_license" and not fields.get("expiry_date"):
        fields["expiry_date"] = "长期"
    return fields


def _fallback_delivery_row(pdf_path: Path) -> dict[str, str]:
    normalized = normalize_product_name(pdf_path.name)
    try:
        page_texts = extract_pdf_text_layer(pdf_path)
        slot_values = _slot_values_from_page_texts(page_texts)
    except Exception:
        slot_values = {slot_type: {} for slot_type in _SLOT_TYPES}
    return _delivery_row(normalized.display_name, slot_values)


def _slot_values_from_page_texts(page_texts) -> dict[str, dict[str, str]]:
    result = {slot_type: {} for slot_type in _SLOT_TYPES}
    sections = segment_document_certificates(page_texts)
    analyses = analyze_document_certificates(page_texts)
    slot_map = {
        "营业执照": "business_license",
        "食品生产许可证": "food_production_license",
        "食品经营许可证": "food_production_license",
        "食品生产加工小作坊登记证": "food_production_license",
        "检测报告": "inspection_report",
    }
    for section, analysis in zip(sections, analyses, strict=True):
        slot_type = slot_map.get(section.certificate_type)
        if slot_type is None:
            continue
        company_candidates = extract_certificate_company_candidates(
            list(section.pages),
            certificate_type=section.certificate_type,
        )
        selected_company = next(
            (item.raw_value for item in company_candidates if item.decision_status == "selected"),
            None,
        )
        if selected_company:
            result[slot_type]["company_name"] = selected_company
        if analysis.expiry_date:
            result[slot_type]["expiry_date"] = analysis.expiry_date
        elif slot_type == "business_license":
            result[slot_type]["expiry_date"] = "长期"
    return result


def _selected_fields(connection, certificate_id: str) -> dict[str, str]:
    rows = connection.execute(
        """SELECT field_type, normalized_value
        FROM field_candidates
        WHERE certificate_id=? AND decision_status='selected'
              AND normalized_value IS NOT NULL
        ORDER BY updated_at DESC, created_at DESC""",
        (certificate_id,),
    ).fetchall()
    fields: dict[str, str] = {}
    for row in rows:
        field_type = str(row["field_type"])
        if field_type not in fields:
            fields[field_type] = str(row["normalized_value"])
    return fields


def _latest_candidate_field(
    connection, *, certificate_id: str, field_type: str
) -> str:
    row = connection.execute(
        """SELECT normalized_value
        FROM field_candidates
        WHERE certificate_id=? AND field_type=? AND normalized_value IS NOT NULL
              AND decision_status IN ('selected', 'pending')
        ORDER BY CASE decision_status WHEN 'selected' THEN 0 ELSE 1 END,
                 updated_at DESC,
                 created_at DESC
        LIMIT 1""",
        (certificate_id, field_type),
    ).fetchone()
    return "" if row is None else str(row["normalized_value"])


def _safe_file_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", value).strip(" ._")
    return cleaned or "本批次"
