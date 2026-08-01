from __future__ import annotations

from datetime import date
from pathlib import Path

from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.monitor_manual_review_service import (
    confirm_manual_field,
    preview_shared_certificate_impact,
    revoke_manual_field_confirmation,
)
from app.services.unified_ledger_service import UnifiedLedger


def _new_document_version(
    ledger: UnifiedLedger,
    *,
    suffix: str = "1",
    sha256: str = "a" * 64,
) -> tuple[str, str]:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT OR IGNORE INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-24', '2026-07-24')"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-24')"""
        )
        connection.execute(
            """INSERT OR IGNORE INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (?, 'BATCH-1', 'merged', ?, ?, ?, ?, ?, 1, '2026-07-24')""",
            (
                f"DOC-{suffix}",
                f"产品{suffix}.pdf",
                f"产品{suffix}",
                f"产品{suffix}",
                f"合并完成/产品{suffix}.pdf",
                sha256,
            ),
        )
    version_id = ledger.register_document_version(
        f"DOC-{suffix}",
        sha256=sha256,
        file_size=100,
        page_count=1,
    )
    product = ledger.register_product_bag_for_document_version(version_id)
    return product.product_id, version_id


def _new_shared_certificate_pair(
    ledger: UnifiedLedger,
) -> tuple[tuple[str, str, str], tuple[str, str, str]]:
    product_a, version_a = _new_document_version(
        ledger, suffix="A", sha256="a" * 64
    )
    product_b, version_b = _new_document_version(
        ledger, suffix="B", sha256="b" * 64
    )
    certificate_a = ledger.add_certificate_instance(
        version_a, certificate_type="business_license"
    )
    certificate_b = ledger.add_certificate_instance(
        version_b, certificate_type="business_license"
    )
    occurrence_a = ledger.link_certificate_to_product_slot(
        product_a,
        slot_type="business_license",
        certificate_id=certificate_a,
        is_current=True,
    )
    occurrence_b = ledger.link_certificate_to_product_slot(
        product_b,
        slot_type="business_license",
        certificate_id=certificate_b,
        is_current=True,
    )
    for certificate_id in (certificate_a, certificate_b):
        ledger.add_field_candidate(
            certificate_id,
            field_type="company_name",
            raw_value="原公司名称",
            normalized_value="原公司名称",
            decision_status="selected",
        )
    created = ledger.register_certificate_fingerprint(
        occurrence_a,
        certificate_number="91440000123456789X",
        company_name="原公司名称",
        content_sha256="1" * 64,
    )
    reused = ledger.register_certificate_fingerprint(
        occurrence_b,
        certificate_number="91440000123456789X",
        company_name="原公司名称",
        content_sha256="1" * 64,
    )
    assert reused.certificate_entity_id == created.certificate_entity_id
    return (
        (product_a, version_a, certificate_a),
        (product_b, version_b, certificate_b),
    )


def _selected_field_value(
    ledger: UnifiedLedger, certificate_id: str, field_type: str
) -> str | None:
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT normalized_value FROM field_candidates
            WHERE certificate_id=? AND field_type=? AND decision_status='selected'
            ORDER BY updated_at DESC, created_at DESC LIMIT 1""",
            (certificate_id, field_type),
        ).fetchone()
    return None if row is None else str(row["normalized_value"])


def test_shared_certificate_impact_lists_every_affected_product(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first, second = _new_shared_certificate_pair(ledger)

    impact = preview_shared_certificate_impact(
        ledger,
        product_id=first[0],
        document_version_id=first[1],
        certificate_id=first[2],
    )

    assert impact.is_shared is True
    assert {item.product_id for item in impact.products} == {first[0], second[0]}
    assert {item.certificate_id for item in impact.products} == {first[2], second[2]}


def test_manual_confirmation_defaults_to_current_product_for_shared_certificate(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first, second = _new_shared_certificate_pair(ledger)

    result = confirm_manual_field(
        ledger,
        product_id=first[0],
        document_version_id=first[1],
        certificate_id=first[2],
        field_type="company_name",
        value="当前产品更正名称",
        reviewer="管理员",
        reason="只更正当前产品",
        rule_version="rules-v3",
    )

    assert result.scope == "current_product"
    assert result.affected_product_ids == (first[0],)
    assert _selected_field_value(ledger, first[2], "company_name") == "当前产品更正名称"
    assert _selected_field_value(ledger, second[2], "company_name") == "原公司名称"


def test_shared_confirmation_rejects_incomplete_affected_product_list_without_writes(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first, second = _new_shared_certificate_pair(ledger)

    try:
        confirm_manual_field(
            ledger,
            product_id=first[0],
            document_version_id=first[1],
            certificate_id=first[2],
            field_type="company_name",
            value="共享更正名称",
            reviewer="管理员",
            reason="同步更正共享证件",
            rule_version="rules-v3",
            scope="shared_certificate",
            affected_product_ids=[first[0]],
        )
    except ValueError as exc:
        assert "受影响产品清单已变化" in str(exc)
    else:
        raise AssertionError("缺少受影响产品时必须拒绝全局修改")

    assert _selected_field_value(ledger, first[2], "company_name") == "原公司名称"
    assert _selected_field_value(ledger, second[2], "company_name") == "原公司名称"


def test_shared_confirmation_updates_all_confirmed_affected_products(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    first, second = _new_shared_certificate_pair(ledger)

    result = confirm_manual_field(
        ledger,
        product_id=first[0],
        document_version_id=first[1],
        certificate_id=first[2],
        field_type="company_name",
        value="共享更正名称",
        reviewer="管理员",
        reason="同步更正共享证件",
        rule_version="rules-v3",
        scope="shared_certificate",
        affected_product_ids=[first[0], second[0]],
    )

    assert result.scope == "shared_certificate"
    assert set(result.affected_product_ids) == {first[0], second[0]}
    assert _selected_field_value(ledger, first[2], "company_name") == "共享更正名称"
    assert _selected_field_value(ledger, second[2], "company_name") == "共享更正名称"


def _report_pages(report_date: str = "2025年07月25日") -> list[MonitorPageText]:
    text = f"检测报告\n签发日期 {report_date}\n委托单位 广州测试食品有限公司"
    return [
        MonitorPageText(
            page_number=1,
            text=text,
            source="ocr",
            evidences=(
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text=text,
                    source_version="rapidocr-1",
                    confidence=0.95,
                ),
            ),
        )
    ]


def test_manual_confirmation_selects_and_locks_field_with_audit(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_document_version(ledger)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=True,
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="2026-07-25",
        normalized_value="2026-07-25",
        decision_status="selected",
        rule_version="rules-v1",
    )

    result = confirm_manual_field(
        ledger,
        product_id=product_id,
        document_version_id=version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        value="2027-07-25",
        reviewer="管理员",
        reason="核对纸质原件",
        rule_version="rules-v2",
    )

    assert result.before_value == "2026-07-25"
    assert result.after_value == "2027-07-25"
    assert result.lock_status == "active"
    with ledger.connect() as connection:
        selected = connection.execute(
            """SELECT normalized_value, decision_status
            FROM field_candidates
            WHERE certificate_id=? AND field_type=? AND decision_status='selected'""",
            (certificate_id, "expiry_date"),
        ).fetchall()
        lock = connection.execute(
            """SELECT product_id, document_version_id, certificate_id, field_type,
                      candidate_id, lock_status, locked_by, lock_reason
            FROM manual_field_locks"""
        ).fetchone()
        review = connection.execute(
            """SELECT before_value, after_value, reviewer, reason
            FROM manual_reviews"""
        ).fetchone()
        certificate = connection.execute(
            "SELECT review_status FROM certificate_instances WHERE certificate_id=?",
            (certificate_id,),
        ).fetchone()

    assert [tuple(row) for row in selected] == [("2027-07-25", "selected")]
    assert tuple(lock) == (
        product_id,
        version_id,
        certificate_id,
        "expiry_date",
        result.candidate_id,
        "active",
        "管理员",
        "核对纸质原件",
    )
    assert tuple(review) == ("2026-07-25", "2027-07-25", "管理员", "核对纸质原件")
    assert certificate[0] == "manual_confirmed"


def test_manual_confirmation_can_be_revoked_with_audit_and_previous_value_restored(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_document_version(ledger)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=True,
    )
    original_candidate_id = ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="2026-07-25",
        normalized_value="2026-07-25",
        decision_status="selected",
        rule_version="rules-v1",
    )
    confirmed = confirm_manual_field(
        ledger,
        product_id=product_id,
        document_version_id=version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        value="2027-07-25",
        reviewer="管理员",
        reason="核对纸质原件",
        rule_version="rules-v2",
    )

    revoked = revoke_manual_field_confirmation(
        ledger,
        product_id=product_id,
        document_version_id=version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        reviewer="复核员",
        reason="确认时录入错误",
        rule_version="rules-v3",
    )

    assert revoked.lock_id == confirmed.lock_id
    assert revoked.before_value == "2027-07-25"
    assert revoked.after_value == "2026-07-25"
    assert revoked.lock_status == "released"
    with ledger.connect() as connection:
        selected = connection.execute(
            """SELECT candidate_id, normalized_value FROM field_candidates
            WHERE certificate_id=? AND field_type='expiry_date'
                  AND decision_status='selected'""",
            (certificate_id,),
        ).fetchall()
        lock = connection.execute(
            """SELECT lock_status, released_by, release_reason
            FROM manual_field_locks WHERE lock_id=?""",
            (confirmed.lock_id,),
        ).fetchone()
        reviews = connection.execute(
            """SELECT action, before_value, after_value, reviewer, reason
            FROM manual_reviews ORDER BY reviewed_at, rowid"""
        ).fetchall()

    assert [tuple(row) for row in selected] == [
        (original_candidate_id, "2026-07-25")
    ]
    assert tuple(lock) == ("released", "复核员", "确认时录入错误")
    assert [tuple(row) for row in reviews] == [
        ("correct", "2026-07-25", "2027-07-25", "管理员", "核对纸质原件"),
        ("revoke", "2027-07-25", "2026-07-25", "复核员", "确认时录入错误"),
    ]


def test_normal_rescan_preserves_manual_locked_field(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_document_version(ledger)
    first = persist_monitor_document_evidence(
        ledger,
        document_version_id=version_id,
        page_texts=_report_pages(),
        rule_version="rules-v1",
        today=date(2026, 7, 24),
    )
    certificate_id = first.certificate_ids[0]
    confirm_manual_field(
        ledger,
        product_id=product_id,
        document_version_id=version_id,
        certificate_id=certificate_id,
        field_type="expiry_date",
        value="2027-07-25",
        reviewer="管理员",
        reason="人工确认有效期",
        rule_version="rules-v2",
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=version_id,
        page_texts=_report_pages("2025年08月01日"),
        rule_version="rules-v3",
        today=date(2026, 7, 24),
    )

    with ledger.connect() as connection:
        selected = connection.execute(
            """SELECT normalized_value FROM field_candidates
            WHERE certificate_id=? AND field_type='expiry_date'
                  AND decision_status='selected'""",
            (certificate_id,),
        ).fetchall()
        automatic = connection.execute(
            """SELECT normalized_value, decision_status, rejection_reason
            FROM field_candidates
            WHERE certificate_id=? AND field_type='expiry_date'
                  AND normalized_value<>'2027-07-25'
            ORDER BY normalized_value""",
            (certificate_id,),
        ).fetchall()
        certificate = connection.execute(
            "SELECT review_status FROM certificate_instances WHERE certificate_id=?",
            (certificate_id,),
        ).fetchone()

    assert [row[0] for row in selected] == ["2027-07-25"]
    assert automatic
    assert all(row[1] != "selected" for row in automatic)
    assert any("人工确认" in str(row[2]) for row in automatic)
    assert certificate[0] == "manual_confirmed"


def test_manual_lock_is_bound_to_document_version(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, first_version_id = _new_document_version(ledger)
    first_certificate_id = ledger.add_certificate_instance(
        first_version_id,
        certificate_type="business_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="business_license",
        certificate_id=first_certificate_id,
        is_current=True,
    )
    confirm_manual_field(
        ledger,
        product_id=product_id,
        document_version_id=first_version_id,
        certificate_id=first_certificate_id,
        field_type="company_name",
        value="广州旧公司有限公司",
        reviewer="管理员",
        reason="人工确认",
        rule_version="rules-v1",
    )

    _, second_version_id = _new_document_version(ledger, sha256="b" * 64)
    second_certificate_id = ledger.add_certificate_instance(
        second_version_id,
        certificate_type="business_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="business_license",
        certificate_id=second_certificate_id,
        is_current=True,
    )

    with ledger.connect() as connection:
        inherited = connection.execute(
            """SELECT COUNT(*) FROM manual_field_locks
            WHERE document_version_id=? AND certificate_id=? AND lock_status='active'""",
            (second_version_id, second_certificate_id),
        ).fetchone()[0]
        second_status = connection.execute(
            "SELECT review_status FROM certificate_instances WHERE certificate_id=?",
            (second_certificate_id,),
        ).fetchone()[0]

    assert inherited == 0
    assert second_status == "pending_review"
