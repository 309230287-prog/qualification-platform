from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.styles import Font

from app.core.paths import ProjectPaths
from app.services.catalog_repository import CatalogDocumentRecord, CatalogSummary
from app.services.formal_field_policy import formal_field_allowed_for_certificate
from app.services.monitor_repository import (
    MonitorCertificateRecord,
    MonitorRecord,
    MonitorRecordDetail,
    MonitorRecordEvent,
)
from app.services.monitor_product_bag_summary_service import fetch_product_bag_summary
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

_LEGACY_MODE = "legacy_0_1_18"
_V2_MODE = "shadow_official"
_MODE_ALIASES = {
    "legacy": _LEGACY_MODE,
    _LEGACY_MODE: _LEGACY_MODE,
    "v2": _V2_MODE,
    _V2_MODE: _V2_MODE,
}


@dataclass(frozen=True)
class OfficialCertificateRecord:
    certificate_id: str
    slot_type: str
    certificate_type: str
    validity_status: str
    usage_status: str
    fields: dict[str, str]
    review_status: str = "not_required"
    page_numbers: tuple[int, ...] = ()
    pending_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class OfficialProductRecord:
    product_id: str
    product_name: str
    product_code: str | None
    document_version_id: str
    file_name: str
    file_path: str
    sha256: str
    processing_run_id: str
    rule_version_id: str
    pending_new_version: bool
    fields: dict[str, str]
    certificates: tuple[OfficialCertificateRecord, ...]
    pending_reasons: tuple[str, ...] = ()
    open_issues: tuple[str, ...] = ()
    pending_pages: tuple[str, ...] = ()
    updated_at: str | None = None


@dataclass(frozen=True)
class OfficialProductSummary:
    business_company_name: str | None
    business_license_status: str
    food_license_expiry_date: str | None
    food_license_status: str
    production_category: str | None
    licensed_scope: str | None
    report_company_name: str | None
    report_date: str | None
    report_status: str
    missing_reasons: tuple[str, ...]
    company_match_status: str
    company_match_detail: str
    overall_status: str
    isolation_state: str


@dataclass(frozen=True)
class OfficialLedgerSnapshot:
    products: tuple[OfficialProductRecord, ...]
    rule_version_ids: tuple[str, ...]


@dataclass(frozen=True)
class OfficialLedgerExcelExport:
    path: Path
    product_count: int
    certificate_count: int
    sha256: str
    download_name: str


OFFICIAL_LEDGER_FIELD_MAPPING_VERSION = "monitor-ledger-v1"


class OfficialLedgerResolver:
    """One read path for shadow monitoring, search, access checks, and exports."""

    def __init__(self, paths: ProjectPaths) -> None:
        self.paths = paths
        self.ledger = UnifiedLedger(unified_ledger_path(paths))

    def snapshot(self) -> OfficialLedgerSnapshot:
        self.ledger.ensure_schema()
        with self.ledger.connect() as connection:
            product_rows = connection.execute(
                """SELECT p.product_id, p.display_name, p.product_code,
                          r.document_version_id, d.file_name, d.file_path,
                          dv.sha256, b.processing_run_id, b.rule_version_id,
                          b.bound_at,
                          CASE WHEN EXISTS (
                              SELECT 1 FROM processing_run_inputs pri
                              WHERE pri.processing_run_id=b.processing_run_id
                                AND pri.product_id=b.product_id
                                AND pri.document_version_id=r.document_version_id
                                AND pri.input_sha256=dv.sha256
                          ) THEN 0 ELSE 1 END AS pending_new_version
                FROM product_current_result_bindings b
                JOIN products p ON p.product_id=b.product_id
                JOIN processing_runs run
                  ON run.processing_run_id=b.processing_run_id
                 AND run.rule_version_id=b.rule_version_id
                 AND run.run_status='verified'
                JOIN processing_run_products rp
                  ON rp.run_product_id=b.run_product_id
                 AND rp.product_id=b.product_id
                 AND rp.processing_run_id=b.processing_run_id
                 AND rp.result_status='verified'
                JOIN rule_versions rv
                  ON rv.rule_version_id=b.rule_version_id
                 AND rv.lifecycle_status='published'
                JOIN product_document_relations r
                  ON r.product_id=p.product_id
                 AND r.relation_type='merged_archive' AND r.is_active=1
                JOIN document_versions dv
                  ON dv.document_version_id=r.document_version_id
                JOIN documents d ON d.document_id=dv.document_id
                ORDER BY p.display_name, p.product_id"""
            ).fetchall()
            certificate_rows = connection.execute(
                """SELECT rc.product_id,
                          COALESCE(rc.source_certificate_id,
                                   rc.run_certificate_id) AS certificate_id,
                          rc.certificate_type, rc.validity_status,
                          rc.usage_status, rc.review_status,
                          rc.page_numbers_json, rc.sequence
                FROM processing_run_certificates rc
                JOIN product_current_result_bindings b
                  ON b.product_id=rc.product_id
                 AND b.processing_run_id=rc.processing_run_id
                 AND b.run_product_id=rc.run_product_id
                ORDER BY rc.product_id, rc.sequence"""
            ).fetchall()
            field_rows = connection.execute(
                """SELECT product_id, certificate_id, field_type, normalized_value
                FROM official_formal_fields
                ORDER BY product_id, certificate_id, field_type"""
            ).fetchall()
            issue_rows = connection.execute(
                """SELECT product_id, message
                FROM product_issue_records
                WHERE issue_status='open'
                ORDER BY product_id, created_at"""
            ).fetchall()
            pending_page_rows = connection.execute(
                """SELECT product_id, page_number, pending_reason
                FROM unclassified_pages
                WHERE review_status IN ('pending', 'assigned')
                ORDER BY product_id, created_at, page_number"""
            ).fetchall()

        fields_by_certificate: dict[str, dict[str, str]] = {}
        fields_by_product: dict[str, dict[str, str]] = {}
        current_certificates = {
            str(row["certificate_id"]): (
                str(row["product_id"]),
                str(row["certificate_type"]),
            )
            for row in certificate_rows
        }
        for row in field_rows:
            if row["normalized_value"] is None:
                continue
            certificate_id = str(row["certificate_id"])
            current_certificate = current_certificates.get(certificate_id)
            if current_certificate is None:
                continue
            product_id, certificate_type = current_certificate
            field_type = str(row["field_type"])
            if product_id != str(row["product_id"]):
                continue
            if not formal_field_allowed_for_certificate(certificate_type, field_type):
                continue
            value = str(row["normalized_value"])
            fields_by_certificate.setdefault(certificate_id, {})[field_type] = value
            fields_by_product.setdefault(product_id, {}).setdefault(field_type, value)
        certificates_by_product: dict[str, list[OfficialCertificateRecord]] = {}
        for row in certificate_rows:
            certificate_id = str(row["certificate_id"])
            page_numbers = _parse_page_numbers_json(row["page_numbers_json"])
            review_status = _normalize_certificate_review_status(row["review_status"])
            certificates_by_product.setdefault(str(row["product_id"]), []).append(
                OfficialCertificateRecord(
                    certificate_id=certificate_id,
                    slot_type=_slot_type_for_certificate_type(
                        str(row["certificate_type"])
                    ),
                    certificate_type=str(row["certificate_type"]),
                    validity_status=str(row["validity_status"]),
                    usage_status=str(row["usage_status"]),
                    review_status=review_status,
                    page_numbers=page_numbers,
                    pending_reasons=_certificate_pending_reasons(
                        str(row["certificate_type"]),
                        dict(fields_by_certificate.get(certificate_id, {})),
                        review_status=review_status,
                    ),
                    fields=dict(fields_by_certificate.get(certificate_id, {})),
                )
            )
        issues_by_product: dict[str, list[str]] = {}
        for row in issue_rows:
            message = str(row["message"]).strip()
            if message:
                issues_by_product.setdefault(str(row["product_id"]), []).append(message)
        pending_pages_by_product: dict[str, list[str]] = {}
        for row in pending_page_rows:
            pending_pages_by_product.setdefault(str(row["product_id"]), []).append(
                f"第 {int(row['page_number'])} 页：{str(row['pending_reason']).strip()}"
            )
        products = tuple(
            OfficialProductRecord(
                product_id=str(row["product_id"]),
                product_name=str(row["display_name"]),
                product_code=(
                    None if row["product_code"] is None else str(row["product_code"])
                ),
                document_version_id=str(row["document_version_id"]),
                file_name=str(row["file_name"]),
                file_path=str(row["file_path"]),
                sha256=str(row["sha256"]),
                processing_run_id=str(row["processing_run_id"]),
                rule_version_id=str(row["rule_version_id"]),
                pending_new_version=bool(row["pending_new_version"]),
                fields=(
                    {}
                    if bool(row["pending_new_version"])
                    else dict(fields_by_product.get(str(row["product_id"]), {}))
                ),
                certificates=tuple(
                    certificates_by_product.get(str(row["product_id"]), [])
                ),
                pending_reasons=(),
                open_issues=tuple(
                    dict.fromkeys(issues_by_product.get(str(row["product_id"]), []))
                ),
                pending_pages=tuple(
                    dict.fromkeys(pending_pages_by_product.get(str(row["product_id"]), []))
                ),
                updated_at=(
                    None if row["bound_at"] is None else str(row["bound_at"])
                ),
            )
            for row in product_rows
        )
        return OfficialLedgerSnapshot(
            products=products,
            rule_version_ids=tuple(
                sorted({product.rule_version_id for product in products})
            ),
        )

    def monitor_rows(self) -> tuple[OfficialProductRecord, ...]:
        return self.snapshot().products

    def search_rows(self, keyword: str) -> tuple[OfficialProductRecord, ...]:
        normalized = keyword.strip().casefold()
        return tuple(
            product
            for product in self.snapshot().products
            if not normalized
            or normalized
            in " ".join(
                (
                    product.product_name,
                    product.product_code or "",
                    product.file_name,
                    *product.fields.values(),
                )
            ).casefold()
        )

    def excel_rows(self) -> tuple[OfficialProductRecord, ...]:
        return self.snapshot().products

    def blocked_product_ids(self) -> set[str]:
        snapshot = self.snapshot()
        blocked = {
            product.product_id
            for product in snapshot.products
            if any(
                certificate.usage_status == "blocked"
                or certificate.validity_status == "expired"
                for certificate in product.certificates
            )
        }
        with self.ledger.connect() as connection:
            rows = connection.execute(
                """SELECT DISTINCT i.product_id FROM product_issue_records i
                JOIN product_current_result_bindings b ON b.product_id=i.product_id
                WHERE i.issue_status='open' AND i.severity='blocking'"""
            ).fetchall()
        blocked.update(str(row["product_id"]) for row in rows)
        return blocked


def _slot_type_for_certificate_type(certificate_type: str) -> str:
    return {
        "business_license": "business_license",
        "food_production_license": "food_production_license",
        "food_business_license": "food_production_license",
        "small_workshop_registration": "food_production_license",
        "inspection_report": "inspection_report",
    }.get(certificate_type, "other_materials")


def _parse_page_numbers_json(value: object) -> tuple[int, ...]:
    if value in (None, ""):
        return ()
    try:
        payload = json.loads(str(value))
    except json.JSONDecodeError:
        return ()
    if not isinstance(payload, list):
        return ()
    result: list[int] = []
    for item in payload:
        try:
            page_number = int(item)
        except (TypeError, ValueError):
            continue
        if page_number > 0:
            result.append(page_number)
    return tuple(result)


def _normalize_certificate_review_status(value: object) -> str:
    raw = "" if value is None else str(value).strip()
    if raw in {"auto_approved", "manual_confirmed", "confirmed"}:
        return "confirmed"
    if raw in {"invalidated_by_new_pdf"}:
        return "invalidated_by_new_pdf"
    if raw in {"not_required"}:
        return "not_required"
    if raw in {"needs_review", "partially_confirmed"}:
        return raw
    return "needs_review" if raw else "not_required"


def _certificate_pending_reasons(
    certificate_type: str,
    fields: dict[str, str],
    *,
    review_status: str,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if review_status in {"needs_review", "partially_confirmed", "invalidated_by_new_pdf"}:
        reasons.append("证件待人工确认")
    if certificate_type in {
        "food_production_license",
        "food_business_license",
        "small_workshop_registration",
    }:
        if not fields.get("expiry_date"):
            reasons.append("许可证附页待确认")
        if not fields.get("license_number"):
            reasons.append("许可证编号待确认")
    if certificate_type == "inspection_report" and not (
        fields.get("key_date") or fields.get("report_date") or fields.get("inspection_date")
    ):
        reasons.append("检测报告日期待确认")
    return tuple(dict.fromkeys(reasons))


def _record_status(product: OfficialProductRecord) -> tuple[str, str]:
    if product.pending_new_version:
        return "pending", "active"
    validity = {item.validity_status for item in product.certificates}
    usage = {item.usage_status for item in product.certificates}
    if "expired" in validity or usage.intersection({"blocked", "paused", "quarantined"}):
        return "expired", "isolated"
    if "warning" in validity:
        return "warning", "active"
    if validity.intersection({"pending", "unknown"}):
        return "pending", "active"
    return "normal", "active"


def _preferred_certificate(product: OfficialProductRecord) -> OfficialCertificateRecord | None:
    severity = {"expired": 4, "warning": 3, "pending": 2, "unknown": 2}
    if not product.certificates:
        return None
    return max(
        product.certificates,
        key=lambda item: (
            item.usage_status in {"blocked", "paused", "quarantined"},
            severity.get(item.validity_status, 1),
        ),
    )


def _days_until(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return (date.fromisoformat(value[:10]) - date.today()).days
    except ValueError:
        return None


def official_product_summary(product: OfficialProductRecord) -> OfficialProductSummary:
    business_certificates = _certificates_by_type(product, {"business_license"})
    food_certificates = _certificates_by_type(
        product,
        {
            "food_production_license",
            "food_business_license",
            "small_workshop_registration",
        },
    )
    report_certificates = _certificates_by_type(product, {"inspection_report"})
    business_name = _joined_certificate_field(business_certificates, "company_name")
    report_name = _joined_certificate_field(report_certificates, "company_name")
    company_match_label, company_match_detail = _company_match_summary(
        business_name, report_name
    )
    overall_status, isolation_state = _record_status(product)
    return OfficialProductSummary(
        business_company_name=business_name or None,
        business_license_status=_certificate_group_status_code(business_certificates),
        food_license_expiry_date=(
            _date_extreme(food_certificates, "expiry_date", latest=False) or None
        ),
        food_license_status=_certificate_group_status_code(food_certificates),
        production_category=(
            _joined_certificate_field(food_certificates, "production_category") or None
        ),
        licensed_scope=(
            _joined_certificate_field(food_certificates, "licensed_scope") or None
        ),
        report_company_name=report_name or None,
        report_date=(
            _date_extreme_any(
                report_certificates,
                ("key_date", "report_date", "inspection_date"),
                latest=True,
            )
            or None
        ),
        report_status=_certificate_group_status_code(report_certificates),
        missing_reasons=tuple(
            _official_product_missing_reasons(
                business_certificates, food_certificates, report_certificates
            )
        ),
        company_match_status={
            "一致": "matched",
            "不一致": "mismatch",
            "待确认": "pending",
        }[company_match_label],
        company_match_detail=company_match_detail,
        overall_status=overall_status,
        isolation_state=isolation_state,
    )


def official_product_pending_reasons(product: OfficialProductRecord) -> tuple[str, ...]:
    summary = official_product_summary(product)
    reasons: list[str] = []
    if product.pending_new_version:
        reasons.append("存在待确认新版本")
    reasons.extend(product.pending_reasons)
    reasons.extend(summary.missing_reasons)
    reasons.extend(product.open_issues)
    reasons.extend(product.pending_pages)
    for certificate in product.certificates:
        reasons.extend(certificate.pending_reasons)
    return tuple(
        reason
        for reason in dict.fromkeys(item.strip() for item in reasons if item and item.strip())
    )


def official_product_review_status(product: OfficialProductRecord) -> str:
    statuses = {certificate.review_status for certificate in product.certificates}
    has_pending_reasons = bool(official_product_pending_reasons(product))
    if "invalidated_by_new_pdf" in statuses:
        return "invalidated_by_new_pdf"
    if "needs_review" in statuses and "confirmed" in statuses:
        return "partially_confirmed"
    if "partially_confirmed" in statuses:
        return "partially_confirmed"
    if "needs_review" in statuses or has_pending_reasons:
        return "needs_review"
    if "confirmed" in statuses:
        return "confirmed"
    return "not_required"


def official_product_status_counts(product: OfficialProductRecord) -> dict[str, int]:
    counts = {"normal": 0, "warning": 0, "expired": 0, "pending": 0, "failed": 0}
    if not product.certificates:
        counts["failed"] = 1 if official_product_pending_reasons(product) else 0
        return counts
    for certificate in product.certificates:
        if certificate.usage_status in {"blocked", "paused", "quarantined"}:
            counts["expired"] += 1
        elif certificate.validity_status in {"expired"}:
            counts["expired"] += 1
        elif certificate.validity_status in {"warning"}:
            counts["warning"] += 1
        elif certificate.validity_status in {"pending", "unknown"}:
            counts["pending"] += 1
        else:
            counts["normal"] += 1
    if product.open_issues or product.pending_pages:
        counts["failed"] += len(product.open_issues) + len(product.pending_pages)
    return counts


_RUNTIME_FAILURE_MARKERS = (
    "OCR运行失败",
    "页面文字不完整",
    "扫描失败",
    "运行失败",
    "任务失败",
    "无法读取",
)


def official_product_processing_status(product: OfficialProductRecord) -> str:
    """区分"运行异常"（OCR/处理真失败）与"存在待确认"（业务待确认）。

    当前 issue 体系只有业务类 issue（缺证件/类型待确认/过期阻断），
    运行失败类 issue 尚未接入，故 open_issues 不等于运行异常。
    """
    if product.pending_new_version:
        return "待确认新版本"
    if any(
        marker in issue
        for issue in product.open_issues
        for marker in _RUNTIME_FAILURE_MARKERS
    ):
        return "运行异常"
    if product.open_issues or official_product_pending_reasons(product):
        return "存在待确认"
    return "当前正式结果"


def official_product_certificate_name(certificate: OfficialCertificateRecord) -> str:
    # 配置驱动显示名兜底（unknown_document/food_related/进口检验检疫等
    # 新类型在此显示中文，不再直接暴露英文代码）
    from app.services.monitor_date_rule_service import display_name_for_type

    return display_name_for_type(certificate.certificate_type)


def official_monitor_records(paths: ProjectPaths) -> list[MonitorRecord]:
    return official_monitor_records_from_products(OfficialLedgerResolver(paths).monitor_rows())


def official_monitor_records_from_products(
    products: tuple[OfficialProductRecord, ...],
) -> list[MonitorRecord]:
    records: list[MonitorRecord] = []
    for product in products:
        summary = official_product_summary(product)
        record_id = int(hashlib.sha256(product.product_id.encode()).hexdigest()[:8], 16)
        report_party_names = tuple(
            value
            for value in (summary.report_company_name or "").split("；")
            if value
        )
        records.append(
            MonitorRecord(
                record_id=record_id,
                batch_name=Path(product.file_path).parent.name,
                file_name=product.file_name,
                display_name=product.product_name,
                normalized_name=product.product_name,
                product_code=product.product_code,
                file_path=product.file_path,
                certificate_type="产品档案袋",
                key_date=summary.report_date,
                expiry_date=summary.food_license_expiry_date,
                status=summary.overall_status,
                days_until_expiry=_days_until(summary.food_license_expiry_date),
                rule_code=product.rule_version_id,
                evidence_page=None,
                evidence_label="当前正式结果",
                evidence_text=None,
                evidence_source="统一台账",
                stamped_count=0,
                primary_stamp_name=None,
                primary_stamped_file_path=None,
                source_count=1,
                primary_source_path=product.file_path,
                isolation_state=summary.isolation_state,
                isolated_at=None,
                clear_after=None,
                cleared_at=None,
                confirmed_at=None,
                note=None,
                business_company_name=summary.business_company_name,
                report_party_names=report_party_names,
                report_party_fields=(),
                company_match_status=summary.company_match_status,
                company_match_detail=summary.company_match_detail,
                business_license_status=summary.business_license_status,
                food_license_expiry_date=summary.food_license_expiry_date,
                food_license_status=summary.food_license_status,
                production_category=summary.production_category,
                licensed_scope=summary.licensed_scope,
                report_company_name=summary.report_company_name,
                report_date=summary.report_date,
                report_status=summary.report_status,
                missing_reasons=summary.missing_reasons,
            )
        )
    return records


def official_product_id_from_record_id(
    products: tuple[OfficialProductRecord, ...],
    record_id: int,
) -> str | None:
    for product in products:
        if int(hashlib.sha256(product.product_id.encode()).hexdigest()[:8], 16) == record_id:
            return product.product_id
    return None


def official_monitor_record_detail_from_product_id(
    paths: ProjectPaths,
    product_id: str,
) -> tuple[MonitorRecordDetail, str] | None:
    return official_monitor_record_detail_from_products_by_product_id(
        paths,
        OfficialLedgerResolver(paths).monitor_rows(),
        product_id,
    )


def official_monitor_record_detail_from_products_by_product_id(
    paths: ProjectPaths,
    products: tuple[OfficialProductRecord, ...],
    product_id: str,
) -> tuple[MonitorRecordDetail, str] | None:
    product_map = {product.product_id: product for product in products}
    product = product_map.get(product_id)
    if product is None:
        return None
    record = next(
        (
            item
            for item in official_monitor_records_from_products(tuple(product_map.values()))
            if item.record_id
            == int(hashlib.sha256(product.product_id.encode()).hexdigest()[:8], 16)
        ),
        None,
    )
    if record is None:
        return None
    bag_summary = fetch_product_bag_summary(
        OfficialLedgerResolver(paths).ledger,
        product_id=product.product_id,
    )
    certificates: list[MonitorCertificateRecord] = []
    for sequence, certificate in enumerate(product.certificates, start=1):
        expiry_date = certificate.fields.get("expiry_date")
        key_date = (
            certificate.fields.get("key_date")
            or certificate.fields.get("report_date")
            or certificate.fields.get("issue_date")
        )
        company_name = certificate.fields.get("company_name")
        license_number = (
            certificate.fields.get("license_number")
            or certificate.fields.get("report_number")
            or certificate.fields.get("certificate_number")
        )
        status = (
            "expired"
            if certificate.validity_status == "expired"
            or certificate.usage_status in {"blocked", "paused", "quarantined"}
            else "warning"
            if certificate.validity_status == "warning"
            else "pending"
            if certificate.validity_status in {"pending", "unknown"}
            else "normal"
        )
        certificates.append(
            MonitorCertificateRecord(
                detail_id=int(
                    hashlib.sha256(certificate.certificate_id.encode()).hexdigest()[:8],
                    16,
                ),
                sequence=sequence,
                certificate_type=certificate.certificate_type,
                key_date=key_date,
                expiry_date=expiry_date,
                status=status,
                days_until_expiry=_days_until(expiry_date),
                rule_code=product.rule_version_id,
                evidence_page=certificate.page_numbers[0] if certificate.page_numbers else None,
                evidence_label=official_product_certificate_name(certificate),
                evidence_text="；".join(certificate.pending_reasons) or company_name or license_number,
                evidence_source="统一台账",
            )
        )
    events: list[MonitorRecordEvent] = []
    if bag_summary is not None:
        for index, issue in enumerate(bag_summary.open_issues, start=1):
            events.append(
                MonitorRecordEvent(
                    event_id=index,
                    file_path=product.file_path,
                    action="product_issue",
                    outcome=issue.severity,
                    detail=issue.message,
                    created_at=product.updated_at or "",
                )
            )
        base_offset = len(events)
        for offset, page in enumerate(bag_summary.pending_pages, start=1):
            events.append(
                MonitorRecordEvent(
                    event_id=base_offset + offset,
                    file_path=product.file_path,
                    action="pending_page",
                    outcome=page.review_status,
                    detail=f"第 {page.page_number} 页：{page.pending_reason}",
                    created_at=product.updated_at or "",
                )
            )
    else:
        for index, issue in enumerate(product.open_issues, start=1):
            events.append(
                MonitorRecordEvent(
                    event_id=index,
                    file_path=product.file_path,
                    action="product_issue",
                    outcome="open",
                    detail=issue,
                    created_at=product.updated_at or "",
                )
            )
        base_offset = len(events)
        for offset, page in enumerate(product.pending_pages, start=1):
            events.append(
                MonitorRecordEvent(
                    event_id=base_offset + offset,
                    file_path=product.file_path,
                    action="pending_page",
                    outcome="pending",
                    detail=page,
                    created_at=product.updated_at or "",
                )
            )
    related_records: list[MonitorRecord] = []
    return (
        MonitorRecordDetail(
            record=record,
            certificates=certificates,
            related_records=related_records,
            events=events,
        ),
        product.product_id,
    )


def official_monitor_record_detail(
    paths: ProjectPaths, record_id: int
) -> tuple[MonitorRecordDetail, str] | None:
    return official_monitor_record_detail_from_products(paths, OfficialLedgerResolver(paths).monitor_rows(), record_id)


def official_monitor_record_detail_from_products(
    paths: ProjectPaths,
    products: tuple[OfficialProductRecord, ...],
    record_id: int,
) -> tuple[MonitorRecordDetail, str] | None:
    product_id = official_product_id_from_record_id(products, record_id)
    if product_id is None:
        return None
    return official_monitor_record_detail_from_products_by_product_id(
        paths,
        products,
        product_id,
    )


class OfficialLedgerCatalogRepository:
    """Catalog-shaped view backed only by current official product bindings."""

    def __init__(self, paths: ProjectPaths) -> None:
        self.paths = paths
        self.resolver = OfficialLedgerResolver(paths)

    def _documents(self) -> list[CatalogDocumentRecord]:
        return [
            CatalogDocumentRecord(
                document_id=product.product_id,  # type: ignore[arg-type]
                source_type="merged",
                stamp_name=None,
                batch_name=Path(product.file_path).parent.name,
                file_name=product.file_name,
                display_name=product.product_name,
                normalized_name=product.product_name,
                product_code=product.product_code,
                file_path=product.file_path,
                indexed_at="",
            )
            for product in self.resolver.search_rows("")
        ]

    def summary(self) -> CatalogSummary:
        documents = self._documents()
        return CatalogSummary(
            available=bool(documents),
            state="ready" if documents else "empty",
            document_count=len(documents),
            merged_count=len(documents),
            stamped_count=0,
            product_count=len(documents),
            last_indexed_at=None,
            stamp_names=[],
        )

    def list_documents(
        self, source_type: str, stamp_name: str | None = None
    ) -> list[CatalogDocumentRecord]:
        del stamp_name
        return self._documents() if source_type == "merged" else []

    def get_documents_by_ids(
        self, document_ids: list[int | str]
    ) -> list[CatalogDocumentRecord]:
        requested = [str(item) for item in dict.fromkeys(document_ids)]
        by_id = {str(item.document_id): item for item in self._documents()}
        return [by_id[item] for item in requested if item in by_id]

    def access_decisions(self, documents: list[CatalogDocumentRecord]):
        from app.services.qualification_access_service import QualificationAccessDecision

        blocked = self.resolver.blocked_product_ids()
        pending = {
            product.product_id
            for product in self.resolver.snapshot().products
            if product.pending_new_version
        }
        return [
            QualificationAccessDecision(
                file_path=Path(document.file_path).resolve(),
                selectable=str(document.document_id) not in blocked | pending,
                status=(
                    "blocked"
                    if str(document.document_id) in blocked
                    else "pending"
                    if str(document.document_id) in pending
                    else "normal"
                ),
                isolation_state=(
                    "isolated" if str(document.document_id) in blocked else "active"
                ),
                restriction_message=(
                    "该资质在当前正式台账中已被禁用，不能选择、导出或盖章。"
                    if str(document.document_id) in blocked
                    else "文件已有新版本，必须完成重新确认后才能选择、导出或盖章。"
                    if str(document.document_id) in pending
                    else ""
                ),
            )
            for document in documents
        ]


def create_official_ledger_excel(
    paths: ProjectPaths, resolver: OfficialLedgerResolver
) -> OfficialLedgerExcelExport:
    return create_official_ledger_excel_from_products(paths, resolver.excel_rows())


def create_official_ledger_excel_from_products(
    paths: ProjectPaths,
    products: tuple[OfficialProductRecord, ...],
    *,
    output_name: str | None = None,
    download_name: str | None = None,
    query_snapshot_id: str | None = None,
    status_as_of_date: str | None = None,
) -> OfficialLedgerExcelExport:
    workbook = Workbook()
    product_sheet = workbook.active
    product_sheet.title = "产品台账"
    product_headers = [
        "产品编号",
        "产品名称",
        "产品编码",
        "文件名",
        "文件版本",
        "规则版本",
        "处理运行",
        "处理状态",
        "营业执照公司名称",
        "营业执照状态",
        "食品证到期日",
        "食品证状态",
        "生产类别",
        "许可范围",
        "食品证数量",
        "待确认食品证数量",
        "正常证件数量",
        "临期证件数量",
        "过期证件数量",
        "待确认证件数量",
        "异常数量",
        "检测报告单位名称",
        "公司名称匹配状态",
        "公司名称匹配说明",
        "检测报告日期",
        "检测报告状态",
        "检测报告数量",
        "待确认报告数量",
        "缺失原因",
        "人工确认状态",
        "状态计算日期",
        "最近更新时间",
    ]
    product_sheet.append(product_headers)
    for product in products:
        summary = official_product_summary(product)
        counts = official_product_status_counts(product)
        food_certificates = _certificates_by_type(
            product,
            {
                "food_production_license",
                "food_business_license",
                "small_workshop_registration",
            },
        )
        report_certificates = _certificates_by_type(product, {"inspection_report"})
        product_sheet.append(
            _excel_safe_row(
                [
                    product.product_id,
                    product.product_name,
                    product.product_code or "",
                    product.file_name,
                    product.document_version_id,
                    product.rule_version_id,
                    product.processing_run_id,
                    official_product_processing_status(product),
                    summary.business_company_name or "",
                    _status_label(summary.business_license_status),
                    summary.food_license_expiry_date or "",
                    _status_label(summary.food_license_status),
                    summary.production_category or "",
                    summary.licensed_scope or "",
                    len(food_certificates),
                    sum(not item.fields.get("expiry_date") for item in food_certificates),
                    counts["normal"],
                    counts["warning"],
                    counts["expired"],
                    counts["pending"],
                    counts["failed"],
                    summary.report_company_name or "",
                    {
                        "matched": "一致",
                        "mismatch": "不一致",
                        "pending": "待确认",
                    }.get(summary.company_match_status, summary.company_match_status),
                    summary.company_match_detail,
                    summary.report_date or "",
                    _status_label(summary.report_status),
                    len(report_certificates),
                    sum(
                        not any(
                            item.fields.get(field_type)
                            for field_type in ("key_date", "report_date", "inspection_date")
                        )
                        for item in report_certificates
                    ),
                    "；".join(summary.missing_reasons),
                    _review_status_label(official_product_review_status(product)),
                    status_as_of_date or "",
                    product.updated_at or "",
                ]
            )
        )
    certificate_sheet = workbook.create_sheet("证件明细")
    certificate_sheet.append(
        [
            "产品编号",
            "产品名称",
            "证件编号",
            "证件槽位",
            "证件类型",
            "有效状态",
            "使用状态",
            "公司名称",
            "关键日期",
            "到期日",
            "许可证编号",
            "食品类别",
            "生产类别",
            "许可范围",
            "报告编号",
            "产品/样品名称",
            "证件名称",
            "来源页码",
            "长期有效",
            "人工确认状态",
            "待确认原因",
            "正式结果版本",
            "状态计算日期",
        ]
    )
    certificate_count = 0
    for product in products:
        for certificate in product.certificates:
            certificate_count += 1
            certificate_sheet.append(
                _excel_safe_row(
                    [
                        product.product_id,
                        product.product_name,
                        certificate.certificate_id,
                        certificate.slot_type,
                        certificate.certificate_type,
                        certificate.validity_status,
                        certificate.usage_status,
                        certificate.fields.get("company_name", ""),
                        certificate.fields.get("key_date", ""),
                        certificate.fields.get("expiry_date", ""),
                        certificate.fields.get("license_number", ""),
                        certificate.fields.get("food_category", ""),
                        certificate.fields.get("production_category", ""),
                        certificate.fields.get("licensed_scope", ""),
                        certificate.fields.get("report_number", ""),
                        certificate.fields.get("product_name", ""),
                        official_product_certificate_name(certificate),
                        "、".join(str(item) for item in certificate.page_numbers),
                        "是" if certificate.validity_status == "long_term" else "否",
                        _review_status_label(certificate.review_status),
                        "；".join(certificate.pending_reasons),
                        product.rule_version_id,
                        status_as_of_date or "",
                    ]
                )
            )
    anomaly_sheet = workbook.create_sheet("异常与待确认")
    anomaly_sheet.append(
        [
            "产品编号",
            "产品名称",
            "文件名",
            "异常来源",
            "异常说明",
            "查询快照",
            "状态计算日期",
        ]
    )
    for product in products:
        reasons = official_product_pending_reasons(product)
        if not product.certificates and not reasons:
            reasons = ("未形成可用证件",)
        for reason in reasons:
            anomaly_sheet.append(
                _excel_safe_row(
                    [
                        product.product_id,
                        product.product_name,
                        product.file_name,
                        _anomaly_source_label(product, reason),
                        reason,
                        query_snapshot_id or "",
                        status_as_of_date or "",
                    ]
                )
            )
    for sheet in (product_sheet, certificate_sheet):
        sheet.freeze_panes = "A2"
        for cell in sheet[1]:
            cell.font = Font(bold=True)
    anomaly_sheet.freeze_panes = "A2"
    for cell in anomaly_sheet[1]:
        cell.font = Font(bold=True)
    output_dir = paths.system_data / "export-temp"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / (output_name or f"official-ledger-{uuid4().hex}.xlsx")
    workbook.save(output)
    sha256 = hashlib.sha256(output.read_bytes()).hexdigest()
    return OfficialLedgerExcelExport(
        path=output,
        product_count=len(products),
        certificate_count=certificate_count,
        sha256=sha256,
        download_name=download_name or output.name,
    )


def _certificates_by_type(
    product: OfficialProductRecord,
    certificate_types: set[str],
) -> tuple[OfficialCertificateRecord, ...]:
    return tuple(
        item for item in product.certificates if item.certificate_type in certificate_types
    )


def _joined_certificate_field(
    certificates: tuple[OfficialCertificateRecord, ...],
    field_type: str,
) -> str:
    values = list(
        dict.fromkeys(
            value
            for item in certificates
            if (value := item.fields.get(field_type, "").strip())
        )
    )
    return "；".join(values)


def _excel_safe_row(values: list[object]) -> list[object]:
    return [_excel_safe_value(value) for value in values]


def _excel_safe_value(value: object) -> object:
    if not isinstance(value, str):
        return value
    if value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _date_extreme(
    certificates: tuple[OfficialCertificateRecord, ...],
    field_type: str,
    *,
    latest: bool,
) -> str:
    values = sorted(
        value
        for item in certificates
        if (value := item.fields.get(field_type, "").strip())
    )
    if not values:
        return ""
    return values[-1] if latest else values[0]


def _date_extreme_any(
    certificates: tuple[OfficialCertificateRecord, ...],
    field_types: tuple[str, ...],
    *,
    latest: bool,
) -> str:
    values = sorted(
        value
        for item in certificates
        for field_type in field_types
        if (value := item.fields.get(field_type, "").strip())
    )
    if not values:
        return ""
    return values[-1] if latest else values[0]


def _certificate_group_status_code(
    certificates: tuple[OfficialCertificateRecord, ...],
) -> str:
    if not certificates:
        return "missing"
    statuses = {item.validity_status for item in certificates}
    usage_statuses = {item.usage_status for item in certificates}
    if "expired" in statuses or usage_statuses.intersection(
        {"blocked", "paused", "quarantined"}
    ):
        return "expired"
    if "warning" in statuses:
        return "warning"
    if statuses.intersection({"pending", "unknown"}):
        return "pending"
    return "normal"


def _status_label(status: str) -> str:
    return {
        "missing": "缺失",
        "expired": "过期",
        "warning": "临期",
        "pending": "待确认",
        "normal": "正常",
    }.get(status, status)


def _review_status_label(status: str) -> str:
    return {
        "not_required": "无需确认",
        "needs_review": "待确认",
        "partially_confirmed": "部分确认",
        "confirmed": "已确认",
        "invalidated_by_new_pdf": "已被新PDF作废",
    }.get(status, status)


def _anomaly_source_label(product: OfficialProductRecord, reason: str) -> str:
    if reason in product.open_issues:
        return "运行问题"
    if reason in product.pending_pages or reason.startswith("第 "):
        return "页面待确认"
    if reason in product.pending_reasons:
        return "产品待确认"
    return "证件待确认"


def _certificate_group_status(
    certificates: tuple[OfficialCertificateRecord, ...],
) -> str:
    return _status_label(_certificate_group_status_code(certificates))


def _company_match_summary(
    business_name: str,
    report_names: str,
) -> tuple[str, str]:
    if not business_name:
        return "待确认", "营业执照公司名称未识别，无法比对。"
    values = [value for value in report_names.split("；") if value]
    if not values:
        return "待确认", "检测报告单位名称未识别，无法比对。"
    if business_name in values:
        return "一致", "营业执照公司名称与检测报告单位名称一致。"
    return "不一致", "营业执照公司名称与检测报告单位名称不一致，需核对主体关系。"


def _official_product_missing_reasons(
    business_certificates: tuple[OfficialCertificateRecord, ...],
    food_certificates: tuple[OfficialCertificateRecord, ...],
    report_certificates: tuple[OfficialCertificateRecord, ...],
) -> list[str]:
    reasons: list[str] = []
    if not business_certificates:
        reasons.append("缺营业执照")
    elif not _joined_certificate_field(business_certificates, "company_name"):
        reasons.append("营业执照公司名称待确认")
    if not food_certificates:
        reasons.append("缺食品许可证")
    else:
        if not _joined_certificate_field(food_certificates, "expiry_date"):
            reasons.append("食品证到期日待确认")
        if not _joined_certificate_field(food_certificates, "production_category"):
            reasons.append("生产类别待确认")
        if not _joined_certificate_field(food_certificates, "licensed_scope"):
            reasons.append("许可范围待确认")
    if not report_certificates:
        reasons.append("缺检测报告")
    elif not _date_extreme_any(
        report_certificates,
        ("key_date", "report_date", "inspection_date"),
        latest=True,
    ):
        reasons.append("检测报告日期待确认")
    return reasons


def formal_data_source_config_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "formal-data-source.json"


def load_formal_data_source_mode(paths: ProjectPaths) -> str:
    target = formal_data_source_config_path(paths)
    if not target.is_file():
        return _LEGACY_MODE
    payload = json.loads(target.read_text(encoding="utf-8"))
    raw_mode = str(payload.get("mode", _LEGACY_MODE))
    mode = _MODE_ALIASES.get(raw_mode)
    if mode is None:
        raise ValueError("正式数据源配置无效。")
    return mode


def resolve_formal_data_source_mode(paths: ProjectPaths) -> str:
    config_path = formal_data_source_config_path(paths)
    if config_path.is_file():
        return load_formal_data_source_mode(paths)

    ledger_path = unified_ledger_path(paths)
    if not ledger_path.is_file():
        return _LEGACY_MODE

    resolver = OfficialLedgerResolver(paths)
    snapshot = resolver.snapshot()
    with resolver.ledger.connect() as connection:
        active_product_count = int(
            connection.execute(
                """SELECT COUNT(DISTINCT product_id)
                   FROM product_document_relations
                   WHERE relation_type='merged_archive' AND is_active=1"""
            ).fetchone()[0]
        )
    if (
        active_product_count > 0
        and len(snapshot.products) == active_product_count
        and all(not product.pending_new_version for product in snapshot.products)
    ):
        return _V2_MODE
    return _LEGACY_MODE


def save_formal_data_source_mode(paths: ProjectPaths, mode: str) -> Path:
    normalized = _MODE_ALIASES.get(mode.strip())
    if normalized is None:
        raise ValueError("正式数据源模式无效。")
    target = formal_data_source_config_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    payload = {
        "mode": normalized,
        "monitor_engine": "v2" if normalized == _V2_MODE else "legacy",
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
