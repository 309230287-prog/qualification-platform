from __future__ import annotations

from pathlib import Path

from app.services.monitor_current_version_service import (
    confirm_current_certificate_version,
    refresh_current_certificate_version,
    revoke_current_certificate_version,
)
from app.services.unified_ledger_service import UnifiedLedger


def _new_bag(ledger: UnifiedLedger) -> tuple[str, str]:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-24', '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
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
        "DOC-1", sha256="a" * 64, file_size=100, page_count=4
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    return bag.product_id, version_id


def _report(
    ledger: UnifiedLedger,
    product_id: str,
    version_id: str,
    *,
    expiry_date: str,
    review_status: str = "auto_approved",
) -> str:
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
        recognition_status="recognized",
        review_status=review_status,
        validity_status="normal",
        usage_status="usable",
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value=expiry_date,
        normalized_value=expiry_date,
        decision_status="selected",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=certificate_id,
        is_current=False,
    )
    return certificate_id


def test_automatic_current_version_uses_latest_business_date(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    older = _report(
        ledger, product_id, version_id, expiry_date="2026-07-01"
    )
    newer = _report(
        ledger, product_id, version_id, expiry_date="2027-07-01"
    )

    result = refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v1",
    )

    assert result.certificate_id == newer
    assert result.selection_source == "automatic"
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT certificate_id, is_current, selection_status
            FROM product_certificate_occurrences
            WHERE product_id=? ORDER BY certificate_id""",
            (product_id,),
        ).fetchall()
    state = {row[0]: (row[1], row[2]) for row in rows}
    assert state[older] == (0, "history")
    assert state[newer] == (1, "selected")


def test_manual_current_version_lock_survives_automatic_refresh(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    older = _report(
        ledger, product_id, version_id, expiry_date="2026-07-01"
    )
    newer = _report(
        ledger, product_id, version_id, expiry_date="2027-07-01"
    )

    manual = confirm_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        certificate_id=older,
        reviewer="管理员",
        reason="客户指定使用旧版报告",
        rule_version="current-v1",
    )
    refreshed = refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v2",
    )

    assert manual.certificate_id == older
    assert refreshed.certificate_id == older
    assert refreshed.selection_source == "manual_lock"
    with ledger.connect() as connection:
        current = connection.execute(
            """SELECT certificate_id FROM product_certificate_occurrences
            WHERE product_id=? AND is_current=1""",
            (product_id,),
        ).fetchone()[0]
        lock = connection.execute(
            """SELECT certificate_id, lock_status, locked_by, lock_reason
            FROM manual_certificate_version_locks"""
        ).fetchone()
        reviews = connection.execute(
            """SELECT action, certificate_id, reviewer, reason
            FROM manual_reviews WHERE action='select_current_version'"""
        ).fetchall()
    assert current == older
    assert tuple(lock) == (older, "active", "管理员", "客户指定使用旧版报告")
    assert [tuple(row) for row in reviews] == [
        ("select_current_version", older, "管理员", "客户指定使用旧版报告")
    ]
    assert newer != older


def test_revoke_manual_current_version_restores_previous_selection(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    older = _report(
        ledger, product_id, version_id, expiry_date="2026-07-01"
    )
    newer = _report(
        ledger, product_id, version_id, expiry_date="2027-07-01"
    )
    refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v1",
    )
    confirm_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        certificate_id=older,
        reviewer="管理员",
        reason="误选旧版报告",
        rule_version="current-v2",
    )

    result = revoke_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        reviewer="复核主管",
        reason="恢复系统原选择",
        rule_version="current-v3",
    )

    assert result.certificate_id == newer
    assert result.selection_source == "restored_previous"
    with ledger.connect() as connection:
        current = connection.execute(
            """SELECT certificate_id FROM product_certificate_occurrences
            WHERE product_id=? AND is_current=1""",
            (product_id,),
        ).fetchone()[0]
        lock = connection.execute(
            """SELECT lock_status, released_by, release_reason
            FROM manual_certificate_version_locks"""
        ).fetchone()
        reviews = connection.execute(
            """SELECT action, before_value, after_value, reviewer, reason
            FROM manual_reviews
            WHERE field_type='current_certificate_version'
            ORDER BY rowid"""
        ).fetchall()

    assert current == newer
    assert tuple(lock) == ("released", "复核主管", "恢复系统原选择")
    assert [row["action"] for row in reviews] == [
        "select_current_version",
        "revoke_current_version",
    ]
    assert reviews[1]["after_value"] == newer


def test_revoke_latest_manual_selection_keeps_previous_manual_lock(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    oldest = _report(
        ledger, product_id, version_id, expiry_date="2026-07-01"
    )
    middle = _report(
        ledger, product_id, version_id, expiry_date="2027-07-01"
    )
    newest = _report(
        ledger, product_id, version_id, expiry_date="2028-07-01"
    )
    refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v1",
    )
    confirm_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        certificate_id=oldest,
        reviewer="管理员甲",
        reason="第一次人工选择",
        rule_version="current-v2",
    )
    confirm_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        certificate_id=middle,
        reviewer="管理员乙",
        reason="第二次人工选择",
        rule_version="current-v3",
    )

    first_revoke = revoke_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        reviewer="复核主管",
        reason="撤销第二次选择",
        rule_version="current-v4",
    )
    refreshed = refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v5",
    )

    assert first_revoke.certificate_id == oldest
    assert first_revoke.selection_source == "restored_manual_lock"
    assert refreshed.certificate_id == oldest
    assert refreshed.selection_source == "manual_lock"
    with ledger.connect() as connection:
        lock = connection.execute(
            """SELECT certificate_id, lock_status, locked_by, lock_reason
            FROM manual_certificate_version_locks"""
        ).fetchone()
    assert tuple(lock) == (oldest, "active", "管理员甲", "第一次人工选择")
    assert newest not in {oldest, middle}


def test_latest_business_date_wins_over_older_field_review_status(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    older = _report(
        ledger,
        product_id,
        version_id,
        expiry_date="2026-07-01",
        review_status="manual_confirmed",
    )
    newer = _report(
        ledger,
        product_id,
        version_id,
        expiry_date="2027-07-01",
        review_status="pending_review",
    )

    result = refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v1",
    )

    assert result.certificate_id == newer
    assert result.certificate_id != older


def test_confirm_failure_rolls_back_all_version_tables(
    tmp_path: Path, monkeypatch
) -> None:
    from app.services import monitor_current_version_service as version_service

    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id = _new_bag(ledger)
    older = _report(ledger, product_id, version_id, expiry_date="2026-07-01")
    newer = _report(ledger, product_id, version_id, expiry_date="2027-07-01")
    refresh_current_certificate_version(
        ledger,
        product_id=product_id,
        slot_type="inspection_report",
        rule_version="current-v1",
    )

    # 人工确认在写入锁与审计记录后、_apply_selection 时崩溃
    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(version_service, "_apply_selection", _boom)
    try:
        confirm_current_certificate_version(
            ledger,
            product_id=product_id,
            slot_type="inspection_report",
            certificate_id=older,
            reviewer="测试员",
            reason="人工指定旧版本",
            rule_version="current-v1",
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("confirm 应抛出模拟崩溃异常")

    with ledger.connect() as connection:
        locks = connection.execute(
            "SELECT lock_id FROM manual_certificate_version_locks WHERE product_id=?",
            (product_id,),
        ).fetchall()
        reviews = connection.execute(
            "SELECT COUNT(*) FROM manual_reviews WHERE action='select_current_version'"
        ).fetchone()[0]
        occurrences = {
            row[0]: (row[1], row[2])
            for row in connection.execute(
                """SELECT certificate_id, is_current, selection_status
                FROM product_certificate_occurrences WHERE product_id=?""",
                (product_id,),
            ).fetchall()
        }
        instances = {
            row[0]: row[1]
            for row in connection.execute(
                """SELECT certificate_id, is_current
                FROM certificate_instances WHERE certificate_id IN (?, ?)""",
                (older, newer),
            ).fetchall()
        }

    # 4 张表全部回滚到刷新结果：无锁、无审计、当前版本仍是最新证书
    assert locks == []
    assert reviews == 0
    assert occurrences[older] == (0, "history")
    assert occurrences[newer] == (1, "selected")
    assert instances[older] == 0
    assert instances[newer] == 1
