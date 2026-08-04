from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class ManualFieldConfirmationResult:
    review_id: str
    lock_id: str
    candidate_id: str
    before_value: str | None
    after_value: str
    lock_status: str
    scope: str = "current_product"
    affected_product_ids: tuple[str, ...] = ()
    current_result_version: str | None = None
    current_result_row_version: int = 0


@dataclass(frozen=True)
class SharedCertificateAffectedProduct:
    product_id: str
    product_name: str
    document_version_id: str
    certificate_id: str


@dataclass(frozen=True)
class SharedCertificateImpact:
    certificate_entity_id: str | None
    certificate_entity_version_id: str | None
    is_shared: bool
    products: tuple[SharedCertificateAffectedProduct, ...]


@dataclass(frozen=True)
class ManualFieldRevocationResult:
    review_id: str
    lock_id: str
    candidate_id: str
    before_value: str | None
    after_value: str | None
    lock_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


def preview_shared_certificate_impact(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    certificate_id: str,
) -> SharedCertificateImpact:
    """Return products tied to the same reusable certificate content version."""
    ledger.ensure_schema()
    with ledger.connect() as connection:
        source = connection.execute(
            """SELECT o.standard_certificate_id,
                      COALESCE(r.certificate_entity_version_id,
                               v.certificate_entity_version_id) AS entity_version_id,
                      p.display_name
            FROM product_certificate_occurrences o
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            JOIN products p ON p.product_id=o.product_id
            LEFT JOIN certificate_reuse_relations r
              ON r.occurrence_id=o.occurrence_id
            LEFT JOIN certificate_entity_versions v
              ON v.certificate_entity_id=o.standard_certificate_id
             AND v.source_document_version_id=c.document_version_id
            WHERE o.product_id=? AND c.document_version_id=?
                  AND c.certificate_id=?""",
            (product_id, document_version_id, certificate_id),
        ).fetchone()
        if source is None:
            raise ValueError("人工确认对象与产品档案袋、文件版本或证件槽位不一致。")

        entity_id = source["standard_certificate_id"]
        entity_version_id = source["entity_version_id"]
        if entity_id is None or entity_version_id is None:
            return SharedCertificateImpact(
                certificate_entity_id=None,
                certificate_entity_version_id=None,
                is_shared=False,
                products=(
                    SharedCertificateAffectedProduct(
                        product_id=product_id,
                        product_name=str(source["display_name"]),
                        document_version_id=document_version_id,
                        certificate_id=certificate_id,
                    ),
                ),
            )

        rows = connection.execute(
            """SELECT DISTINCT o.product_id, p.display_name,
                              c.document_version_id, c.certificate_id
            FROM product_certificate_occurrences o
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            JOIN products p ON p.product_id=o.product_id
            LEFT JOIN certificate_reuse_relations r
              ON r.occurrence_id=o.occurrence_id
            LEFT JOIN certificate_entity_versions v
              ON v.certificate_entity_id=o.standard_certificate_id
             AND v.source_document_version_id=c.document_version_id
            WHERE o.standard_certificate_id=?
              AND COALESCE(r.certificate_entity_version_id,
                           v.certificate_entity_version_id)=?
            ORDER BY p.display_name, o.product_id, c.certificate_id""",
            (entity_id, entity_version_id),
        ).fetchall()
    products = tuple(
        SharedCertificateAffectedProduct(
            product_id=str(row["product_id"]),
            product_name=str(row["display_name"]),
            document_version_id=str(row["document_version_id"]),
            certificate_id=str(row["certificate_id"]),
        )
        for row in rows
    )
    return SharedCertificateImpact(
        certificate_entity_id=str(entity_id),
        certificate_entity_version_id=str(entity_version_id),
        is_shared=len({item.product_id for item in products}) > 1,
        products=products,
    )


def confirm_manual_field(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    certificate_id: str,
    field_type: str,
    value: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    candidate_id: str | None = None,
    scope: str = "current_product",
    affected_product_ids: list[str] | tuple[str, ...] | None = None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> ManualFieldConfirmationResult:
    normalized_scope = scope.strip()
    if normalized_scope not in {"current_product", "shared_certificate"}:
        raise ValueError("人工确认范围无效。")
    impact = preview_shared_certificate_impact(
        ledger,
        product_id=product_id,
        document_version_id=document_version_id,
        certificate_id=certificate_id,
    )
    targets = tuple(
        item
        for item in impact.products
        if normalized_scope == "shared_certificate" or item.product_id == product_id
    )
    if normalized_scope == "shared_certificate":
        actual_ids = {item.product_id for item in impact.products}
        submitted_ids = {str(item) for item in (affected_product_ids or ())}
        if not impact.is_shared:
            raise ValueError("当前证件没有关联其他产品，无需执行共享证件修改。")
        if submitted_ids != actual_ids:
            raise ValueError("共享证件受影响产品清单已变化，请刷新后重新确认。")

    primary_result: ManualFieldConfirmationResult | None = None
    for target in targets:
        result = _confirm_manual_field_single(
            ledger,
            product_id=target.product_id,
            document_version_id=target.document_version_id,
            certificate_id=target.certificate_id,
            field_type=field_type,
            value=value,
            reviewer=reviewer,
            reason=reason,
            rule_version=rule_version,
            candidate_id=candidate_id if target.certificate_id == certificate_id else None,
            expected_result_version=expected_result_version
            if target.certificate_id == certificate_id
            else None,
            expected_row_version=expected_row_version
            if target.certificate_id == certificate_id
            else None,
        )
        if target.certificate_id == certificate_id:
            primary_result = result
    if primary_result is None:
        raise ValueError("当前产品不在共享证件影响范围内。")
    return ManualFieldConfirmationResult(
        review_id=primary_result.review_id,
        lock_id=primary_result.lock_id,
        candidate_id=primary_result.candidate_id,
        before_value=primary_result.before_value,
        after_value=primary_result.after_value,
        lock_status=primary_result.lock_status,
        scope=normalized_scope,
        affected_product_ids=tuple(dict.fromkeys(item.product_id for item in targets)),
        current_result_version=primary_result.current_result_version,
        current_result_row_version=primary_result.current_result_row_version,
    )


def _confirm_manual_field_single(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    certificate_id: str,
    field_type: str,
    value: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    candidate_id: str | None = None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> ManualFieldConfirmationResult:
    """Confirm one field and lock it to the exact document version."""
    normalized_value = value.strip()
    normalized_field_type = field_type.strip()
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if not normalized_value:
        raise ValueError("人工确认值不能为空。")
    if not normalized_field_type:
        raise ValueError("字段类型不能为空。")
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("人工确认原因不能为空。")

    ledger.ensure_schema()
    review_id = f"REVIEW-{uuid4().hex}"
    lock_id = f"LOCK-{uuid4().hex}"
    resolved_candidate_id = candidate_id
    current_result_version: str | None = None
    current_result_row_version = 0

    with ledger.connect() as connection:
        ownership = connection.execute(
            """SELECT 1
            FROM certificate_instances c
            JOIN product_certificate_occurrences o
              ON o.certificate_id=c.certificate_id
            WHERE c.certificate_id=? AND c.document_version_id=?
                  AND o.product_id=?""",
            (certificate_id, document_version_id, product_id),
        ).fetchone()
        if ownership is None:
            raise ValueError("人工确认对象与产品档案袋、文件版本或证件槽位不一致。")

        selected = connection.execute(
            """SELECT candidate_id, normalized_value
            FROM field_candidates
            WHERE certificate_id=? AND field_type=? AND decision_status='selected'
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1""",
            (certificate_id, normalized_field_type),
        ).fetchone()
        before_value = None if selected is None else selected["normalized_value"]

        if resolved_candidate_id is not None:
            candidate = connection.execute(
                """SELECT candidate_id FROM field_candidates
                WHERE candidate_id=? AND certificate_id=? AND field_type=?""",
                (resolved_candidate_id, certificate_id, normalized_field_type),
            ).fetchone()
            if candidate is None:
                raise ValueError("所选字段候选不属于当前证件或字段。")
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        if resolved_candidate_id is not None:
            connection.execute(
                """UPDATE field_candidates
                SET raw_value=?, normalized_value=?, updated_at=CURRENT_TIMESTAMP
                WHERE candidate_id=?""",
                (normalized_value, normalized_value, resolved_candidate_id),
            )
        else:
            resolved_candidate_id = f"FIELD-MANUAL-{uuid4().hex}"
            connection.execute(
                """INSERT INTO field_candidates (
                    candidate_id, certificate_id, field_type, raw_value,
                    normalized_value, decision_status, rejection_reason, score,
                    rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, 1.0, ?,
                          CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                (
                    resolved_candidate_id,
                    certificate_id,
                    normalized_field_type,
                    normalized_value,
                    normalized_value,
                    rule_version,
                ),
            )
            connection.execute(
                """INSERT INTO field_evidences (
                    evidence_id, candidate_id, extraction_id, page_number,
                    source_type, evidence_text, bounding_box_json, confidence,
                    label_distance, format_valid, created_at
                ) VALUES (?, ?, NULL, 0, 'manual', ?, NULL, 1.0, NULL, 1,
                          CURRENT_TIMESTAMP)""",
                (
                    f"EVID-MANUAL-{uuid4().hex}",
                    resolved_candidate_id,
                    f"人工确认：{normalized_reason}",
                ),
            )

        connection.execute(
            """UPDATE field_candidates
            SET decision_status='rejected',
                rejection_reason='已由人工确认结果替代。',
                updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id=? AND field_type=? AND candidate_id<>?""",
            (certificate_id, normalized_field_type, resolved_candidate_id),
        )
        connection.execute(
            """UPDATE field_candidates
            SET decision_status='selected', rejection_reason=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE candidate_id=?""",
            (resolved_candidate_id,),
        )

        existing_lock = connection.execute(
            """SELECT lock_id FROM manual_field_locks
            WHERE certificate_id=? AND field_type=?""",
            (certificate_id, normalized_field_type),
        ).fetchone()
        if existing_lock is not None:
            lock_id = str(existing_lock["lock_id"])
        connection.execute(
            """INSERT INTO manual_field_locks (
                lock_id, product_id, document_version_id, certificate_id,
                field_type, candidate_id, lock_status, locked_by, lock_reason,
                locked_at, released_by, release_reason, released_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, CURRENT_TIMESTAMP,
                      NULL, NULL, NULL, CURRENT_TIMESTAMP)
            ON CONFLICT(certificate_id, field_type) DO UPDATE SET
                product_id=excluded.product_id,
                document_version_id=excluded.document_version_id,
                candidate_id=excluded.candidate_id,
                lock_status='active',
                locked_by=excluded.locked_by,
                lock_reason=excluded.lock_reason,
                locked_at=CURRENT_TIMESTAMP,
                released_by=NULL,
                release_reason=NULL,
                released_at=NULL,
                updated_at=CURRENT_TIMESTAMP""",
            (
                lock_id,
                product_id,
                document_version_id,
                certificate_id,
                normalized_field_type,
                resolved_candidate_id,
                normalized_reviewer,
                normalized_reason,
            ),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                review_id,
                document_version_id,
                certificate_id,
                resolved_candidate_id,
                normalized_field_type,
                "confirm" if before_value is None else "correct",
                before_value,
                normalized_value,
                normalized_reason,
                normalized_reviewer,
                rule_version,
            ),
        )
        connection.execute(
            """UPDATE certificate_instances
            SET review_status='manual_confirmed', updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id=?""",
            (certificate_id,),
        )

    ledger.refresh_product_company_match_results(product_id, rule_version=rule_version)
    return ManualFieldConfirmationResult(
        review_id=review_id,
        lock_id=lock_id,
        candidate_id=resolved_candidate_id,
        before_value=None if before_value is None else str(before_value),
        after_value=normalized_value,
        lock_status="active",
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )


def revoke_manual_field_confirmation(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    document_version_id: str,
    certificate_id: str,
    field_type: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> ManualFieldRevocationResult:
    normalized_field_type = field_type.strip()
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if not normalized_field_type:
        raise ValueError("字段类型不能为空。")
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("撤销原因不能为空。")

    ledger.ensure_schema()
    review_id = f"REVIEW-{uuid4().hex}"
    current_result_version: str | None = None
    current_result_row_version = 0
    with ledger.connect() as connection:
        lock = connection.execute(
            """SELECT lock_id, candidate_id
            FROM manual_field_locks
            WHERE product_id=? AND document_version_id=? AND certificate_id=?
                  AND field_type=? AND lock_status='active'""",
            (
                product_id,
                document_version_id,
                certificate_id,
                normalized_field_type,
            ),
        ).fetchone()
        if lock is None:
            raise ValueError("当前字段没有可撤销的人工确认。")

        lock_id = str(lock["lock_id"])
        locked_candidate_id = str(lock["candidate_id"])
        confirmation = connection.execute(
            """SELECT before_value, after_value
            FROM manual_reviews
            WHERE document_version_id=? AND certificate_id=? AND field_type=?
                  AND candidate_id=? AND action IN ('confirm', 'correct')
            ORDER BY reviewed_at DESC, rowid DESC
            LIMIT 1""",
            (
                document_version_id,
                certificate_id,
                normalized_field_type,
                locked_candidate_id,
            ),
        ).fetchone()
        if confirmation is None:
            raise ValueError("人工确认锁缺少对应审计记录，已拒绝撤销。")

        before_value = confirmation["after_value"]
        restored_value = confirmation["before_value"]
        restored_candidate_id = locked_candidate_id
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        connection.execute(
            """UPDATE field_candidates
            SET decision_status='rejected', rejection_reason='人工确认已撤销。',
                updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id=? AND field_type=?""",
            (certificate_id, normalized_field_type),
        )
        if restored_value is not None:
            previous = connection.execute(
                """SELECT candidate_id FROM field_candidates
                WHERE certificate_id=? AND field_type=? AND candidate_id<>?
                      AND normalized_value=?
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 1""",
                (
                    certificate_id,
                    normalized_field_type,
                    locked_candidate_id,
                    restored_value,
                ),
            ).fetchone()
            if previous is not None:
                restored_candidate_id = str(previous["candidate_id"])
            else:
                connection.execute(
                    """UPDATE field_candidates
                    SET raw_value=?, normalized_value=?, updated_at=CURRENT_TIMESTAMP
                    WHERE candidate_id=?""",
                    (restored_value, restored_value, restored_candidate_id),
                )
            connection.execute(
                """UPDATE field_candidates
                SET decision_status='selected', rejection_reason=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE candidate_id=?""",
                (restored_candidate_id,),
            )

        connection.execute(
            """UPDATE manual_field_locks
            SET lock_status='released', released_by=?, release_reason=?,
                released_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
            WHERE lock_id=?""",
            (normalized_reviewer, normalized_reason, lock_id),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, ?, ?, 'revoke', ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                review_id,
                document_version_id,
                certificate_id,
                locked_candidate_id,
                normalized_field_type,
                before_value,
                restored_value,
                normalized_reason,
                normalized_reviewer,
                rule_version,
            ),
        )
        remaining_manual = connection.execute(
            """SELECT (
                EXISTS(SELECT 1 FROM manual_field_locks
                       WHERE certificate_id=? AND lock_status='active')
                OR EXISTS(SELECT 1 FROM manual_certificate_version_locks
                          WHERE certificate_id=? AND lock_status='active')
            )""",
            (certificate_id, certificate_id),
        ).fetchone()[0]
        connection.execute(
            """UPDATE certificate_instances
            SET review_status=?, updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id=?""",
            ("manual_confirmed" if remaining_manual else "pending_review", certificate_id),
        )

    ledger.refresh_product_company_match_results(product_id, rule_version=rule_version)
    return ManualFieldRevocationResult(
        review_id=review_id,
        lock_id=lock_id,
        candidate_id=restored_candidate_id,
        before_value=None if before_value is None else str(before_value),
        after_value=None if restored_value is None else str(restored_value),
        lock_status="released",
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )


def _advance_current_result_row_version(
    connection,
    *,
    product_id: str,
    expected_result_version: str | None,
    expected_row_version: int | None,
) -> tuple[str | None, int]:
    binding = connection.execute(
        """SELECT run_product_id, row_version
        FROM product_current_result_bindings
        WHERE product_id=?""",
        (product_id,),
    ).fetchone()
    if binding is None:
        if expected_result_version not in (None, "") or expected_row_version not in (None, 0):
            raise ValueError("result_version_conflict: 当前结果版本已变化。")
        return None, 0
    current_result_version = str(binding["run_product_id"])
    current_row_version = int(binding["row_version"])
    if (
        expected_result_version is not None
        and str(expected_result_version) != current_result_version
    ):
        raise ValueError("result_version_conflict: 当前结果版本已变化。")
    if expected_row_version is not None and int(expected_row_version) != current_row_version:
        raise ValueError("result_version_conflict: 当前结果版本已变化。")
    updated = connection.execute(
        """UPDATE product_current_result_bindings
        SET row_version=row_version + 1,
            bound_at=CURRENT_TIMESTAMP
        WHERE product_id=?
          AND run_product_id=?
          AND row_version=?""",
        (product_id, current_result_version, current_row_version),
    ).rowcount
    if updated == 0:
        raise ValueError("result_version_conflict: 当前结果版本已变化。")
    return current_result_version, current_row_version + 1
