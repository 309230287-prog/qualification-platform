from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class CertificateBusinessStatus:
    certificate_id: str
    slot_type: str
    validity_status: str
    usage_status: str
    reason: str
    rule_code: str
    evidence_field_type: str | None
    evidence_value: str | None
    expiry_date: str | None


@dataclass(frozen=True)
class ProductBusinessStatus:
    product_id: str
    usage_status: str
    blocking_reasons: tuple[str, ...]
    warning_reasons: tuple[str, ...]
    certificates: tuple[CertificateBusinessStatus, ...]
    rule_version: str


_REQUIRED_SLOT_LABELS = {
    "business_license": "营业执照",
    "inspection_report": "检测报告",
}


def recalculate_product_business_status(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    today: date,
    rule_version: str,
    required_slot_types: tuple[str, ...] = ("business_license", "inspection_report"),
) -> ProductBusinessStatus:
    """Calculate explainable business status from the product's official fields."""
    clean_rule_version = rule_version.strip()
    if not clean_rule_version:
        raise ValueError("状态规则版本不能为空。")
    ledger.ensure_schema()
    with ledger.connect() as connection:
        product = connection.execute(
            "SELECT 1 FROM products WHERE product_id=?", (product_id,)
        ).fetchone()
        if product is None:
            raise ValueError("产品档案袋不存在。")
        slot_rows = connection.execute(
            """SELECT s.slot_id, s.slot_type, o.occurrence_id,
                      c.certificate_id, c.processing_status
            FROM product_certificate_slots s
            LEFT JOIN product_certificate_occurrences o
              ON o.occurrence_id=s.current_occurrence_id AND o.is_current=1
            LEFT JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE s.product_id=? ORDER BY s.slot_order""",
            (product_id,),
        ).fetchall()
        field_rows = connection.execute(
            """SELECT certificate_id, field_type, normalized_value
            FROM official_formal_fields WHERE product_id=?""",
            (product_id,),
        ).fetchall()

    fields_by_certificate: dict[str, dict[str, str]] = {}
    for row in field_rows:
        if row["normalized_value"] is not None:
            fields_by_certificate.setdefault(str(row["certificate_id"]), {})[
                str(row["field_type"])
            ] = str(row["normalized_value"])

    certificates: list[CertificateBusinessStatus] = []
    blocking_reasons: list[str] = []
    warning_reasons: list[str] = []
    issue_details: list[tuple[str | None, str | None, str, dict[str, str | None]]] = []
    current_by_slot = {
        str(row["slot_type"]): row
        for row in slot_rows
        if row["certificate_id"] is not None
    }
    for slot_type in required_slot_types:
        if slot_type not in current_by_slot:
            label = _REQUIRED_SLOT_LABELS.get(slot_type, slot_type)
            reason = f"缺少当前{label}。"
            blocking_reasons.append(reason)
            slot = next((row for row in slot_rows if row["slot_type"] == slot_type), None)
            issue_details.append(
                (
                    None if slot is None else str(slot["slot_id"]),
                    None,
                    reason,
                    {"slot_type": slot_type, "rule_code": "REQUIRED_CERTIFICATE_MISSING"},
                )
            )

    for row in slot_rows:
        if row["certificate_id"] is None:
            continue
        certificate_id = str(row["certificate_id"])
        slot_type = str(row["slot_type"])
        status = _certificate_status(
            certificate_id=certificate_id,
            slot_type=slot_type,
            processing_status=str(row["processing_status"]),
            fields=fields_by_certificate.get(certificate_id, {}),
            today=today,
        )
        certificates.append(status)
        if status.usage_status == "blocked":
            blocking_reasons.append(status.reason)
            issue_details.append(
                (
                    str(row["slot_id"]),
                    str(row["occurrence_id"]),
                    status.reason,
                    {
                        "certificate_id": certificate_id,
                        "field_type": status.evidence_field_type,
                        "field_value": status.evidence_value,
                        "expiry_date": status.expiry_date,
                        "rule_code": status.rule_code,
                    },
                )
            )
        elif status.usage_status == "usable_with_warning":
            warning_reasons.append(status.reason)

    usage_status = (
        "blocked"
        if blocking_reasons
        else "usable_with_warning"
        if warning_reasons
        else "usable"
    )
    _persist_statuses(
        ledger,
        product_id=product_id,
        certificates=certificates,
        issue_details=issue_details,
        rule_version=clean_rule_version,
        today=today,
    )
    return ProductBusinessStatus(
        product_id=product_id,
        usage_status=usage_status,
        blocking_reasons=tuple(blocking_reasons),
        warning_reasons=tuple(warning_reasons),
        certificates=tuple(certificates),
        rule_version=clean_rule_version,
    )


def _certificate_status(
    *,
    certificate_id: str,
    slot_type: str,
    processing_status: str,
    fields: dict[str, str],
    today: date,
) -> CertificateBusinessStatus:
    if processing_status in {"paused", "isolated"}:
        return CertificateBusinessStatus(
            certificate_id,
            slot_type,
            "unknown",
            "blocked",
            "证件已暂停或隔离，不能继续使用。",
            "CERTIFICATE_PAUSED_OR_ISOLATED",
            None,
            None,
            None,
        )
    if slot_type == "inspection_report":
        field_type, raw_date = _first_field(
            fields, "inspection_date", "report_date", "key_date"
        )
        parsed = _parse_iso_date(raw_date)
        if parsed is None:
            return _warning(certificate_id, slot_type, "检测日期需要确认。")
        expiry = _plus_one_year(parsed)
        expired = today > expiry
        return CertificateBusinessStatus(
            certificate_id,
            slot_type,
            "expired" if expired else "normal",
            "blocked" if expired else "usable",
            "检测报告已超过内部一年有效期。" if expired else "检测报告在内部一年有效期内。",
            "TEST_REPORT_ONE_YEAR",
            field_type,
            raw_date,
            expiry.isoformat(),
        )

    field_type, raw_expiry = _first_field(fields, "expiry_date", "valid_until")
    if raw_expiry and raw_expiry.strip() in {"长期", "长期有效", "永久"}:
        return CertificateBusinessStatus(
            certificate_id,
            slot_type,
            "long_term",
            "usable",
            "营业执照长期有效。",
            "BUSINESS_LICENSE_LONG_TERM",
            field_type,
            raw_expiry,
            None,
        )
    parsed_expiry = _parse_iso_date(raw_expiry)
    if parsed_expiry is None:
        label = "食品生产许可证" if slot_type == "food_production_license" else "证件"
        return _warning(certificate_id, slot_type, f"{label}有效期需要确认。")
    expired = today > parsed_expiry
    label = "食品生产许可证" if slot_type == "food_production_license" else "证件"
    return CertificateBusinessStatus(
        certificate_id,
        slot_type,
        "expired" if expired else "normal",
        "blocked" if expired else "usable",
        f"{label}已过期。" if expired else f"{label}在有效期内。",
        "EXPLICIT_EXPIRY_DATE",
        field_type,
        raw_expiry,
        parsed_expiry.isoformat(),
    )


def _warning(certificate_id: str, slot_type: str, reason: str) -> CertificateBusinessStatus:
    return CertificateBusinessStatus(
        certificate_id,
        slot_type,
        "unknown",
        "usable_with_warning",
        reason,
        "DATE_REQUIRES_CONFIRMATION",
        None,
        None,
        None,
    )


def _first_field(fields: dict[str, str], *field_types: str) -> tuple[str | None, str | None]:
    for field_type in field_types:
        if fields.get(field_type):
            return field_type, fields[field_type]
    return None, None


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _plus_one_year(value: date) -> date:
    try:
        return value.replace(year=value.year + 1)
    except ValueError:
        return value.replace(year=value.year + 1, day=28)


def _persist_statuses(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    certificates: list[CertificateBusinessStatus],
    issue_details: list[tuple[str | None, str | None, str, dict[str, str | None]]],
    rule_version: str,
    today: date,
) -> None:
    now = f"{today.isoformat()}T00:00:00"
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE product_issue_records SET issue_status='resolved', resolved_at=?
            WHERE product_id=? AND issue_type IN (
                'certificate_business_blocked', 'required_certificate_missing'
            ) AND issue_status='open'""",
            (now, product_id),
        )
        for status in certificates:
            connection.execute(
                """UPDATE certificate_instances
                SET validity_status=?, usage_status=?, rule_version=?, updated_at=?
                WHERE certificate_id=?""",
                (
                    status.validity_status,
                    status.usage_status,
                    rule_version,
                    now,
                    status.certificate_id,
                ),
            )
        for slot_id, occurrence_id, reason, evidence in issue_details:
            issue_type = (
                "required_certificate_missing"
                if evidence.get("rule_code") == "REQUIRED_CERTIFICATE_MISSING"
                else "certificate_business_blocked"
            )
            issue_id = _stable_issue_id(product_id, issue_type, slot_id or "", reason)
            connection.execute(
                """INSERT INTO product_issue_records (
                    issue_id, product_id, slot_id, occurrence_id, issue_type,
                    issue_status, severity, message, evidence_json,
                    rule_version, created_at
                ) VALUES (?, ?, ?, ?, ?, 'open', 'blocking', ?, ?, ?, ?)
                ON CONFLICT(issue_id) DO UPDATE SET
                    issue_status='open', message=excluded.message,
                    evidence_json=excluded.evidence_json,
                    rule_version=excluded.rule_version, resolved_at=NULL""",
                (
                    issue_id,
                    product_id,
                    slot_id,
                    occurrence_id,
                    issue_type,
                    reason,
                    json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                    rule_version,
                    now,
                ),
            )


def _stable_issue_id(product_id: str, issue_type: str, slot_id: str, reason: str) -> str:
    payload = "\x1f".join((product_id, issue_type, slot_id, reason)).encode("utf-8")
    return f"ISSUE-{sha256(payload).hexdigest()[:32]}"
