from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core.paths import ProjectPaths
from app.core.version import APP_VERSION
from app.services.delivery_batch_service import (
    TERMINAL_DELIVERY_BATCH_STATUSES,
    DeliveryBatch,
    DeliveryBatchService,
    DeliverySelection,
)
from app.services.monitor_manual_review_service import confirm_manual_field
from app.services.qualification_access_service import (
    QualificationAccessDecision,
    evaluate_qualification_paths,
)

DELIVERY_PACKAGE_HEADERS = (
    "客户输入商品名称",
    "归档库商品名称",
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

_OVERRIDABLE_FIELDS = frozenset(
    (DELIVERY_PACKAGE_HEADERS[0], *DELIVERY_PACKAGE_HEADERS[2:])
)

_FORMAL_FIELD_MAP = {
    "营业执照公司名称": ("business_license", "company_name"),
    "检测报告公司名称": ("inspection_report", "company_name"),
    "食品生产许可证公司名称": ("food_production_license", "company_name"),
    "营业执照到期日": ("business_license", "expiry_date"),
    "食品生产许可证到期日": ("food_production_license", "expiry_date"),
    "检测报告到期日": ("inspection_report", "expiry_date"),
}


class DeliveryPackageError(ValueError):
    pass


def _load_snapshot_payload(payload_json: object) -> dict[str, object]:
    try:
        payload = json.loads(str(payload_json))
    except (TypeError, ValueError) as exc:
        raise DeliveryPackageError("交付快照格式无效，无法读取历史交付记录。") from exc
    if not isinstance(payload, dict):
        raise DeliveryPackageError("交付快照格式无效，无法读取历史交付记录。")
    return payload


@dataclass(frozen=True)
class DeliveryPackageResult:
    batch_id: str
    output_directory: Path
    pdf_directory: Path
    excel_path: Path
    txt_path: Path
    zip_path: Path
    pdf_count: int
    excel_row_count: int
    not_delivered_count: int
    snapshot_version: int
    status: str


def _require_editable_delivery_batch(batch: DeliveryBatch) -> None:
    if batch.status in TERMINAL_DELIVERY_BATCH_STATUSES:
        raise DeliveryPackageError(
            "交付批次已经结束，只能查看或按历史快照重新生成。"
        )


def generate_delivery_package(
    paths: ProjectPaths,
    *,
    batch_id: str,
    confirm_partial: bool = False,
    confirm_incomplete_fields: bool = False,
) -> DeliveryPackageResult:
    service = DeliveryBatchService(paths)
    batch = service.get_batch(batch_id)
    if batch is None:
        raise DeliveryPackageError("没有找到交付批次。")
    _require_editable_delivery_batch(batch)
    _record_unselected_request_items(service, batch_id)
    batch = service.get_batch(batch_id)
    assert batch is not None
    restriction_messages = _revalidate_delivered_selections(service, batch)
    batch = service.get_batch(batch_id)
    assert batch is not None
    delivered = [item for item in batch.selections if item.status == "delivered"]
    if not delivered:
        if restriction_messages:
            raise DeliveryPackageError(restriction_messages[0])
        raise DeliveryPackageError("当前交付批次还没有可交付的 PDF。")
    unfinished = [
        item
        for item in batch.selections
        if item.status not in {"delivered", "failed"}
    ]
    if unfinished:
        raise DeliveryPackageError("仍有资质尚未完成选择或盖章，不能生成交付包。")
    if batch.not_delivered_items and not confirm_partial:
        raise DeliveryPackageError("本批次存在未交付项目，请确认部分交付后再生成。")

    output_directory = (
        Path(batch.output_directory)
        if batch.output_directory
        else paths.delivery_files / _safe_file_name(batch.display_name)
    )
    pdf_directory = output_directory / "资质PDF"
    output_directory.mkdir(parents=True, exist_ok=True)
    rows = _delivery_rows(service, batch_id)
    if not rows:
        raise DeliveryPackageError("交付清单中没有已完成项目。")
    missing_fields = _missing_fields(rows)
    if missing_fields and not confirm_incomplete_fields:
        raise DeliveryPackageError(
            f"交付清单仍有 {missing_fields} 个字段为空，请确认后再生成。"
        )
    pdf_paths = _verified_delivery_pdfs(service, batch_id, pdf_directory)

    excel_path = output_directory / "资质清单.xlsx"
    txt_path = output_directory / "未交付清单.txt"
    zip_path = output_directory / f"交付包_{_safe_file_name(batch.display_name)}.zip"
    not_delivered_payload = _not_delivered_payload(service, batch_id)
    _write_excel(excel_path, rows)
    _write_not_delivered_txt(txt_path, not_delivered_payload)
    _write_zip(zip_path, pdf_paths, excel_path, txt_path)

    status_value = "partial_completed" if batch.not_delivered_items else "completed"
    snapshot_version = _save_snapshot(
        service,
        batch_id=batch_id,
        rows=rows,
        not_delivered=not_delivered_payload,
        pdf_paths=pdf_paths,
        status_value=status_value,
    )
    now = datetime.now().isoformat(timespec="seconds")
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE delivery_batches SET status=?,output_directory=?,"
            "completed_at=?,updated_at=? WHERE batch_id=?",
            (status_value, str(output_directory), now, now, batch_id),
        )
    return DeliveryPackageResult(
        batch_id=batch_id,
        output_directory=output_directory,
        pdf_directory=pdf_directory,
        excel_path=excel_path,
        txt_path=txt_path,
        zip_path=zip_path,
        pdf_count=len(pdf_paths),
        excel_row_count=len(rows),
        not_delivered_count=len(batch.not_delivered_items),
        snapshot_version=snapshot_version,
        status=status_value,
    )


def get_delivery_package_preview(
    paths: ProjectPaths, *, batch_id: str
) -> dict[str, object]:
    service = DeliveryBatchService(paths)
    batch = service.get_batch(batch_id)
    if batch is None:
        raise DeliveryPackageError("没有找到交付批次。")
    if batch.status in TERMINAL_DELIVERY_BATCH_STATUSES:
        historical = _historical_delivery_package_preview(service, batch)
        if historical is not None:
            return historical
    else:
        _record_unselected_request_items(service, batch_id)
        batch = service.get_batch(batch_id)
        assert batch is not None
    rows = _delivery_rows(service, batch_id)
    overrides = _field_overrides(service, batch_id)
    preview_rows: list[dict[str, object]] = []
    for row in rows:
        selection_id = str(row["_selection_id"])
        fields: dict[str, dict[str, str]] = {}
        for header in DELIVERY_PACKAGE_HEADERS:
            value = str(row.get(header, "") or "")
            override = overrides.get((selection_id, header))
            if override is not None:
                status_value = "overridden"
                source = "本批次临时修正"
            elif not value.strip():
                status_value = "warning"
                source = "正式数据库无可靠值"
            elif header == DELIVERY_PACKAGE_HEADERS[0]:
                status_value = "normal"
                source = "客户输入"
            elif header == DELIVERY_PACKAGE_HEADERS[1]:
                status_value = "normal"
                source = "归档选择关系"
            elif header == "营业执照到期日" and value == "长期":
                status_value = "normal"
                source = "营业执照长期规则"
            else:
                status_value = "normal"
                source = "正式数据库已确认值"
            fields[header] = {
                "value": value,
                "status": status_value,
                "source": source,
            }
        preview_rows.append(
            {
                "selection_id": selection_id,
                "document_version_id": str(row["_document_version_id"]),
                "fields": fields,
            }
        )
    return {
        "batch_id": batch_id,
        "batch_name": batch.display_name,
        "headers": list(DELIVERY_PACKAGE_HEADERS),
        "rows": preview_rows,
        "row_count": len(preview_rows),
        "missing_field_count": _missing_fields(rows),
        "not_delivered_count": len(batch.not_delivered_items),
        "failed_selection_count": sum(
            item.status == "failed" for item in batch.selections
        ),
        "direct_failed_selection_count": sum(
            item.status == "failed" and item.processing_route == "direct"
            for item in batch.selections
        ),
    }


def _historical_delivery_package_preview(
    service: DeliveryBatchService,
    batch: DeliveryBatch,
) -> dict[str, object] | None:
    with service.ledger.connect() as connection:
        snapshot = connection.execute(
            "SELECT payload_json FROM delivery_snapshots "
            "WHERE batch_id=? ORDER BY snapshot_version DESC LIMIT 1",
            (batch.batch_id,),
        ).fetchone()
    if snapshot is None:
        return None
    payload = _load_snapshot_payload(snapshot["payload_json"])
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise DeliveryPackageError("交付快照中的清单格式无效。")
    rows = [dict(row) for row in raw_rows if isinstance(row, dict)]
    raw_sources = payload.get("field_sources")
    field_sources = raw_sources if isinstance(raw_sources, dict) else {}
    preview_rows: list[dict[str, object]] = []
    for row in rows:
        selection_id = str(row.get("_selection_id") or "")
        selection_sources = field_sources.get(selection_id)
        if not isinstance(selection_sources, dict):
            selection_sources = {}
        fields: dict[str, dict[str, str]] = {}
        for header in DELIVERY_PACKAGE_HEADERS:
            value = str(row.get(header, "") or "")
            source_code = str(selection_sources.get(header) or "")
            if source_code == "batch_override":
                status_value = "overridden"
                source = "本批次临时修正"
            elif source_code == "request_item":
                status_value = "normal"
                source = "客户输入"
            elif source_code == "delivery_selection":
                status_value = "normal"
                source = "归档选择关系"
            elif source_code == "business_license_rule":
                status_value = "normal"
                source = "营业执照长期规则"
            elif source_code == "missing" or not value.strip():
                status_value = "warning"
                source = "交付快照中无可靠值"
            else:
                status_value = "normal"
                source = "交付快照已确认值"
            fields[header] = {
                "value": value,
                "status": status_value,
                "source": source,
            }
        preview_rows.append(
            {
                "selection_id": selection_id,
                "document_version_id": str(row.get("_document_version_id") or ""),
                "fields": fields,
            }
        )
    raw_not_delivered = payload.get("not_delivered")
    not_delivered = raw_not_delivered if isinstance(raw_not_delivered, list) else []
    return {
        "batch_id": batch.batch_id,
        "batch_name": batch.display_name,
        "headers": list(DELIVERY_PACKAGE_HEADERS),
        "rows": preview_rows,
        "row_count": len(preview_rows),
        "missing_field_count": _missing_fields(rows),
        "not_delivered_count": len(not_delivered),
        "failed_selection_count": int(
            payload.get(
                "failed_selection_count",
                sum(item.status == "failed" for item in batch.selections),
            )
        ),
        "direct_failed_selection_count": int(
            payload.get(
                "direct_failed_selection_count",
                sum(
                    item.status == "failed" and item.processing_route == "direct"
                    for item in batch.selections
                ),
            )
        ),
    }


def save_delivery_field_overrides(
    paths: ProjectPaths,
    *,
    batch_id: str,
    updates: list[dict[str, object]],
    operator: str,
) -> dict[str, object]:
    service = DeliveryBatchService(paths)
    batch = service.get_batch(batch_id)
    if batch is None:
        raise DeliveryPackageError("没有找到交付批次。")
    _require_editable_delivery_batch(batch)
    clean_operator = operator.strip() or "本机用户"
    base_rows = {
        str(row["_selection_id"]): row
        for row in _delivery_rows(service, batch_id, apply_overrides=False)
    }
    now = datetime.now().isoformat(timespec="seconds")
    with service.ledger.connect() as connection:
        for update in updates:
            selection_id = str(update.get("selection_id", "")).strip()
            field_name = str(update.get("field_name", "")).strip()
            if selection_id not in base_rows:
                raise DeliveryPackageError("临时修改项不属于当前可交付清单。")
            if field_name not in _OVERRIDABLE_FIELDS:
                raise DeliveryPackageError(f"字段不允许在交付批次中临时修改：{field_name}")
            value = str(update.get("value", ""))
            previous_value = str(base_rows[selection_id].get(field_name, "") or "")
            connection.execute(
                """INSERT INTO delivery_field_overrides (
                override_id,batch_id,selection_id,field_name,previous_value,
                override_value,operator,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(batch_id,selection_id,field_name) DO UPDATE SET
                    override_value=excluded.override_value,
                    operator=excluded.operator,
                    updated_at=excluded.updated_at""",
                (
                    f"DOVR-{uuid4().hex}",
                    batch_id,
                    selection_id,
                    field_name,
                    previous_value,
                    value,
                    clean_operator,
                    now,
                    now,
                ),
            )
    return get_delivery_package_preview(paths, batch_id=batch_id)


def save_formal_delivery_field_correction(
    paths: ProjectPaths,
    *,
    batch_id: str,
    selection_id: str,
    field_name: str,
    value: str,
    reviewer: str,
    reason: str,
) -> dict[str, object]:
    mapping = _FORMAL_FIELD_MAP.get(field_name)
    if mapping is None:
        raise DeliveryPackageError("该字段不能写回正式监控数据库。")
    service = DeliveryBatchService(paths)
    batch = service.get_batch(batch_id)
    if batch is None:
        raise DeliveryPackageError("没有找到交付批次。")
    _require_editable_delivery_batch(batch)
    certificate_type, field_type = mapping
    with service.ledger.connect() as connection:
        selection = connection.execute(
            """SELECT product_id,merged_document_version_id
            FROM delivery_selections
            WHERE batch_id=? AND selection_id=? AND status='delivered'""",
            (batch_id, selection_id),
        ).fetchone()
        if selection is None:
            raise DeliveryPackageError("正式修正项不属于当前已交付清单。")
        certificate = connection.execute(
            """SELECT certificate_id,rule_version
            FROM certificate_instances
            WHERE document_version_id=? AND certificate_type=?
            ORDER BY CASE WHEN is_current=1 THEN 0 ELSE 1 END,sequence
            LIMIT 1""",
            (str(selection["merged_document_version_id"]), certificate_type),
        ).fetchone()
    if certificate is None:
        raise DeliveryPackageError("实际交付文件中没有对应证件，不能写回正式字段。")
    try:
        confirm_manual_field(
            service.ledger,
            product_id=str(selection["product_id"]),
            document_version_id=str(selection["merged_document_version_id"]),
            certificate_id=str(certificate["certificate_id"]),
            field_type=field_type,
            value=value,
            reviewer=reviewer,
            reason=reason,
            rule_version=(
                str(certificate["rule_version"])
                if certificate["rule_version"] is not None
                else None
            ),
        )
    except ValueError as exc:
        raise DeliveryPackageError(str(exc)) from None
    with service.ledger.connect() as connection:
        connection.execute(
            "DELETE FROM delivery_field_overrides "
            "WHERE batch_id=? AND selection_id=? AND field_name=?",
            (batch_id, selection_id, field_name),
        )
    return get_delivery_package_preview(paths, batch_id=batch_id)


def regenerate_delivery_artifact(
    paths: ProjectPaths, *, batch_id: str, artifact: str
) -> Path:
    if artifact not in {"excel", "txt", "zip", "all"}:
        raise DeliveryPackageError("不支持的交付文件类型。")
    service = DeliveryBatchService(paths)
    batch = service.get_batch(batch_id)
    if batch is None:
        raise DeliveryPackageError("没有找到交付批次。")
    if not batch.output_directory:
        raise DeliveryPackageError("该交付批次还没有生成记录。")
    with service.ledger.connect() as connection:
        snapshot = connection.execute(
            "SELECT snapshot_version,payload_json FROM delivery_snapshots "
            "WHERE batch_id=? ORDER BY snapshot_version DESC LIMIT 1",
            (batch_id,),
        ).fetchone()
    if snapshot is None:
        raise DeliveryPackageError("该交付批次没有可用于重新生成的快照。")
    payload = _load_snapshot_payload(snapshot["payload_json"])
    rows = list(payload.get("rows") or [])
    not_delivered = list(payload.get("not_delivered") or [])
    output_directory = Path(batch.output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    pdf_directory = output_directory / "资质PDF"
    excel_path = output_directory / "资质清单.xlsx"
    txt_path = output_directory / "未交付清单.txt"
    zip_path = output_directory / f"交付包_{_safe_file_name(batch.display_name)}.zip"
    if artifact in {"excel", "zip", "all"}:
        _write_excel(excel_path, rows)
    if artifact in {"txt", "zip", "all"}:
        _write_not_delivered_txt(txt_path, not_delivered)
    if artifact in {"zip", "all"}:
        pdf_paths = _snapshot_delivery_pdfs(
            payload, pdf_directory, restore_missing=artifact == "all"
        )
        _write_zip(zip_path, pdf_paths, excel_path, txt_path)
        result = output_directory if artifact == "all" else zip_path
    elif artifact == "excel":
        result = excel_path
    else:
        result = txt_path
    _clone_snapshot(
        service,
        batch_id=batch_id,
        payload=payload,
        regenerated_artifact=artifact,
    )
    return result


def _delivery_rows(
    service: DeliveryBatchService,
    batch_id: str,
    *,
    apply_overrides: bool = True,
) -> list[dict[str, str]]:
    with service.ledger.connect() as connection:
        selections = connection.execute(
            """SELECT s.selection_id,s.archive_name,s.merged_document_version_id,
                      r.original_name,r.request_order
            FROM delivery_selections s
            JOIN delivery_request_items r ON r.request_item_id=s.request_item_id
            WHERE s.batch_id=? AND s.status='delivered'
            ORDER BY r.request_order,s.created_at,s.selection_id""",
            (batch_id,),
        ).fetchall()
        rows: list[dict[str, str]] = []
        for selection in selections:
            slots = _version_slot_values(
                connection, str(selection["merged_document_version_id"])
            )
            rows.append(
                {
                    "_selection_id": str(selection["selection_id"]),
                    "_document_version_id": str(
                        selection["merged_document_version_id"]
                    ),
                    "客户输入商品名称": str(selection["original_name"]),
                    "归档库商品名称": str(selection["archive_name"]),
                    "营业执照公司名称": slots["business_license"].get(
                        "company_name", ""
                    ),
                    "检测报告公司名称": slots["inspection_report"].get(
                        "company_name", ""
                    ),
                    "食品生产许可证公司名称": slots[
                        "food_production_license"
                    ].get("company_name", ""),
                    "营业执照到期日": slots["business_license"].get(
                        "expiry_date", ""
                    ),
                    "食品生产许可证到期日": slots[
                        "food_production_license"
                    ].get("expiry_date", ""),
                    "检测报告到期日": slots["inspection_report"].get(
                        "expiry_date", ""
                    ),
                }
            )
    if apply_overrides:
        overrides = _field_overrides(service, batch_id)
        for row in rows:
            selection_id = str(row["_selection_id"])
            for field_name in DELIVERY_PACKAGE_HEADERS:
                override = overrides.get((selection_id, field_name))
                if override is not None:
                    row[field_name] = override["override_value"]
    return rows


def _field_overrides(
    service: DeliveryBatchService, batch_id: str
) -> dict[tuple[str, str], dict[str, str]]:
    with service.ledger.connect() as connection:
        rows = connection.execute(
            "SELECT selection_id,field_name,previous_value,override_value,operator,updated_at "
            "FROM delivery_field_overrides WHERE batch_id=?",
            (batch_id,),
        ).fetchall()
    return {
        (str(row["selection_id"]), str(row["field_name"])): {
            "previous_value": str(row["previous_value"] or ""),
            "override_value": str(row["override_value"]),
            "operator": str(row["operator"]),
            "updated_at": str(row["updated_at"]),
        }
        for row in rows
    }


def _version_slot_values(connection, document_version_id: str) -> dict[str, dict[str, str]]:
    result = {slot_type: {} for slot_type in _SLOT_TYPES}
    for slot_type in _SLOT_TYPES:
        row = connection.execute(
            """SELECT c.certificate_id
            FROM certificate_instances c
            LEFT JOIN product_certificate_occurrences o
              ON o.certificate_id=c.certificate_id
            LEFT JOIN product_certificate_slots s ON s.slot_id=o.slot_id
            WHERE c.document_version_id=? AND c.certificate_type=?
                  AND (s.slot_type IS NULL OR s.slot_type=?)
            ORDER BY CASE WHEN o.is_current=1 THEN 0 ELSE 1 END,
                     CASE WHEN c.is_current=1 THEN 0 ELSE 1 END,
                     c.sequence
            LIMIT 1""",
            (document_version_id, slot_type, slot_type),
        ).fetchone()
        if row is None:
            continue
        result[slot_type] = _certificate_fields(
            connection, str(row["certificate_id"]), slot_type
        )
    return result


def _certificate_fields(connection, certificate_id: str, slot_type: str) -> dict[str, str]:
    rows = connection.execute(
        """SELECT field_type,normalized_value,decision_status
        FROM field_candidates
        WHERE certificate_id=? AND normalized_value IS NOT NULL
              AND decision_status='selected'
        ORDER BY updated_at DESC,created_at DESC""",
        (certificate_id,),
    ).fetchall()
    fields: dict[str, str] = {}
    for row in rows:
        field_type = str(row["field_type"])
        if field_type not in fields:
            fields[field_type] = str(row["normalized_value"])
    if slot_type == "business_license" and not fields.get("expiry_date"):
        fields["expiry_date"] = "长期"
    return fields


def _record_unselected_request_items(
    service: DeliveryBatchService, batch_id: str
) -> None:
    now = datetime.now().isoformat(timespec="seconds")
    with service.ledger.connect() as connection:
        items = connection.execute(
            """SELECT r.request_item_id,r.original_name
            FROM delivery_request_items r
            WHERE r.batch_id=?
              AND NOT EXISTS (
                  SELECT 1 FROM delivery_selections s
                  WHERE s.request_item_id=r.request_item_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM delivery_not_delivered_items n
                  WHERE n.request_item_id=r.request_item_id
              )
            ORDER BY r.request_order,r.created_at,r.request_item_id""",
            (batch_id,),
        ).fetchall()
        for item in items:
            connection.execute(
                """INSERT INTO delivery_not_delivered_items (
                not_delivered_id,batch_id,request_item_id,original_name,category,
                reason,archive_name,file_path,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    f"DNOT-{uuid4().hex}",
                    batch_id,
                    str(item["request_item_id"]),
                    str(item["original_name"]),
                    "unselected",
                    "尚未选择交付资质",
                    None,
                    None,
                    now,
                ),
            )
            connection.execute(
                "UPDATE delivery_request_items SET match_status='unselected',updated_at=? "
                "WHERE request_item_id=?",
                (now, str(item["request_item_id"])),
            )


def _revalidate_delivered_selections(
    service: DeliveryBatchService, batch: DeliveryBatch
) -> list[str]:
    delivered = [item for item in batch.selections if item.status == "delivered"]
    if not delivered:
        return []
    decisions = evaluate_qualification_paths(
        service.paths, [item.archive_file_path for item in delivered]
    )
    invalid = [
        (selection, decision)
        for selection, decision in zip(delivered, decisions, strict=True)
        if not decision.selectable
    ]
    if not invalid:
        return []
    now = datetime.now().isoformat(timespec="seconds")
    messages: list[str] = []
    with service.ledger.connect() as connection:
        for selection, decision in invalid:
            reason = decision.restriction_message or "该资质当前禁止交付。"
            messages.append(reason)
            request_item = connection.execute(
                "SELECT original_name FROM delivery_request_items WHERE request_item_id=?",
                (selection.request_item_id,),
            ).fetchone()
            connection.execute(
                "UPDATE delivery_selections SET status='failed',failure_reason=?,updated_at=? "
                "WHERE selection_id=?",
                (reason, now, selection.selection_id),
            )
            connection.execute(
                "DELETE FROM delivery_not_delivered_items "
                "WHERE request_item_id=? AND category='expired_or_isolated'",
                (selection.request_item_id,),
            )
            connection.execute(
                """INSERT INTO delivery_not_delivered_items (
                not_delivered_id,batch_id,request_item_id,original_name,category,
                reason,archive_name,file_path,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    f"DNOT-{uuid4().hex}",
                    batch.batch_id,
                    selection.request_item_id,
                    str(request_item["original_name"]),
                    "expired_or_isolated",
                    reason,
                    selection.archive_name,
                    selection.archive_file_path,
                    now,
                ),
            )
            connection.execute(
                "UPDATE delivery_request_items "
                "SET match_status='expired_or_isolated',updated_at=? "
                "WHERE request_item_id=?",
                (now, selection.request_item_id),
            )
    _remove_invalid_delivery_copies(service, batch, invalid)
    return messages


def _remove_invalid_delivery_copies(
    service: DeliveryBatchService,
    batch: DeliveryBatch,
    invalid: list[tuple[DeliverySelection, QualificationAccessDecision]],
) -> None:
    if not batch.output_directory:
        return
    with service.ledger.connect() as connection:
        remaining = {
            Path(str(row[0])).name.casefold()
            for row in connection.execute(
                "SELECT archive_file_path FROM delivery_selections "
                "WHERE batch_id=? AND status='delivered'",
                (batch.batch_id,),
            ).fetchall()
        }
    pdf_root = (Path(batch.output_directory) / "资质PDF").resolve()
    for selection, _ in invalid:
        file_name = Path(str(selection.archive_file_path)).name
        if file_name.casefold() in remaining:
            continue
        target = (pdf_root / file_name).resolve()
        if target.is_relative_to(pdf_root):
            target.unlink(missing_ok=True)


def _missing_fields(rows: list[dict[str, str]]) -> int:
    required = DELIVERY_PACKAGE_HEADERS[2:]
    return sum(not str(row.get(header, "")).strip() for row in rows for header in required)


def _verified_delivery_pdfs(
    service: DeliveryBatchService, batch_id: str, pdf_directory: Path
) -> list[Path]:
    with service.ledger.connect() as connection:
        versions = connection.execute(
            """SELECT DISTINCT s.document_version_id,dv.sha256,d.file_name
            FROM delivery_selections s
            JOIN document_versions dv ON dv.document_version_id=s.document_version_id
            JOIN documents d ON d.document_id=dv.document_id
            WHERE s.batch_id=? AND s.status='delivered'
            ORDER BY d.file_name,s.document_version_id""",
            (batch_id,),
        ).fetchall()
    by_name: dict[str, tuple[str, Path]] = {}
    for row in versions:
        file_name = str(row["file_name"])
        expected_hash = str(row["sha256"])
        target = pdf_directory / file_name
        if not target.is_file():
            raise DeliveryPackageError(f"交付目录缺少 PDF：{file_name}")
        actual_hash = _sha256(target)
        if actual_hash != expected_hash:
            raise DeliveryPackageError(f"交付 PDF 校验失败：{file_name}")
        previous = by_name.get(file_name.casefold())
        if previous is not None and previous[0] != expected_hash:
            raise DeliveryPackageError(f"交付目录存在同名不同内容的 PDF：{file_name}")
        by_name[file_name.casefold()] = (expected_hash, target)
    return [item[1] for item in by_name.values()]


def _write_excel(path: Path, rows: list[dict[str, str]]) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "资质清单"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(DELIVERY_PACKAGE_HEADERS))}1"
    sheet.append(DELIVERY_PACKAGE_HEADERS)
    header_fill = PatternFill("solid", fgColor="D9EAD3")
    warning_fill = PatternFill("solid", fgColor="FFF2CC")
    for cell in sheet[1]:
        cell.font = Font(name="Microsoft YaHei", bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row in rows:
        sheet.append(tuple(row.get(header, "") for header in DELIVERY_PACKAGE_HEADERS))
        for cell in sheet[sheet.max_row]:
            cell.font = Font(name="Microsoft YaHei")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if cell.column >= 3 and not str(cell.value or "").strip():
                cell.fill = warning_fill
    for index, width in enumerate((24, 24, 30, 30, 30, 18, 22, 18), start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        workbook.save(temporary)
        os.replace(temporary, path)
    finally:
        workbook.close()
        temporary.unlink(missing_ok=True)


def _write_not_delivered_txt(path: Path, items: tuple[object, ...] | list[object]) -> None:
    if not items:
        content = "本批次无未交付资质\n"
    else:
        groups = (
            ("归档库未找到", {"not_found"}),
            ("已过期或已隔离", {"expired_or_isolated"}),
            ("其他未交付原因", None),
        )
        lines: list[str] = []
        consumed: set[str] = set()
        for heading, categories in groups:
            selected = [
                item
                for item in items
                if (
                    _item_value(item, "not_delivered_id") not in consumed
                    and (
                        categories is None
                        or _item_value(item, "category") in categories
                    )
                )
            ]
            lines.append(f"【{heading}】")
            if not selected:
                lines.append("无")
            for item in selected:
                consumed.add(_item_value(item, "not_delivered_id"))
                archive_name = _item_value(item, "archive_name")
                archive = f"；归档={archive_name}" if archive_name else ""
                brand = _item_value(item, "brand")
                brand_text = f"；品牌={brand}" if brand else ""
                specification = _item_value(item, "specification")
                specification_text = f"；规格={specification}" if specification else ""
                file_path = _item_value(item, "file_path")
                file_text = f"；来源={file_path}" if file_path else ""
                lines.append(
                    f"- {_item_value(item, 'original_name')}；"
                    f"原因={_item_value(item, 'reason')}{brand_text}"
                    f"{specification_text}{archive}{file_text}"
                )
            lines.append("")
        content = "\n".join(lines).rstrip() + "\n"
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8-sig")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _item_value(item: object, name: str) -> str:
    if isinstance(item, dict):
        return str(item.get(name) or "")
    return str(getattr(item, name, "") or "")


def _not_delivered_payload(
    service: DeliveryBatchService, batch_id: str
) -> list[dict[str, object]]:
    with service.ledger.connect() as connection:
        rows = connection.execute(
            """SELECT n.*,r.normalized_search_text,r.brand,r.specification,
                      r.source_row_number
            FROM delivery_not_delivered_items n
            LEFT JOIN delivery_request_items r
              ON r.request_item_id=n.request_item_id
            WHERE n.batch_id=?
            ORDER BY n.created_at,n.not_delivered_id""",
            (batch_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _write_zip(zip_path: Path, pdf_paths: list[Path], excel_path: Path, txt_path: Path) -> None:
    temporary = zip_path.with_name(f".{zip_path.name}.{uuid4().hex}.tmp")
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for pdf_path in sorted(pdf_paths, key=lambda item: item.name.casefold()):
                archive.write(pdf_path, f"资质PDF/{pdf_path.name}")
            archive.write(excel_path, "资质清单.xlsx")
            archive.write(txt_path, "未交付清单.txt")
        os.replace(temporary, zip_path)
    finally:
        temporary.unlink(missing_ok=True)


def _save_snapshot(
    service: DeliveryBatchService,
    *,
    batch_id: str,
    rows: list[dict[str, str]],
    not_delivered: list[dict[str, object]],
    pdf_paths: list[Path],
    status_value: str,
) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    with service.ledger.connect() as connection:
        version = int(
            connection.execute(
                "SELECT COALESCE(MAX(snapshot_version),0)+1 FROM delivery_snapshots "
                "WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
        )
        rule_versions = [
            str(row[0])
            for row in connection.execute(
                """SELECT DISTINCT c.rule_version
                FROM certificate_instances c
                JOIN delivery_selections s
                  ON s.merged_document_version_id=c.document_version_id
                WHERE s.batch_id=? AND s.status='delivered'
                  AND c.rule_version IS NOT NULL
                ORDER BY c.rule_version""",
                (batch_id,),
            ).fetchall()
        ]
        overrides = _field_overrides(service, batch_id)
        override_rows = [
            {
                "selection_id": selection_id,
                "field_name": field_name,
                **values,
            }
            for (selection_id, field_name), values in sorted(overrides.items())
        ]
        field_sources = _snapshot_field_sources(rows, overrides)
        database_path = Path(service.ledger.database_path)
        batch = service.get_batch(batch_id)
        if batch is None:
            raise DeliveryPackageError("没有找到交付批次。")
        payload = {
            "batch_id": batch_id,
            "status": status_value,
            "rows": rows,
            "not_delivered": not_delivered,
            "pdf_files": [path.name for path in pdf_paths],
            "pdf_manifest": [
                {
                    "name": str(row["file_name"]),
                    "sha256": str(row["sha256"]),
                    "source_path": str(row["archive_file_path"]),
                }
                for row in connection.execute(
                    """SELECT DISTINCT d.file_name,dv.sha256,s.archive_file_path
                    FROM delivery_selections s
                    JOIN document_versions dv
                      ON dv.document_version_id=s.document_version_id
                    JOIN documents d ON d.document_id=dv.document_id
                    WHERE s.batch_id=? AND s.status='delivered'
                    ORDER BY d.file_name,s.document_version_id""",
                    (batch_id,),
                ).fetchall()
            ],
            "app_version": APP_VERSION,
            "rule_versions": rule_versions,
            "ledger_database": str(database_path),
            "ledger_database_mtime_ns": (
                database_path.stat().st_mtime_ns if database_path.exists() else None
            ),
            "field_sources": field_sources,
            "field_overrides": override_rows,
            "failed_selection_count": sum(
                item.status == "failed" for item in batch.selections
            ),
            "direct_failed_selection_count": sum(
                item.status == "failed" and item.processing_route == "direct"
                for item in batch.selections
            ),
            "created_at": now,
        }
        connection.execute(
            "INSERT INTO delivery_snapshots "
            "(snapshot_id,batch_id,snapshot_version,payload_json,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                f"DSNAP-{uuid4().hex}",
                batch_id,
                version,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
    return version


def _snapshot_delivery_pdfs(
    payload: dict[str, object],
    pdf_directory: Path,
    *,
    restore_missing: bool = False,
) -> list[Path]:
    manifest = payload.get("pdf_manifest")
    if isinstance(manifest, list) and manifest:
        verified: list[Path] = []
        for item in manifest:
            if not isinstance(item, dict):
                raise DeliveryPackageError("交付快照中的 PDF 清单格式无效。")
            name = str(item.get("name") or "")
            expected_hash = str(item.get("sha256") or "")
            if not name or Path(name).name != name or not expected_hash:
                raise DeliveryPackageError("交付快照中的 PDF 清单不完整。")
            target = pdf_directory / name
            if restore_missing and not target.is_file():
                source_path = str(item.get("source_path") or "")
                source = Path(source_path) if source_path else None
                if source is None or not source.is_file():
                    raise DeliveryPackageError(f"交付快照来源 PDF 不存在：{name}")
                if _sha256(source) != expected_hash:
                    raise DeliveryPackageError(f"交付快照来源 PDF 校验失败：{name}")
                pdf_directory.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
                try:
                    import shutil

                    shutil.copy2(source, temporary)
                    if _sha256(temporary) != expected_hash:
                        raise DeliveryPackageError(f"交付快照 PDF 恢复校验失败：{name}")
                    os.replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
            if not target.is_file():
                raise DeliveryPackageError(f"交付目录缺少快照 PDF：{name}")
            if _sha256(target) != expected_hash:
                raise DeliveryPackageError(f"交付快照 PDF 校验失败：{name}")
            verified.append(target)
        return verified

    legacy_files = payload.get("pdf_files")
    if not isinstance(legacy_files, list) or not legacy_files:
        raise DeliveryPackageError("交付快照中没有 PDF 文件清单。")
    verified = []
    for raw_name in legacy_files:
        name = str(raw_name)
        if not name or Path(name).name != name:
            raise DeliveryPackageError("交付快照中的 PDF 文件名无效。")
        target = pdf_directory / name
        if not target.is_file():
            raise DeliveryPackageError(f"交付目录缺少快照 PDF：{name}")
        verified.append(target)
    return verified


def _snapshot_field_sources(
    rows: list[dict[str, str]],
    overrides: dict[tuple[str, str], dict[str, str]],
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        selection_id = str(row["_selection_id"])
        sources: dict[str, str] = {}
        for header in DELIVERY_PACKAGE_HEADERS:
            if (selection_id, header) in overrides:
                source = "batch_override"
            elif header == DELIVERY_PACKAGE_HEADERS[0]:
                source = "request_item"
            elif header == DELIVERY_PACKAGE_HEADERS[1]:
                source = "delivery_selection"
            elif not str(row.get(header, "") or "").strip():
                source = "missing"
            elif header == "营业执照到期日" and row.get(header) == "长期":
                source = "business_license_rule"
            else:
                source = "selected_candidate"
            sources[header] = source
        result[selection_id] = sources
    return result


def _clone_snapshot(
    service: DeliveryBatchService,
    *,
    batch_id: str,
    payload: dict[str, object],
    regenerated_artifact: str,
) -> int:
    now = datetime.now().isoformat(timespec="seconds")
    cloned = dict(payload)
    cloned["regenerated_artifact"] = regenerated_artifact
    cloned["regenerated_at"] = now
    with service.ledger.connect() as connection:
        version = int(
            connection.execute(
                "SELECT COALESCE(MAX(snapshot_version),0)+1 FROM delivery_snapshots "
                "WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
        )
        connection.execute(
            "INSERT INTO delivery_snapshots "
            "(snapshot_id,batch_id,snapshot_version,payload_json,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                f"DSNAP-{uuid4().hex}",
                batch_id,
                version,
                json.dumps(cloned, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
    return version


def _safe_file_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", value).strip(" ._")
    return cleaned or "交付批次"


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
