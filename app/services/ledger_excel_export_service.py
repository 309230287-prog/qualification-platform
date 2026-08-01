from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core.paths import ProjectPaths
from app.services.data_scope_service import ResolvedDataScope
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorCertificateRecord, MonitorRepository
from app.services.remote_ledger_query_service import RemoteLedgerCatalogRepository
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

LEDGER_HEADERS = (
    "名称",
    "营业执照公司名称",
    "检测报告单位名称",
    "公司名称匹配状态",
    "公司名称匹配说明",
    "编号",
    "归档批次",
    "归档日期",
    "食品证到期日",
    "食品证到期天数",
    "检测报告日期",
    "检测报告到期天数",
    "生产类别",
    "资料库来源",
    "文件类型",
    "印章名称",
    "有效期状态",
    "隔离状态",
    "文件名",
    "文件 SHA-256",
    "归档路径",
    "原合并母版编号",
    "终端编号",
    "最后更新时间",
    "OCR/人工确认来源",
    "备注",
)

STATUS_LABELS = {
    "normal": "正常",
    "warning": "临期",
    "expired": "过期",
    "pending": "待确认",
    "unmonitored": "待确认",
}
ISOLATION_LABELS = {
    "active": "正常",
    "isolated": "隔离",
    "cleared": "已清除",
}
COMPANY_MATCH_LABELS = {
    "matched": "一致",
    "mismatch": "不一致",
    "pending": "待确认",
}
STATUS_FILLS = {
    "临期": PatternFill("solid", fgColor="FFFFE699"),
    "过期": PatternFill("solid", fgColor="FFF4CCCC"),
    "隔离": PatternFill("solid", fgColor="FFD9D9D9"),
    "已清除": PatternFill("solid", fgColor="FFD9D9D9"),
}


@dataclass(frozen=True)
class LedgerExportFilters:
    certificate_type: str | None = None
    stamp_name: str | None = None
    archive_batch: str | None = None
    status: tuple[str, ...] = ()
    archive_date_from: str | None = None
    archive_date_to: str | None = None


@dataclass(frozen=True)
class LedgerExportRow:
    name: str
    business_company_name: str
    report_party_names: str
    company_match_status: str
    company_match_detail: str
    number: str
    archive_batch: str
    archive_date: str
    food_license_expiry_date: str
    food_license_days: int | None
    report_date: str
    report_expiry_days: int | None
    food_category: str
    repository_source: str
    file_type: str
    stamp_name: str
    validity_status: str
    isolation_status: str
    file_name: str
    sha256: str
    archive_path: str
    master_document_id: str
    terminal_id: str
    last_updated_at: str
    evidence_source: str
    note: str

    def values(self) -> tuple[object, ...]:
        return (
            self.name,
            self.business_company_name,
            self.report_party_names,
            self.company_match_status,
            self.company_match_detail,
            self.number,
            self.archive_batch,
            self.archive_date,
            self.food_license_expiry_date,
            self.food_license_days,
            self.report_date,
            self.report_expiry_days,
            self.food_category,
            self.repository_source,
            self.file_type,
            self.stamp_name,
            self.validity_status,
            self.isolation_status,
            self.file_name,
            self.sha256,
            self.archive_path,
            self.master_document_id,
            self.terminal_id,
            self.last_updated_at,
            self.evidence_source,
            self.note,
        )


@dataclass(frozen=True)
class LedgerExcelExport:
    path: Path
    download_name: str
    record_count: int


def create_ledger_excel_export(
    paths: ProjectPaths,
    rows: list[LedgerExportRow],
    *,
    repository_name: str,
    exported_on: date | None = None,
) -> LedgerExcelExport:
    selected_day = exported_on or date.today()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "资料台账"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(LEDGER_HEADERS))}1"
    sheet.append(LEDGER_HEADERS)
    header_fill = PatternFill("solid", fgColor="D9EAD3")
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    status_column = LEDGER_HEADERS.index("有效期状态") + 1
    for row in rows:
        sheet.append(row.values())
        row_number = sheet.max_row
        effective_state = (
            row.isolation_status
            if row.isolation_status in {"隔离", "已清除"}
            else row.validity_status
        )
        fill = STATUS_FILLS.get(effective_state)
        if fill is not None:
            sheet.cell(row_number, status_column).fill = fill
        for cell in sheet[row_number]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    widths = (
        22,  # 名称
        28,  # 营业执照公司名称
        28,  # 检测报告单位名称
        16,  # 公司名称匹配状态
        36,  # 公司名称匹配说明
        18,  # 编号
        21,  # 归档批次
        13,  # 归档日期
        15,  # 食品证到期日
        15,  # 食品证到期天数
        15,  # 检测报告日期
        17,  # 检测报告到期天数
        32,  # 生产类别
        18,  # 资料库来源
        12,  # 文件类型
        16,  # 印章名称
        13,  # 有效期状态
        13,  # 隔离状态
        28,  # 文件名
        68,  # 文件 SHA-256
        52,  # 归档路径
        24,  # 原合并母版编号
        18,  # 终端编号
        21,  # 最后更新时间
        20,  # OCR/人工确认来源
        32,  # 备注
    )
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[1].height = 26

    export_dir = paths.system_data / "export-temp"
    export_dir.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix="ledger-", suffix=".xlsx", dir=export_dir
    )
    os.close(descriptor)
    export_path = Path(temporary_name)
    try:
        workbook.save(export_path)
    except Exception:
        export_path.unlink(missing_ok=True)
        raise

    safe_repository = re.sub(r'[<>:"/\\|?*]+', "_", repository_name).strip(" ._")
    safe_repository = safe_repository or "资料库"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return LedgerExcelExport(
        path=export_path,
        download_name=f"资料台账_{safe_repository}_{selected_day:%Y%m%d}_{timestamp}.xlsx",
        record_count=len(rows),
    )


def remove_ledger_excel_export(path: Path) -> None:
    Path(path).unlink(missing_ok=True)


def collect_ledger_export_rows(
    paths: ProjectPaths,
    scope: ResolvedDataScope,
    filters: LedgerExportFilters,
    *,
    terminal_id: str = "",
    exported_on: date | None = None,
) -> list[LedgerExportRow]:
    selected_day = exported_on or date.today()
    if scope.mode == "standalone":
        rows = _collect_local_rows(paths, terminal_id=terminal_id, exported_on=selected_day)
    else:
        rows = _collect_remote_rows(scope, exported_on=selected_day)
    return [row for row in rows if _matches_filters(row, filters)]


def _collect_local_rows(
    paths: ProjectPaths,
    *,
    terminal_id: str,
    exported_on: date,
) -> list[LedgerExportRow]:
    repository = MonitorRepository(monitor_database_path(paths))
    repository.refresh_company_metadata_from_cache()
    records = repository.list_merged_documents()
    current_fields = _current_product_bag_fields(paths)
    details_by_path = _local_certificate_details(repository.database_path)
    updated_at = repository.summary().last_indexed_at or ""
    rows: list[LedgerExportRow] = []
    for record in records:
        current = current_fields.get(str(Path(record.file_path).resolve()), {})
        certificates = list(details_by_path.get(record.file_path, ()))
        certificates.append(
            MonitorCertificateRecord(
                detail_id=0,
                sequence=0,
                certificate_type=record.certificate_type,
                key_date=record.key_date,
                expiry_date=record.expiry_date,
                status=record.status,
                days_until_expiry=record.days_until_expiry,
                rule_code=record.rule_code,
                evidence_page=record.evidence_page,
                evidence_label=record.evidence_label,
                evidence_text=record.evidence_text,
                evidence_source=record.evidence_source,
            )
        )
        food = _select_certificate(certificates, "food")
        report = _select_certificate(certificates, "report")
        path = Path(record.file_path)
        rows.append(
            LedgerExportRow(
                name=record.display_name,
                business_company_name=current.get("business_company_name")
                or record.business_company_name
                or "",
                report_party_names=current.get("report_party_names")
                or "；".join(record.report_party_names),
                company_match_status=COMPANY_MATCH_LABELS.get(
                    current.get("company_match_status")
                    or record.company_match_status
                    or "pending"
                ),
                company_match_detail=current.get("company_match_detail")
                or record.company_match_detail,
                number=record.product_code or "",
                archive_batch=record.batch_name,
                archive_date=_archive_date(record.batch_name),
                food_license_expiry_date=current.get("food_license_expiry_date")
                or (food.expiry_date if food and food.expiry_date else ""),
                food_license_days=_days_until(
                    current.get("food_license_expiry_date")
                    or (food.expiry_date if food else None),
                    exported_on,
                ),
                report_date=current.get("report_date")
                or (report.key_date if report and report.key_date else ""),
                report_expiry_days=_days_until(
                    _default_report_expiry(
                        current.get("report_date")
                        or (report.key_date if report else None)
                    ),
                    exported_on,
                ),
                food_category=current.get("food_category", ""),
                repository_source="本地资料库",
                file_type="合并完成",
                stamp_name=record.primary_stamp_name or "",
                validity_status=STATUS_LABELS.get(record.status, record.status or "待确认"),
                isolation_status=ISOLATION_LABELS.get(
                    record.isolation_state, record.isolation_state or "正常"
                ),
                file_name=record.file_name,
                sha256=_sha256(path),
                archive_path=str(path),
                master_document_id=_stable_document_id(path),
                terminal_id=terminal_id,
                last_updated_at=updated_at,
                evidence_source=_evidence_label(certificates),
                note=record.note or "",
            )
        )
    return rows


def _collect_remote_rows(
    scope: ResolvedDataScope,
    *,
    exported_on: date,
) -> list[LedgerExportRow]:
    repository = RemoteLedgerCatalogRepository(scope)
    merged = repository.list_documents("merged")
    stamped_by_name: dict[str, list[object]] = {}
    for item in repository.list_documents("stamped"):
        stamped_by_name.setdefault(item.normalized_name, []).append(item)
    display_names = {item.repository_id: item.display_name for item in scope.repositories}
    rows: list[LedgerExportRow] = []
    for item in merged:
        certificate_type = item.certificate_type or ""
        is_food = _certificate_kind(certificate_type) == "food"
        is_report = _certificate_kind(certificate_type) == "report"
        related_stamps = stamped_by_name.get(item.normalized_name, [])
        repository_source = "、".join(
            display_names.get(repository_id, repository_id)
            for repository_id in item.repository_ids
        )
        rows.append(
            LedgerExportRow(
                name=item.display_name,
                business_company_name="",
                report_party_names="",
                company_match_status="待确认",
                company_match_detail="远端资料库尚未同步公司名称识别结果",
                number=item.product_code or "",
                archive_batch=item.batch_name,
                archive_date=_archive_date(item.batch_name),
                food_license_expiry_date=item.expiry_date if is_food and item.expiry_date else "",
                food_license_days=(
                    _days_until(item.expiry_date, exported_on) if is_food else None
                ),
                report_date=item.key_date if is_report and item.key_date else "",
                report_expiry_days=(
                    _days_until(
                        item.expiry_date or _default_report_expiry(item.key_date),
                        exported_on,
                    )
                    if is_report
                    else None
                ),
                food_category="",
                repository_source=repository_source,
                file_type="合并完成",
                stamp_name="、".join(
                    sorted({str(stamp.stamp_name) for stamp in related_stamps if stamp.stamp_name})
                ),
                validity_status=STATUS_LABELS.get(item.status, item.status or "待确认"),
                isolation_status=ISOLATION_LABELS.get(
                    item.isolation_state, item.isolation_state or "正常"
                ),
                file_name=item.file_name,
                sha256=item.sha256 or "",
                archive_path=item.file_path,
                master_document_id=item.ledger_document_id,
                terminal_id="",
                last_updated_at=item.indexed_at,
                evidence_source=_source_label(item.evidence_source),
                note="",
            )
        )
    return rows


def _current_product_bag_fields(paths: ProjectPaths) -> dict[str, dict[str, str]]:
    """Read product-bag fields with current-first, historical fallback semantics.

    A new scan can create a current certificate occurrence before every field has
    been reselected.  The old export joined only that occurrence and consequently
    erased a value that was still present in an earlier occurrence.  Keep current
    values authoritative, but use the newest selected historical value when the
    current occurrence has no value.
    """
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT d.file_path, s.slot_type, o.is_current,
                      o.updated_at AS occurrence_updated_at,
                      f.field_type, f.normalized_value, f.updated_at AS field_updated_at,
                      f.candidate_id
            FROM product_document_relations relation
            JOIN document_versions dv ON dv.document_version_id=relation.document_version_id
            JOIN documents d ON d.document_id=dv.document_id
            JOIN product_certificate_slots s ON s.product_id=relation.product_id
            JOIN product_certificate_occurrences o ON o.slot_id=s.slot_id
            JOIN field_candidates f ON f.certificate_id=o.certificate_id
            WHERE relation.relation_type='merged_archive' AND relation.is_active=1
                  AND o.selection_status<>'superseded'
                  AND f.decision_status='selected'
            ORDER BY d.file_path, s.slot_type, o.is_current DESC,
                     o.updated_at DESC, f.updated_at DESC, f.candidate_id DESC"""
        ).fetchall()
    candidates: dict[str, dict[str, list[tuple[bool, str, str, str]]]] = {}
    for row in rows:
        file_path = str(Path(str(row["file_path"])).resolve())
        slot_type = str(row["slot_type"])
        field_type = str(row["field_type"])
        value = str(row["normalized_value"] or "").strip()
        if not value:
            continue
        key = f"{slot_type}:{field_type}"
        candidates.setdefault(file_path, {}).setdefault(key, []).append(
            (
                bool(row["is_current"]),
                str(row["occurrence_updated_at"] or ""),
                str(row["field_updated_at"] or ""),
                value,
            )
        )

    def pick(
        item: dict[str, list[tuple[bool, str, str, str]]],
        slot_type: str,
        field_types: tuple[str, ...],
    ) -> str:
        for field_type in field_types:
            values = item.get(f"{slot_type}:{field_type}", [])
            current = [candidate for candidate in values if candidate[0]]
            pool = current or values
            if pool:
                selected = max(
                    pool,
                    key=lambda candidate: (candidate[1], candidate[2], candidate[3]),
                )
                return selected[3]
        return ""

    values: dict[str, dict[str, str]] = {}
    for file_path, item_candidates in candidates.items():
        item: dict[str, str] = {}
        business_name = pick(item_candidates, "business_license", ("company_name",))
        report_names = _pick_all_current_first(
            item_candidates, "inspection_report", ("company_name",)
        )
        food_expiry = pick(
            item_candidates,
            "food_production_license",
            ("expiry_date",),
        )
        report_date = pick(item_candidates, "inspection_report", ("key_date",))
        production_category = pick(
            item_candidates,
            "food_production_license",
            ("production_category", "food_category"),
        )
        if business_name:
            item["business_company_name"] = business_name
        if report_names:
            item["report_party_names"] = "；".join(report_names)
        if food_expiry:
            item["food_license_expiry_date"] = food_expiry
        if report_date:
            item["report_date"] = report_date
        if production_category:
            item["food_category"] = production_category
        if item:
            values[file_path] = item
    for item in values.values():
        business = item.get("business_company_name")
        reports = item.get("report_party_names", "")
        if business and reports:
            item["company_match_status"] = (
                "matched" if business in reports.split("；") else "mismatch"
            )
            item["company_match_detail"] = (
                "营业执照公司名称与检测报告单位一致。"
                if item["company_match_status"] == "matched"
                else "营业执照公司名称与检测报告单位不一致。"
            )
    return values


def _pick_all_current_first(
    candidates: dict[str, list[tuple[bool, str, str, str]]],
    slot_type: str,
    field_types: tuple[str, ...],
) -> list[str]:
    rows = [
        row
        for field_type in field_types
        for row in candidates.get(f"{slot_type}:{field_type}", [])
    ]
    current = [row for row in rows if row[0]]
    pool = current or rows
    values: list[str] = []
    for _is_current, _occurrence_updated, _field_updated, value in sorted(
        pool, key=lambda row: (row[1], row[2], row[3]), reverse=True
    ):
        if value not in values:
            values.append(value)
    return list(reversed(values))


def _local_certificate_details(
    database_path: Path,
) -> dict[str, tuple[MonitorCertificateRecord, ...]]:
    import sqlite3

    if not database_path.is_file():
        return {}
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT id, merged_file_path, sequence, certificate_type, key_date,
                      expiry_date, status, days_until_expiry, rule_code, evidence_page,
                      evidence_label, evidence_text, evidence_source
               FROM monitor_certificate_details
               ORDER BY merged_file_path, sequence, id"""
        ).fetchall()
    grouped: dict[str, list[MonitorCertificateRecord]] = {}
    for row in rows:
        grouped.setdefault(str(row["merged_file_path"]), []).append(
            MonitorCertificateRecord(
                detail_id=int(row["id"]),
                sequence=int(row["sequence"]),
                certificate_type=str(row["certificate_type"]),
                key_date=row["key_date"],
                expiry_date=row["expiry_date"],
                status=str(row["status"]),
                days_until_expiry=row["days_until_expiry"],
                rule_code=str(row["rule_code"]),
                evidence_page=row["evidence_page"],
                evidence_label=row["evidence_label"],
                evidence_text=row["evidence_text"],
                evidence_source=row["evidence_source"],
            )
        )
    return {key: tuple(value) for key, value in grouped.items()}


def _select_certificate(
    certificates: list[MonitorCertificateRecord], kind: str
) -> MonitorCertificateRecord | None:
    candidates = [item for item in certificates if _certificate_kind(item.certificate_type) == kind]
    if not candidates:
        return None
    date_field = "expiry_date" if kind == "food" else "key_date"
    dated_candidates = [
        item for item in candidates if _parse_date(getattr(item, date_field, None)) is not None
    ]
    if dated_candidates:
        candidates = dated_candidates
    severity = {"expired": 4, "warning": 3, "pending": 2, "normal": 1}
    return max(candidates, key=lambda item: (severity.get(item.status, 0), item.sequence))


def _certificate_kind(certificate_type: str) -> str:
    value = str(certificate_type or "")
    if "食品" in value and ("许可" in value or "经营" in value):
        return "food"
    if "检测" in value or "检验报告" in value:
        return "report"
    return "other"


def _certificate_days(
    certificate: MonitorCertificateRecord | None,
    exported_on: date,
) -> int | None:
    if certificate is None:
        return None
    expiry = certificate.expiry_date or _default_report_expiry(certificate.key_date)
    return _days_until(expiry, exported_on)


def _default_report_expiry(value: str | None) -> str | None:
    parsed = _parse_date(value)
    if parsed is None:
        return None
    try:
        return parsed.replace(year=parsed.year + 1).isoformat()
    except ValueError:
        return parsed.replace(year=parsed.year + 1, day=28).isoformat()


def _days_until(value: str | None, exported_on: date) -> int | None:
    parsed = _parse_date(value)
    return (parsed - exported_on).days if parsed is not None else None


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _archive_date(batch_name: str) -> str:
    match = re.search(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)", batch_name)
    if match is None:
        return ""
    try:
        return date(int(match[1]), int(match[2]), int(match[3])).isoformat()
    except ValueError:
        return ""


def _sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _stable_document_id(path: Path) -> str:
    return "LOCAL-" + hashlib.sha256(str(path.resolve()).casefold().encode()).hexdigest()[:24]


def _evidence_label(certificates: list[MonitorCertificateRecord]) -> str:
    labels = {_source_label(item.evidence_source) for item in certificates}
    labels.discard("")
    return "、".join(sorted(labels))


def _source_label(value: str | None) -> str:
    source = str(value or "").lower()
    if "manual" in source or "人工" in source:
        return "人工确认"
    if "ocr" in source:
        return "OCR"
    if "text" in source or "文本" in source:
        return "文本"
    if "ledger" in source:
        return "统一台账"
    return str(value or "")


def _matches_filters(row: LedgerExportRow, filters: LedgerExportFilters) -> bool:
    if filters.certificate_type:
        expected = filters.certificate_type.strip()
        fields = (row.food_license_expiry_date, row.report_date)
        if expected == "食品证" and not fields[0]:
            return False
        if expected == "检测报告" and not fields[1]:
            return False
    if filters.stamp_name and filters.stamp_name not in row.stamp_name:
        return False
    if filters.archive_batch and filters.archive_batch not in row.archive_batch:
        return False
    if filters.status:
        accepted = {STATUS_LABELS.get(item, item) for item in filters.status}
        effective = (
            row.isolation_status
            if row.isolation_status in {"隔离", "已清除"}
            else row.validity_status
        )
        if effective not in accepted:
            return False
    if filters.archive_date_from and (
        not row.archive_date or row.archive_date < filters.archive_date_from
    ):
        return False
    return not (
        filters.archive_date_to
        and (not row.archive_date or row.archive_date > filters.archive_date_to)
    )
