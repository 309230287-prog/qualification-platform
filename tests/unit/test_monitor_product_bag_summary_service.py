from __future__ import annotations

from pathlib import Path

import pytest

from app.services.monitor_manual_review_service import confirm_manual_field
from app.services.monitor_pending_page_review_service import (
    assign_pending_page_to_certificate,
    revoke_pending_page_assignment,
)
from app.services.monitor_product_bag_summary_service import fetch_product_bag_summary
from app.services.unified_ledger_service import UnifiedLedger


def _new_bag(ledger: UnifiedLedger) -> tuple[str, str, str]:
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
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (
                'DOC-1', 'BATCH-1', 'merged', '白菜.pdf', '白菜',
                '白菜', '合并完成/白菜.pdf', ?, 1, '2026-07-24'
            )""",
            ("a" * 64,),
        )
    version_id = ledger.register_document_version(
        "DOC-1",
        sha256="a" * 64,
        file_size=100,
        page_count=3,
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    return bag.product_id, bag.document_version_id, bag.document_id


def test_fetch_product_bag_summary_returns_slots_fields_and_issues(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="business_license",
        validity_status="long_term",
        usage_status="usable",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="business_license",
        certificate_id=certificate_id,
        is_current=True,
        selection_reason="测试",
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="company_name",
        raw_value="广州市测试食品有限公司",
        normalized_value="广州市测试食品有限公司",
        decision_status="selected",
        rule_version="company-v1",
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="长期",
        normalized_value="长期",
        decision_status="selected",
        rule_version="date-v1",
    )
    ledger.refresh_product_core_slot_issues(
        product_id,
        document_version_id=version_id,
        rule_version="monitor-rules-v4",
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    assert summary.product_name == "白菜"
    assert summary.document_version_id == version_id
    slots = {slot.slot_type: slot for slot in summary.slots}
    assert slots["business_license"].certificate_id == certificate_id
    assert slots["business_license"].company_name == "广州市测试食品有限公司"
    assert slots["business_license"].expiry_date == "长期"
    assert slots["other_materials"].slot_status == "missing"
    assert [issue.message for issue in summary.open_issues] == [
        "产品档案袋缺少食品生产许可证。",
        "产品档案袋缺少检测报告。",
    ]


def test_fetch_product_bag_summary_returns_none_for_unknown_product(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    ledger.ensure_schema()

    assert fetch_product_bag_summary(ledger, product_id="PROD-missing") is None


def test_fetch_product_bag_summary_returns_company_match_results(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    business_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="business_license",
    )
    food_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="food_production_license",
    )
    report_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
    )
    for slot_type, certificate_id in (
        ("business_license", business_id),
        ("food_production_license", food_id),
        ("inspection_report", report_id),
    ):
        ledger.link_certificate_to_product_slot(
            product_id,
            slot_type=slot_type,
            certificate_id=certificate_id,
            is_current=True,
        )
    ledger.add_field_candidate(
        business_id,
        field_type="company_name",
        raw_value="广州市测试食品有限公司",
        normalized_value="广州市测试食品有限公司",
        decision_status="selected",
    )
    ledger.add_field_candidate(
        food_id,
        field_type="company_name",
        raw_value="广州市测试食品有限公司",
        normalized_value="广州市测试食品有限公司",
        decision_status="selected",
    )
    ledger.add_field_candidate(
        report_id,
        field_type="company_name",
        raw_value="深圳市其他食品有限公司",
        normalized_value="深圳市其他食品有限公司",
        decision_status="selected",
    )
    ledger.refresh_product_company_match_results(product_id, rule_version="company-v1")

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    assert [(item.label, item.match_status, item.reason) for item in summary.company_matches] == [
        (
            "食品生产许可证公司名称",
            "matched",
            "营业执照公司名称与食品生产许可证公司名称一致。",
        ),
        (
            "检测报告公司名称",
            "mismatch",
            "营业执照公司名称与检测报告公司名称不一致。",
        ),
        (
            "食品经营许可证公司名称",
            "pending",
            "缺少营业执照公司名称或食品经营许可证公司名称，需人工确认。",
        ),
    ]


def test_summary_includes_special_fields_candidates_evidence_and_manual_lock(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    food_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="food_production_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="food_production_license",
        certificate_id=food_id,
        is_current=True,
    )
    extraction_id = ledger.add_page_extraction(
        version_id,
        page_number=2,
        source_type="ocr",
        source_version="paddle-v5",
        raw_text="许可证编号 SC123456 食品类别 调味品",
    )
    number_id = ledger.add_field_candidate(
        food_id,
        field_type="license_number",
        raw_value="SC123456",
        normalized_value="SC123456",
        decision_status="selected",
    )
    ledger.add_field_evidence(
        number_id,
        extraction_id=extraction_id,
        page_number=2,
        evidence_text="许可证编号 SC123456",
        confidence=0.96,
    )
    ledger.add_field_candidate(
        food_id,
        field_type="food_category",
        raw_value="调味品",
        normalized_value="调味品",
        decision_status="selected",
    )
    ledger.add_field_candidate(
        food_id,
        field_type="production_category",
        raw_value="调味品",
        normalized_value="调味品",
        decision_status="selected",
    )
    confirm_manual_field(
        ledger,
        product_id=product_id,
        document_version_id=version_id,
        certificate_id=food_id,
        field_type="licensed_scope",
        value="酱油、食醋",
        reviewer="管理员",
        reason="核对原件",
        rule_version="rules-v2",
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    slot = {item.slot_type: item for item in summary.slots}["food_production_license"]
    assert slot.license_number == "SC123456"
    assert slot.food_category == "调味品"
    assert slot.production_category == "调味品"
    assert slot.licensed_scope == "酱油、食醋"
    assert slot.manual_locked_fields == ("licensed_scope",)
    candidates = {item.field_type: item for item in slot.field_candidates}
    assert candidates["license_number"].evidences[0].page_number == 2
    assert candidates["license_number"].evidences[0].source_type == "ocr"
    assert candidates["licensed_scope"].manual_locked is True


def test_summary_distinguishes_current_and_historical_certificate_versions(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    old_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
        validity_status="expired",
    )
    new_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="inspection_report",
        validity_status="normal",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=old_id,
        is_current=True,
        selection_reason="历史报告",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=new_id,
        is_current=True,
        selection_reason="日期更新",
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    slot = {item.slot_type: item for item in summary.slots}["inspection_report"]
    assert slot.current_version is not None
    assert slot.current_version.certificate_id == new_id
    assert slot.current_version.selection_reason == "日期更新"
    assert [item.certificate_id for item in slot.historical_versions] == [old_id]


def test_summary_keeps_multiple_same_type_slots_separate(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    first_id = ledger.add_certificate_instance(version_id, certificate_type="inspection_report")
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="inspection_report",
        certificate_id=first_id,
        is_current=True,
    )
    second_slot_id = ledger.add_product_certificate_slot(
        product_id,
        slot_type="inspection_report",
        logical_key="report-2",
    )
    second_id = ledger.add_certificate_instance(version_id, certificate_type="inspection_report")
    with pytest.raises(ValueError, match="不唯一"):
        ledger.link_certificate_to_product_slot(
            product_id,
            slot_type="inspection_report",
            certificate_id=second_id,
            is_current=True,
        )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_id=second_slot_id,
        certificate_id=second_id,
        is_current=True,
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    report_slots = [slot for slot in summary.slots if slot.slot_type == "inspection_report"]
    assert len(report_slots) == 2
    assert [slot.certificate_id for slot in report_slots] == [first_id, second_id]
    assert [slot.current_version.certificate_id for slot in report_slots] == [
        first_id,
        second_id,
    ]
    assert all(slot.historical_versions == () for slot in report_slots)


def test_summary_lists_pending_page_region_without_hiding_other_regions(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at, lifecycle_status
            ) VALUES ('RULE-1', 'monitor', 'v1', ?, 1, '2026-07-26', 'validated')""",
            ("a" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-1', 'RULE-1', 'rule_replay', 'running', ?, ?,
                      '2026-07-26', '2026-07-26')""",
            ("b" * 64, "c" * 64),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-OLD', 'RULE-1', 'rule_replay', 'running', ?, ?,
                      '2026-07-25', '2026-07-25')""",
            ("d" * 64, "e" * 64),
        )
    old_region_id = ledger.add_page_region(
        "RUN-OLD",
        version_id,
        page_number=3,
        region_order=1,
        bounding_box_json="[[0,0],[50,0],[50,50],[0,50]]",
        classification_status="pending",
    )
    ledger.add_unclassified_page(
        "RUN-OLD",
        product_id,
        version_id,
        page_number=3,
        page_region_id=old_region_id,
        pending_reason="历史运行待确认",
    )
    ledger.add_page_region(
        "RUN-1",
        version_id,
        page_number=2,
        region_order=1,
        bounding_box_json="[[0,0],[100,0],[100,100],[0,100]]",
        certificate_type="business_license",
        classification_status="automatic",
    )
    pending_region_id = ledger.add_page_region(
        "RUN-1",
        version_id,
        page_number=2,
        region_order=2,
        bounding_box_json="[[100,0],[200,0],[200,100],[100,100]]",
        classification_status="pending",
    )
    ledger.add_unclassified_page(
        "RUN-1",
        product_id,
        version_id,
        page_number=2,
        page_region_id=pending_region_id,
        pending_reason="同页第二份资料类型不明确",
    )
    ledger.set_processing_run_status("RUN-OLD", "candidate")
    ledger.set_processing_run_status("RUN-1", "candidate")

    summary = fetch_product_bag_summary(ledger, product_id=product_id)

    assert summary is not None
    assert len(summary.pending_pages) == 1
    pending = summary.pending_pages[0]
    assert pending.page_number == 2
    assert pending.page_region_id == pending_region_id
    assert pending.pending_reason == "同页第二份资料类型不明确"
    assert pending.bounding_box_json == "[[100,0],[200,0],[200,100],[100,100]]"
    with ledger.connect() as connection:
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM page_regions
            WHERE processing_run_id='RUN-1' AND page_number=2"""
            ).fetchone()[0]
            == 2
        )


def test_assign_pending_region_to_current_product_certificate_with_audit(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    product_id, version_id, _document_id = _new_bag(ledger)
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
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at
            ) VALUES ('RULE-ASSIGN', 'monitor', 'v1', ?, 1, '2026-07-26')""",
            ("a" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-ASSIGN', 'RULE-ASSIGN', 'rule_replay', 'running',
                      ?, ?, '2026-07-26', '2026-07-26')""",
            ("b" * 64, "c" * 64),
        )
    region_id = ledger.add_page_region(
        "RUN-ASSIGN",
        version_id,
        page_number=2,
        region_order=1,
        bounding_box_json="[[10,20],[110,20],[110,120],[10,120]]",
        classification_status="pending",
    )
    ledger.add_unclassified_page(
        "RUN-ASSIGN",
        product_id,
        version_id,
        page_number=2,
        page_region_id=region_id,
        pending_reason="报告日期页类型待确认",
    )
    ledger.set_processing_run_status("RUN-ASSIGN", "candidate")

    result = assign_pending_page_to_certificate(
        ledger,
        product_id=product_id,
        processing_run_id="RUN-ASSIGN",
        document_version_id=version_id,
        page_number=2,
        page_region_id=region_id,
        certificate_id=certificate_id,
        reviewer="管理员",
        reason="核对后确认是检测报告日期页",
        rule_version="rules-v2",
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)
    assert result.review_status == "assigned"
    assert summary is not None and summary.pending_pages == ()
    assert len(summary.assigned_pages) == 1
    assert summary.assigned_pages[0].assignment_review_id == result.review_id
    assert summary.assigned_pages[0].segment_id == result.segment_id
    assert summary.assigned_pages[0].certificate_id == certificate_id
    with ledger.connect() as connection:
        segment = connection.execute(
            """SELECT certificate_id, page_number, region_json, assignment_status
            FROM certificate_page_segments WHERE segment_id=?""",
            (result.segment_id,),
        ).fetchone()
        region = connection.execute(
            """SELECT certificate_type, classification_status
            FROM page_regions WHERE page_region_id=?""",
            (region_id,),
        ).fetchone()
        review = connection.execute(
            """SELECT action, before_value, after_value, reason, reviewer
            FROM manual_reviews WHERE review_id=?""",
            (result.review_id,),
        ).fetchone()

    assert tuple(segment) == (
        certificate_id,
        2,
        "[[10,20],[110,20],[110,120],[10,120]]",
        "manual_assigned",
    )
    assert tuple(region) == (None, "pending")
    assert tuple(review) == (
        "assign_page",
        "报告日期页类型待确认",
        certificate_id,
        "核对后确认是检测报告日期页",
        "管理员",
    )

    revoked = revoke_pending_page_assignment(
        ledger,
        product_id=product_id,
        assignment_review_id=result.review_id,
        reviewer="复核主管",
        reason="页面归错证件",
        rule_version="rules-v3",
    )

    summary = fetch_product_bag_summary(ledger, product_id=product_id)
    assert revoked.review_status == "pending"
    assert summary is not None and len(summary.pending_pages) == 1
    assert summary.pending_pages[0].page_region_id == region_id
    assert summary.assigned_pages == ()
    with ledger.connect() as connection:
        segment = connection.execute(
            "SELECT assignment_status FROM certificate_page_segments WHERE segment_id=?",
            (result.segment_id,),
        ).fetchone()
        reviews = connection.execute(
            """SELECT action, before_value, after_value, reason, reviewer
            FROM manual_reviews
            WHERE review_id IN (?, ?)
            ORDER BY reviewed_at, action""",
            (result.review_id, revoked.review_id),
        ).fetchall()

    assert segment["assignment_status"] == "manual_assignment_revoked"
    assert [row["action"] for row in reviews] == ["assign_page", "revoke_page_assignment"]
    revoke_review = next(row for row in reviews if row["action"] == "revoke_page_assignment")
    assert tuple(revoke_review) == (
        "revoke_page_assignment",
        result.review_id,
        result.unclassified_page_id,
        "页面归错证件",
        "复核主管",
    )
