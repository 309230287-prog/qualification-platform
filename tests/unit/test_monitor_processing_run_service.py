from __future__ import annotations

import copy
from pathlib import Path

import pytest

from app.services.unified_ledger_service import UnifiedLedger


def _seed_product(ledger: UnifiedLedger) -> str:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-1', '产品一', '产品一', '2026-07-26', '2026-07-26')"""
        )
    return "PROD-1"


def _seed_document_product(ledger: UnifiedLedger) -> tuple[str, str]:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-26', '2026-07-26')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind,
                entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-26')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES ('DOC-1', 'BATCH-1', 'merged', '产品一.pdf', '产品一',
                      '产品一', '合并完成/产品一.pdf', ?, 1, '2026-07-26')""",
            ("9" * 64,),
        )
    version_id = ledger.register_document_version(
        "DOC-1", sha256="9" * 64, file_size=100, page_count=2
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    return bag.product_id, version_id


def _candidate_payload(document_version_id: str) -> dict:
    return {
        "schema_version": 1,
        "run_id": "REPLAY-TEST-001",
        "rule_version": "monitor-rules-v19",
        "documents": [
            {
                "document_version_id": document_version_id,
                "certificates": [
                    {
                        "sequence": 1,
                        "certificate_type": "营业执照",
                        "page_numbers": [1],
                        "recognition_status": "complete",
                        "fields": [
                            {
                                "field_type": "company_name",
                                "label": "公司名称",
                                "raw_value": "示例食品有限公司",
                                "normalized_value": "示例食品有限公司",
                                "page_number": 1,
                                "evidence_text": "名称 示例食品有限公司",
                                "source_type": "ocr",
                                "decision_status": "selected",
                                "rejection_reason": None,
                            }
                        ],
                    }
                ],
                "pages": [
                    {
                        "document_version_id": document_version_id,
                        "page_number": 1,
                        "status": "automatic",
                        "certificate_type": "营业执照",
                        "confidence": "high",
                        "score": 20,
                        "old_certificate_type": "待确认",
                        "source_types": ["营业执照"],
                    },
                    {
                        "document_version_id": document_version_id,
                        "page_number": 2,
                        "status": "no_text",
                        "certificate_type": "待确认",
                        "confidence": "low",
                        "score": 0,
                        "old_certificate_type": None,
                        "source_types": [],
                    },
                ],
            }
        ],
    }


def test_processing_runs_only_bind_verified_immutable_results_and_can_rollback(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id = _seed_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor",
        version="v1",
        definition_sha256="a" * 64,
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")
    first_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="rule_replay",
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )
    first_result = ledger.add_processing_run_product(
        first_run,
        product_id=product_id,
        result_sha256="d" * 64,
    )
    with pytest.raises(ValueError, match="已验证"):
        ledger.bind_processing_run_products(
            first_run, product_ids=[product_id], operator_name="tester", reason="过早启用"
        )
    ledger.set_processing_run_status(first_run, "candidate")
    with pytest.raises(ValueError, match="不可修改"):
        ledger.add_processing_run_product(first_run, product_id=product_id, result_sha256="e" * 64)
    ledger.set_processing_run_status(first_run, "verified")
    first_event = ledger.bind_processing_run_products(
        first_run, product_ids=[product_id], operator_name="tester", reason="首次启用"
    )[0]
    with pytest.raises(ValueError, match="不可修改"):
        ledger.add_page_region(
            first_run,
            "DOCVER-MISSING",
            page_number=1,
            region_order=1,
        )

    second_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental",
        input_snapshot_sha256="f" * 64,
        evidence_set_sha256="1" * 64,
    )
    second_result = ledger.add_processing_run_product(
        second_run, product_id=product_id, result_sha256="2" * 64
    )
    ledger.set_processing_run_status(second_run, "candidate")
    ledger.set_processing_run_status(second_run, "verified")
    second_event = ledger.bind_processing_run_products(
        second_run, product_ids=[product_id], operator_name="tester", reason="增量启用"
    )[0]
    with ledger.connect() as connection:
        expected_row_version = connection.execute(
            "SELECT row_version FROM product_current_result_bindings WHERE product_id=?",
            (product_id,),
        ).fetchone()[0]
    ledger.rollback_result_binding(
        second_event,
        operator_name="tester",
        reason="验证回滚",
        expected_row_version=expected_row_version,
    )

    with ledger.connect() as connection:
        binding = connection.execute(
            """SELECT processing_run_id, run_product_id, row_version
            FROM product_current_result_bindings WHERE product_id=?""",
            (product_id,),
        ).fetchone()
        actions = [
            row[0]
            for row in connection.execute(
                """SELECT action FROM product_result_binding_events
                WHERE product_id=? ORDER BY created_at, rowid""",
                (product_id,),
            ).fetchall()
        ]

    assert tuple(binding) == (first_run, first_result, 3)
    assert first_event != second_event
    assert first_result != second_result
    assert actions == ["activate", "activate", "rollback"]


def test_failed_processing_run_cannot_be_bound(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id = _seed_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v1", definition_sha256="a" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")
    run_id = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="rule_replay",
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )
    ledger.add_processing_run_product(run_id, product_id=product_id, result_sha256="d" * 64)
    ledger.set_processing_run_status(run_id, "failed", error_message="测试失败")

    with pytest.raises(ValueError, match="已验证"):
        ledger.bind_processing_run_products(
            run_id, product_ids=[product_id], operator_name="tester", reason="不应启用"
        )


def test_rule_replay_candidate_import_is_run_isolated_and_idempotent(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _seed_document_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19", definition_sha256="a" * 64
    )
    payload = _candidate_payload(version_id)

    first = ledger.import_rule_replay_candidate(
        payload,
        rule_version_id=rule_id,
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )
    repeated = ledger.import_rule_replay_candidate(
        payload,
        rule_version_id=rule_id,
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )

    assert repeated == first
    assert first.product_count == 1
    assert first.page_count == 2
    assert first.certificate_count == 1
    assert first.field_count == 1
    assert first.pending_page_count == 1
    with ledger.connect() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM processing_runs WHERE processing_run_id=?",
                (first.processing_run_id,),
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM processing_run_products WHERE product_id=?",
                (product_id,),
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM processing_run_certificates").fetchone()[0]
            == 1
        )
        assert connection.execute("SELECT COUNT(*) FROM processing_run_fields").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM page_regions").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM unclassified_pages").fetchone()[0] == 1


def test_rule_replay_candidate_import_rolls_back_entire_invalid_batch(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _product_id, version_id = _seed_document_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19", definition_sha256="a" * 64
    )
    payload = _candidate_payload(version_id)
    invalid_document = copy.deepcopy(payload["documents"][0])
    invalid_document["document_version_id"] = "DOCVER-MISSING"
    for page in invalid_document["pages"]:
        page["document_version_id"] = "DOCVER-MISSING"
    payload["documents"].append(invalid_document)

    with pytest.raises(ValueError, match="唯一产品"):
        ledger.import_rule_replay_candidate(
            payload,
            rule_version_id=rule_id,
            input_snapshot_sha256="b" * 64,
            evidence_set_sha256="c" * 64,
        )

    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM processing_runs").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM processing_run_certificates").fetchone()[0]
            == 0
        )


def test_rule_publish_and_multi_product_binding_are_one_transaction(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first_product = _seed_product(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-2', '产品二', '产品二', '2026-07-26', '2026-07-26')"""
        )
    old_rule = ledger.register_rule_version(
        rule_family="monitor", version="old", definition_sha256="1" * 64
    )
    ledger.set_rule_version_status(old_rule, "validated")
    ledger.set_rule_version_status(old_rule, "published")
    old_run = ledger.create_processing_run(
        rule_version_id=old_rule,
        run_type="baseline",
        input_snapshot_sha256="2" * 64,
        evidence_set_sha256="3" * 64,
    )
    for product_id, digest in ((first_product, "4" * 64), ("PROD-2", "5" * 64)):
        ledger.add_processing_run_product(old_run, product_id=product_id, result_sha256=digest)
    ledger.set_processing_run_status(old_run, "candidate")
    ledger.set_processing_run_status(old_run, "verified")
    ledger.bind_processing_run_products(
        old_run,
        product_ids=[first_product, "PROD-2"],
        operator_name="tester",
        reason="旧规则启用",
    )

    new_rule = ledger.register_rule_version(
        rule_family="monitor", version="new", definition_sha256="6" * 64
    )
    ledger.set_rule_version_status(new_rule, "validated")
    incomplete_run = ledger.create_processing_run(
        rule_version_id=new_rule,
        run_type="full_recalc",
        input_snapshot_sha256="7" * 64,
        evidence_set_sha256="8" * 64,
    )
    ledger.add_processing_run_product(
        incomplete_run, product_id=first_product, result_sha256="9" * 64
    )
    ledger.set_processing_run_status(incomplete_run, "candidate")
    ledger.set_processing_run_status(incomplete_run, "verified")

    with pytest.raises(ValueError, match="产品没有已验证结果"):
        ledger.bind_processing_run_products(
            incomplete_run,
            product_ids=[first_product, "PROD-2"],
            operator_name="tester",
            reason="不完整的新规则",
        )

    with ledger.connect() as connection:
        published = connection.execute(
            "SELECT rule_version_id FROM rule_versions WHERE lifecycle_status='published'"
        ).fetchone()[0]
        bound_runs = {
            (row[0], row[1])
            for row in connection.execute(
                "SELECT processing_run_id, row_version FROM product_current_result_bindings"
            ).fetchall()
        }
    assert published == old_rule
    assert bound_runs == {(old_run, 1)}

    complete_run = ledger.create_processing_run(
        rule_version_id=new_rule,
        run_type="full_recalc",
        input_snapshot_sha256="a" * 64,
        evidence_set_sha256="b" * 64,
    )
    for product_id, digest in ((first_product, "c" * 64), ("PROD-2", "d" * 64)):
        ledger.add_processing_run_product(complete_run, product_id=product_id, result_sha256=digest)
    ledger.set_processing_run_status(complete_run, "candidate")
    ledger.set_processing_run_status(complete_run, "verified")
    ledger.bind_processing_run_products(
        complete_run,
        product_ids=[first_product, "PROD-2"],
        operator_name="tester",
        reason="完整新规则",
    )

    with ledger.connect() as connection:
        published = connection.execute(
            "SELECT rule_version_id FROM rule_versions WHERE lifecycle_status='published'"
        ).fetchone()[0]
        bound_runs = {
            (row[0], row[1])
            for row in connection.execute(
                "SELECT processing_run_id, row_version FROM product_current_result_bindings"
            ).fetchall()
        }
    assert published == new_rule
    assert bound_runs == {(complete_run, 2)}


def test_stale_rollback_result_binding_rejected_without_audit_pollution(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id = _seed_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v1", definition_sha256="a" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")

    first_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="baseline",
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )
    ledger.add_processing_run_product(first_run, product_id=product_id, result_sha256="d" * 64)
    ledger.set_processing_run_status(first_run, "candidate")
    ledger.set_processing_run_status(first_run, "verified")
    ledger.bind_processing_run_products(
        first_run, product_ids=[product_id], operator_name="tester", reason="首版启用"
    )

    second_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental",
        input_snapshot_sha256="e" * 64,
        evidence_set_sha256="f" * 64,
    )
    ledger.add_processing_run_product(second_run, product_id=product_id, result_sha256="1" * 64)
    ledger.set_processing_run_status(second_run, "candidate")
    ledger.set_processing_run_status(second_run, "verified")
    second_event = ledger.bind_processing_run_products(
        second_run, product_ids=[product_id], operator_name="tester", reason="二版启用"
    )[0]

    third_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental",
        input_snapshot_sha256="2" * 64,
        evidence_set_sha256="3" * 64,
    )
    ledger.add_processing_run_product(third_run, product_id=product_id, result_sha256="4" * 64)
    ledger.set_processing_run_status(third_run, "candidate")
    ledger.set_processing_run_status(third_run, "verified")
    ledger.bind_processing_run_products(
        third_run, product_ids=[product_id], operator_name="tester", reason="三版启用"
    )

    with pytest.raises(ValueError, match="result_version_conflict"):
        ledger.rollback_result_binding(
            second_event, operator_name="tester", reason="旧回退不应覆盖新结果"
        )

    with ledger.connect() as connection:
        binding = connection.execute(
            """SELECT processing_run_id, row_version
            FROM product_current_result_bindings WHERE product_id=?""",
            (product_id,),
        ).fetchone()
        actions = [
            row[0]
            for row in connection.execute(
                """SELECT action FROM product_result_binding_events
                WHERE product_id=? ORDER BY created_at, rowid""",
                (product_id,),
            ).fetchall()
        ]

    assert tuple(binding) == (third_run, 3)
    assert actions == ["activate", "activate", "activate"]


def test_rollback_result_binding_rejects_stale_expected_row_version(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id = _seed_product(ledger)
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v1", definition_sha256="a" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")

    first_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="baseline",
        input_snapshot_sha256="b" * 64,
        evidence_set_sha256="c" * 64,
    )
    ledger.add_processing_run_product(first_run, product_id=product_id, result_sha256="d" * 64)
    ledger.set_processing_run_status(first_run, "candidate")
    ledger.set_processing_run_status(first_run, "verified")
    ledger.bind_processing_run_products(
        first_run, product_ids=[product_id], operator_name="tester", reason="首版启用"
    )

    second_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental",
        input_snapshot_sha256="e" * 64,
        evidence_set_sha256="f" * 64,
    )
    ledger.add_processing_run_product(second_run, product_id=product_id, result_sha256="1" * 64)
    ledger.set_processing_run_status(second_run, "candidate")
    ledger.set_processing_run_status(second_run, "verified")
    second_event = ledger.bind_processing_run_products(
        second_run, product_ids=[product_id], operator_name="tester", reason="二版启用"
    )[0]

    with pytest.raises(ValueError, match="result_version_conflict"):
        ledger.rollback_result_binding(
            second_event,
            operator_name="tester",
            reason="使用过期行版本回退",
            expected_row_version=1,
        )

    with ledger.connect() as connection:
        binding = connection.execute(
            """SELECT processing_run_id, row_version
            FROM product_current_result_bindings WHERE product_id=?""",
            (product_id,),
        ).fetchone()
        actions = connection.execute(
            """SELECT action FROM product_result_binding_events
            WHERE product_id=? ORDER BY created_at, rowid""",
            (product_id,),
        ).fetchall()

    assert tuple(binding) == (second_run, 2)
    assert [row[0] for row in actions] == ["activate", "activate"]


def test_multiple_single_product_runs_verify_and_bind_atomically(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first_product = _seed_product(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-2', '产品二', '产品二', '2026-07-28', '2026-07-28')"""
        )
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19-batch", definition_sha256="e" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")

    assignments: list[tuple[str, str]] = []
    for index, product_id in enumerate((first_product, "PROD-2"), start=1):
        run_id = ledger.create_processing_run(
            rule_version_id=rule_id,
            run_type="incremental_document",
            input_snapshot_sha256=str(index) * 64,
            evidence_set_sha256=str(index + 2) * 64,
        )
        ledger.add_processing_run_product(
            run_id,
            product_id=product_id,
            result_sha256=str(index + 4) * 64,
        )
        ledger.set_processing_run_status(run_id, "candidate")
        assignments.append((run_id, product_id))

    event_ids = ledger.verify_and_bind_processing_run_products(
        assignments,
        operator_name="tester",
        reason="批量验收通过",
    )

    with ledger.connect() as connection:
        run_statuses = connection.execute(
            "SELECT run_status FROM processing_runs ORDER BY processing_run_id"
        ).fetchall()
        bindings = connection.execute(
            """SELECT product_id, processing_run_id
            FROM product_current_result_bindings ORDER BY product_id"""
        ).fetchall()

    assert len(event_ids) == 2
    assert [row[0] for row in run_statuses] == ["verified", "verified"]
    assert {(row[0], row[1]) for row in bindings} == {
        (product_id, run_id) for run_id, product_id in assignments
    }


def test_multiple_single_product_runs_verify_and_bind_uses_row_version_cas(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first_product = _seed_product(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-2', '产品二', '产品二', '2026-07-28', '2026-07-28')"""
        )
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19-batch", definition_sha256="e" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")

    baseline = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="baseline",
        input_snapshot_sha256="1" * 64,
        evidence_set_sha256="2" * 64,
    )
    for index, product_id in enumerate((first_product, "PROD-2"), start=3):
        ledger.add_processing_run_product(
            baseline,
            product_id=product_id,
            result_sha256=str(index) * 64,
        )
    ledger.set_processing_run_status(baseline, "candidate")
    ledger.set_processing_run_status(baseline, "verified")
    ledger.bind_processing_run_products(
        baseline,
        product_ids=[first_product, "PROD-2"],
        operator_name="tester",
        reason="建立当前正式版本",
    )

    assignments: list[tuple[str, str]] = []
    for index, (product_id, digest) in enumerate(
        ((first_product, "a" * 64), ("PROD-2", "b" * 64)),
        start=5,
    ):
        run_id = ledger.create_processing_run(
            rule_version_id=rule_id,
            run_type="incremental_document",
            input_snapshot_sha256=str(index) * 64,
            evidence_set_sha256=str(index + 2) * 64,
        )
        ledger.add_processing_run_product(
            run_id,
            product_id=product_id,
            result_sha256=digest,
        )
        ledger.set_processing_run_status(run_id, "candidate")
        assignments.append((run_id, product_id))

    ledger.verify_and_bind_processing_run_products(
        assignments,
        operator_name="tester",
        reason="批量验收通过",
        expected_row_versions={first_product: 1, "PROD-2": 1},
    )

    with ledger.connect() as connection:
        bindings = connection.execute(
            """SELECT product_id, processing_run_id, row_version
            FROM product_current_result_bindings ORDER BY product_id"""
        ).fetchall()

    assert {(row[0], row[1], row[2]) for row in bindings} == {
        (product_id, run_id, 2) for run_id, product_id in assignments
    }


def test_multiple_run_binding_rolls_back_everything_when_one_result_is_invalid(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first_product = _seed_product(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-2', '产品二', '产品二', '2026-07-28', '2026-07-28')"""
        )
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19-batch", definition_sha256="e" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")
    valid_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental_document",
        input_snapshot_sha256="1" * 64,
        evidence_set_sha256="2" * 64,
    )
    ledger.add_processing_run_product(valid_run, product_id=first_product, result_sha256="3" * 64)
    ledger.set_processing_run_status(valid_run, "candidate")
    invalid_run = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="incremental_document",
        input_snapshot_sha256="4" * 64,
        evidence_set_sha256="5" * 64,
    )
    ledger.add_processing_run_product(invalid_run, product_id="PROD-2", result_sha256="6" * 64)
    ledger.set_processing_run_status(invalid_run, "failed", error_message="失败")

    with pytest.raises(ValueError, match="候选状态"):
        ledger.verify_and_bind_processing_run_products(
            [(valid_run, first_product), (invalid_run, "PROD-2")],
            operator_name="tester",
            reason="不应部分启用",
        )

    with ledger.connect() as connection:
        assert (
            connection.execute(
                "SELECT run_status FROM processing_runs WHERE processing_run_id=?",
                (valid_run,),
            ).fetchone()[0]
            == "candidate"
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM product_current_result_bindings").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM product_result_binding_events").fetchone()[0]
            == 0
        )


def test_multiple_run_binding_rejects_stale_row_version_atomically(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first_product = _seed_product(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO products (
                product_id, display_name, normalized_name, created_at, updated_at
            ) VALUES ('PROD-2', '产品二', '产品二', '2026-07-28', '2026-07-28')"""
        )
    rule_id = ledger.register_rule_version(
        rule_family="monitor", version="v19-batch", definition_sha256="e" * 64
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")

    baseline = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="baseline",
        input_snapshot_sha256="1" * 64,
        evidence_set_sha256="2" * 64,
    )
    for product_id, digest in ((first_product, "3" * 64), ("PROD-2", "4" * 64)):
        ledger.add_processing_run_product(baseline, product_id=product_id, result_sha256=digest)
    ledger.set_processing_run_status(baseline, "candidate")
    ledger.set_processing_run_status(baseline, "verified")
    ledger.bind_processing_run_products(
        baseline,
        product_ids=[first_product, "PROD-2"],
        operator_name="tester",
        reason="建立当前正式版本",
    )

    assignments: list[tuple[str, str]] = []
    for product_id, digest, input_sha, evidence_sha in (
        (first_product, "a" * 64, "5" * 64, "6" * 64),
        ("PROD-2", "b" * 64, "7" * 64, "8" * 64),
    ):
        run_id = ledger.create_processing_run(
            rule_version_id=rule_id,
            run_type="incremental_document",
            input_snapshot_sha256=input_sha,
            evidence_set_sha256=evidence_sha,
        )
        ledger.add_processing_run_product(run_id, product_id=product_id, result_sha256=digest)
        ledger.set_processing_run_status(run_id, "candidate")
        assignments.append((run_id, product_id))

    with pytest.raises(ValueError, match="result_version_conflict"):
        ledger.verify_and_bind_processing_run_products(
            assignments,
            operator_name="tester",
            reason="一项版本已过期",
            expected_row_versions={first_product: 1, "PROD-2": 2},
        )

    with ledger.connect() as connection:
        bindings = connection.execute(
            """SELECT product_id, processing_run_id, row_version
            FROM product_current_result_bindings ORDER BY product_id"""
        ).fetchall()
        events = connection.execute(
            """SELECT action FROM product_result_binding_events
            ORDER BY created_at, rowid"""
        ).fetchall()

    assert {(row[0], row[1], row[2]) for row in bindings} == {
        (first_product, baseline, 1),
        ("PROD-2", baseline, 1),
    }
    assert [row[0] for row in events] == ["activate", "activate"]
