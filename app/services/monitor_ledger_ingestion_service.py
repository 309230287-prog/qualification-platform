from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date

from app.services.monitor_current_version_service import (
    refresh_current_certificate_version,
)
from app.services.monitor_date_rule_service import (
    MonitorCertificateSection,
    MonitorDateCandidate,
    MonitorFieldCandidate,
    MonitorPageText,
    MonitorTextEvidence,
    analyze_document_certificates,
    extract_certificate_company_candidates,
    extract_certificate_date_candidates,
    extract_certificate_special_field_candidates,
    load_certificate_rules,
    segment_document_certificates,
)
from app.services.unified_ledger_service import UnifiedLedger

_CERTIFICATE_TYPE_CODES = {
    "营业执照": "business_license",
    "食品生产许可证": "food_production_license",
    "食品生产加工小作坊登记证": "small_workshop_registration",
    "食品经营许可证": "food_business_license",
    "动物防疫条件合格证": "animal_epidemic_prevention_certificate",
    "清真食品生产经营证明": "halal_food_certificate",
    "食盐定点生产企业证书": "salt_designated_production_certificate",
    "HACCP体系认证证书": "haccp_certificate",
    "食品安全管理体系认证证书": "food_safety_management_certificate",
    "商品条码系统成员证书": "barcode_membership_certificate",
    "食品相关证件": "food_related",
    # classify_page_text 三分类兜底直接返回英文 food_related（有测试锁定），
    # 必须显式映射，否则认证证书/清真证等兜底页会落成 unsupported_document
    "food_related": "food_related",
    "入境货物检验检疫证明": "import_inspection_certificate",
    "检测报告": "inspection_report",
    "授权书": "authorization",
    # classify 其他资料特征统一返回"其他资料"（授权书/公司关系证明/
    # 承诺达标合格证等），映射到 other_materials 槽位
    "其他资料": "other_materials",
    "待确认": "unknown_document",
}
_VALIDITY_STATUS_CODES = {
    "normal": "normal",
    "warning": "warning",
    "expired": "expired",
    "pending": "unknown",
}
_USAGE_STATUS_CODES = {
    "normal": "usable",
    "warning": "usable_with_warning",
    "expired": "blocked",
    "pending": "usable_with_warning",
}
_PRODUCT_SLOT_BY_CERTIFICATE_TYPE = {
    "business_license": "business_license",
    "food_production_license": "food_production_license",
    "small_workshop_registration": "food_production_license",
    "food_business_license": "food_operation_license",
    "animal_epidemic_prevention_certificate": "food_operation_license",
    "halal_food_certificate": "food_operation_license",
    "salt_designated_production_certificate": "food_production_license",
    "haccp_certificate": "food_production_license",
    "food_safety_management_certificate": "food_production_license",
    "barcode_membership_certificate": "food_related",
    "food_related": "food_related",
    "import_inspection_certificate": "food_related",
    "inspection_report": "inspection_report",
    "authorization": "other_materials",
    "other_materials": "other_materials",
}
_AUTO_SLOT_REASON = {
    "business_license": "自动识别为营业执照。",
    "food_production_license": "自动识别为食品生产许可证。",
    "food_operation_license": "自动识别为食品经营许可证。",
    "food_business_license": "自动识别为食品经营许可证。",
    "animal_epidemic_prevention_certificate": "自动识别为动物防疫条件合格证。",
    "halal_food_certificate": "自动识别为清真食品生产经营证明。",
    "salt_designated_production_certificate": "自动识别为食盐定点生产企业证书。",
    "haccp_certificate": "自动识别为HACCP体系认证证书。",
    "food_safety_management_certificate": "自动识别为食品安全管理体系认证证书。",
    "barcode_membership_certificate": "自动识别为商品条码系统成员证书。",
    "food_related": "自动识别为食品相关证件。",
    "import_inspection_certificate": "自动识别为入境货物检验检疫证明。",
    "inspection_report": "自动识别为检测报告。",
    "other_materials": "自动识别为其他资料。",
}


@dataclass(frozen=True)
class MonitorLedgerIngestionResult:
    document_version_id: str
    extraction_ids: tuple[str, ...]
    certificate_ids: tuple[str, ...]
    segment_ids: tuple[str, ...]
    candidate_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]

    @property
    def extraction_count(self) -> int:
        return len(self.extraction_ids)

    @property
    def certificate_count(self) -> int:
        return len(self.certificate_ids)


def persist_monitor_document_evidence(
    ledger: UnifiedLedger,
    *,
    document_version_id: str,
    page_texts: list[MonitorPageText],
    rule_version: str,
    today: date | None = None,
    activate_current_versions: bool = True,
) -> MonitorLedgerIngestionResult:
    """Persist one parsed document version without changing the legacy monitor path."""
    ledger.ensure_schema()
    product_id = ledger.find_product_id_by_document_version(document_version_id)
    normalized_page_texts = sorted(
        page_texts,
        key=lambda item: (int(item.page_number), item.text),
    )
    sections = segment_document_certificates(normalized_page_texts)
    analyses = analyze_document_certificates(normalized_page_texts, today=today)
    if len(sections) != len(analyses):
        raise ValueError("证件分段数量与规则分析数量不一致。")

    extraction_ids: list[str] = []
    certificate_ids: list[str] = []
    segment_ids: list[str] = []
    candidate_ids: list[str] = []
    evidence_ids: list[str] = []
    extraction_by_page: dict[int, list[tuple[MonitorTextEvidence, str]]] = {}
    slot_assignments: list[tuple[str, str, str]] = []
    review_issues: list[tuple[str, str]] = []
    identity_occurrences: dict[str, int] = {}

    with ledger.connect() as connection:
        if (
            connection.execute(
                "SELECT 1 FROM document_versions WHERE document_version_id=?",
                (document_version_id,),
            ).fetchone()
            is None
        ):
            raise ValueError(f"文档版本不存在：{document_version_id}")

        previous_selected_candidates = _selected_automatic_candidates(
            connection,
            document_version_id=document_version_id,
        )
        stale_slot_types = _retire_automatic_document_results(
            connection,
            document_version_id=document_version_id,
            # 工作版本不退休正式结果；正式发布时才退休（50号文档原子发布契约）
            retire_formal=activate_current_versions,
        )

        for page in normalized_page_texts:
            page_extractions: list[tuple[MonitorTextEvidence, str]] = []
            for evidence in page.evidences:
                extraction_id = _stable_id(
                    "EXT",
                    document_version_id,
                    str(page.page_number),
                    evidence.source_type,
                    evidence.source_version,
                    evidence.preprocessing_profile,
                    evidence.raw_text,
                )
                connection.execute(
                    """INSERT INTO page_extractions (
                        extraction_id, document_version_id, page_number, source_type,
                        source_version, preprocessing_profile, page_image_hash,
                        raw_text, layout_json, confidence, error_message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(extraction_id) DO UPDATE SET
                        source_version=excluded.source_version,
                        preprocessing_profile=excluded.preprocessing_profile,
                        raw_text=excluded.raw_text,
                        layout_json=excluded.layout_json,
                        confidence=excluded.confidence,
                        error_message=excluded.error_message""",
                    (
                        extraction_id,
                        document_version_id,
                        page.page_number,
                        evidence.source_type,
                        evidence.source_version,
                        evidence.preprocessing_profile,
                        evidence.raw_text,
                        evidence.layout_json,
                        evidence.confidence,
                        evidence.error_message,
                    ),
                )
                extraction_ids.append(extraction_id)
                page_extractions.append((evidence, extraction_id))
            extraction_by_page[page.page_number] = page_extractions

        for section, analysis in zip(sections, analyses, strict=True):
            identity_seed = _certificate_identity_seed(section)
            identity_occurrences[identity_seed] = identity_occurrences.get(identity_seed, 0) + 1
            certificate_id = _stable_id(
                "CERT",
                document_version_id,
                identity_seed,
                str(identity_occurrences[identity_seed]),
            )
            certificate_type = _CERTIFICATE_TYPE_CODES.get(
                section.certificate_type,
                "unsupported_document",
            )
            validity_status = _VALIDITY_STATUS_CODES.get(analysis.status, "unknown")
            usage_status = _USAGE_STATUS_CODES.get(
                analysis.status,
                "usable_with_warning",
            )
            connection.execute(
                """INSERT INTO certificate_instances (
                    certificate_id, document_version_id, sequence, certificate_type,
                    processing_status, recognition_status, review_status,
                    validity_status, usage_status, sync_status, company_match_status,
                    rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'completed', ?, 'pending_review', ?, ?,
                          'local_only', 'not_applicable', ?, CURRENT_TIMESTAMP,
                          CURRENT_TIMESTAMP)
                ON CONFLICT(certificate_id) DO UPDATE SET
                    sequence=excluded.sequence,
                    certificate_type=excluded.certificate_type,
                    processing_status=excluded.processing_status,
                    recognition_status=excluded.recognition_status,
                    review_status=CASE
                        WHEN certificate_instances.review_status='manual_confirmed'
                        THEN certificate_instances.review_status
                        ELSE excluded.review_status
                    END,
                    validity_status=excluded.validity_status,
                    usage_status=excluded.usage_status,
                    rule_version=excluded.rule_version,
                    updated_at=CURRENT_TIMESTAMP""",
                (
                    certificate_id,
                    document_version_id,
                    section.sequence,
                    certificate_type,
                    section.recognition_status,
                    validity_status,
                    usage_status,
                    rule_version,
                ),
            )
            certificate_ids.append(certificate_id)
            slot_type = _slot_type_for_certificate(
                certificate_type,
                recognition_status=section.recognition_status,
            )
            if slot_type is not None:
                slot_assignments.append((slot_type, certificate_id, _AUTO_SLOT_REASON[slot_type]))
            elif _needs_certificate_type_review(section):
                review_issues.append(
                    (
                        "certificate_type_confirmation_required",
                        _certificate_type_review_message(section),
                    )
                )

            for segment_order, page in enumerate(section.pages, start=1):
                segment_id = _stable_id(
                    "SEG",
                    certificate_id,
                    str(page.page_number),
                    str(segment_order),
                )
                assignment_status = (
                    "pending"
                    if section.recognition_status == "page_assignment_pending"
                    else "assigned"
                )
                connection.execute(
                    """INSERT INTO certificate_page_segments (
                        segment_id, certificate_id, page_number, segment_order,
                        region_json, assignment_status, confidence, created_at
                    ) VALUES (?, ?, ?, ?, NULL, ?, NULL, CURRENT_TIMESTAMP)
                    ON CONFLICT(segment_id) DO UPDATE SET
                        assignment_status=excluded.assignment_status""",
                    (
                        segment_id,
                        certificate_id,
                        page.page_number,
                        segment_order,
                        assignment_status,
                    ),
                )
                segment_ids.append(segment_id)

            date_candidates = extract_certificate_date_candidates(
                list(section.pages),
                certificate_type=section.certificate_type,
                today=today,
            )
            field_candidates: tuple[MonitorDateCandidate | MonitorFieldCandidate, ...] = (
                *date_candidates,
                *extract_certificate_company_candidates(
                    list(section.pages),
                    certificate_type=section.certificate_type,
                ),
                *extract_certificate_special_field_candidates(
                    list(section.pages),
                    certificate_type=section.certificate_type,
                ),
            )
            locked_field_rows = connection.execute(
                """SELECT field_type FROM manual_field_locks
                WHERE certificate_id=? AND document_version_id=?
                      AND lock_status='active'""",
                (certificate_id, document_version_id),
            ).fetchall()
            locked_field_types = {str(row["field_type"]) for row in locked_field_rows}
            for candidate in field_candidates:
                decision_status = candidate.decision_status
                rejection_reason = candidate.rejection_reason
                if candidate.field_type in locked_field_types:
                    decision_status = "rejected"
                    rejection_reason = "字段已人工确认，本次自动识别结果仅保留为证据。"
                candidate_id = _stable_id(
                    "FIELD",
                    certificate_id,
                    candidate.field_type,
                    candidate.normalized_value,
                    rule_version,
                    candidate.rule_code,
                    candidate.label if candidate.field_type == "company_name" else "",
                )
                connection.execute(
                    """INSERT INTO field_candidates (
                        candidate_id, certificate_id, field_type, raw_value,
                        normalized_value, company_role, decision_status,
                        rejection_reason, score, rule_version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?,
                              CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT(candidate_id) DO UPDATE SET
                        raw_value=excluded.raw_value,
                        normalized_value=excluded.normalized_value,
                        company_role=excluded.company_role,
                        decision_status=excluded.decision_status,
                        rejection_reason=excluded.rejection_reason,
                        rule_version=excluded.rule_version,
                        updated_at=CURRENT_TIMESTAMP""",
                    (
                        candidate_id,
                        certificate_id,
                        candidate.field_type,
                        candidate.raw_value,
                        candidate.normalized_value,
                        candidate.label if candidate.field_type == "company_name" else None,
                        decision_status,
                        rejection_reason,
                        rule_version,
                    ),
                )
                candidate_ids.append(candidate_id)

                for (
                    evidence_page,
                    evidence,
                    extraction_id,
                    evidence_text,
                ) in _candidate_evidences(
                    candidate,
                    extraction_by_page,
                ):
                    evidence_id = _stable_id(
                        "EVID",
                        candidate_id,
                        extraction_id,
                        evidence_text,
                    )
                    bounding_box_json = _matching_bounding_box_json(
                        evidence.layout_json,
                        evidence_text=evidence_text,
                        label=candidate.label,
                        raw_value=candidate.raw_value,
                    )
                    connection.execute(
                        """INSERT INTO field_evidences (
                            evidence_id, candidate_id, extraction_id, page_number,
                            source_type, evidence_text, bounding_box_json, confidence,
                            label_distance, format_valid, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 1,
                                  CURRENT_TIMESTAMP)
                        ON CONFLICT(evidence_id) DO UPDATE SET
                            evidence_text=excluded.evidence_text,
                            bounding_box_json=excluded.bounding_box_json,
                            confidence=excluded.confidence,
                            format_valid=excluded.format_valid""",
                        (
                            evidence_id,
                            candidate_id,
                            extraction_id,
                            evidence_page,
                            evidence.source_type,
                            evidence_text,
                            bounding_box_json,
                            evidence.confidence,
                        ),
                    )
                    evidence_ids.append(evidence_id)

            # 根据字段候选状态自动计算人工确认需求（按证件类型区分关键字段）：
            # - 检测报告：识别出报告日期/检测日期即可，单位名不叫 company_name；
            # - 其他证件：公司名 + 关键日期（营业执照长期有效只有成立日期也正常）。
            # T6: review 规则配置驱动——主体必选 + 日期任一。
            # 配置 review_rules: 首个字段为主体(必选), 其余为日期组(任一即可)。
            selected_types = {
                candidate.field_type
                for candidate in field_candidates
                if candidate.decision_status == "selected"
            }
            rules_config = load_certificate_rules()
            # 用英文类型代码判断（certificate_type 已转英文，此前中文比较永远 False）
            if certificate_type == "inspection_report":
                category_key = "inspection_report"
            elif certificate_type == "business_license":
                category_key = "business_license"
            else:
                category_key = "food_related"
            required_fields = tuple(rules_config.get("review_rules", {}).get(category_key, ()))
            if not required_fields:
                needs_review = True
            else:
                subject_field = required_fields[0]
                date_fields = required_fields[1:]
                needs_review = not (
                    subject_field in selected_types
                    and any(field in selected_types for field in date_fields)
                )
            computed_review = "needs_review" if needs_review else "not_required"
            connection.execute(
                """UPDATE certificate_instances
                SET review_status=CASE
                        WHEN review_status='manual_confirmed'
                        THEN review_status
                        ELSE ?
                    END,
                    updated_at=CURRENT_TIMESTAMP
                WHERE certificate_id=?""",
                (computed_review, certificate_id),
            )

        _restore_missing_automatic_candidates(
            connection,
            previous_selected_candidates,
        )

    if product_id is not None:
        affected_slot_types: set[str] = set(stale_slot_types)
        for slot_type, certificate_id, selection_reason in slot_assignments:
            ledger.link_certificate_to_product_slot(
                product_id,
                slot_type=slot_type,
                certificate_id=certificate_id,
                is_current=False,
                selection_reason=selection_reason,
                rule_version=rule_version,
            )
            affected_slot_types.add(slot_type)
        if activate_current_versions:
            for slot_type in sorted(affected_slot_types):
                if _slot_has_current_candidates(
                    ledger,
                    product_id=product_id,
                    slot_type=slot_type,
                ):
                    refresh_current_certificate_version(
                        ledger,
                        product_id=product_id,
                        slot_type=slot_type,
                        rule_version=rule_version,
                    )
        if activate_current_versions:
            # 先关闭本文档版本旧的"类型待确认"事项：已重新分类的页面
            # （备案凭证/认证证书等）不应残留 open；仍待确认的由下方
            # add_product_issue_record 重新 upsert 为 open（50号文档：
            # 发布新版本时关闭已解决事项、复制仍有效事项）
            with ledger.connect() as issue_connection:
                issue_connection.execute(
                    """UPDATE product_issue_records
                    SET issue_status='resolved', resolved_at=CURRENT_TIMESTAMP
                    WHERE product_id=? AND document_version_id=?
                          AND issue_type='certificate_type_confirmation_required'
                          AND issue_status='open'""",
                    (product_id, document_version_id),
                )
        for issue_type, message in review_issues:
            ledger.add_product_issue_record(
                product_id,
                issue_type=issue_type,
                message=message,
                document_version_id=document_version_id,
                severity="warning",
                rule_version=rule_version,
            )
        if activate_current_versions:
            ledger.refresh_product_core_slot_issues(
                product_id,
                document_version_id=document_version_id,
                rule_version=rule_version,
            )
            ledger.refresh_product_company_match_results(
                product_id,
                rule_version=rule_version,
            )

    # 记录处理时使用的三分类规则版本（供规则变更后增量重扫比较）
    current_ruleset = load_certificate_rules()["ruleset_version"]
    with ledger.connect() as version_connection:
        version_connection.execute(
            """UPDATE document_versions
            SET certificate_ruleset_version=?, updated_at=CURRENT_TIMESTAMP
            WHERE document_version_id=?""",
            (current_ruleset, document_version_id),
        )

    return MonitorLedgerIngestionResult(
        document_version_id=document_version_id,
        extraction_ids=tuple(extraction_ids),
        certificate_ids=tuple(certificate_ids),
        segment_ids=tuple(segment_ids),
        candidate_ids=tuple(candidate_ids),
        evidence_ids=tuple(evidence_ids),
    )


def _retire_automatic_document_results(
    connection,
    *,
    document_version_id: str,
    retire_formal: bool,
) -> set[str]:
    """Retire the prior machine interpretation while preserving source OCR and locks.

    retire_formal=False（写工作版本）：只重建分段/字段候选，不动正式结果；
    retire_formal=True（正式发布）：同时退休旧正式结果（occurrences/slots/
    instances），保证"工作版本不破坏正式结果"（50号文档原子发布契约——
    真实样本：rescan 后 candidate 未激活导致 18 个产品 0 本当前证件）。
    """
    stale_slot_types = {
        str(row["slot_type"])
        for row in connection.execute(
            """SELECT DISTINCT s.slot_type
            FROM product_certificate_occurrences o
            JOIN product_certificate_slots s ON s.slot_id=o.slot_id
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE c.document_version_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM manual_field_locks f
                      WHERE f.certificate_id=c.certificate_id
                            AND f.lock_status='active'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM manual_certificate_version_locks v
                      WHERE v.certificate_id=c.certificate_id
                            AND v.lock_status='active'
                  )""",
            (document_version_id,),
        ).fetchall()
    }
    connection.execute(
        """UPDATE certificate_page_segments
        SET assignment_status='superseded'
        WHERE assignment_status<>'manual_assigned'
              AND certificate_id IN (
                  SELECT certificate_id FROM certificate_instances
                  WHERE document_version_id=?
              )""",
        (document_version_id,),
    )
    connection.execute(
        """UPDATE field_candidates
        SET decision_status='rejected',
            rejection_reason='被新规则版本替代。',
            updated_at=CURRENT_TIMESTAMP
        WHERE certificate_id IN (
                  SELECT certificate_id FROM certificate_instances
                  WHERE document_version_id=?
              )
              AND NOT EXISTS (
                  SELECT 1 FROM manual_field_locks f
                  WHERE f.candidate_id=field_candidates.candidate_id
                        AND f.lock_status='active'
              )""",
        (document_version_id,),
    )
    if retire_formal:
        connection.execute(
            """UPDATE product_certificate_occurrences
            SET is_current=0, selection_status='superseded',
                selection_reason='被新规则版本替代。',
                updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id IN (
                      SELECT c.certificate_id FROM certificate_instances c
                      WHERE c.document_version_id=?
                            AND NOT EXISTS (
                                SELECT 1 FROM manual_field_locks f
                                WHERE f.certificate_id=c.certificate_id
                                      AND f.lock_status='active'
                            )
                            AND NOT EXISTS (
                                SELECT 1 FROM manual_certificate_version_locks v
                                WHERE v.certificate_id=c.certificate_id
                                      AND v.lock_status='active'
                            )
                  )""",
            (document_version_id,),
        )
        connection.execute(
            """UPDATE product_certificate_slots
            SET slot_status='missing', current_occurrence_id=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE current_occurrence_id IN (
                SELECT o.occurrence_id
                FROM product_certificate_occurrences o
                JOIN certificate_instances c ON c.certificate_id=o.certificate_id
                WHERE c.document_version_id=?
                      AND o.selection_status='superseded'
            )""",
            (document_version_id,),
        )
        # 先把旧负数 sequence 推到不冲突区间（-1000000 段），
        # 避免后续正数变号与已存在的负数碰撞（UNIQUE(document_version_id, sequence)）。
        connection.execute(
            """UPDATE certificate_instances
            SET sequence = -1000000 - ABS(sequence)
            WHERE document_version_id=?
                  AND sequence < 0""",
            (document_version_id,),
        )
        connection.execute(
            """UPDATE certificate_instances AS c
            SET processing_status='superseded', is_current=0,
                current_reason=NULL,
                sequence=CASE
                    WHEN c.sequence > 0 THEN -c.sequence
                    ELSE c.sequence
                END,
                updated_at=CURRENT_TIMESTAMP
            WHERE c.document_version_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM manual_field_locks f
                      WHERE f.certificate_id=c.certificate_id
                            AND f.lock_status='active'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM manual_certificate_version_locks v
                      WHERE v.certificate_id=c.certificate_id
                            AND v.lock_status='active'
                  )""",
            (document_version_id,),
        )
    return stale_slot_types


def _selected_automatic_candidates(
    connection,
    *,
    document_version_id: str,
) -> tuple[str, ...]:
    rows = connection.execute(
        """SELECT f.candidate_id
        FROM field_candidates f
        JOIN certificate_instances c ON c.certificate_id=f.certificate_id
        WHERE c.document_version_id=? AND f.decision_status='selected'
              AND NOT EXISTS (
                  SELECT 1 FROM manual_field_locks lock
                  WHERE lock.candidate_id=f.candidate_id
                        AND lock.lock_status='active'
              )""",
        (document_version_id,),
    ).fetchall()
    return tuple(str(row["candidate_id"]) for row in rows)


def _restore_missing_automatic_candidates(
    connection,
    candidate_ids: tuple[str, ...],
) -> None:
    """A partial OCR run must not erase an already evidenced automatic field."""
    for candidate_id in candidate_ids:
        row = connection.execute(
            """SELECT certificate_id, field_type FROM field_candidates
            WHERE candidate_id=?""",
            (candidate_id,),
        ).fetchone()
        if row is None:
            continue
        replacement = connection.execute(
            """SELECT 1 FROM field_candidates
            WHERE certificate_id=? AND field_type=? AND decision_status='selected'
                  AND candidate_id<>?
            LIMIT 1""",
            (row["certificate_id"], row["field_type"], candidate_id),
        ).fetchone()
        if replacement is not None:
            continue
        connection.execute(
            """UPDATE field_candidates
            SET decision_status='selected',
                rejection_reason='本轮OCR未取得替代证据，保留已有识别结果。',
                updated_at=CURRENT_TIMESTAMP
            WHERE candidate_id=?""",
            (candidate_id,),
        )


def _slot_has_current_candidates(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    slot_type: str,
) -> bool:
    with ledger.connect() as connection:
        return (
            connection.execute(
                """SELECT 1
            FROM product_certificate_occurrences o
            JOIN product_certificate_slots s ON s.slot_id=o.slot_id
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE s.product_id=? AND s.slot_type=?
                  AND c.processing_status<>'superseded'
                  AND o.selection_status<>'superseded'
            LIMIT 1""",
                (product_id, slot_type),
            ).fetchone()
            is not None
        )


def _slot_type_for_certificate(
    certificate_type: str,
    *,
    recognition_status: str,
) -> str | None:
    if recognition_status != "recognized":
        return None
    return _PRODUCT_SLOT_BY_CERTIFICATE_TYPE.get(certificate_type)


def _needs_certificate_type_review(section: MonitorCertificateSection) -> bool:
    return section.certificate_type == "待确认" or section.recognition_status.endswith("pending")


def _certificate_type_review_message(section: MonitorCertificateSection) -> str:
    page_numbers = [page.page_number for page in section.pages]
    if not page_numbers:
        return "文档没有可识别页面，需要人工检查。"
    if len(page_numbers) == 1:
        return f"第{page_numbers[0]}页证件类型无法自动确认，需要人工检查。"
    return f"第{page_numbers[0]}-{page_numbers[-1]}页证件类型无法自动确认，需要人工检查。"


def _certificate_identity_seed(section: MonitorCertificateSection) -> str:
    page_numbers = ",".join(
        str(page.page_number) for page in sorted(section.pages, key=lambda item: item.page_number)
    )
    primary_identifier = _certificate_primary_identifier(section)
    if primary_identifier:
        return f"{section.certificate_type}|{page_numbers}|{primary_identifier}"
    return f"{section.certificate_type}|{page_numbers}"


def _certificate_primary_identifier(section: MonitorCertificateSection) -> str | None:
    compact = re.sub(r"\s+", "", "\n".join(page.text for page in section.pages)).upper()
    if section.certificate_type == "营业执照":
        matched = re.search(
            r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{18}(?![0-9A-Z])",
            compact,
            re.I,
        )
    elif section.certificate_type == "食品生产许可证":
        matched = re.search(r"(?<![0-9A-Z])SC[0-9A-Z]{14}(?![0-9A-Z])", compact, re.I)
    elif section.certificate_type == "食品经营许可证":
        matched = re.search(r"(?<![0-9A-Z])JY[0-9A-Z]{14}(?![0-9A-Z])", compact, re.I)
    elif section.certificate_type == "检测报告":
        matched = re.search(
            r"(?:报告编号|报告号|NO\.?|№)[：:]?(?:[\u4E00-\u9FFF]{1,8})?([A-Z0-9][A-Z0-9/-]{5,})",
            compact,
            re.I,
        )
        return matched.group(1) if matched else None
    else:
        matched = re.search(
            r"(?:证书编号|许可证编号|统一社会信用代码|代码编号|NO\.?|编号)[：:]?([A-Z0-9/-]{6,})",
            compact,
            re.I,
        )
    return matched.group(0) if matched else None


def _candidate_evidences(
    candidate: MonitorDateCandidate | MonitorFieldCandidate,
    extraction_by_page: dict[int, list[tuple[MonitorTextEvidence, str]]],
) -> tuple[tuple[int, MonitorTextEvidence, str, str], ...]:
    merged_blocks = _merged_field_evidence_blocks(candidate.evidence_text)
    if merged_blocks:
        return tuple(
            (page_number, evidence, extraction_id, evidence_text)
            for page_number, evidence_text in merged_blocks
            for evidence, extraction_id in extraction_by_page.get(page_number, [])
            if _candidate_text_matches_evidence(
                candidate,
                evidence_text=evidence_text,
                raw_text=evidence.raw_text,
            )
        )
    return tuple(
        (
            candidate.page_number,
            evidence,
            extraction_id,
            candidate.evidence_text,
        )
        for evidence, extraction_id in extraction_by_page.get(candidate.page_number, [])
        if evidence.source_type == candidate.source_type
        and evidence.source_version == candidate.source_version
        and evidence.preprocessing_profile == candidate.preprocessing_profile
        and _candidate_text_matches_evidence(
            candidate,
            evidence_text=candidate.evidence_text,
            raw_text=evidence.raw_text,
        )
    )


def _candidate_text_matches_evidence(
    candidate: MonitorDateCandidate | MonitorFieldCandidate,
    *,
    evidence_text: str,
    raw_text: str,
) -> bool:
    if not raw_text.strip():
        return False
    if evidence_text in raw_text:
        return True

    compact_raw = _compact_evidence_text(raw_text)
    compact_evidence = _compact_evidence_text(evidence_text)
    if compact_evidence and compact_evidence in compact_raw:
        return True

    fragments = _meaningful_evidence_fragments(evidence_text)
    if len(fragments) >= 2 and all(fragment in compact_raw for fragment in fragments):
        return True

    values = [
        _compact_evidence_text(value)
        for value in re.split(r"[；;]", candidate.raw_value)
        if _compact_evidence_text(value)
    ]
    return bool(values) and all(value in compact_raw for value in values)


def _compact_evidence_text(value: str) -> str:
    return re.sub(r"\s+", "", value or "")


def _meaningful_evidence_fragments(value: str) -> tuple[str, ...]:
    fragments: list[str] = []
    for part in re.split(r"[\r\n]+", value):
        compact = _compact_evidence_text(part).strip(" :：,，;；|。-—_·•")
        if re.fullmatch(r"第\d+页：?", compact) or len(compact) < 2:
            continue
        if compact not in fragments:
            fragments.append(compact)
    return tuple(fragments)


def _merged_field_evidence_blocks(evidence_text: str) -> tuple[tuple[int, str], ...]:
    markers = list(re.finditer(r"(?m)^第(\d+)页：", evidence_text))
    if not markers:
        return ()
    blocks: list[tuple[int, str]] = []
    for index, marker in enumerate(markers):
        start = marker.end()
        end = markers[index + 1].start() if index + 1 < len(markers) else len(evidence_text)
        block_text = evidence_text[start:end].strip()
        if block_text:
            blocks.append((int(marker.group(1)), block_text))
    return tuple(blocks)


def _matching_bounding_box_json(
    layout_json: str | None,
    *,
    evidence_text: str,
    label: str,
    raw_value: str,
) -> str | None:
    if not layout_json:
        return None
    try:
        layout = json.loads(layout_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(layout, list):
        return None

    compact_evidence = re.sub(r"\s+", "", evidence_text)
    compact_labeled_value = re.sub(r"\s+", "", f"{label}{raw_value}")
    compact_value = re.sub(r"\s+", "", raw_value)
    best_box: object | None = None
    best_score = 0
    for item in layout:
        if not isinstance(item, dict):
            continue
        line_text = item.get("text")
        box = item.get("box")
        if not isinstance(line_text, str) or not isinstance(box, list):
            continue
        compact_line = re.sub(r"\s+", "", line_text)
        score = 0
        if compact_line == compact_evidence:
            score = 3
        elif compact_line and (
            compact_line in compact_evidence or compact_evidence in compact_line
        ):
            score = 2
        elif compact_labeled_value and compact_labeled_value in compact_line:
            score = 2
        elif len(compact_value) >= 2 and compact_value in compact_line:
            score = 1
        if score > best_score:
            best_score = score
            best_box = box

    if best_box is None:
        return None
    return json.dumps(best_box, ensure_ascii=False, separators=(",", ":"))


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:32]}"
