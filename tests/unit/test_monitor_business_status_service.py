from __future__ import annotations

from datetime import date
from pathlib import Path

from app.services.monitor_business_status_service import recalculate_product_business_status
from app.services.unified_ledger_service import UnifiedLedger


def _seed_product(ledger: UnifiedLedger) -> tuple[str, str]:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-27', '2026-07-27')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind,
                entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-27')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (
                'DOC-1', 'BATCH-1', 'merged', '产品A.pdf', '产品A',
                '产品A', '合并完成/产品A.pdf', ?, 1, '2026-07-27'
            )""",
            ("a" * 64,),
        )
    version_id = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=100, page_count=3
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    return bag.product_id, version_id


def _add_current_certificate(
    ledger: UnifiedLedger,
    product_id: str,
    version_id: str,
    certificate_type: str,
    fields: dict[str, str],
) -> str:
    certificate_id = ledger.add_certificate_instance(
        version_id, certificate_type=certificate_type
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type=certificate_type,
        certificate_id=certificate_id,
        is_current=True,
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT OR IGNORE INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at, lifecycle_status, published_at
            ) VALUES ('RULE-STATUS', 'monitor', 'status-v1', ?, 1,
                      '2026-07-27', 'published', '2026-07-27')""",
            ("b" * 64,),
        )
        connection.execute(
            """INSERT OR IGNORE INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-STATUS', 'RULE-STATUS', 'rule_replay', 'verified',
                      ?, ?, '2026-07-27', '2026-07-27')""",
            ("c" * 64, "d" * 64),
        )
        connection.execute(
            """INSERT OR IGNORE INTO processing_run_products (
                run_product_id, processing_run_id, product_id,
                result_status, result_sha256, created_at
            ) VALUES ('RUNPROD-STATUS', 'RUN-STATUS', ?, 'verified', ?, '2026-07-27')""",
            (product_id, "e" * 64),
        )
        connection.execute(
            """INSERT OR IGNORE INTO product_current_result_bindings (
                product_id, processing_run_id, run_product_id,
                rule_version_id, bound_at
            ) VALUES (?, 'RUN-STATUS', 'RUNPROD-STATUS', 'RULE-STATUS', '2026-07-27')""",
            (product_id,),
        )
    for index, (field_type, value) in enumerate(fields.items(), start=1):
        candidate_id = ledger.add_field_candidate(
            certificate_id,
            field_type=field_type,
            raw_value=value,
            normalized_value=value,
            decision_status="selected",
            rule_version="status-v1",
        )
        with ledger.connect() as connection:
            connection.execute(
                """INSERT INTO formal_fields (
                    formal_field_id, processing_run_id, run_product_id, product_id,
                    certificate_id, field_type, normalized_value, source_candidate_id,
                    field_status, rule_version_id, created_at
                ) VALUES (?, 'RUN-STATUS', 'RUNPROD-STATUS', ?, ?, ?, ?, ?,
                          'formal', 'RULE-STATUS', '2026-07-27')""",
                (
                    f"FORMAL-{certificate_id}-{index}",
                    product_id,
                    certificate_id,
                    field_type,
                    value,
                    candidate_id,
                ),
            )
    return certificate_id


def test_long_term_business_license_and_current_report_are_usable(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _seed_product(ledger)
    business_id = _add_current_certificate(
        ledger,
        product_id,
        version_id,
        "business_license",
        {"expiry_date": "长期"},
    )
    report_id = _add_current_certificate(
        ledger,
        product_id,
        version_id,
        "inspection_report",
        {"key_date": "2025-07-28", "report_number": "待复核也不阻断"},
    )

    result = recalculate_product_business_status(
        ledger,
        product_id=product_id,
        today=date(2026, 7, 27),
        rule_version="status-v1",
    )

    assert result.usage_status == "usable"
    assert result.blocking_reasons == ()
    by_id = {item.certificate_id: item for item in result.certificates}
    assert by_id[business_id].validity_status == "long_term"
    assert by_id[business_id].rule_code == "BUSINESS_LICENSE_LONG_TERM"
    assert by_id[report_id].validity_status == "normal"
    assert by_id[report_id].expiry_date == "2026-07-28"


def test_expired_report_blocks_product_and_records_rule_evidence(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _seed_product(ledger)
    _add_current_certificate(
        ledger, product_id, version_id, "business_license", {"expiry_date": "长期"}
    )
    report_id = _add_current_certificate(
        ledger,
        product_id,
        version_id,
        "inspection_report",
        {"key_date": "2025-07-26"},
    )

    result = recalculate_product_business_status(
        ledger,
        product_id=product_id,
        today=date(2026, 7, 27),
        rule_version="status-v1",
    )

    assert result.usage_status == "blocked"
    assert "检测报告已超过内部一年有效期" in result.blocking_reasons[0]
    with ledger.connect() as connection:
        certificate = connection.execute(
            """SELECT validity_status, usage_status FROM certificate_instances
            WHERE certificate_id=?""",
            (report_id,),
        ).fetchone()
        assert tuple(certificate) == ("expired", "blocked")
        issue = connection.execute(
            """SELECT issue_type, severity, rule_version, evidence_json
            FROM product_issue_records WHERE product_id=? AND issue_status='open'""",
            (product_id,),
        ).fetchone()
        assert tuple(issue)[:3] == ("certificate_business_blocked", "blocking", "status-v1")
        assert "2025-07-26" in issue["evidence_json"]
        assert "TEST_REPORT_ONE_YEAR" in issue["evidence_json"]


def test_missing_required_report_blocks_but_missing_food_license_does_not(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _seed_product(ledger)
    _add_current_certificate(
        ledger, product_id, version_id, "business_license", {"expiry_date": "长期"}
    )

    result = recalculate_product_business_status(
        ledger,
        product_id=product_id,
        today=date(2026, 7, 27),
        rule_version="status-v1",
    )

    assert result.usage_status == "blocked"
    assert result.blocking_reasons == ("缺少当前检测报告。",)
    assert all("食品生产许可证" not in reason for reason in result.blocking_reasons)


def test_present_expired_food_license_blocks_product(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _seed_product(ledger)
    _add_current_certificate(
        ledger, product_id, version_id, "business_license", {"expiry_date": "长期"}
    )
    _add_current_certificate(
        ledger,
        product_id,
        version_id,
        "inspection_report",
        {"key_date": "2026-01-01"},
    )
    food_id = _add_current_certificate(
        ledger,
        product_id,
        version_id,
        "food_production_license",
        {"expiry_date": "2026-07-26", "licensed_scope": "酱油"},
    )

    result = recalculate_product_business_status(
        ledger,
        product_id=product_id,
        today=date(2026, 7, 27),
        rule_version="status-v1",
    )

    assert result.usage_status == "blocked"
    assert any("食品生产许可证已过期" in reason for reason in result.blocking_reasons)
    assert next(
        item for item in result.certificates if item.certificate_id == food_id
    ).usage_status == "blocked"
