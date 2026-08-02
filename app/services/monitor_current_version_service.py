from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import uuid4

from app.services.monitor_manual_review_service import _advance_current_result_row_version
from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class CurrentCertificateVersionResult:
    product_id: str
    slot_type: str
    slot_id: str
    certificate_id: str | None
    occurrence_id: str | None
    selection_source: str
    selection_reason: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


@dataclass(frozen=True)
class _Candidate:
    occurrence_id: str
    certificate_id: str
    document_version_id: str
    recognition_status: str
    review_status: str
    expiry_date: str | None
    key_date: str | None
    is_current: bool
    prior_selection_reason: str | None

    @property
    def business_date(self) -> str | None:
        return self.expiry_date or self.key_date

    @property
    def rank(self) -> tuple[int, int, str, int]:
        recognition_rank = 1 if self.recognition_status == "recognized" else 0
        review_rank = {
            "manual_confirmed": 3,
            "auto_approved": 2,
            "pending_review": 1,
        }.get(self.review_status, 0)
        business_date = self.business_date
        return (
            recognition_rank,
            1 if business_date is not None else 0,
            business_date or "",
            review_rank,
        )


def refresh_current_certificate_version(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    slot_type: str,
    rule_version: str | None,
) -> CurrentCertificateVersionResult:
    """Select the current certificate without overriding an active manual lock."""
    ledger.ensure_schema()
    with ledger.connect() as connection:
        # 显式写锁：读-选-写（_apply_selection 跨4表）在并发下原子化，
        # 防止两个刷新互相读到旧状态后覆盖（lost update）。
        connection.execute("BEGIN IMMEDIATE")
        slot_id = _slot_id(connection, product_id=product_id, slot_type=slot_type)
        candidates = _candidates(connection, slot_id=slot_id)
        if not candidates:
            raise ValueError("当前证件槽位没有可选版本。")

        lock = connection.execute(
            """SELECT certificate_id FROM manual_certificate_version_locks
            WHERE slot_id=? AND lock_status='active'""",
            (slot_id,),
        ).fetchone()
        if lock is not None:
            locked = next(
                (
                    item
                    for item in candidates
                    if item.certificate_id == str(lock["certificate_id"])
                ),
                None,
            )
            if locked is not None:
                reason = "保留管理员人工指定的当前证件版本。"
                _apply_selection(
                    connection,
                    product_id=product_id,
                    slot_id=slot_id,
                    slot_type=slot_type,
                    candidates=candidates,
                    selected=locked,
                    selection_status="manual_selected",
                    selection_reason=reason,
                    rule_version=rule_version,
                )
                return _result(
                    product_id,
                    slot_type,
                    slot_id,
                    locked,
                    "manual_lock",
                    reason,
                )

        best_rank = max(item.rank for item in candidates)
        best = [item for item in candidates if item.rank == best_rank]
        if len(best) > 1:
            existing = next((item for item in best if item.is_current), None)
            if existing is None:
                reason = "存在多个同等可信的证件版本，需要人工指定当前版本。"
                _apply_selection(
                    connection,
                    product_id=product_id,
                    slot_id=slot_id,
                    slot_type=slot_type,
                    candidates=candidates,
                    selected=None,
                    selection_status="pending",
                    selection_reason=reason,
                    rule_version=rule_version,
                )
                return CurrentCertificateVersionResult(
                    product_id=product_id,
                    slot_type=slot_type,
                    slot_id=slot_id,
                    certificate_id=None,
                    occurrence_id=None,
                    selection_source="pending_review",
                    selection_reason=reason,
                )
            best = [existing]

        selected = best[0]
        reason = _automatic_reason(selected, candidate_count=len(candidates))
        _apply_selection(
            connection,
            product_id=product_id,
            slot_id=slot_id,
            slot_type=slot_type,
            candidates=candidates,
            selected=selected,
            selection_status="selected",
            selection_reason=reason,
            rule_version=rule_version,
        )
        return _result(
            product_id,
            slot_type,
            slot_id,
            selected,
            "automatic",
            reason,
        )


def confirm_current_certificate_version(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    slot_type: str,
    certificate_id: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> CurrentCertificateVersionResult:
    """Lock one occurrence as the current version for an exact product slot."""
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("人工指定原因不能为空。")

    ledger.ensure_schema()
    with ledger.connect() as connection:
        # 显式写锁：行版本校验与锁/审计/_apply_selection 跨表更新并发下原子化
        connection.execute("BEGIN IMMEDIATE")
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        slot_id = _slot_id(connection, product_id=product_id, slot_type=slot_type)
        candidates = _candidates(connection, slot_id=slot_id)
        selected = next(
            (item for item in candidates if item.certificate_id == certificate_id),
            None,
        )
        if selected is None:
            raise ValueError("所选证件不属于当前产品档案袋的这个槽位。")
        current = next((item for item in candidates if item.is_current), None)
        before_value = None if current is None else current.certificate_id
        lock = connection.execute(
            "SELECT lock_id FROM manual_certificate_version_locks WHERE slot_id=?",
            (slot_id,),
        ).fetchone()
        lock_id = str(lock["lock_id"]) if lock is not None else f"VERSION-LOCK-{uuid4().hex}"
        connection.execute(
            """INSERT INTO manual_certificate_version_locks (
                lock_id, product_id, slot_id, certificate_id, lock_status,
                locked_by, lock_reason, locked_at, released_by, release_reason,
                released_at, updated_at
            ) VALUES (?, ?, ?, ?, 'active', ?, ?, CURRENT_TIMESTAMP,
                      NULL, NULL, NULL, CURRENT_TIMESTAMP)
            ON CONFLICT(slot_id) DO UPDATE SET
                product_id=excluded.product_id,
                certificate_id=excluded.certificate_id,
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
                slot_id,
                certificate_id,
                normalized_reviewer,
                normalized_reason,
            ),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, NULL, 'current_certificate_version',
                      'select_current_version', ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                f"REVIEW-{uuid4().hex}",
                selected.document_version_id,
                certificate_id,
                before_value,
                certificate_id,
                normalized_reason,
                normalized_reviewer,
                rule_version,
            ),
        )
        selection_reason = f"管理员人工指定：{normalized_reason}"
        _apply_selection(
            connection,
            product_id=product_id,
            slot_id=slot_id,
            slot_type=slot_type,
            candidates=candidates,
            selected=selected,
            selection_status="manual_selected",
            selection_reason=selection_reason,
            rule_version=rule_version,
        )

    return _result(
        product_id,
        slot_type,
        slot_id,
        selected,
        "manual_lock",
        selection_reason,
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )


def revoke_current_certificate_version(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    slot_type: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> CurrentCertificateVersionResult:
    """Release the active manual lock and restore the pre-lock selection."""
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("当前版本撤销原因不能为空。")

    ledger.ensure_schema()
    with ledger.connect() as connection:
        # 显式写锁：行版本校验与锁释放/审计/_apply_selection 跨表更新并发下原子化
        connection.execute("BEGIN IMMEDIATE")
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        slot_id = _slot_id(connection, product_id=product_id, slot_type=slot_type)
        candidates = _candidates(connection, slot_id=slot_id)
        lock = connection.execute(
            """SELECT lock_id, certificate_id
            FROM manual_certificate_version_locks
            WHERE product_id=? AND slot_id=? AND lock_status='active'""",
            (product_id, slot_id),
        ).fetchone()
        if lock is None:
            raise ValueError("当前证件版本没有可撤销的人工指定。")
        selected_review = connection.execute(
            """SELECT m.review_id, m.document_version_id, m.certificate_id,
                      m.before_value
            FROM manual_reviews m
            JOIN product_certificate_occurrences o
              ON o.certificate_id=m.certificate_id
            WHERE m.action='select_current_version'
                  AND m.field_type='current_certificate_version'
                  AND m.certificate_id=? AND o.slot_id=?
                  AND NOT EXISTS (
                      SELECT 1 FROM manual_reviews revoked
                      WHERE revoked.action='revoke_current_version'
                        AND revoked.before_value=m.review_id
                  )
            ORDER BY m.reviewed_at DESC, m.rowid DESC
            LIMIT 1""",
            (lock["certificate_id"], slot_id),
        ).fetchone()
        if selected_review is None:
            raise ValueError("当前人工指定缺少可撤销的审计记录。")

        previous_certificate_id = selected_review["before_value"]
        previous = (
            None
            if previous_certificate_id is None
            else next(
                (
                    item
                    for item in candidates
                    if item.certificate_id == str(previous_certificate_id)
                ),
                None,
            )
        )
        if previous_certificate_id is not None and previous is None:
            raise ValueError("撤销前的证件版本已不属于当前槽位，无法自动恢复。")

        prior_manual = (
            None
            if previous is None
            else connection.execute(
                """SELECT m.review_id, m.reviewer, m.reason, m.reviewed_at
                FROM manual_reviews m
                JOIN product_certificate_occurrences o
                  ON o.certificate_id=m.certificate_id
                WHERE m.action='select_current_version'
                      AND m.field_type='current_certificate_version'
                      AND m.review_id<>? AND m.certificate_id=? AND o.slot_id=?
                      AND NOT EXISTS (
                          SELECT 1 FROM manual_reviews revoked
                          WHERE revoked.action='revoke_current_version'
                            AND revoked.before_value=m.review_id
                      )
                ORDER BY m.reviewed_at DESC, m.rowid DESC
                LIMIT 1""",
                (selected_review["review_id"], previous.certificate_id, slot_id),
            ).fetchone()
        )
        if prior_manual is None:
            connection.execute(
                """UPDATE manual_certificate_version_locks
                SET lock_status='released', released_by=?, release_reason=?,
                    released_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
                WHERE lock_id=?""",
                (normalized_reviewer, normalized_reason, lock["lock_id"]),
            )
        else:
            connection.execute(
                """UPDATE manual_certificate_version_locks
                SET certificate_id=?, lock_status='active', locked_by=?,
                    lock_reason=?, locked_at=?, released_by=NULL,
                    release_reason=NULL, released_at=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE lock_id=?""",
                (
                    previous.certificate_id,
                    prior_manual["reviewer"],
                    prior_manual["reason"],
                    prior_manual["reviewed_at"],
                    lock["lock_id"],
                ),
            )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, NULL, 'current_certificate_version',
                      'revoke_current_version', ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                f"REVIEW-{uuid4().hex}",
                selected_review["document_version_id"],
                selected_review["certificate_id"],
                selected_review["review_id"],
                previous_certificate_id,
                normalized_reason,
                normalized_reviewer,
                rule_version,
            ),
        )
        selection_reason = (
            f"恢复上一次人工指定：{prior_manual['reason']}"
            if prior_manual is not None
            else "撤销人工指定，恢复撤销前的当前证件版本。"
        )
        _apply_selection(
            connection,
            product_id=product_id,
            slot_id=slot_id,
            slot_type=slot_type,
            candidates=candidates,
            selected=previous,
            selection_status="manual_selected" if prior_manual is not None else "selected",
            selection_reason=selection_reason,
            rule_version=rule_version,
        )

    if previous is None:
        return CurrentCertificateVersionResult(
            product_id=product_id,
            slot_type=slot_type,
            slot_id=slot_id,
            certificate_id=None,
            occurrence_id=None,
            selection_source="restored_pending",
            selection_reason=selection_reason,
            current_result_version=current_result_version,
            current_result_row_version=current_result_row_version,
        )
    return _result(
        product_id,
        slot_type,
        slot_id,
        previous,
        "restored_manual_lock" if prior_manual is not None else "restored_previous",
        selection_reason,
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )


def _slot_id(connection, *, product_id: str, slot_type: str) -> str:
    row = connection.execute(
        """SELECT slot_id FROM product_certificate_slots
        WHERE product_id=? AND slot_type=?""",
        (product_id, slot_type),
    ).fetchone()
    if row is None:
        raise ValueError("产品档案袋中不存在指定的证件槽位。")
    return str(row["slot_id"])


def _candidates(connection, *, slot_id: str) -> list[_Candidate]:
    rows = connection.execute(
        """SELECT o.occurrence_id, o.certificate_id, o.is_current,
                  o.selection_reason,
                  c.document_version_id, c.recognition_status, c.review_status,
                  MAX(CASE WHEN f.field_type='expiry_date'
                                AND f.decision_status='selected'
                           THEN f.normalized_value END) AS expiry_date,
                  MAX(CASE WHEN f.field_type='key_date'
                                AND f.decision_status='selected'
                           THEN f.normalized_value END) AS key_date
        FROM product_certificate_occurrences o
        JOIN certificate_instances c ON c.certificate_id=o.certificate_id
        LEFT JOIN field_candidates f ON f.certificate_id=c.certificate_id
        WHERE o.slot_id=? AND c.processing_status<>'superseded'
              AND o.selection_status<>'superseded'
        GROUP BY o.occurrence_id, o.certificate_id, o.is_current,
                 c.document_version_id, c.recognition_status, c.review_status""",
        (slot_id,),
    ).fetchall()
    return [
        _Candidate(
            occurrence_id=str(row["occurrence_id"]),
            certificate_id=str(row["certificate_id"]),
            document_version_id=str(row["document_version_id"]),
            recognition_status=str(row["recognition_status"]),
            review_status=str(row["review_status"]),
            expiry_date=_valid_iso_date(row["expiry_date"]),
            key_date=_valid_iso_date(row["key_date"]),
            is_current=bool(row["is_current"]),
            prior_selection_reason=(
                None
                if row["selection_reason"] is None
                else str(row["selection_reason"])
            ),
        )
        for row in rows
    ]


def _valid_iso_date(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _automatic_reason(selected: _Candidate, *, candidate_count: int) -> str:
    if candidate_count == 1 and selected.prior_selection_reason:
        return selected.prior_selection_reason
    if selected.expiry_date:
        return f"自动选择到期日最新的证件版本（{selected.expiry_date}）。"
    if selected.key_date:
        return f"自动选择业务日期最新的证件版本（{selected.key_date}）。"
    return "当前槽位只有一个可信证件版本，自动设为当前版本。"


def _apply_selection(
    connection,
    *,
    product_id: str,
    slot_id: str,
    slot_type: str,
    candidates: list[_Candidate],
    selected: _Candidate | None,
    selection_status: str,
    selection_reason: str,
    rule_version: str | None,
) -> None:
    selected_certificate_id = None if selected is None else selected.certificate_id
    selected_occurrence_id = None if selected is None else selected.occurrence_id
    connection.execute(
        """UPDATE product_certificate_occurrences
        SET is_current=0, selection_status=?, selection_reason=?,
            rule_version=?, updated_at=CURRENT_TIMESTAMP
        WHERE slot_id=?""",
        (
            "pending" if selected is None else "history",
            selection_reason if selected is None else "保留为历史证件版本。",
            rule_version,
            slot_id,
        ),
    )
    if selected is not None:
        connection.execute(
            """UPDATE product_certificate_occurrences
            SET is_current=1, selection_status=?, selection_reason=?,
                rule_version=?, updated_at=CURRENT_TIMESTAMP
            WHERE occurrence_id=?""",
            (
                selection_status,
                selection_reason,
                rule_version,
                selected.occurrence_id,
            ),
        )
    connection.execute(
        """UPDATE product_certificate_slots
        SET slot_status=?, current_occurrence_id=?, updated_at=CURRENT_TIMESTAMP
        WHERE slot_id=?""",
        (
            "pending_review" if selected is None else "present",
            selected_occurrence_id,
            slot_id,
        ),
    )
    certificate_ids = [item.certificate_id for item in candidates]
    placeholders = ",".join("?" for _ in certificate_ids)
    connection.execute(
        f"""UPDATE certificate_instances
        SET is_current=0, current_reason=NULL, updated_at=CURRENT_TIMESTAMP
        WHERE certificate_id IN ({placeholders})""",
        certificate_ids,
    )
    if selected_certificate_id is not None:
        connection.execute(
            """UPDATE certificate_instances
            SET is_current=1, current_reason=?, updated_at=CURRENT_TIMESTAMP
            WHERE certificate_id=?""",
            (selection_reason, selected_certificate_id),
        )
    for rank, item in enumerate(
        sorted(candidates, key=lambda candidate: candidate.rank, reverse=True),
        start=1,
    ):
        relation_id = f"VERSION-{uuid4().hex}"
        is_current = item.certificate_id == selected_certificate_id
        connection.execute(
            """INSERT INTO certificate_version_relations (
                version_relation_id, product_id, certificate_id,
                version_group_key, version_rank, is_current, selection_status,
                selection_reason, rule_version, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id, certificate_id, version_group_key) DO UPDATE SET
                version_rank=excluded.version_rank,
                is_current=excluded.is_current,
                selection_status=excluded.selection_status,
                selection_reason=excluded.selection_reason,
                rule_version=excluded.rule_version,
                decided_at=CURRENT_TIMESTAMP""",
            (
                relation_id,
                product_id,
                item.certificate_id,
                slot_type,
                rank,
                int(is_current),
                selection_status if is_current else ("pending" if selected is None else "history"),
                selection_reason if is_current or selected is None else "保留为历史证件版本。",
                rule_version,
            ),
        )


def _result(
    product_id: str,
    slot_type: str,
    slot_id: str,
    selected: _Candidate,
    selection_source: str,
    selection_reason: str,
    current_result_version: str | None = None,
    current_result_row_version: int = 0,
) -> CurrentCertificateVersionResult:
    return CurrentCertificateVersionResult(
        product_id=product_id,
        slot_type=slot_type,
        slot_id=slot_id,
        certificate_id=selected.certificate_id,
        occurrence_id=selected.occurrence_id,
        selection_source=selection_source,
        selection_reason=selection_reason,
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )
