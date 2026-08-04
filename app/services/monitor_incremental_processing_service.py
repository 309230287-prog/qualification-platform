from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.formal_field_policy import formal_field_allowed_for_certificate
from app.services.monitor_business_status_service import (
    ProductBusinessStatus,
    recalculate_product_business_status,
)
from app.services.monitor_current_version_service import (
    refresh_current_certificate_version,
)
from app.services.monitor_date_rule_service import (
    FOOD_PRODUCTION_CATEGORY_NAMES,
    MonitorPageText,
)
from app.services.monitor_document_version_service import register_changed_document_version
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.unified_ledger_service import UnifiedLedger

_PACKAGED_RULE_VERSION = "0.1.19-rules-20260728-1"


@dataclass(frozen=True)
class IncrementalProcessingResult:
    processing_run_id: str
    run_product_id: str
    product_id: str
    document_version_id: str
    run_status: str
    reused: bool
    requires_reconfirmation: bool


@dataclass(frozen=True)
class IncrementalActivationResult:
    processing_run_id: str
    product_id: str
    binding_event_id: str
    business_status: ProductBusinessStatus


@dataclass(frozen=True)
class IncrementalBatchResult:
    discovered_count: int
    processed_count: int
    reused_count: int
    activated_count: int
    candidate_count: int
    failure_count: int
    failures: tuple[str, ...]


def prepare_incremental_document(
    ledger: UnifiedLedger,
    *,
    document_id: str,
    sha256: str,
    file_size: int | None,
    page_count: int | None,
    rule_version_id: str,
    page_text_provider: Callable[[], list[MonitorPageText]],
    operator: str = "系统增量处理",
    reason: str = "归档文件新增或内容发生变化",
    force_reprocess: bool = False,
) -> IncrementalProcessingResult:
    """Build one product candidate without changing its current official binding."""
    _require_published_rule(ledger, rule_version_id)
    changed = register_changed_document_version(
        ledger,
        document_id=document_id,
        sha256=sha256,
        file_size=file_size,
        page_count=page_count,
        operator=operator,
        reason=reason,
        rule_version=rule_version_id,
    )
    if not force_reprocess:
        # 三分类规则版本过期 → 强制重新处理（配置变更后增量重扫）
        try:
            from app.services.monitor_date_rule_service import load_certificate_rules

            current_ruleset = load_certificate_rules()["ruleset_version"]
            with ledger.connect() as conn:
                row = conn.execute(
                    "SELECT certificate_ruleset_version FROM document_versions "
                    "WHERE document_version_id=?",
                    (changed.document_version_id,),
                ).fetchone()
                stored_ruleset = row[0] if row is not None else None
            # NULL(旧文档未记录规则版本) 或版本不一致 → 强制重处理
            if (stored_ruleset or "") != current_ruleset:
                force_reprocess = True
        except Exception:
            force_reprocess = False
    if not force_reprocess:
        current = _find_current_binding_for_input(
            ledger,
            product_id=changed.product_id,
            document_version_id=changed.document_version_id,
            input_sha256=sha256,
            rule_version_id=rule_version_id,
        )
        if current is not None:
            return IncrementalProcessingResult(
                processing_run_id=str(current["processing_run_id"]),
                run_product_id=str(current["run_product_id"]),
                product_id=changed.product_id,
                document_version_id=changed.document_version_id,
                run_status="verified",
                reused=True,
                requires_reconfirmation=False,
            )
        existing = _find_reusable_run(
            ledger,
            product_id=changed.product_id,
            document_version_id=changed.document_version_id,
            input_sha256=sha256,
            rule_version_id=rule_version_id,
        )
        if existing is not None:
            return IncrementalProcessingResult(
                processing_run_id=str(existing["processing_run_id"]),
                run_product_id=str(existing["run_product_id"]),
                product_id=changed.product_id,
                document_version_id=changed.document_version_id,
                run_status=str(existing["run_status"]),
                reused=True,
                requires_reconfirmation=changed.requires_reconfirmation,
            )

    placeholder_evidence = _digest(f"pending:{sha256}:{rule_version_id}")
    run_id = ledger.create_processing_run(
        rule_version_id=rule_version_id,
        run_type="incremental_document",
        input_snapshot_sha256=sha256,
        evidence_set_sha256=placeholder_evidence,
    )
    _insert_processing_input(
        ledger,
        processing_run_id=run_id,
        product_id=changed.product_id,
        document_version_id=changed.document_version_id,
        input_sha256=sha256,
        evidence_set_json="[]",
    )
    try:
        page_texts = page_text_provider()
        evidence_json = _serialize_page_texts(page_texts)
        evidence_sha256 = _digest(evidence_json)
        with ledger.connect() as connection:
            connection.execute(
                """UPDATE processing_runs SET evidence_set_sha256=?
                WHERE processing_run_id=?""",
                (evidence_sha256, run_id),
            )
            connection.execute(
                """UPDATE processing_run_inputs SET evidence_set_json=?
                WHERE processing_run_id=? AND product_id=?""",
                (evidence_json, run_id, changed.product_id),
            )
        ingestion = persist_monitor_document_evidence(
            ledger,
            document_version_id=changed.document_version_id,
            page_texts=page_texts,
            rule_version=rule_version_id,
            activate_current_versions=False,
        )
        runtime_failure = _page_text_runtime_failure_message(page_texts)
        if runtime_failure is not None:
            raise RuntimeError(runtime_failure)
        incomplete_pages = _pages_without_text_or_ocr_attempt(page_texts)
        if incomplete_pages:
            page_labels = "、".join(f"第{number}页" for number in incomplete_pages)
            raise RuntimeError(f"页面文字不完整；{page_labels}没有可用文字，也没有OCR运行证据。")
        result_sha256 = _digest(
            json.dumps(
                {
                    "document_version_id": changed.document_version_id,
                    "certificates": ingestion.certificate_ids,
                    "candidates": ingestion.candidate_ids,
                    "evidence_sha256": evidence_sha256,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        run_product_id = ledger.add_processing_run_product(
            run_id,
            product_id=changed.product_id,
            result_sha256=result_sha256,
        )
        _create_candidate_run_snapshot(
            ledger,
            processing_run_id=run_id,
            run_product_id=run_product_id,
            product_id=changed.product_id,
            document_version_id=changed.document_version_id,
        )
        _create_candidate_formal_fields(
            ledger,
            processing_run_id=run_id,
            run_product_id=run_product_id,
            product_id=changed.product_id,
            document_version_id=changed.document_version_id,
            rule_version_id=rule_version_id,
        )
        ledger.set_processing_run_status(run_id, "candidate")
    except Exception as exc:
        ledger.set_processing_run_status(run_id, "failed", error_message=str(exc))
        raise

    return IncrementalProcessingResult(
        processing_run_id=run_id,
        run_product_id=run_product_id,
        product_id=changed.product_id,
        document_version_id=changed.document_version_id,
        run_status="candidate",
        reused=False,
        requires_reconfirmation=changed.requires_reconfirmation,
    )


def activate_incremental_result(
    ledger: UnifiedLedger,
    *,
    processing_run_id: str,
    operator: str,
    reason: str,
    today: date | None = None,
    expected_row_version: int | None = None,
) -> IncrementalActivationResult:
    clean_operator = operator.strip()
    clean_reason = reason.strip()
    if not clean_operator or not clean_reason:
        raise ValueError("启用增量结果必须填写操作人和原因。")
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT r.run_status, r.rule_version_id, rp.product_id,
                      rp.run_product_id, i.document_version_id
            FROM processing_runs r
            JOIN processing_run_products rp
              ON rp.processing_run_id=r.processing_run_id
            JOIN processing_run_inputs i
              ON i.processing_run_id=r.processing_run_id
             AND i.product_id=rp.product_id
            WHERE r.processing_run_id=?""",
            (processing_run_id,),
        ).fetchone()
    if row is None:
        raise ValueError("增量处理运行不存在。")
    if str(row["run_status"]) != "candidate":
        raise ValueError("只有候选状态的增量结果可以启用。")
    product_id = str(row["product_id"])
    document_version_id = str(row["document_version_id"])
    rule_version_id = str(row["rule_version_id"])

    with ledger.connect() as connection:
        connection.execute(
            """UPDATE formal_fields SET field_status='formal'
            WHERE processing_run_id=? AND run_product_id=?""",
            (processing_run_id, str(row["run_product_id"])),
        )
    ledger.set_processing_run_status(processing_run_id, "verified")
    _activate_certificate_slots(
        ledger,
        product_id=product_id,
        document_version_id=document_version_id,
        rule_version_id=rule_version_id,
    )
    event_id = ledger.bind_processing_run_products(
        processing_run_id,
        product_ids=[product_id],
        operator_name=clean_operator,
        reason=clean_reason,
        expected_row_versions=(
            None if expected_row_version is None else {product_id: expected_row_version}
        ),
    )[0]
    business_status = recalculate_product_business_status(
        ledger,
        product_id=product_id,
        today=today or date.today(),
        rule_version=rule_version_id,
    )
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE product_issue_records
            SET issue_status='resolved', resolved_at=CURRENT_TIMESTAMP
            WHERE product_id=? AND document_version_id=?
              AND issue_type='new_document_version_requires_reconfirmation'
              AND issue_status='open'""",
            (product_id, document_version_id),
        )
    # 50号文档契约：发布新版本时关闭已解决事项、复制仍有效事项。
    # 规则版本未变化的 reused 文档不会重新 persist，旧"类型待确认"
    # 事项会残留 open（真实样本：备案凭证页已识别仍显示待确认），
    # 必须在发布时按当前分段重算：关闭旧的，仍待确认的分段重新生成。
    _resync_certificate_type_confirmation_issues(
        ledger,
        product_id=product_id,
        document_version_id=document_version_id,
        rule_version=rule_version_id,
    )
    return IncrementalActivationResult(
        processing_run_id=processing_run_id,
        product_id=product_id,
        binding_event_id=event_id,
        business_status=business_status,
    )


def process_incremental_archive_changes(
    paths: ProjectPaths,
    *,
    page_text_provider: Callable[[Path], list[MonitorPageText]],
    auto_activate: bool = True,
    operator: str = "系统增量处理",
    archive_paths: list[Path] | None = None,
    force_reprocess: bool = False,
    progress_callback: Callable[[int, int, Path], None] | None = None,
) -> IncrementalBatchResult:
    """Discover completed PDFs and process only new or changed official inputs."""
    ledger = UnifiedLedger(_unified_ledger_path(paths))
    ledger.ensure_schema()
    rule_version_id = _published_rule_version(ledger)
    archive_root = paths.completed_archives / "合并完成"
    if archive_paths is None:
        pdfs = (
            sorted(path for path in archive_root.glob("*/*.pdf") if path.is_file())
            if archive_root.is_dir()
            else []
        )
    else:
        pdfs = sorted({Path(path).resolve() for path in archive_paths if Path(path).is_file()})
    processed = reused = activated = candidates = 0
    failures: list[str] = []
    total = len(pdfs)
    for index, pdf_path in enumerate(pdfs, start=1):
        if progress_callback is not None:
            progress_callback(index, total, pdf_path)
        try:
            input_sha256 = _file_sha256(pdf_path)
            document_id = _find_or_register_archive_document(
                paths,
                ledger,
                pdf_path,
                sha256=input_sha256,
            )
            stat = pdf_path.stat()
            result = prepare_incremental_document(
                ledger,
                document_id=document_id,
                sha256=input_sha256,
                file_size=stat.st_size,
                page_count=None,
                rule_version_id=rule_version_id,
                page_text_provider=lambda path=pdf_path: page_text_provider(path),
                operator=operator,
                force_reprocess=force_reprocess,
            )
            if result.reused:
                reused += 1
                continue
            processed += 1
            if auto_activate and incremental_candidate_auto_approvable(
                ledger, processing_run_id=result.processing_run_id
            ):
                activate_incremental_result(
                    ledger,
                    processing_run_id=result.processing_run_id,
                    operator=operator,
                    reason="关键证件和关键字段通过自动验收门槛",
                )
                activated += 1
            else:
                candidates += 1
        except Exception as exc:
            failures.append(f"{pdf_path.name}：{str(exc) or '增量处理失败'}")
    return IncrementalBatchResult(
        discovered_count=len(pdfs),
        processed_count=processed,
        reused_count=reused,
        activated_count=activated,
        candidate_count=candidates,
        failure_count=len(failures),
        failures=tuple(failures),
    )


def _resync_certificate_type_confirmation_issues(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    rule_version: str | None,
) -> None:
    """按当前分段重算"类型待确认"事项：关闭已解决，重建仍待确认。

    关闭该产品所有 open 的类型待确认，再按当前证件分段重新生成：
    - 当前证件为 unknown/pending 的分段
    - 提取了页面文字但无当前证件归属的页面（乱码/未分类页，
      如真实样本 1高盛 页1-3），不得静默消失
    """
    with ledger.connect() as issue_connection:
        issue_connection.execute(
            """UPDATE product_issue_records
            SET issue_status='resolved', resolved_at=CURRENT_TIMESTAMP
            WHERE product_id=? AND issue_type='certificate_type_confirmation_required'
                  AND issue_status='open'""",
            (product_id,),
        )
        pending_rows = issue_connection.execute(
            """SELECT DISTINCT s.page_number
            FROM certificate_page_segments s
            JOIN certificate_instances c ON c.certificate_id=s.certificate_id
            WHERE c.document_version_id=? AND c.is_current=1
                  AND (c.certificate_type='unknown_document'
                       OR c.recognition_status LIKE '%pending%')
            UNION
            SELECT page_number FROM page_extractions
            WHERE document_version_id=?
            EXCEPT
            SELECT DISTINCT s.page_number
            FROM certificate_page_segments s
            JOIN certificate_instances c ON c.certificate_id=s.certificate_id
            WHERE c.is_current=1 AND c.document_version_id=?
            ORDER BY page_number""",
            (document_version_id, document_version_id, document_version_id),
        ).fetchall()
    if pending_rows:
        pages = [int(row[0]) for row in pending_rows]
        if len(pages) == 1:
            issue_message = f"第{pages[0]}页证件类型无法自动确认，需要人工检查。"
        else:
            issue_message = f"第{pages[0]}-{pages[-1]}页证件类型无法自动确认，需要人工检查。"
        ledger.add_product_issue_record(
            product_id,
            issue_type="certificate_type_confirmation_required",
            message=issue_message,
            document_version_id=document_version_id,
            severity="warning",
            rule_version=rule_version,
        )


def ensure_published_monitor_rule_version(ledger: UnifiedLedger) -> str:
    """Return the single published 0.1.19 monitor rule used by official runs."""
    return _published_rule_version(ledger)


def incremental_candidate_auto_approvable(ledger: UnifiedLedger, *, processing_run_id: str) -> bool:
    with ledger.connect() as connection:
        run = connection.execute(
            "SELECT run_status FROM processing_runs WHERE processing_run_id=?",
            (processing_run_id,),
        ).fetchone()
        if run is None or str(run["run_status"]) != "candidate":
            return False
        rows = connection.execute(
            """SELECT c.certificate_type, c.recognition_status, fc.field_type,
                      fc.normalized_value,
                      EXISTS (
                          SELECT 1 FROM certificate_page_segments segment
                          JOIN page_extractions extraction
                            ON extraction.document_version_id=i.document_version_id
                           AND extraction.page_number=segment.page_number
                          WHERE segment.certificate_id=c.certificate_id
                            AND extraction.raw_text LIKE '%长期%'
                      ) AS has_long_term_evidence
            FROM processing_run_inputs i
            JOIN certificate_instances c
              ON c.document_version_id=i.document_version_id
            LEFT JOIN field_candidates fc
              ON fc.certificate_id=c.certificate_id
             AND fc.decision_status='selected'
            WHERE i.processing_run_id=?""",
            (processing_run_id,),
        ).fetchall()
    fields: dict[str, dict[str, set[str]]] = {}
    recognized: dict[str, bool] = {}
    business_has_long_term_evidence = False
    for row in rows:
        certificate_type = str(row["certificate_type"])
        recognized[certificate_type] = (
            recognized.get(certificate_type, True)
            and str(row["recognition_status"]) == "recognized"
        )
        if certificate_type == "business_license":
            business_has_long_term_evidence = business_has_long_term_evidence or bool(
                row["has_long_term_evidence"]
            )
        if row["field_type"] and row["normalized_value"]:
            fields.setdefault(certificate_type, {}).setdefault(str(row["field_type"]), set()).add(
                str(row["normalized_value"]).strip().casefold()
            )
    if not recognized.get("business_license") or not recognized.get("inspection_report"):
        return False
    business_fields = fields.get("business_license", {})
    report_fields = fields.get("inspection_report", {})
    business_names = business_fields.get("company_name", set())
    report_names = report_fields.get("company_name", set())
    business_validity = business_fields.get("expiry_date", set()) | business_fields.get(
        "valid_until", set()
    )
    report_has_date = any(
        report_fields.get(field_type)
        for field_type in ("inspection_date", "report_date", "key_date")
    )
    return bool(
        business_names
        and report_names
        and business_names.intersection(report_names)
        and (business_validity or business_has_long_term_evidence)
        and report_has_date
    )


def _require_published_rule(ledger: UnifiedLedger, rule_version_id: str) -> None:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT lifecycle_status FROM rule_versions WHERE rule_version_id=?",
            (rule_version_id,),
        ).fetchone()
    if row is None or str(row["lifecycle_status"]) != "published":
        raise ValueError("增量处理只能使用当前已发布规则版本。")


def _published_rule_version(ledger: UnifiedLedger) -> str:
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT rule_version_id FROM rule_versions
            WHERE lifecycle_status='published' AND enabled=1
            ORDER BY published_at DESC"""
        ).fetchall()
    if not rows:
        rule_id = ledger.register_rule_version(
            rule_family="monitor",
            version=_PACKAGED_RULE_VERSION,
            definition_sha256=_digest(_PACKAGED_RULE_VERSION),
        )
        with ledger.connect() as connection:
            status_row = connection.execute(
                """SELECT lifecycle_status FROM rule_versions
                WHERE rule_version_id=?""",
                (rule_id,),
            ).fetchone()
        lifecycle_status = None if status_row is None else str(status_row[0])
        if lifecycle_status == "draft":
            ledger.set_rule_version_status(rule_id, "validated")
            lifecycle_status = "validated"
        if lifecycle_status == "validated":
            ledger.set_rule_version_status(rule_id, "published")
            lifecycle_status = "published"
        if lifecycle_status != "published":
            raise ValueError("内置监控规则版本无法发布。")
        return rule_id
    if len(rows) != 1:
        raise ValueError("必须且只能有一个已启用的已发布规则版本。")
    return str(rows[0]["rule_version_id"])


def _find_current_binding_for_input(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    input_sha256: str,
    rule_version_id: str,
):
    with ledger.connect() as connection:
        return connection.execute(
            """SELECT b.processing_run_id, b.run_product_id
            FROM product_current_result_bindings b
            JOIN processing_runs r ON r.processing_run_id=b.processing_run_id
            JOIN processing_run_products rp ON rp.run_product_id=b.run_product_id
            JOIN processing_run_inputs i
              ON i.processing_run_id=b.processing_run_id
             AND i.product_id=b.product_id
            JOIN document_versions dv ON dv.document_version_id=i.document_version_id
            WHERE b.product_id=? AND b.rule_version_id=?
              AND i.document_version_id=? AND i.input_sha256=?
              AND dv.sha256=? AND r.run_status='verified'
              AND rp.result_status='verified'""",
            (
                product_id,
                rule_version_id,
                document_version_id,
                input_sha256.lower(),
                input_sha256.lower(),
            ),
        ).fetchone()


def _find_reusable_run(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    input_sha256: str,
    rule_version_id: str,
):
    with ledger.connect() as connection:
        return connection.execute(
            """SELECT r.processing_run_id, r.run_status, rp.run_product_id
            FROM processing_runs r
            JOIN processing_run_inputs i ON i.processing_run_id=r.processing_run_id
            JOIN processing_run_products rp
              ON rp.processing_run_id=r.processing_run_id
             AND rp.product_id=i.product_id
            WHERE r.rule_version_id=? AND i.product_id=?
              AND i.document_version_id=? AND i.input_sha256=?
              AND r.run_status IN ('candidate', 'verified')
            ORDER BY r.created_at DESC LIMIT 1""",
            (rule_version_id, product_id, document_version_id, input_sha256.lower()),
        ).fetchone()


def _insert_processing_input(
    ledger: UnifiedLedger,
    *,
    processing_run_id: str,
    product_id: str,
    document_version_id: str,
    input_sha256: str,
    evidence_set_json: str,
) -> None:
    run_input_id = (
        "RUNINPUT-"
        + _digest("\x1f".join((processing_run_id, product_id, document_version_id)))[:32]
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO processing_run_inputs (
                run_input_id, processing_run_id, product_id, document_version_id,
                input_sha256, evidence_set_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                run_input_id,
                processing_run_id,
                product_id,
                document_version_id,
                input_sha256.lower(),
                evidence_set_json,
            ),
        )


def _create_candidate_formal_fields(
    ledger: UnifiedLedger,
    *,
    processing_run_id: str,
    run_product_id: str,
    product_id: str,
    document_version_id: str,
    rule_version_id: str,
) -> None:
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT fc.candidate_id, fc.certificate_id, c.certificate_type,
                      fc.field_type,
                      fc.company_role, fc.normalized_value
            FROM field_candidates fc
            JOIN certificate_instances c ON c.certificate_id=fc.certificate_id
            WHERE c.document_version_id=? AND fc.decision_status='selected'
            ORDER BY fc.certificate_id, fc.field_type, fc.company_role,
                     fc.updated_at DESC, fc.candidate_id DESC""",
            (document_version_id,),
        ).fetchall()
        seen_fields: set[tuple[str, str, str]] = set()
        for row in rows:
            field_key = (
                str(row["certificate_id"]),
                str(row["field_type"]),
                str(row["company_role"] or ""),
            )
            if field_key in seen_fields:
                continue
            seen_fields.add(field_key)
            if not _formal_field_value_is_acceptable(
                certificate_type=str(row["certificate_type"]),
                field_type=str(row["field_type"]),
                value=str(row["normalized_value"] or ""),
            ):
                continue
            formal_id = (
                "FORMAL-"
                + _digest(
                    "\x1f".join(
                        (
                            processing_run_id,
                            str(row["certificate_id"]),
                            str(row["field_type"]),
                            str(row["company_role"] or ""),
                        )
                    )
                )[:32]
            )
            connection.execute(
                """INSERT INTO formal_fields (
                    formal_field_id, processing_run_id, run_product_id, product_id,
                    certificate_id, field_type, company_role, normalized_value,
                    source_candidate_id, field_status, rule_version_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'candidate', ?, CURRENT_TIMESTAMP)""",
                (
                    formal_id,
                    processing_run_id,
                    run_product_id,
                    product_id,
                    row["certificate_id"],
                    row["field_type"],
                    row["company_role"],
                    row["normalized_value"],
                    row["candidate_id"],
                    rule_version_id,
                ),
            )


def _formal_field_value_is_acceptable(
    *,
    certificate_type: str,
    field_type: str,
    value: str,
) -> bool:
    clean = value.strip()
    if not clean:
        return False
    if not formal_field_allowed_for_certificate(certificate_type, field_type):
        return False
    if certificate_type in {"unknown_document", "unsupported_document"}:
        return False
    if field_type in {"food_category", "production_category"} and certificate_type in {
        "food_production_license",
        "food_business_license",
        "small_workshop_registration",
    }:
        return clean == "食品" or any(
            category in clean for category in FOOD_PRODUCTION_CATEGORY_NAMES
        )
    if field_type == "license_number":
        compact = re.sub(r"\s+", "", clean).upper()
        if certificate_type == "food_production_license":
            return re.fullmatch(r"SC\d{14}", compact) is not None
        if certificate_type == "food_business_license":
            return re.fullmatch(r"JY\d{14}", compact) is not None
        if certificate_type == "small_workshop_registration":
            return len(compact) >= 6 and compact not in {"序号", "编号", "备注"}
        if certificate_type == "business_license":
            return re.fullmatch(r"[0-9A-Z]{18}", compact) is not None
    if field_type == "licensed_scope" and certificate_type in {
        "food_production_license",
        "food_business_license",
        "small_workshop_registration",
    }:
        if len(clean) < 4:
            return False
        invalid_markers = (
            "生产者名称",
            "食品经营者名称",
            "发证日期",
            "发证机关",
            "监督管理局",
            "行政审批",
            "专用章",
            "序号",
            "备注",
        )
        return not any(marker in clean for marker in invalid_markers)
    return True


def _page_text_runtime_failure_message(page_texts: list[MonitorPageText]) -> str | None:
    failures: list[str] = []
    for page in page_texts:
        for evidence in page.evidences:
            if evidence.source_type not in {"ocr", "rapidocr"} or not evidence.error_message:
                continue
            failures.append(f"第{page.page_number}页：{evidence.error_message}")
    if not failures:
        return None
    return "OCR运行失败；" + "；".join(dict.fromkeys(failures))


def _pages_without_text_or_ocr_attempt(
    page_texts: list[MonitorPageText],
) -> tuple[int, ...]:
    """返回既无可用文字、也无任何 OCR 运行证据的页码。

    用于漏扫防护：页面若从未被 OCR 处理（无证据），说明扫描链路遗漏，
    任务应报错而非静默标记完成。
    """
    ocr_sources = {"ocr", "enhanced_ocr", "structure_ocr", "rapidocr"}
    return tuple(
        page.page_number
        for page in page_texts
        if not page.text.strip()
        and not any(evidence.source_type in ocr_sources for evidence in page.evidences)
    )


def _create_candidate_run_snapshot(
    ledger: UnifiedLedger,
    *,
    processing_run_id: str,
    run_product_id: str,
    product_id: str,
    document_version_id: str,
) -> None:
    with ledger.connect() as connection:
        certificates = connection.execute(
            """SELECT certificate_id, sequence, certificate_type,
                      recognition_status, review_status, validity_status,
                      usage_status
            FROM certificate_instances
            WHERE document_version_id=? AND processing_status<>'superseded'
            ORDER BY sequence""",
            (document_version_id,),
        ).fetchall()
        for certificate in certificates:
            certificate_id = str(certificate["certificate_id"])
            sequence = int(certificate["sequence"])
            run_certificate_id = (
                "RUNCERT-"
                + _digest("\x1f".join((processing_run_id, document_version_id, str(sequence))))[:32]
            )
            page_numbers = [
                int(row["page_number"])
                for row in connection.execute(
                    """SELECT DISTINCT page_number
                    FROM certificate_page_segments
                    WHERE certificate_id=?
                          AND assignment_status IN ('assigned', 'manual_assigned')
                    ORDER BY page_number""",
                    (certificate_id,),
                ).fetchall()
            ]
            connection.execute(
                """INSERT INTO processing_run_certificates (
                    run_certificate_id, processing_run_id, run_product_id,
                    product_id, document_version_id, sequence,
                    source_certificate_id, certificate_type, page_numbers_json,
                    recognition_status, review_status, validity_status,
                    usage_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          CURRENT_TIMESTAMP)""",
                (
                    run_certificate_id,
                    processing_run_id,
                    run_product_id,
                    product_id,
                    document_version_id,
                    sequence,
                    certificate_id,
                    certificate["certificate_type"],
                    json.dumps(page_numbers, separators=(",", ":")),
                    certificate["recognition_status"],
                    certificate["review_status"],
                    certificate["validity_status"],
                    certificate["usage_status"],
                ),
            )
            fields = connection.execute(
                """SELECT f.candidate_id, f.field_type, f.company_role,
                          f.raw_value, f.normalized_value, f.decision_status,
                          f.rejection_reason,
                          (SELECT e.page_number FROM field_evidences e
                           WHERE e.candidate_id=f.candidate_id
                           ORDER BY e.confidence DESC, e.created_at, e.evidence_id
                           LIMIT 1) AS page_number,
                          (SELECT e.evidence_text FROM field_evidences e
                           WHERE e.candidate_id=f.candidate_id
                           ORDER BY e.confidence DESC, e.created_at, e.evidence_id
                           LIMIT 1) AS evidence_text,
                          (SELECT e.source_type FROM field_evidences e
                           WHERE e.candidate_id=f.candidate_id
                           ORDER BY e.confidence DESC, e.created_at, e.evidence_id
                           LIMIT 1) AS source_type
                FROM field_candidates f
                WHERE f.certificate_id=?
                ORDER BY f.field_type, f.candidate_id""",
                (certificate_id,),
            ).fetchall()
            for field_order, field in enumerate(fields, start=1):
                run_field_id = (
                    "RUNFIELD-" + _digest("\x1f".join((run_certificate_id, str(field_order))))[:32]
                )
                connection.execute(
                    """INSERT INTO processing_run_fields (
                        run_field_id, processing_run_id, run_certificate_id,
                        field_order, field_type, label, raw_value,
                        normalized_value, page_number, evidence_text, source_type,
                        decision_status, rejection_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              CURRENT_TIMESTAMP)""",
                    (
                        run_field_id,
                        processing_run_id,
                        run_certificate_id,
                        field_order,
                        field["field_type"],
                        field["company_role"],
                        field["raw_value"],
                        field["normalized_value"],
                        field["page_number"],
                        field["evidence_text"],
                        field["source_type"],
                        field["decision_status"],
                        field["rejection_reason"],
                    ),
                )


def _activate_certificate_slots(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    rule_version_id: str,
) -> None:
    with ledger.connect() as connection:
        slot_types = connection.execute(
            """SELECT DISTINCT s.slot_type
            FROM product_certificate_occurrences o
            JOIN product_certificate_slots s ON s.slot_id=o.slot_id
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE o.product_id=? AND c.document_version_id=?""",
            (product_id, document_version_id),
        ).fetchall()
    for row in slot_types:
        refresh_current_certificate_version(
            ledger,
            product_id=product_id,
            slot_type=str(row["slot_type"]),
            rule_version=rule_version_id,
        )


def _serialize_page_texts(page_texts: list[MonitorPageText]) -> str:
    payload = [
        {
            "page_number": page.page_number,
            "text": page.text,
            "source": page.source,
            "evidences": [evidence.__dict__ for evidence in page.evidences],
        }
        for page in page_texts
    ]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _unified_ledger_path(paths: ProjectPaths) -> Path:
    from app.services.unified_ledger_service import unified_ledger_path

    return unified_ledger_path(paths)


def _find_or_register_archive_document(
    paths: ProjectPaths,
    ledger: UnifiedLedger,
    pdf_path: Path,
    *,
    sha256: str,
) -> str:
    resolved = str(pdf_path.resolve())
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT document_id, file_path FROM documents
            WHERE source_type='merged' AND file_name=?""",
            (pdf_path.name,),
        ).fetchall()
        matching = [
            row
            for row in rows
            if str(Path(row["file_path"]).resolve()).casefold() == resolved.casefold()
        ]
        if len(matching) == 1:
            return str(matching[0]["document_id"])
        if len(matching) > 1:
            raise ValueError("同一路径对应多个文档身份，不能自动处理。")

        hash_matches = connection.execute(
            """SELECT DISTINCT d.document_id
            FROM documents d
            JOIN document_versions dv ON dv.document_id=d.document_id
            WHERE d.source_type='merged' AND dv.sha256=?""",
            (sha256.lower(),),
        ).fetchall()
        if len(hash_matches) == 1:
            document_id = str(hash_matches[0]["document_id"])
            connection.execute(
                """UPDATE documents
                SET file_path=?, file_name=?, sha256=?, updated_at=CURRENT_TIMESTAMP
                WHERE document_id=?""",
                (resolved, pdf_path.name, sha256.lower(), document_id),
            )
            return document_id
        if len(hash_matches) > 1:
            raise ValueError("同一文件哈希对应多个文档身份，不能自动处理。")

    from app.services.product_name_normalizer import normalize_product_name

    normalized = normalize_product_name(pdf_path.name)
    stat = pdf_path.stat()
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name=pdf_path.parent.name,
        archive_kind="merged",
        file_name=pdf_path.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=resolved,
        relative_path=pdf_path.relative_to(paths.completed_archives).as_posix(),
        sha256=sha256,
        file_size=stat.st_size,
        page_count=None,
        document_role="merged_archive",
    )
    return registration.document_id


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
