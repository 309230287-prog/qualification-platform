from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.services.unified_ledger_service import UnifiedLedger


def _seed_v1_ledger(path: Path) -> None:
    ledger = UnifiedLedger(path)
    ledger.ensure_schema(target_version=1)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-22', '2026-07-22')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '20260722_批次', 'merged', 1, '2026-07-22')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (
                'DOC-1', 'BATCH-1', 'merged', '白菜.pdf', '白菜',
                '白菜', '合并完成/白菜.pdf', ?, 1, '2026-07-22'
            )""",
            ("a" * 64,),
        )


def _insert_document(ledger: UnifiedLedger, document_id: str = "DOC-1") -> None:
    with ledger.connect() as connection:
        connection.execute(
            """INSERT OR IGNORE INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-22', '2026-07-22')"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
            ) VALUES ('BATCH-TEST', 'local', '测试批次', 'merged', 1, '2026-07-22')"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (?, 'BATCH-TEST', 'merged', ?, ?, ?, ?, ?, 1, '2026-07-22')""",
            (
                document_id,
                f"{document_id}.pdf",
                document_id,
                document_id,
                f"合并完成/{document_id}.pdf",
                "a" * 64,
            ),
        )


def _new_document_version(ledger: UnifiedLedger) -> tuple[str, str]:
    ledger.ensure_schema()
    _insert_document(ledger)
    version_id = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=100, page_count=4
    )
    return "DOC-1", version_id


def test_latest_schema_upgrade_preserves_v1_rows(tmp_path: Path) -> None:
    database = tmp_path / "ledger.sqlite3"
    _seed_v1_ledger(database)

    ledger = UnifiedLedger(database)
    ledger.ensure_schema()

    assert ledger.fetch_documents()[0]["document_id"] == "DOC-1"
    with ledger.connect() as connection:
        versions = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]


def test_latest_schema_preserves_ocr_runtime_errors(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()

    with ledger.connect() as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(page_extractions)")}

    assert "error_message" in columns


def test_latest_schema_preserves_company_roles_for_field_candidates(tmp_path: Path) -> None:
    database = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(database)
    ledger.ensure_schema(target_version=4)

    ledger.ensure_schema()

    with ledger.connect() as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(field_candidates)")}
        versions = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]

    assert "company_role" in columns
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]


def test_latest_schema_enables_wal_busy_timeout_and_runtime_meta(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()

    with ledger.connect() as connection:
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        busy_timeout = int(connection.execute("PRAGMA busy_timeout").fetchone()[0])
        task_columns = {row[1] for row in connection.execute("PRAGMA table_info(monitor_tasks)")}
        binding_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(product_current_result_bindings)")
        }
        meta = dict(
            connection.execute(
                "SELECT key, value FROM ledger_meta WHERE key IN (?, ?, ?) ORDER BY key",
                (
                    "database_schema_version",
                    "result_schema_version",
                    "certificates_schema_version",
                ),
            ).fetchall()
        )

    assert journal_mode == "wal"
    assert busy_timeout == 5000
    assert {"lease_owner", "lease_expires_at", "heartbeat_at"} <= task_columns
    assert "row_version" in binding_columns
    assert meta == {
        "certificates_schema_version": "1",
        "database_schema_version": "14",
        "result_schema_version": "1",
    }


def test_v2_schema_contains_monitoring_evidence_and_task_entities(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()

    assert ledger.table_names() >= {
        "document_versions",
        "document_locations",
        "products",
        "product_name_history",
        "product_document_relations",
        "product_certificate_slots",
        "product_certificate_occurrences",
        "product_issue_records",
        "monitor_task_snapshots",
        "monitor_task_differences",
        "certificate_instances",
        "certificate_page_segments",
        "page_extractions",
        "field_candidates",
        "field_evidences",
        "certificate_version_relations",
        "company_match_results",
        "manual_reviews",
        "manual_field_locks",
        "monitor_tasks",
        "monitor_task_items",
        "rule_versions",
        "certificate_entities",
        "certificate_entity_versions",
        "certificate_fingerprints",
        "certificate_reuse_candidates",
        "certificate_reuse_relations",
        "page_regions",
        "unclassified_pages",
        "formal_fields",
        "evidence_versions",
        "processing_runs",
        "processing_run_inputs",
        "processing_run_products",
        "processing_run_certificates",
        "processing_run_fields",
        "product_current_result_bindings",
        "product_result_binding_events",
        "product_certificate_overrides",
        "seal_identities",
        "seal_versions",
    }


def test_latest_schema_exposes_documented_monitor_contract_views(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()

    with ledger.connect() as connection:
        view_names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='view'"
            ).fetchall()
        }
        counts = {
            "monitor_product_archives": connection.execute(
                "SELECT COUNT(*) FROM monitor_product_archives"
            ).fetchone()[0],
            "monitor_result_versions": connection.execute(
                "SELECT COUNT(*) FROM monitor_result_versions"
            ).fetchone()[0],
            "monitor_review_items": connection.execute(
                "SELECT COUNT(*) FROM monitor_review_items"
            ).fetchone()[0],
            "monitor_review_actions": connection.execute(
                "SELECT COUNT(*) FROM monitor_review_actions"
            ).fetchone()[0],
        }

    assert {
        "monitor_product_archives",
        "monitor_result_versions",
        "monitor_review_items",
        "monitor_review_actions",
    } <= view_names
    assert counts == {
        "monitor_product_archives": 0,
        "monitor_result_versions": 0,
        "monitor_review_items": 0,
        "monitor_review_actions": 0,
    }


def test_v6_upgrade_allows_multiple_logical_slots_of_the_same_type(
    tmp_path: Path,
) -> None:
    database = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(database)
    ledger.ensure_schema(target_version=5)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-1', '产品一', '产品一', '2026-07-26', '2026-07-26')"""
        )
        connection.execute(
            """INSERT INTO product_certificate_slots (
                slot_id, product_id, slot_type, slot_order, created_at, updated_at
            ) VALUES ('SLOT-1', 'PROD-1', 'inspection_report', 1,
                      '2026-07-26', '2026-07-26')"""
        )

    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO product_certificate_slots (
                slot_id, product_id, slot_type, slot_order, created_at, updated_at
            ) VALUES ('SLOT-2', 'PROD-1', 'inspection_report', 2,
                      '2026-07-26', '2026-07-26')"""
        )
        rows = connection.execute(
            """SELECT slot_id, slot_type FROM product_certificate_slots
            WHERE product_id='PROD-1' ORDER BY slot_order"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        ("SLOT-1", "inspection_report"),
        ("SLOT-2", "inspection_report"),
    ]


def test_v6_upgrade_failure_rolls_back_slot_table_and_migration_record(
    tmp_path: Path,
) -> None:
    database = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(database)
    ledger.ensure_schema(target_version=5)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-1', '产品一', '产品一', '2026-07-26', '2026-07-26')"""
        )
        connection.execute(
            """INSERT INTO product_certificate_slots (
                slot_id, product_id, slot_type, slot_order, created_at, updated_at
            ) VALUES ('SLOT-1', 'PROD-1', 'inspection_report', 1,
                      '2026-07-26', '2026-07-26')"""
        )
        connection.execute(
            "CREATE VIEW certificate_entities AS SELECT 'blocked' AS certificate_entity_id"
        )

    with pytest.raises(sqlite3.OperationalError):
        ledger.ensure_schema()

    with ledger.connect() as connection:
        versions = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        rows = connection.execute(
            "SELECT slot_id, slot_type FROM product_certificate_slots"
        ).fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO product_certificate_slots (
                    slot_id, product_id, slot_type, slot_order, created_at, updated_at
                ) VALUES ('SLOT-2', 'PROD-1', 'inspection_report', 2,
                          '2026-07-26', '2026-07-26')"""
            )

    assert versions == [1, 2, 3, 4, 5]
    assert [tuple(row) for row in rows] == [("SLOT-1", "inspection_report")]


def test_official_formal_fields_view_hides_unverified_candidate_results(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(version_id)
    certificate_id = ledger.add_certificate_instance(
        version_id, certificate_type="inspection_report"
    )
    candidate_id = ledger.add_field_candidate(
        certificate_id,
        field_type="report_number",
        raw_value="BG-001",
        normalized_value="BG-001",
        decision_status="selected",
        rule_version="rules-v1",
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at, lifecycle_status, published_at
            ) VALUES ('RULE-1', 'monitor', 'v1', ?, 1, '2026-07-26',
                      'published', '2026-07-26')""",
            ("a" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-1', 'RULE-1', 'rule_replay', 'candidate', ?, ?,
                      '2026-07-26', '2026-07-26')""",
            ("b" * 64, "c" * 64),
        )
        connection.execute(
            """INSERT INTO processing_run_products (
                run_product_id, processing_run_id, product_id,
                result_status, result_sha256, created_at
            ) VALUES ('RUNPROD-1', 'RUN-1', ?, 'candidate', ?, '2026-07-26')""",
            (bag.product_id, "d" * 64),
        )
        connection.execute(
            """INSERT INTO formal_fields (
                formal_field_id, processing_run_id, run_product_id, product_id,
                certificate_id, field_type, normalized_value, source_candidate_id,
                field_status, rule_version_id, created_at
            ) VALUES ('FIELD-1', 'RUN-1', 'RUNPROD-1', ?, ?, 'report_number',
                      'BG-001', ?, 'candidate', 'RULE-1', '2026-07-26')""",
            (bag.product_id, certificate_id, candidate_id),
        )
        connection.execute(
            """INSERT INTO product_current_result_bindings (
                product_id, processing_run_id, run_product_id,
                rule_version_id, bound_at
            ) VALUES (?, 'RUN-1', 'RUNPROD-1', 'RULE-1', '2026-07-26')""",
            (bag.product_id,),
        )
        hidden_count = connection.execute("SELECT COUNT(*) FROM official_formal_fields").fetchone()[
            0
        ]
        connection.execute(
            "UPDATE processing_runs SET run_status='verified' WHERE processing_run_id='RUN-1'"
        )
        connection.execute(
            """UPDATE processing_run_products SET result_status='verified'
            WHERE run_product_id='RUNPROD-1'"""
        )
        connection.execute(
            "UPDATE formal_fields SET field_status='formal' WHERE formal_field_id='FIELD-1'"
        )
        visible = connection.execute(
            """SELECT product_id, field_type, normalized_value
            FROM official_formal_fields"""
        ).fetchall()

    assert hidden_count == 0
    assert [tuple(row) for row in visible] == [(bag.product_id, "report_number", "BG-001")]


def test_register_product_bag_creates_fixed_certificate_slots(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_id, version_id = _new_document_version(ledger)

    result = ledger.register_product_bag_for_document_version(version_id)
    repeated = ledger.register_product_bag_for_document_version(version_id)

    assert repeated == result
    assert result.product_id.startswith("PROD-")
    assert result.document_id == document_id
    assert result.document_version_id == version_id
    assert result.slot_types == (
        "business_license",
        "food_production_license",
        "food_operation_license",
        "food_related",
        "inspection_report",
        "other_materials",
    )
    with ledger.connect() as connection:
        product = connection.execute(
            "SELECT display_name, normalized_name FROM products WHERE product_id=?",
            (result.product_id,),
        ).fetchone()
        slots = connection.execute(
            """SELECT slot_type, slot_status, current_occurrence_id
            FROM product_certificate_slots
            WHERE product_id=?
            ORDER BY slot_order""",
            (result.product_id,),
        ).fetchall()
        history_count = connection.execute(
            "SELECT COUNT(*) FROM product_name_history WHERE product_id=?",
            (result.product_id,),
        ).fetchone()[0]
        relation_count = connection.execute(
            "SELECT COUNT(*) FROM product_document_relations WHERE product_id=?",
            (result.product_id,),
        ).fetchone()[0]

    assert tuple(product) == ("DOC-1", "DOC-1")
    assert [tuple(row) for row in slots] == [
        ("business_license", "missing", None),
        ("food_production_license", "missing", None),
        ("food_operation_license", "missing", None),
        ("food_related", "missing", None),
        ("inspection_report", "missing", None),
        ("other_materials", "missing", None),
    ]
    assert history_count == 1
    assert relation_count == 1


def test_product_slot_current_certificate_is_unique_and_old_one_becomes_history(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(version_id)
    old_certificate = ledger.add_certificate_instance(
        version_id,
        certificate_type="business_license",
        validity_status="long_term",
    )
    new_certificate = ledger.add_certificate_instance(
        version_id,
        certificate_type="business_license",
        validity_status="normal",
    )

    old_occurrence = ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type="business_license",
        certificate_id=old_certificate,
        is_current=True,
        selection_reason="首次识别",
    )
    new_occurrence = ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type="business_license",
        certificate_id=new_certificate,
        is_current=True,
        selection_reason="新版本更清晰",
    )

    assert old_occurrence != new_occurrence
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT occurrence_id, is_current, selection_reason
            FROM product_certificate_occurrences
            WHERE slot_id = (
                SELECT slot_id FROM product_certificate_slots
                WHERE product_id=? AND slot_type='business_license'
            )""",
            (bag.product_id,),
        ).fetchall()
        slot = connection.execute(
            """SELECT slot_status, current_occurrence_id
            FROM product_certificate_slots
            WHERE product_id=? AND slot_type='business_license'""",
            (bag.product_id,),
        ).fetchone()

    rows_by_id = {str(row["occurrence_id"]): row for row in rows}
    assert (
        rows_by_id[old_occurrence]["is_current"],
        rows_by_id[old_occurrence]["selection_reason"],
    ) == (
        0,
        "首次识别",
    )
    assert (
        rows_by_id[new_occurrence]["is_current"],
        rows_by_id[new_occurrence]["selection_reason"],
    ) == (
        1,
        "新版本更清晰",
    )
    assert tuple(slot) == ("present", new_occurrence)


def test_database_rejects_two_current_occurrences_in_one_slot(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(version_id)
    first = ledger.add_certificate_instance(version_id, certificate_type="business_license")
    second = ledger.add_certificate_instance(version_id, certificate_type="business_license")

    with ledger.connect() as connection:
        slot_id = connection.execute(
            """SELECT slot_id FROM product_certificate_slots
            WHERE product_id=? AND slot_type='business_license'""",
            (bag.product_id,),
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO product_certificate_occurrences (
                occurrence_id, product_id, slot_id, certificate_id,
                is_current, selection_status, created_at, updated_at
            ) VALUES ('OCCUR-1', ?, ?, ?, 1, 'selected', '2026-07-24', '2026-07-24')""",
            (bag.product_id, slot_id, first),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO product_certificate_occurrences (
                    occurrence_id, product_id, slot_id, certificate_id,
                    is_current, selection_status, created_at, updated_at
                ) VALUES ('OCCUR-2', ?, ?, ?, 1, 'selected', '2026-07-24', '2026-07-24')""",
                (bag.product_id, slot_id, second),
            )


def test_document_versions_are_idempotent_by_document_and_sha256(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()
    _insert_document(ledger)

    first = ledger.register_document_version("DOC-1", sha256="a" * 64, file_size=100, page_count=3)
    repeated = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=100, page_count=3
    )
    changed = ledger.register_document_version(
        "DOC-1", sha256="b" * 64, file_size=120, page_count=4
    )

    assert repeated == first
    assert changed != first
    with ledger.connect() as connection:
        rows = connection.execute(
            "SELECT sha256, version_number FROM document_versions ORDER BY version_number"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("a" * 64, 1), ("b" * 64, 2)]


def test_document_version_holds_multiple_certificates_and_page_segments(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()
    _, version_id = _new_document_version(ledger)

    license_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="business_license",
        review_status="auto_approved",
        validity_status="long_term",
    )
    report_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
        review_status="pending_review",
        validity_status="unknown",
        company_match_status="pending",
    )
    ledger.add_certificate_page_segment(license_id, page_number=1, segment_order=1)
    ledger.add_certificate_page_segment(report_id, page_number=2, segment_order=1)
    ledger.add_certificate_page_segment(report_id, page_number=3, segment_order=2)

    with ledger.connect() as connection:
        certificates = connection.execute(
            "SELECT certificate_type, review_status, validity_status "
            "FROM certificate_instances ORDER BY certificate_type"
        ).fetchall()
        segments = connection.execute(
            "SELECT certificate_id, page_number FROM certificate_page_segments ORDER BY page_number"
        ).fetchall()

    assert [tuple(row) for row in certificates] == [
        ("business_license", "auto_approved", "long_term"),
        ("inspection_report", "pending_review", "unknown"),
    ]
    assert [tuple(row) for row in segments] == [
        (license_id, 1),
        (report_id, 2),
        (report_id, 3),
    ]


def test_field_evidence_is_preserved_and_manual_reviews_are_append_only(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()
    _, version_id = _new_document_version(ledger)
    certificate_id = ledger.add_certificate_instance(
        version_id, certificate_type="food_production_license"
    )
    extraction_id = ledger.add_page_extraction(
        version_id,
        page_number=1,
        source_type="ocr",
        source_version="paddleocr-1",
        raw_text="有效期至 2028年6月30日",
    )
    candidate_id = ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="2028年6月30日",
        normalized_value="2028-06-30",
        decision_status="selected",
        rule_version="food-license-v1",
    )
    ledger.add_field_evidence(
        candidate_id,
        extraction_id=extraction_id,
        page_number=1,
        evidence_text="有效期至 2028年6月30日",
        confidence=0.96,
    )
    ledger.add_field_evidence(
        candidate_id,
        extraction_id=None,
        page_number=1,
        evidence_text="人工核对原件",
        source_type="manual",
        confidence=1.0,
    )
    first_review = ledger.append_manual_review(
        version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        before_value=None,
        after_value="2028-06-30",
        action="confirm",
        reason="人工核对",
        reviewer="tester",
        rule_version="food-license-v1",
    )
    second_review = ledger.append_manual_review(
        version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        before_value="2028-06-30",
        after_value="2028-07-01",
        action="correct",
        reason="复核更正",
        reviewer="tester",
        rule_version="food-license-v1",
    )

    assert first_review != second_review
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM field_evidences").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM manual_reviews").fetchone()[0] == 2


def test_monitor_tasks_and_items_survive_new_connections(tmp_path: Path) -> None:
    database = tmp_path / "ledger.sqlite3"
    ledger = UnifiedLedger(database)
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-22', '2026-07-22')"""
        )
    task_id = ledger.create_monitor_task(
        task_type="selected_rescan",
        scope_json='{"document_version_ids":["DV-1"]}',
        repository_id="local",
        terminal_id="TERM-1",
        operator_name="tester",
        total_items=1,
        rule_version="rules-v1",
        ocr_version="ocr-v1",
        app_version="0.1.14",
    )
    item_id = ledger.add_monitor_task_item(
        task_id,
        document_version_id=None,
        page_number=1,
        item_status="failed",
        failure_code="OCR_TIMEOUT",
        failure_message="单页识别超时",
    )

    reopened = UnifiedLedger(database)
    with reopened.connect() as connection:
        task = connection.execute(
            "SELECT task_type, task_status, total_items FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        item = connection.execute(
            "SELECT item_status, failure_code, failure_message "
            "FROM monitor_task_items WHERE task_item_id=?",
            (item_id,),
        ).fetchone()

    assert tuple(task) == ("selected_rescan", "queued", 1)
    assert tuple(item) == ("failed", "OCR_TIMEOUT", "单页识别超时")


def test_monitor_task_snapshot_records_product_bag_scope(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(version_id)
    task_id = ledger.create_monitor_task(
        task_type="full_rescan",
        scope_json='{"document_version_ids":["DV-1"]}',
        repository_id="local",
        terminal_id="TERM-1",
        operator_name="tester",
        total_items=1,
        rule_version="rules-v1",
        ocr_version="ocr-v1",
        app_version="0.1.17",
    )
    snapshot_id = ledger.add_monitor_task_snapshot(
        task_id,
        product_id=bag.product_id,
        document_version_id=version_id,
        repository_id="local",
        relative_path="合并完成/测试批次/DOC-1.pdf",
        sha256="a" * 64,
        file_size=100,
        page_count=4,
    )

    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        snapshot = connection.execute(
            """SELECT product_id, document_version_id, relative_path, sha256,
                      file_size, page_count
            FROM monitor_task_snapshots WHERE snapshot_id=?""",
            (snapshot_id,),
        ).fetchone()
        item = connection.execute(
            "SELECT document_version_id, item_status FROM monitor_task_items WHERE task_id=?",
            (task_id,),
        ).fetchone()

    assert row[0] == 1
    assert tuple(snapshot) == (
        bag.product_id,
        version_id,
        "合并完成/测试批次/DOC-1.pdf",
        "a" * 64,
        100,
        4,
    )
    assert tuple(item) == (version_id, "queued")
    assert bag.product_id.startswith("PROD-")


def test_monitor_task_snapshot_shared_document_two_products_do_not_collide(
    tmp_path: Path,
) -> None:
    """同一文档版本被两个产品共享时（9红酒/9港洋冻虾仁），
    扫描项 ID 必须按产品区分，不能主键冲突（用户报"更新档案袋"500 的回归场景）。"""
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    # 两个真实存在的产品共享同一文档版本（同码 9 的 9红酒/9港洋冻虾仁场景）
    with ledger.connect() as connection:
        for product_id, display_name in (
            ("PROD-RED-WINE", "9红酒（长城干红葡萄酒）"),
            ("PROD-FROZEN-SHRIMP", "9港洋冻虾仁"),
        ):
            connection.execute(
                """INSERT INTO products (
                    product_id, display_name, normalized_name, product_code,
                    created_at, updated_at
                ) VALUES (?, ?, ?, '9', '2026-08-03T10:00:00+08:00',
                '2026-08-03T10:00:00+08:00')""",
                (product_id, display_name, display_name),
            )
    task_id = ledger.create_monitor_task(
        task_type="full_rescan",
        scope_json='{"archive_kind":"merged"}',
        repository_id="local",
        terminal_id="TERM-1",
        operator_name="tester",
        total_items=2,
        rule_version="rules-v1",
        ocr_version="ocr-v1",
        app_version="0.1.22",
    )
    for product_id in ("PROD-RED-WINE", "PROD-FROZEN-SHRIMP"):
        ledger.add_monitor_task_snapshot(
            task_id,
            product_id=product_id,
            document_version_id=version_id,
            repository_id="local",
            relative_path="合并完成/测试批次/9红酒（长城干红葡萄酒）.pdf",
            sha256="a" * 64,
            file_size=100,
            page_count=4,
        )

    with ledger.connect() as connection:
        items = connection.execute(
            "SELECT task_item_id, document_version_id, item_status "
            "FROM monitor_task_items WHERE task_id=?",
            (task_id,),
        ).fetchall()
        snapshots = connection.execute(
            "SELECT COUNT(*) FROM monitor_task_snapshots WHERE task_id=?",
            (task_id,),
        ).fetchone()[0]

    assert len(items) == 2
    assert snapshots == 2
    assert {str(row["document_version_id"]) for row in items} == {version_id}
    assert len({str(row["task_item_id"]) for row in items}) == 2


def test_monitor_task_snapshot_keeps_total_fixed_when_archive_changes(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _, version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(version_id)
    task_id = ledger.create_monitor_task(
        task_type="full_rescan",
        scope_json='{"archive_kind":"merged"}',
        repository_id="local",
        terminal_id="TERM-1",
        operator_name="tester",
        total_items=1,
        rule_version="rules-v1",
        ocr_version="ocr-v1",
        app_version="0.1.17",
    )
    ledger.add_monitor_task_snapshot(
        task_id,
        product_id=bag.product_id,
        document_version_id=version_id,
        repository_id="local",
        relative_path="合并完成/测试批次/DOC-1.pdf",
        sha256="a" * 64,
        file_size=100,
        page_count=4,
    )
    ledger.add_monitor_task_difference(
        task_id,
        difference_type="added_after_snapshot",
        relative_path="合并完成/测试批次/新增.pdf",
        sha256="b" * 64,
        message="任务开始后新增文件，进入下次扫描。",
    )

    with ledger.connect() as connection:
        task_total = connection.execute(
            "SELECT total_items FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()[0]
        snapshot_count = connection.execute(
            "SELECT COUNT(*) FROM monitor_task_snapshots WHERE task_id=?",
            (task_id,),
        ).fetchone()[0]
        difference = connection.execute(
            """SELECT difference_type, relative_path, sha256, message
            FROM monitor_task_differences WHERE task_id=?""",
            (task_id,),
        ).fetchone()

    assert task_total == 1
    assert snapshot_count == 1
    assert tuple(difference) == (
        "added_after_snapshot",
        "合并完成/测试批次/新增.pdf",
        "b" * 64,
        "任务开始后新增文件，进入下次扫描。",
    )
