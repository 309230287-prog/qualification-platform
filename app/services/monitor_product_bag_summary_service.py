from __future__ import annotations

from dataclasses import dataclass

from app.services.monitor_date_rule_service import display_name_for_type
from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class ProductFieldEvidenceSummary:
    page_number: int
    source_type: str
    evidence_text: str
    confidence: float | None


@dataclass(frozen=True)
class ProductFieldCandidateSummary:
    candidate_id: str
    field_type: str
    raw_value: str | None
    normalized_value: str | None
    decision_status: str
    rejection_reason: str | None
    score: float | None
    manual_locked: bool
    evidences: tuple[ProductFieldEvidenceSummary, ...]


@dataclass(frozen=True)
class ProductCertificateVersionSummary:
    certificate_id: str
    document_version_id: str
    certificate_type: str
    recognition_status: str
    review_status: str
    validity_status: str
    usage_status: str
    is_current: bool
    selection_status: str
    selection_reason: str | None


@dataclass(frozen=True)
class ProductCertificateSlotSummary:
    slot_id: str
    slot_type: str
    slot_status: str
    certificate_id: str | None
    certificate_type: str | None
    validity_status: str | None
    usage_status: str | None
    key_date: str | None
    expiry_date: str | None
    company_name: str | None
    license_number: str | None = None
    food_category: str | None = None
    production_category: str | None = None
    licensed_scope: str | None = None
    report_number: str | None = None
    product_name: str | None = None
    manual_locked_fields: tuple[str, ...] = ()
    field_candidates: tuple[ProductFieldCandidateSummary, ...] = ()
    current_version: ProductCertificateVersionSummary | None = None
    historical_versions: tuple[ProductCertificateVersionSummary, ...] = ()


@dataclass(frozen=True)
class ProductIssueSummary:
    issue_type: str
    severity: str
    message: str


@dataclass(frozen=True)
class ProductCompanyMatchSummary:
    label: str
    match_status: str
    reason: str


@dataclass(frozen=True)
class ProductPendingPageSummary:
    processing_run_id: str
    document_version_id: str
    page_number: int
    page_region_id: str | None
    bounding_box_json: str | None
    pending_reason: str
    review_status: str


@dataclass(frozen=True)
class ProductAssignedPageSummary:
    assignment_review_id: str
    segment_id: str
    processing_run_id: str
    document_version_id: str
    page_number: int
    page_region_id: str | None
    bounding_box_json: str | None
    pending_reason: str
    certificate_id: str
    certificate_type: str
    reviewer: str
    reviewed_at: str


@dataclass(frozen=True)
class ProductBagSummary:
    product_id: str
    product_name: str
    document_version_id: str
    current_result_version: str | None
    current_result_row_version: int
    slots: tuple[ProductCertificateSlotSummary, ...]
    company_matches: tuple[ProductCompanyMatchSummary, ...]
    open_issues: tuple[ProductIssueSummary, ...]
    pending_pages: tuple[ProductPendingPageSummary, ...]
    assigned_pages: tuple[ProductAssignedPageSummary, ...]


def fetch_product_bag_summary(
    ledger: UnifiedLedger,
    *,
    product_id: str,
) -> ProductBagSummary | None:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        product = connection.execute(
            """SELECT p.product_id, p.display_name, r.document_version_id
            FROM products p
            JOIN product_document_relations r ON r.product_id=p.product_id
            WHERE p.product_id=? AND r.relation_type='merged_archive'
                  AND r.is_active=1
            ORDER BY r.created_at DESC
            LIMIT 1""",
            (product_id,),
        ).fetchone()
        if product is None:
            return None

        slot_rows = connection.execute(
            """SELECT s.slot_id, s.slot_type, s.slot_status, c.certificate_id,
                      c.certificate_type, c.validity_status, c.usage_status
            FROM product_certificate_slots s
            LEFT JOIN product_certificate_occurrences o
                ON o.occurrence_id=s.current_occurrence_id
            LEFT JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE s.product_id=?
            ORDER BY s.slot_order""",
            (product_id,),
        ).fetchall()

        slots: list[ProductCertificateSlotSummary] = []
        for row in slot_rows:
            certificate_id = row["certificate_id"]
            fields = _selected_fields(connection, certificate_id) if certificate_id else {}
            versions = _certificate_versions_for_slot(
                connection,
                slot_id=str(row["slot_id"]),
            )
            candidates = (
                _field_candidates(connection, str(certificate_id)) if certificate_id else ()
            )
            locked_fields = tuple(
                sorted(
                    candidate.field_type
                    for candidate in candidates
                    if candidate.manual_locked
                )
            )
            slots.append(
                ProductCertificateSlotSummary(
                    slot_id=str(row["slot_id"]),
                    slot_type=str(row["slot_type"]),
                    slot_status=str(row["slot_status"]),
                    certificate_id=None if certificate_id is None else str(certificate_id),
                    certificate_type=(
                        None
                        if row["certificate_type"] is None
                        else display_name_for_type(str(row["certificate_type"]))
                    ),
                    validity_status=(
                        None if row["validity_status"] is None else str(row["validity_status"])
                    ),
                    usage_status=None if row["usage_status"] is None else str(row["usage_status"]),
                    key_date=fields.get("key_date"),
                    expiry_date=fields.get("expiry_date"),
                    company_name=fields.get("company_name"),
                    license_number=fields.get("license_number"),
                    food_category=fields.get("food_category"),
                    production_category=fields.get("production_category"),
                    licensed_scope=fields.get("licensed_scope"),
                    report_number=fields.get("report_number"),
                    product_name=fields.get("product_name"),
                    manual_locked_fields=locked_fields,
                    field_candidates=candidates,
                    current_version=next(
                        (version for version in versions if version.is_current),
                        None,
                    ),
                    historical_versions=tuple(
                        version for version in versions if not version.is_current
                    ),
                )
            )

        issue_rows = connection.execute(
            """SELECT i.issue_type, i.severity, i.message
            FROM product_issue_records i
            LEFT JOIN product_certificate_slots s ON s.slot_id=i.slot_id
            WHERE i.product_id=? AND i.issue_status='open'
            ORDER BY COALESCE(s.slot_order, 99), i.severity DESC, i.created_at""",
            (product_id,),
        ).fetchall()

        match_rows = connection.execute(
            """SELECT report_company_label, match_status, reason
            FROM company_match_results
            WHERE product_id=?
            ORDER BY CASE report_company_label
                WHEN '食品生产许可证公司名称' THEN 1
                WHEN '检测报告公司名称' THEN 2
                ELSE 99
            END, created_at""",
            (product_id,),
        ).fetchall()
        binding = connection.execute(
            """SELECT processing_run_id, run_product_id, row_version
            FROM product_current_result_bindings WHERE product_id=?""",
            (product_id,),
        ).fetchone()
        review_run = connection.execute(
            """SELECT u.processing_run_id
            FROM unclassified_pages u
            JOIN processing_runs run
              ON run.processing_run_id=u.processing_run_id
            WHERE u.product_id=? AND u.review_status IN ('pending', 'assigned')
                  AND run.run_status IN ('candidate', 'verified')
            ORDER BY run.created_at DESC, run.processing_run_id DESC
            LIMIT 1""",
            (product_id,),
        ).fetchone()
        selected_run = review_run if review_run is not None else binding
        pending_rows = (
            []
            if selected_run is None
            else connection.execute(
                """SELECT u.processing_run_id, u.document_version_id, u.page_number,
                          u.page_region_id, r.bounding_box_json,
                          u.pending_reason, u.review_status
                FROM unclassified_pages u
                LEFT JOIN page_regions r ON r.page_region_id=u.page_region_id
                WHERE u.product_id=? AND u.processing_run_id=?
                      AND u.review_status='pending'
                ORDER BY u.created_at, u.page_number, r.region_order""",
                (product_id, selected_run["processing_run_id"]),
            ).fetchall()
        )
        assigned_rows = (
            []
            if selected_run is None
            else connection.execute(
                """SELECT u.processing_run_id, u.document_version_id, u.page_number,
                          u.page_region_id, r.bounding_box_json, u.pending_reason,
                          m.review_id AS assignment_review_id, m.field_type,
                          m.certificate_id, c.certificate_type,
                          m.reviewer, m.reviewed_at
                FROM unclassified_pages u
                LEFT JOIN page_regions r ON r.page_region_id=u.page_region_id
                JOIN manual_reviews m
                  ON m.action='assign_page'
                 AND m.field_type LIKE
                     'page_assignment:' || u.unclassified_page_id || ':%'
                JOIN certificate_instances c ON c.certificate_id=m.certificate_id
                WHERE u.product_id=? AND u.processing_run_id=?
                      AND u.review_status='assigned'
                      AND NOT EXISTS (
                          SELECT 1 FROM manual_reviews revoked
                          WHERE revoked.action='revoke_page_assignment'
                            AND revoked.before_value=m.review_id
                      )
                ORDER BY u.created_at, u.page_number, r.region_order""",
                (product_id, selected_run["processing_run_id"]),
            ).fetchall()
        )

    return ProductBagSummary(
        product_id=str(product["product_id"]),
        product_name=str(product["display_name"]),
        document_version_id=str(product["document_version_id"]),
        current_result_version=(
            None if binding is None or binding["run_product_id"] is None else str(binding["run_product_id"])
        ),
        current_result_row_version=0 if binding is None else int(binding["row_version"]),
        slots=tuple(slots),
        company_matches=tuple(
            ProductCompanyMatchSummary(
                label=str(row["report_company_label"]),
                match_status=str(row["match_status"]),
                reason=str(row["reason"]),
            )
            for row in match_rows
        ),
        open_issues=tuple(
            ProductIssueSummary(
                issue_type=str(row["issue_type"]),
                severity=str(row["severity"]),
                message=str(row["message"]),
            )
            for row in issue_rows
        ),
        pending_pages=tuple(
            ProductPendingPageSummary(
                processing_run_id=str(row["processing_run_id"]),
                document_version_id=str(row["document_version_id"]),
                page_number=int(row["page_number"]),
                page_region_id=(
                    None if row["page_region_id"] is None else str(row["page_region_id"])
                ),
                bounding_box_json=(
                    None
                    if row["bounding_box_json"] is None
                    else str(row["bounding_box_json"])
                ),
                pending_reason=str(row["pending_reason"]),
                review_status=str(row["review_status"]),
            )
            for row in pending_rows
        ),
        assigned_pages=tuple(
            ProductAssignedPageSummary(
                assignment_review_id=str(row["assignment_review_id"]),
                segment_id=str(row["field_type"]).rsplit(":", 1)[-1],
                processing_run_id=str(row["processing_run_id"]),
                document_version_id=str(row["document_version_id"]),
                page_number=int(row["page_number"]),
                page_region_id=(
                    None if row["page_region_id"] is None else str(row["page_region_id"])
                ),
                bounding_box_json=(
                    None
                    if row["bounding_box_json"] is None
                    else str(row["bounding_box_json"])
                ),
                pending_reason=str(row["pending_reason"]),
                certificate_id=str(row["certificate_id"]),
                certificate_type=(
                    display_name_for_type(str(row["certificate_type"]))
                    if row["certificate_type"] is not None
                    else None
                ),
                reviewer=str(row["reviewer"]),
                reviewed_at=str(row["reviewed_at"]),
            )
            for row in assigned_rows
        ),
    )


def _selected_fields(connection, certificate_id: str) -> dict[str, str]:
    rows = connection.execute(
        """SELECT field_type, normalized_value
        FROM field_candidates
        WHERE certificate_id=? AND decision_status='selected'
              AND normalized_value IS NOT NULL
        ORDER BY updated_at DESC, created_at DESC""",
        (certificate_id,),
    ).fetchall()
    result: dict[str, str] = {}
    for row in rows:
        field_type = str(row["field_type"])
        if field_type in result:
            continue
        result[field_type] = str(row["normalized_value"])
    return result


def _certificate_versions_for_slot(
    connection,
    *,
    slot_id: str,
) -> tuple[ProductCertificateVersionSummary, ...]:
    rows = connection.execute(
        """SELECT c.certificate_id, c.document_version_id, c.certificate_type,
                  c.recognition_status, c.review_status, c.validity_status,
                  c.usage_status, o.is_current, o.selection_status,
                  o.selection_reason
        FROM product_certificate_slots s
        JOIN product_certificate_occurrences o ON o.slot_id=s.slot_id
        JOIN certificate_instances c ON c.certificate_id=o.certificate_id
        WHERE s.slot_id=?
        ORDER BY o.is_current DESC, o.updated_at DESC, o.created_at DESC""",
        (slot_id,),
    ).fetchall()
    return tuple(
        ProductCertificateVersionSummary(
            certificate_id=str(row["certificate_id"]),
            document_version_id=str(row["document_version_id"]),
            certificate_type=display_name_for_type(str(row["certificate_type"])),
            recognition_status=str(row["recognition_status"]),
            review_status=str(row["review_status"]),
            validity_status=str(row["validity_status"]),
            usage_status=str(row["usage_status"]),
            is_current=bool(row["is_current"]),
            selection_status=str(row["selection_status"]),
            selection_reason=(
                None if row["selection_reason"] is None else str(row["selection_reason"])
            ),
        )
        for row in rows
    )


def _field_candidates(
    connection,
    certificate_id: str,
) -> tuple[ProductFieldCandidateSummary, ...]:
    rows = connection.execute(
        """SELECT c.candidate_id, c.field_type, c.raw_value,
                  c.normalized_value, c.decision_status, c.rejection_reason,
                  c.score,
                  CASE WHEN l.lock_status='active' THEN 1 ELSE 0 END AS manual_locked
        FROM field_candidates c
        LEFT JOIN manual_field_locks l
          ON l.candidate_id=c.candidate_id AND l.lock_status='active'
        WHERE c.certificate_id=?
        ORDER BY c.field_type,
                 CASE c.decision_status WHEN 'selected' THEN 0 ELSE 1 END,
                 c.updated_at DESC, c.created_at DESC""",
        (certificate_id,),
    ).fetchall()
    candidates: list[ProductFieldCandidateSummary] = []
    for row in rows:
        evidence_rows = connection.execute(
            """SELECT page_number, source_type, evidence_text, confidence
            FROM field_evidences
            WHERE candidate_id=?
            ORDER BY page_number, created_at""",
            (row["candidate_id"],),
        ).fetchall()
        candidates.append(
            ProductFieldCandidateSummary(
                candidate_id=str(row["candidate_id"]),
                field_type=str(row["field_type"]),
                raw_value=None if row["raw_value"] is None else str(row["raw_value"]),
                normalized_value=(
                    None
                    if row["normalized_value"] is None
                    else str(row["normalized_value"])
                ),
                decision_status=str(row["decision_status"]),
                rejection_reason=(
                    None
                    if row["rejection_reason"] is None
                    else str(row["rejection_reason"])
                ),
                score=None if row["score"] is None else float(row["score"]),
                manual_locked=bool(row["manual_locked"]),
                evidences=tuple(
                    ProductFieldEvidenceSummary(
                        page_number=int(evidence["page_number"]),
                        source_type=str(evidence["source_type"]),
                        evidence_text=str(evidence["evidence_text"]),
                        confidence=(
                            None
                            if evidence["confidence"] is None
                            else float(evidence["confidence"])
                        ),
                    )
                    for evidence in evidence_rows
                ),
            )
        )
    return tuple(candidates)
