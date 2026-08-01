from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256 as hash_sha256

from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class ChangedDocumentVersionResult:
    product_id: str
    document_version_id: str
    previous_document_version_id: str | None
    requires_reconfirmation: bool


def register_changed_document_version(
    ledger: UnifiedLedger,
    *,
    document_id: str,
    sha256: str,
    file_size: int | None,
    page_count: int | None,
    operator: str,
    reason: str,
    rule_version: str | None,
) -> ChangedDocumentVersionResult:
    """Register a changed PDF without carrying old confirmations into the new version."""
    clean_operator = operator.strip()
    clean_reason = reason.strip()
    if not clean_operator:
        raise ValueError("操作人不能为空。")
    if not clean_reason:
        raise ValueError("文件版本变化原因不能为空。")

    ledger.ensure_schema()
    with ledger.connect() as connection:
        previous = connection.execute(
            """SELECT r.product_id, r.document_version_id
            FROM product_document_relations r
            JOIN document_versions dv
              ON dv.document_version_id=r.document_version_id
            WHERE dv.document_id=? AND r.relation_type='merged_archive'
                  AND r.is_active=1
            ORDER BY dv.version_number DESC LIMIT 1""",
            (document_id,),
        ).fetchone()

    document_version_id = ledger.register_document_version(
        document_id,
        sha256=sha256,
        file_size=file_size,
        page_count=page_count,
    )
    if previous is not None and str(previous["document_version_id"]) == document_version_id:
        return ChangedDocumentVersionResult(
            product_id=str(previous["product_id"]),
            document_version_id=document_version_id,
            previous_document_version_id=document_version_id,
            requires_reconfirmation=False,
        )

    bag = ledger.register_product_bag_for_document_version(document_version_id)
    previous_version_id = (
        None if previous is None else str(previous["document_version_id"])
    )
    requires_reconfirmation = previous_version_id is not None
    if not requires_reconfirmation:
        return ChangedDocumentVersionResult(
            product_id=bag.product_id,
            document_version_id=document_version_id,
            previous_document_version_id=None,
            requires_reconfirmation=False,
        )

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    issue_id = _stable_id(
        "ISSUE", bag.product_id, document_version_id, "requires-reconfirmation"
    )
    review_id = _stable_id(
        "REVIEW", bag.product_id, document_version_id, "requires-reconfirmation"
    )
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE product_document_relations
            SET is_active=CASE WHEN document_version_id=? THEN 1 ELSE 0 END
            WHERE product_id=? AND relation_type='merged_archive'""",
            (document_version_id, bag.product_id),
        )
        connection.execute(
            """UPDATE product_certificate_occurrences
            SET is_current=0, selection_status='historical',
                selection_reason='文件内容变化，旧结果转为历史',
                updated_at=?
            WHERE product_id=? AND is_current=1""",
            (now, bag.product_id),
        )
        connection.execute(
            """UPDATE product_certificate_slots
            SET slot_status=CASE
                    WHEN current_occurrence_id IS NULL THEN slot_status
                    ELSE 'pending_review'
                END,
                current_occurrence_id=NULL,
                updated_at=?
            WHERE product_id=?""",
            (now, bag.product_id),
        )
        connection.execute(
            """INSERT INTO product_issue_records (
                issue_id, product_id, document_version_id, issue_type,
                issue_status, severity, message, evidence_json,
                rule_version, created_at
            ) VALUES (?, ?, ?, 'new_document_version_requires_reconfirmation',
                      'open', 'warning', ?, ?, ?, ?)
            ON CONFLICT(issue_id) DO NOTHING""",
            (
                issue_id,
                bag.product_id,
                document_version_id,
                "文件内容已变化，旧人工确认仅保留为历史，请重新核对新版本。",
                (
                    '{"previous_document_version_id":"'
                    + previous_version_id
                    + '","new_document_version_id":"'
                    + document_version_id
                    + '"}'
                ),
                rule_version,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, NULL, NULL, NULL,
                      'new_document_version_requires_reconfirmation',
                      ?, ?, ?, ?, ?, ?)
            ON CONFLICT(review_id) DO NOTHING""",
            (
                review_id,
                document_version_id,
                previous_version_id,
                document_version_id,
                clean_reason,
                clean_operator,
                rule_version,
                now,
            ),
        )
        connection.execute(
            """UPDATE documents SET sha256=?, updated_at=? WHERE document_id=?""",
            (sha256.lower(), now, document_id),
        )

    return ChangedDocumentVersionResult(
        product_id=bag.product_id,
        document_version_id=document_version_id,
        previous_document_version_id=previous_version_id,
        requires_reconfirmation=True,
    )


def _stable_id(prefix: str, *parts: str) -> str:
    payload = "\x1f".join(parts).encode("utf-8")
    return f"{prefix}-{hash_sha256(payload).hexdigest()[:32]}"
