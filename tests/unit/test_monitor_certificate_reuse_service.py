from __future__ import annotations

from pathlib import Path

from app.services.unified_ledger_service import UnifiedLedger


def _new_product_certificate(
    ledger: UnifiedLedger,
    suffix: str,
    *,
    certificate_type: str,
) -> tuple[str, str, str, str]:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT OR IGNORE INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-26', '2026-07-26')"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind,
                entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-26')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (?, 'BATCH-1', 'merged', ?, ?, ?, ?, ?, 1, '2026-07-26')""",
            (
                f"DOC-{suffix}",
                f"{suffix}.pdf",
                suffix,
                suffix,
                f"合并完成/{suffix}.pdf",
                suffix[0].encode().hex().ljust(64, "0")[:64],
            ),
        )
    version_id = ledger.register_document_version(
        f"DOC-{suffix}",
        sha256=suffix[0].encode().hex().ljust(64, "0")[:64],
        file_size=100,
        page_count=1,
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type=certificate_type,
    )
    slot_type = (
        "inspection_report" if certificate_type == "inspection_report" else "business_license"
    )
    occurrence_id = ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type=slot_type,
        certificate_id=certificate_id,
        is_current=True,
    )
    return bag.product_id, version_id, certificate_id, occurrence_id


def test_certificate_reuse_requires_exact_identity_and_preserves_versions(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first = _new_product_certificate(ledger, "A", certificate_type="business_license")
    second = _new_product_certificate(ledger, "B", certificate_type="business_license")
    changed = _new_product_certificate(ledger, "C", certificate_type="business_license")
    other_company = _new_product_certificate(ledger, "D", certificate_type="business_license")

    created = ledger.register_certificate_fingerprint(
        first[3],
        certificate_number="91440000123456789X",
        company_name="示例食品有限公司",
        content_sha256="1" * 64,
    )
    reused = ledger.register_certificate_fingerprint(
        second[3],
        certificate_number="91440000123456789X",
        company_name="示例食品有限公司",
        content_sha256="1" * 64,
    )
    candidate = ledger.register_certificate_fingerprint(
        changed[3],
        certificate_number="91440000123456789X",
        company_name="示例食品有限公司",
        content_sha256="2" * 64,
    )
    not_reused = ledger.register_certificate_fingerprint(
        other_company[3],
        certificate_number="91440000123456789X",
        company_name="另一家公司",
        content_sha256="1" * 64,
    )

    assert created.decision == "created_entity"
    assert reused.decision == "reused_exact"
    assert reused.certificate_entity_id == created.certificate_entity_id
    assert candidate.decision == "reuse_candidate"
    assert candidate.certificate_entity_id != created.certificate_entity_id
    assert candidate.reuse_candidate_id is not None
    assert not_reused.decision == "created_entity"
    assert not_reused.certificate_entity_id != created.certificate_entity_id

    replacement_id = ledger.add_certificate_instance(first[1], certificate_type="business_license")
    replacement_occurrence = ledger.link_certificate_to_product_slot(
        first[0],
        slot_type="business_license",
        certificate_id=replacement_id,
        is_current=True,
    )
    new_version = ledger.register_certificate_fingerprint(
        replacement_occurrence,
        certificate_number="91440000123456789X",
        company_name="示例食品有限公司",
        content_sha256="3" * 64,
    )

    assert new_version.decision == "new_entity_version"
    assert new_version.certificate_entity_id == created.certificate_entity_id

    different_identity_id = ledger.add_certificate_instance(
        first[1], certificate_type="business_license"
    )
    different_identity_occurrence = ledger.link_certificate_to_product_slot(
        first[0],
        slot_type="business_license",
        certificate_id=different_identity_id,
        is_current=True,
    )
    different_identity = ledger.register_certificate_fingerprint(
        different_identity_occurrence,
        certificate_number="91440000999999999X",
        company_name="完全不同公司",
        content_sha256="5" * 64,
    )

    assert different_identity.decision == "created_entity"
    assert different_identity.certificate_entity_id != created.certificate_entity_id
    with ledger.connect() as connection:
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM certificate_entity_versions
            WHERE certificate_entity_id=?""",
                (created.certificate_entity_id,),
            ).fetchone()[0]
            == 2
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM certificate_reuse_candidates").fetchone()[0]
            == 1
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM certificate_reuse_relations").fetchone()[0]
            == 1
        )


def test_inspection_reports_do_not_reuse_across_products_by_default(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first = _new_product_certificate(ledger, "R", certificate_type="inspection_report")
    second = _new_product_certificate(ledger, "S", certificate_type="inspection_report")

    one = ledger.register_certificate_fingerprint(
        first[3],
        certificate_number="REPORT-001",
        company_name="示例食品有限公司",
        content_sha256="4" * 64,
    )
    two = ledger.register_certificate_fingerprint(
        second[3],
        certificate_number="REPORT-001",
        company_name="示例食品有限公司",
        content_sha256="4" * 64,
    )

    assert one.decision == "created_entity"
    assert two.decision == "created_entity"
    assert one.certificate_entity_id != two.certificate_entity_id
