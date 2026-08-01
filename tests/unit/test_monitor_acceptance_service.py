from __future__ import annotations

from pathlib import Path

from app.services.monitor_acceptance_manifest import (
    AcceptanceManifest,
    AcceptanceSample,
)
from app.services.monitor_acceptance_service import evaluate_acceptance_manifest
from app.services.unified_ledger_service import UnifiedLedger


def _seed_accepted_product(ledger: UnifiedLedger) -> None:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-24', '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind,
                entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '批次A', 'merged', 1, '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES ('DOC-1', 'BATCH-1', 'merged', '白菜.pdf', '白菜',
                      '白菜', '合并完成/批次A/白菜.pdf', ?, 1, '2026-07-24')""",
            ("a" * 64,),
        )
    version_id = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=100, page_count=2
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
        recognition_status="recognized",
        review_status="auto_approved",
        validity_status="normal",
        usage_status="usable",
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="2027-07-01",
        normalized_value="2027-07-01",
        decision_status="selected",
    )
    ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=True,
    )


def _manifest(*, expected_expiry: str = "2027-07-01") -> AcceptanceManifest:
    return AcceptanceManifest(
        schema_version=1,
        group="regression",
        frozen_at="2026-07-24T10:00:00+08:00",
        samples=(
            AcceptanceSample(
                sample_id="SAMPLE-001",
                relative_path="合并完成/批次A/白菜.pdf",
                sha256="a" * 64,
                expected_certificate_types=("inspection_report",),
                expected_fields={
                    "inspection_report.expiry_date": expected_expiry,
                },
                expected_statuses={
                    "inspection_report.review_status": "auto_approved",
                    "inspection_report.usage_status": "usable",
                },
            ),
        ),
    )


def test_acceptance_report_matches_hash_certificate_fields_and_statuses(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _seed_accepted_product(ledger)

    report = evaluate_acceptance_manifest(ledger, _manifest())

    assert report.group == "regression"
    assert report.total_samples == 1
    assert report.passed_samples == 1
    assert report.failed_samples == 0
    assert report.results[0].mismatches == ()


def test_acceptance_report_explains_wrong_field_without_changing_ledger(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _seed_accepted_product(ledger)

    report = evaluate_acceptance_manifest(
        ledger,
        _manifest(expected_expiry="2028-07-01"),
    )

    assert report.failed_samples == 1
    assert report.results[0].passed is False
    assert "inspection_report.expiry_date" in report.results[0].mismatches[0]
    with ledger.connect() as connection:
        stored = connection.execute(
            "SELECT normalized_value FROM field_candidates"
        ).fetchone()[0]
    assert stored == "2027-07-01"
