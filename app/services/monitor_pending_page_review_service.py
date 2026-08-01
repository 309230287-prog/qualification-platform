from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from app.services.monitor_manual_review_service import _advance_current_result_row_version
from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class PendingPageAssignmentResult:
    review_id: str
    unclassified_page_id: str
    segment_id: str
    certificate_id: str
    review_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


@dataclass(frozen=True)
class PendingPageAssignmentRevocationResult:
    review_id: str
    assignment_review_id: str
    unclassified_page_id: str
    segment_id: str
    certificate_id: str
    review_status: str
    current_result_version: str | None = None
    current_result_row_version: int = 0


def assign_pending_page_to_certificate(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    processing_run_id: str,
    document_version_id: str,
    page_number: int,
    page_region_id: str | None,
    certificate_id: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> PendingPageAssignmentResult:
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if page_number < 1:
        raise ValueError("待归类页码必须大于 0。")
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("页面归属确认原因不能为空。")

    ledger.ensure_schema()
    review_id = f"REVIEW-{uuid4().hex}"
    segment_id = f"SEG-{uuid4().hex}"
    with ledger.connect() as connection:
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        pending = connection.execute(
            """SELECT u.unclassified_page_id, u.pending_reason,
                      r.bounding_box_json
            FROM unclassified_pages u
            LEFT JOIN page_regions r ON r.page_region_id=u.page_region_id
            WHERE u.processing_run_id=? AND u.product_id=?
                  AND u.document_version_id=? AND u.page_number=?
                  AND ((u.page_region_id=? ) OR
                       (u.page_region_id IS NULL AND ? IS NULL))
                  AND u.review_status='pending'""",
            (
                processing_run_id,
                product_id,
                document_version_id,
                page_number,
                page_region_id,
                page_region_id,
            ),
        ).fetchone()
        if pending is None:
            raise ValueError("没有找到对应的待归类页面，或该页面已经处理。")

        target = connection.execute(
            """SELECT c.certificate_type
            FROM certificate_instances c
            JOIN product_certificate_occurrences o
              ON o.certificate_id=c.certificate_id
            WHERE c.certificate_id=? AND c.document_version_id=?
                  AND o.product_id=?
            LIMIT 1""",
            (certificate_id, document_version_id, product_id),
        ).fetchone()
        if target is None:
            raise ValueError("目标证件不属于当前产品或当前文件版本。")

        next_order = connection.execute(
            """SELECT COALESCE(MAX(segment_order), 0) + 1
            FROM certificate_page_segments WHERE certificate_id=?""",
            (certificate_id,),
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO certificate_page_segments (
                segment_id, certificate_id, page_number, segment_order,
                region_json, assignment_status, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, 'manual_assigned', 1.0, CURRENT_TIMESTAMP)""",
            (
                segment_id,
                certificate_id,
                page_number,
                int(next_order),
                pending["bounding_box_json"],
            ),
        )
        connection.execute(
            """UPDATE unclassified_pages
            SET review_status='assigned', resolved_at=CURRENT_TIMESTAMP
            WHERE unclassified_page_id=?""",
            (pending["unclassified_page_id"],),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, NULL, ?, 'assign_page', ?, ?,
                      ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                review_id,
                document_version_id,
                certificate_id,
                f"page_assignment:{pending['unclassified_page_id']}:{segment_id}",
                pending["pending_reason"],
                certificate_id,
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

    return PendingPageAssignmentResult(
        review_id=review_id,
        unclassified_page_id=str(pending["unclassified_page_id"]),
        segment_id=segment_id,
        certificate_id=certificate_id,
        review_status="assigned",
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )


def revoke_pending_page_assignment(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    assignment_review_id: str,
    reviewer: str,
    reason: str,
    rule_version: str | None,
    expected_result_version: str | None = None,
    expected_row_version: int | None = None,
) -> PendingPageAssignmentRevocationResult:
    normalized_reviewer = reviewer.strip()
    normalized_reason = reason.strip()
    if not normalized_reviewer:
        raise ValueError("操作人不能为空。")
    if not normalized_reason:
        raise ValueError("页面归属撤销原因不能为空。")

    ledger.ensure_schema()
    review_id = f"REVIEW-{uuid4().hex}"
    with ledger.connect() as connection:
        current_result_version, current_result_row_version = _advance_current_result_row_version(
            connection,
            product_id=product_id,
            expected_result_version=expected_result_version,
            expected_row_version=expected_row_version,
        )
        assignment = connection.execute(
            """SELECT document_version_id, certificate_id, field_type
            FROM manual_reviews
            WHERE review_id=? AND action='assign_page'""",
            (assignment_review_id,),
        ).fetchone()
        if assignment is None:
            raise ValueError("没有找到对应的页面归属记录。")
        field_parts = str(assignment["field_type"] or "").split(":", 2)
        if len(field_parts) != 3 or field_parts[0] != "page_assignment":
            raise ValueError("页面归属记录缺少可撤销的页段信息。")
        unclassified_page_id, segment_id = field_parts[1:]
        certificate_id = str(assignment["certificate_id"] or "")
        document_version_id = str(assignment["document_version_id"])

        target = connection.execute(
            """SELECT 1
            FROM product_certificate_occurrences
            WHERE product_id=? AND certificate_id=?
            LIMIT 1""",
            (product_id, certificate_id),
        ).fetchone()
        if target is None:
            raise ValueError("该页面归属记录不属于当前产品。")
        pending = connection.execute(
            """SELECT review_status
            FROM unclassified_pages
            WHERE unclassified_page_id=? AND product_id=?
                  AND document_version_id=?""",
            (unclassified_page_id, product_id, document_version_id),
        ).fetchone()
        segment = connection.execute(
            """SELECT assignment_status
            FROM certificate_page_segments
            WHERE segment_id=? AND certificate_id=?""",
            (segment_id, certificate_id),
        ).fetchone()
        already_revoked = connection.execute(
            """SELECT 1 FROM manual_reviews
            WHERE action='revoke_page_assignment' AND before_value=?
            LIMIT 1""",
            (assignment_review_id,),
        ).fetchone()
        if (
            pending is None
            or pending["review_status"] != "assigned"
            or segment is None
            or segment["assignment_status"] != "manual_assigned"
            or already_revoked is not None
        ):
            raise ValueError("该页面归属已经撤销或当前状态不允许撤销。")

        connection.execute(
            """UPDATE certificate_page_segments
            SET assignment_status='manual_assignment_revoked'
            WHERE segment_id=?""",
            (segment_id,),
        )
        connection.execute(
            """UPDATE unclassified_pages
            SET review_status='pending', resolved_at=NULL
            WHERE unclassified_page_id=?""",
            (unclassified_page_id,),
        )
        connection.execute(
            """INSERT INTO manual_reviews (
                review_id, document_version_id, certificate_id, candidate_id,
                field_type, action, before_value, after_value, reason,
                reviewer, rule_version, reviewed_at
            ) VALUES (?, ?, ?, NULL, ?, 'revoke_page_assignment', ?, ?,
                      ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                review_id,
                document_version_id,
                certificate_id,
                assignment["field_type"],
                assignment_review_id,
                unclassified_page_id,
                normalized_reason,
                normalized_reviewer,
                rule_version,
            ),
        )

    return PendingPageAssignmentRevocationResult(
        review_id=review_id,
        assignment_review_id=assignment_review_id,
        unclassified_page_id=unclassified_page_id,
        segment_id=segment_id,
        certificate_id=certificate_id,
        review_status="pending",
        current_result_version=current_result_version,
        current_result_row_version=current_result_row_version,
    )
