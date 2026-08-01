from __future__ import annotations

import json
from pathlib import Path

from app.services.unified_ledger_service import UnifiedLedger
from scripts.run_monitor_acceptance import run_monitor_acceptance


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


def test_monitor_acceptance_script_writes_report_and_preserves_ledger(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(ledger_path)
    _seed_accepted_product(ledger)
    manifest_path = tmp_path / "acceptance-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "group": "regression",
                "frozen_at": "2026-07-30T12:00:00+08:00",
                "samples": [
                    {
                        "sample_id": "SAMPLE-001",
                        "relative_path": "合并完成/批次A/白菜.pdf",
                        "sha256": "a" * 64,
                        "expected_certificate_types": ["inspection_report"],
                        "expected_fields": {
                            "inspection_report.expiry_date": "2027-07-01"
                        },
                        "expected_statuses": {
                            "inspection_report.review_status": "auto_approved",
                            "inspection_report.usage_status": "usable",
                        },
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    report_path = tmp_path / "acceptance-report.json"

    report = run_monitor_acceptance(
        ledger_path=ledger_path,
        manifest_path=manifest_path,
        output_path=report_path,
    )

    assert report["group"] == "regression"
    assert report["total_samples"] == 1
    assert report["passed_samples"] == 1
    assert report["failed_samples"] == 0
    assert report["all_passed"] is True
    assert report_path.is_file()
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["all_passed"] is True
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
