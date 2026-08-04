from __future__ import annotations

from pathlib import Path

from app.services.monitor_document_version_service import register_changed_document_version
from app.services.monitor_manual_review_service import confirm_manual_field
from app.services.monitor_product_bag_summary_service import fetch_product_bag_summary
from app.services.unified_ledger_service import UnifiedLedger


def _seed_existing_product(ledger: UnifiedLedger) -> tuple[str, str, str, str]:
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
    old_version = ledger.register_document_version(
        "DOC-1", sha256="a" * 64, file_size=100, page_count=2
    )
    bag = ledger.register_product_bag_for_document_version(old_version)
    certificate_id = ledger.add_certificate_instance(
        old_version, certificate_type="business_license"
    )
    occurrence_id = ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type="business_license",
        certificate_id=certificate_id,
        is_current=True,
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="company_name",
        raw_value="旧公司名称",
        normalized_value="旧公司名称",
        decision_status="selected",
    )
    confirm_manual_field(
        ledger,
        product_id=bag.product_id,
        document_version_id=old_version,
        certificate_id=certificate_id,
        field_type="company_name",
        value="人工确认公司名称",
        reviewer="管理员",
        reason="核对原件",
        rule_version="rules-v1",
    )
    return bag.product_id, old_version, certificate_id, occurrence_id


def test_changed_document_version_requires_fresh_confirmation_and_keeps_history(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, old_version, certificate_id, occurrence_id = _seed_existing_product(ledger)

    result = register_changed_document_version(
        ledger,
        document_id="DOC-1",
        sha256="b" * 64,
        file_size=120,
        page_count=3,
        operator="系统",
        reason="归档 PDF 内容变化",
        rule_version="rules-v2",
    )

    assert result.product_id == product_id
    assert result.previous_document_version_id == old_version
    assert result.requires_reconfirmation is True
    with ledger.connect() as connection:
        relations = connection.execute(
            """SELECT document_version_id, is_active
            FROM product_document_relations
            WHERE product_id=? AND relation_type='merged_archive'
            ORDER BY document_version_id""",
            (product_id,),
        ).fetchall()
        assert {(row["document_version_id"], row["is_active"]) for row in relations} == {
            (old_version, 0),
            (result.document_version_id, 1),
        }
        occurrence = connection.execute(
            """SELECT is_current FROM product_certificate_occurrences
            WHERE occurrence_id=?""",
            (occurrence_id,),
        ).fetchone()
        assert occurrence["is_current"] == 0
        slot = connection.execute(
            """SELECT slot_status, current_occurrence_id
            FROM product_certificate_slots
            WHERE product_id=? AND slot_type='business_license'""",
            (product_id,),
        ).fetchone()
        assert tuple(slot) == ("pending_review", None)
        lock = connection.execute(
            """SELECT document_version_id, lock_status FROM manual_field_locks
            WHERE certificate_id=? AND field_type='company_name'""",
            (certificate_id,),
        ).fetchone()
        assert tuple(lock) == (old_version, "active")
        issue = connection.execute(
            """SELECT issue_type, document_version_id, issue_status
            FROM product_issue_records WHERE product_id=?""",
            (product_id,),
        ).fetchone()
        assert tuple(issue) == (
            "new_document_version_requires_reconfirmation",
            result.document_version_id,
            "open",
        )
        audit = connection.execute(
            """SELECT action, document_version_id, reviewer
            FROM manual_reviews
            WHERE action='new_document_version_requires_reconfirmation'"""
        ).fetchone()
        assert tuple(audit) == (
            "new_document_version_requires_reconfirmation",
            result.document_version_id,
            "系统",
        )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)
    assert summary is not None
    assert summary.document_version_id == result.document_version_id
    assert summary.slots[0].current_version is None
    assert summary.slots[0].historical_versions[0].certificate_id == certificate_id
    assert summary.open_issues[0].issue_type == "new_document_version_requires_reconfirmation"


def test_registering_same_changed_hash_is_idempotent(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    _seed_existing_product(ledger)
    first = register_changed_document_version(
        ledger,
        document_id="DOC-1",
        sha256="b" * 64,
        file_size=120,
        page_count=3,
        operator="系统",
        reason="归档 PDF 内容变化",
        rule_version="rules-v2",
    )
    second = register_changed_document_version(
        ledger,
        document_id="DOC-1",
        sha256="b" * 64,
        file_size=120,
        page_count=3,
        operator="系统",
        reason="重复扫描同一文件",
        rule_version="rules-v2",
    )

    assert second.document_version_id == first.document_version_id
    assert second.requires_reconfirmation is False
    with ledger.connect() as connection:
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM product_issue_records
            WHERE issue_type='new_document_version_requires_reconfirmation'"""
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM manual_reviews
            WHERE action='new_document_version_requires_reconfirmation'"""
            ).fetchone()[0]
            == 1
        )
