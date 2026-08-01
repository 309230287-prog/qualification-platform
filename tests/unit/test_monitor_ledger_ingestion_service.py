from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.unified_ledger_service import UnifiedLedger


def _new_document_version(ledger: UnifiedLedger) -> str:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-22', '2026-07-22')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
            ) VALUES ('BATCH-1', 'local', '测试批次', 'merged', 1, '2026-07-22')"""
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
    return ledger.register_document_version(
        "DOC-1",
        sha256="a" * 64,
        file_size=100,
        page_count=2,
    )


def _inspection_report_pages() -> list[MonitorPageText]:
    return [
        MonitorPageText(
            page_number=1,
            text="检测报告\n报告签发日期 2025年07月25日",
            source="mixed",
            evidences=(
                MonitorTextEvidence(
                    source_type="pdf_text",
                    raw_text="检测报告",
                    source_version="pypdf-5",
                ),
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text="报告签发日期 2025年07月25日",
                    source_version="rapidocr-1",
                    confidence=0.91,
                ),
                MonitorTextEvidence(
                    source_type="enhanced_ocr",
                    raw_text="报告签发日期 2025年07月25日",
                    source_version="rapidocr-1",
                    preprocessing_profile="orientation_or_keyword_crop",
                    confidence=0.97,
                ),
            ),
        ),
        MonitorPageText(
            page_number=2,
            text="检验结果合格",
            source="ocr",
            evidences=(
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text="检验结果合格",
                    source_version="rapidocr-1",
                ),
            ),
        ),
    ]


def test_persists_each_page_text_source_and_certificate_segments(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    result = persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=_inspection_report_pages(),
        rule_version="monitor-rules-v2",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        extractions = connection.execute(
            """SELECT page_number, source_type, source_version,
                      preprocessing_profile, raw_text, confidence
            FROM page_extractions ORDER BY page_number, source_type"""
        ).fetchall()
        certificates = connection.execute(
            """SELECT certificate_id, sequence, certificate_type, recognition_status,
                      validity_status, rule_version
            FROM certificate_instances ORDER BY sequence"""
        ).fetchall()
        segments = connection.execute(
            """SELECT certificate_id, page_number, segment_order, assignment_status
            FROM certificate_page_segments ORDER BY page_number"""
        ).fetchall()

    assert result.extraction_count == 4
    assert result.certificate_count == 1
    assert [tuple(row) for row in extractions] == [
        (
            1,
            "enhanced_ocr",
            "rapidocr-1",
            "orientation_or_keyword_crop",
            "报告签发日期 2025年07月25日",
            0.97,
        ),
        (1, "ocr", "rapidocr-1", "default", "报告签发日期 2025年07月25日", 0.91),
        (1, "pdf_text", "pypdf-5", "default", "检测报告", None),
        (2, "ocr", "rapidocr-1", "default", "检验结果合格", None),
    ]
    certificate_id = str(certificates[0][0])
    assert tuple(certificates[0][1:]) == (
        1,
        "inspection_report",
        "recognized",
        "warning",
        "monitor-rules-v2",
    )
    assert [tuple(row) for row in segments] == [
        (certificate_id, 1, 1, "assigned"),
        (certificate_id, 2, 2, "assigned"),
    ]


def test_certificate_identity_is_stable_when_input_pages_arrive_out_of_order(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    ordered_pages = [
        MonitorPageText(
            page_number=1,
            text="营业执照\n统一社会信用代码 914401010000000000",
        ),
        MonitorPageText(
            page_number=2,
            text="检测报告\n报告编号 BG20260001\n报告签发日期 2025年07月25日",
        ),
    ]

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[ordered_pages[1], ordered_pages[0]],
        rule_version="monitor-rules-v20-a",
        today=date(2026, 7, 22),
    )
    with ledger.connect() as connection:
        first_rows = connection.execute(
            """SELECT certificate_id, certificate_type, sequence
               FROM certificate_instances
               WHERE document_version_id=?
               ORDER BY certificate_type""",
            (document_version_id,),
        ).fetchall()

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=ordered_pages,
        rule_version="monitor-rules-v20-b",
        today=date(2026, 7, 22),
    )
    with ledger.connect() as connection:
        second_rows = connection.execute(
            """SELECT certificate_id, certificate_type, sequence
               FROM certificate_instances
               WHERE document_version_id=?
               ORDER BY certificate_type""",
            (document_version_id,),
        ).fetchall()

    assert [tuple(row) for row in first_rows] == [tuple(row) for row in second_rows]


def test_certificate_identity_is_stable_when_same_page_multi_cert_blocks_reorder(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    block_a = "营业执照\n统一社会信用代码 914401010000000000"
    block_b = "检测报告\n报告编号 BG20260001\n报告签发日期 2025年07月25日"

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=f"{block_b}\n\n{block_a}",
            )
        ],
        rule_version="monitor-rules-v20-c",
        today=date(2026, 7, 22),
    )
    with ledger.connect() as connection:
        first_rows = connection.execute(
            """SELECT certificate_id, certificate_type
               FROM certificate_instances
               WHERE document_version_id=?
               ORDER BY certificate_type""",
            (document_version_id,),
        ).fetchall()

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=f"{block_a}\n\n{block_b}",
            )
        ],
        rule_version="monitor-rules-v20-d",
        today=date(2026, 7, 22),
    )
    with ledger.connect() as connection:
        second_rows = connection.execute(
            """SELECT certificate_id, certificate_type
               FROM certificate_instances
               WHERE document_version_id=?
               ORDER BY certificate_type""",
            (document_version_id,),
        ).fetchall()

    assert [tuple(row) for row in first_rows] == [tuple(row) for row in second_rows]


def test_persists_all_pages_for_merged_production_category_evidence(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=(
                    "食品生产许可证\n生产者名称 广州示例食品有限公司\n"
                    "许可证编号 SC12345678901234"
                ),
            ),
            MonitorPageText(
                page_number=2,
                text=(
                    "食品生产许可品种明细表\n食品、食品添加剂类别\n"
                    "类别编号\n类别名称\n品种明细\n"
                    "1\n粮食加工品\n0104\n其他粮食加工品\n玉米粉"
                ),
            ),
            MonitorPageText(
                page_number=3,
                text=(
                    "食品生产许可品种明细表\n食品、食品添加剂类别\n"
                    "类别编号\n类别名称\n品种明细\n"
                    "2\n调味品\n0305\n调味料\n复合调味粉"
                ),
            ),
        ],
        rule_version="monitor-rules-v5",
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """
            SELECT f.normalized_value, f.decision_status, e.page_number
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            WHERE f.field_type='production_category'
            ORDER BY e.page_number
            """
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        ("粮食加工品；调味品", "selected", 2),
        ("粮食加工品；调味品", "selected", 3),
    ]


def test_links_whitespace_normalized_date_to_original_ocr_evidence(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    raw_text = (
        "食品生产许可证\n生产者名称：广州示例食品有限公司\n"
        "许可证编号：SC12345678901234\n有效日期至：\n2030年09月29日"
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=raw_text,
                source="ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text=raw_text,
                        source_version="PP-OCRv5_mobile",
                        preprocessing_profile="original",
                    ),
                ),
            )
        ],
        rule_version="monitor-rules-v19",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT f.normalized_value, e.page_number, x.raw_text
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            JOIN page_extractions x ON x.extraction_id=e.extraction_id
            WHERE f.field_type='expiry_date' AND f.decision_status='selected'"""
        ).fetchone()

    assert tuple(row) == ("2030-09-29", 1, raw_text)


def test_links_fragmented_business_name_to_original_ocr_evidence(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    raw_text = (
        "营业执照\n统一社会信用代码91440300MA5FBP3W9C\n"
        "名类住\n称\n深圳市裕元兴商\n型\n有限责任公司\n所\n"
        "法定代表人 林大泽\n成立日期2018年10月15日"
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[MonitorPageText(page_number=1, text=raw_text, source="ocr")],
        rule_version="monitor-rules-v19",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT f.normalized_value, e.page_number, x.raw_text
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            JOIN page_extractions x ON x.extraction_id=e.extraction_id
            WHERE f.field_type='company_name' AND f.decision_status='selected'"""
        ).fetchone()

    assert tuple(row) == ("深圳市裕元兴商有限责任公司", 1, raw_text)


def test_links_vertical_food_table_category_to_original_ocr_evidence(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    raw_text = (
        "食品生产许可证\n生产者名称：广州示例食品有限公司\n"
        "许可证编号：SC12345678901234\n食品生产许可品种明细表\n"
        "食品、食品添加剂类别\n类别编号\n类别名称\n品种明细\n"
        "1\n速冻食品\n1102\n速冻调制食品\n菜肴制品\n"
        "2\n水产制品\n2204\n冷冻水产制品\n冻煮制品"
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[MonitorPageText(page_number=1, text=raw_text, source="ocr")],
        rule_version="monitor-rules-v19",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT f.normalized_value, e.page_number, x.raw_text
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            JOIN page_extractions x ON x.extraction_id=e.extraction_id
            WHERE f.field_type='production_category'
              AND f.decision_status='selected'"""
        ).fetchone()

    assert tuple(row) == ("速冻食品；水产制品", 1, raw_text)


def test_table_category_uses_the_correct_orientation_evidence(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    corrected_text = (
        "食品生产许可证\n食品生产许可品种明细表\n"
        "食品、食品添加剂类别\n类别编号\n类别名称\n品种明细\n"
        "1\n速冻食品\n1102\n速冻调制食品\n菜肴制品"
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=corrected_text,
                source="mixed",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="乱码但有编号1102",
                        source_version="PP-OCRv5_mobile",
                        preprocessing_profile="original",
                    ),
                    MonitorTextEvidence(
                        source_type="enhanced_ocr",
                        raw_text=corrected_text,
                        source_version="PP-OCRv5_mobile",
                        preprocessing_profile="orientation_90_clockwise",
                    ),
                ),
            )
        ],
        rule_version="monitor-rules-v19",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT f.normalized_value, e.source_type,
                      x.preprocessing_profile
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            JOIN page_extractions x ON x.extraction_id=e.extraction_id
            WHERE f.field_type='production_category'
              AND f.decision_status='selected'"""
        ).fetchone()

    assert tuple(row) == (
        "速冻食品",
        "enhanced_ocr",
        "orientation_90_clockwise",
    )


def test_merged_table_category_can_link_different_sources_per_page(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    first = (
        "食品生产许可证\n食品生产许可品种明细表\n"
        "食品、食品添加剂类别\n类别编号\n类别名称\n品种明细\n"
        "1\n速冻食品\n1102\n速冻调制食品\n菜肴制品"
    )
    second = (
        "食品生产许可品种明细表\n食品、食品添加剂类别\n"
        "类别编号\n类别名称\n品种明细\n"
        "2\n水产制品\n2204\n冷冻水产制品\n冻煮制品"
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(page_number=1, text=first, source="ocr"),
            MonitorPageText(
                page_number=2,
                text=second,
                source="mixed",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="旋转前乱码2204",
                        source_version="legacy",
                    ),
                    MonitorTextEvidence(
                        source_type="enhanced_ocr",
                        raw_text=second,
                        source_version="PP-OCRv5_mobile",
                        preprocessing_profile="orientation_90_clockwise",
                    ),
                ),
            ),
        ],
        rule_version="monitor-rules-v19",
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT e.page_number, e.source_type
            FROM field_candidates f
            JOIN field_evidences e ON e.candidate_id=f.candidate_id
            WHERE f.field_type='production_category'
              AND f.decision_status='selected'
            ORDER BY e.page_number"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (1, "ocr"),
        (2, "enhanced_ocr"),
    ]


def test_persists_ocr_runtime_error_for_empty_evidence(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="",
                        source_version="PP-OCRv5_mobile",
                        error_message="OCR运行依赖加载失败",
                        layout_json='[{"text":"失败页","box":[[1,2],[3,4]]}]',
                    ),
                ),
            )
        ],
        rule_version="monitor-rules-v4",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT raw_text, error_message, layout_json FROM page_extractions"
        ).fetchone()

    assert tuple(row) == (
        "",
        "OCR运行依赖加载失败",
        '[{"text":"失败页","box":[[1,2],[3,4]]}]',
    )


def test_links_recognized_certificates_to_product_bag_slots(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n报告签发日期 2025年07月25日",
            ),
            MonitorPageText(
                page_number=4,
                text="授权书\n授权经销本产品",
            ),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT s.slot_type, s.slot_status, c.certificate_type,
                      o.selection_reason
            FROM product_certificate_slots s
            LEFT JOIN product_certificate_occurrences o
                ON o.slot_id=s.slot_id AND o.is_current=1
            LEFT JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE s.product_id=?
            ORDER BY s.slot_order""",
            (bag.product_id,),
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (
            "business_license",
            "present",
            "business_license",
            "自动识别为营业执照。",
        ),
        (
            "food_production_license",
            "present",
            "food_production_license",
            "自动识别为食品生产许可证。",
        ),
        (
            "food_operation_license",
            "missing",
            None,
            None,
        ),
        (
            "food_related",
            "missing",
            None,
            None,
        ),
        (
            "inspection_report",
            "present",
            "inspection_report",
            "自动识别为检测报告。",
        ),
        (
            "other_materials",
            "present",
            "authorization",
            "自动识别为其他资料。",
        ),
    ]


def test_unknown_pages_create_review_issue_instead_of_filling_other_slot(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(page_number=1, text="营业执照\n名称 广州市测试食品有限公司"),
            MonitorPageText(page_number=2, text="食品生产许可证\n有效期至 2028年06月30日"),
            MonitorPageText(page_number=3, text="检测报告\n报告签发日期 2025年07月25日"),
            MonitorPageText(page_number=4, text="扫描不清晰 需人工确认"),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        other_slot = connection.execute(
            """SELECT slot_status, current_occurrence_id
            FROM product_certificate_slots
            WHERE product_id=? AND slot_type='other_materials'""",
            (bag.product_id,),
        ).fetchone()
        issues = connection.execute(
            """SELECT issue_type, issue_status, severity, message
            FROM product_issue_records
            WHERE product_id=?
            ORDER BY issue_type""",
            (bag.product_id,),
        ).fetchall()

    assert tuple(other_slot) == ("missing", None)
    assert [tuple(row) for row in issues] == [
        (
            "certificate_type_confirmation_required",
            "open",
            "warning",
            "第4页证件类型无法自动确认，需要人工检查。",
        )
    ]


def test_missing_core_certificate_slots_create_issues_but_other_materials_do_not(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="食品生产许可证\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=2,
                text="检测报告\n报告签发日期 2025年07月25日",
            ),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        issues = connection.execute(
            """SELECT issue_type, issue_status, severity, message
            FROM product_issue_records
            WHERE product_id=?
            ORDER BY message""",
            (bag.product_id,),
        ).fetchall()

    assert [tuple(row) for row in issues] == [
        (
            "core_certificate_missing",
            "open",
            "warning",
            "产品档案袋缺少营业执照。",
        )
    ]


def test_missing_core_certificate_issue_is_resolved_after_certificate_is_found(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(page_number=1, text="食品生产许可证\n有效期至 2028年06月30日"),
            MonitorPageText(page_number=2, text="检测报告\n报告签发日期 2025年07月25日"),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )
    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(page_number=1, text="营业执照\n名称 广州市测试食品有限公司"),
            MonitorPageText(page_number=2, text="食品生产许可证\n有效期至 2028年06月30日"),
            MonitorPageText(page_number=3, text="检测报告\n报告签发日期 2025年07月25日"),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        issues = connection.execute(
            """SELECT issue_status, resolved_at
            FROM product_issue_records
            WHERE product_id=? AND issue_type='core_certificate_missing'""",
            (bag.product_id,),
        ).fetchall()

    assert [(row["issue_status"], row["resolved_at"] is not None) for row in issues] == [
        ("resolved", True)
    ]


def test_persistence_is_idempotent_for_same_document_version(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    pages = _inspection_report_pages()

    first = persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=pages,
        rule_version="monitor-rules-v2",
        today=date(2026, 7, 22),
    )
    repeated = persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=pages,
        rule_version="monitor-rules-v2",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "page_extractions",
                "certificate_instances",
                "certificate_page_segments",
                "field_candidates",
                "field_evidences",
            )
        }

    assert repeated == first
    assert counts == {
        "page_extractions": 4,
        "certificate_instances": 1,
        "certificate_page_segments": 2,
        "field_candidates": 2,
        "field_evidences": 4,
    }


def test_reprocessing_retires_machine_results_missing_from_new_classification(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    ledger.register_product_bag_for_document_version(document_version_id)
    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n报告签发日期 2025年07月25日",
            ),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司",
            ),
            MonitorPageText(
                page_number=2,
                text="检测报告\n报告签发日期 2026年07月25日",
            ),
        ],
        rule_version="monitor-rules-v5",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        active_certificates = connection.execute(
            """SELECT certificate_type FROM certificate_instances
            WHERE document_version_id=? AND processing_status='completed'
            ORDER BY sequence""",
            (document_version_id,),
        ).fetchall()
        active_segments = connection.execute(
            """SELECT s.page_number
            FROM certificate_page_segments s
            JOIN certificate_instances c ON c.certificate_id=s.certificate_id
            WHERE c.document_version_id=? AND c.processing_status='completed'
                  AND s.assignment_status IN ('assigned', 'manual_assigned')
            ORDER BY s.page_number""",
            (document_version_id,),
        ).fetchall()
        stale_selected = connection.execute(
            """SELECT COUNT(*) FROM field_candidates f
            JOIN certificate_instances c ON c.certificate_id=f.certificate_id
            WHERE c.document_version_id=? AND c.processing_status='completed'
                  AND f.decision_status='selected' AND f.rule_version<>?""",
            (document_version_id, "monitor-rules-v5"),
        ).fetchone()[0]

    assert [row["certificate_type"] for row in active_certificates] == [
        "business_license",
        "inspection_report",
    ]
    assert [row["page_number"] for row in active_segments] == [1, 2]
    assert stale_selected == 0


def test_date_candidates_link_to_the_specific_matching_extractions(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=_inspection_report_pages(),
        rule_version="monitor-rules-v2",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        candidates = connection.execute(
            """SELECT candidate_id, field_type, normalized_value, decision_status
            FROM field_candidates ORDER BY field_type"""
        ).fetchall()
        evidences = connection.execute(
            """SELECT candidate_id, extraction_id, source_type, evidence_text
            FROM field_evidences ORDER BY candidate_id, source_type"""
        ).fetchall()

    assert [(row[1], row[2], row[3]) for row in candidates] == [
        ("expiry_date", "2026-07-25", "selected"),
        ("key_date", "2025-07-25", "selected"),
    ]
    assert len(evidences) == 4
    assert {str(row[2]) for row in evidences} == {"ocr", "enhanced_ocr"}
    assert all(row[1] is not None for row in evidences)
    assert all("2025年07月25日" in str(row[3]) for row in evidences)


def test_persists_all_date_candidates_with_decisions_and_exact_sources(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    pages = [
        MonitorPageText(
            page_number=1,
            source="mixed",
            text=(
                "检测报告\n"
                "报告签发日期 2025年07月25日\n"
                "报告日期 2025年07月20日\n"
                "打印日期 2025年07月30日"
            ),
            evidences=(
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text=(
                        "报告签发日期 2025年07月25日\n"
                        "报告日期 2025年07月20日\n"
                        "打印日期 2025年07月30日"
                    ),
                    source_version="rapidocr-1",
                    confidence=0.91,
                ),
                MonitorTextEvidence(
                    source_type="enhanced_ocr",
                    raw_text="报告签发日期 2025年07月26日",
                    source_version="rapidocr-1",
                    preprocessing_profile="keyword_crop",
                    confidence=0.74,
                ),
            ),
        )
    ]

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=pages,
        rule_version="monitor-rules-v3",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        candidates = connection.execute(
            """SELECT candidate_id, field_type, raw_value, normalized_value,
                      decision_status, rejection_reason, rule_version
            FROM field_candidates ORDER BY field_type, normalized_value"""
        ).fetchall()
        evidence_rows = connection.execute(
            """SELECT c.field_type, c.normalized_value, e.source_type,
                      e.page_number, e.evidence_text
            FROM field_evidences e
            JOIN field_candidates c ON c.candidate_id=e.candidate_id
            ORDER BY c.field_type, c.normalized_value"""
        ).fetchall()

    assert [tuple(row[1:]) for row in candidates] == [
        (
            "expiry_date",
            "2025年07月25日",
            "2026-07-25",
            "selected",
            None,
            "monitor-rules-v3",
        ),
        (
            "key_date",
            "2025年07月20日",
            "2025-07-20",
            "rejected",
            "已有更高优先级的签发日期。",
            "monitor-rules-v3",
        ),
        (
            "key_date",
            "2025年07月25日",
            "2025-07-25",
            "selected",
            None,
            "monitor-rules-v3",
        ),
        (
            "key_date",
            "2025年07月26日",
            "2025-07-26",
            "pending",
            "同优先级日期与当前采用值冲突，需人工确认。",
            "monitor-rules-v3",
        ),
        (
            "key_date",
            "2025年07月30日",
            "2025-07-30",
            "rejected",
            "打印日期不能作为检测报告有效期起算日。",
            "monitor-rules-v3",
        ),
    ]
    assert [tuple(row) for row in evidence_rows] == [
        ("expiry_date", "2026-07-25", "ocr", 1, "报告签发日期 2025年07月25日"),
        ("key_date", "2025-07-20", "ocr", 1, "报告日期 2025年07月20日"),
        ("key_date", "2025-07-25", "ocr", 1, "报告签发日期 2025年07月25日"),
        (
            "key_date",
            "2025-07-26",
            "enhanced_ocr",
            1,
            "报告签发日期 2025年07月26日",
        ),
        ("key_date", "2025-07-30", "ocr", 1, "打印日期 2025年07月30日"),
    ]


def test_persists_company_name_candidates_for_three_core_certificates(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 广州市测试食品有限公司\n报告签发日期 2025年07月25日",
            ),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT c.certificate_type, f.field_type, f.raw_value,
                      f.normalized_value, f.decision_status
            FROM field_candidates f
            JOIN certificate_instances c ON c.certificate_id=f.certificate_id
            WHERE f.field_type='company_name'
            ORDER BY c.sequence"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (
            "business_license",
            "company_name",
            "广州市测试食品有限公司",
            "广州市测试食品有限公司",
            "selected",
        ),
        (
            "food_production_license",
            "company_name",
            "广州市测试食品有限公司",
            "广州市测试食品有限公司",
            "selected",
        ),
        (
            "inspection_report",
            "company_name",
            "广州市测试食品有限公司",
            "广州市测试食品有限公司",
            "selected",
        ),
    ]


def test_reprocessing_missing_company_name_keeps_prior_selected_value(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            )
        ],
        rule_version="monitor-rules-v4",
    )
    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[MonitorPageText(page_number=1, text="营业执照\n营业期限 长期")],
        rule_version="monitor-rules-v5",
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT normalized_value, decision_status
            FROM field_candidates f
            JOIN certificate_instances c ON c.certificate_id=f.certificate_id
            WHERE c.certificate_type='business_license'
                  AND f.field_type='company_name'
            ORDER BY f.updated_at DESC
            LIMIT 1"""
        ).fetchone()

    assert tuple(row) == ("广州市测试食品有限公司", "selected")


def test_persists_company_match_results_between_core_certificates(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(page_number=1, text="营业执照\n名称 广州市测试食品有限公司"),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 深圳市其他食品有限公司\n报告签发日期 2025年07月25日",
            ),
        ],
        rule_version="monitor-rules-v4",
        today=date(2026, 7, 22),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT report_company_label, match_status, reason
            FROM company_match_results
            WHERE product_id=?
            ORDER BY report_company_label""",
            (bag.product_id,),
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (
            "检测报告公司名称",
            "mismatch",
            "营业执照公司名称与检测报告委托单位不一致。",
        ),
        (
            "食品生产许可证公司名称",
            "matched",
            "营业执照公司名称与食品生产许可证公司名称一致。",
        ),
        (
            "食品经营许可证公司名称",
            "pending",
            "缺少营业执照公司名称或食品经营许可证公司名称，需人工确认。",
        ),
    ]


def test_company_match_uses_report_party_role_instead_of_row_order(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    bag = ledger.register_product_bag_for_document_version(document_version_id)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州采购有限公司",
            ),
            MonitorPageText(
                page_number=2,
                text=(
                    "检测报告\n"
                    "生产单位 佛山生产有限公司\n"
                    "委托单位 广州采购有限公司\n"
                    "报告签发日期 2025年07月25日"
                ),
            ),
        ],
        rule_version="monitor-rules-v18",
        today=date(2026, 7, 26),
    )

    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT match_status, reason
               FROM company_match_results
               WHERE product_id=? AND report_company_label='检测报告公司名称'""",
            (bag.product_id,),
        ).fetchone()

    assert tuple(row) == (
        "matched",
        "营业执照公司名称与检测报告委托单位一致。",
    )



def test_persists_food_and_report_special_field_candidates(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    pages = [
        MonitorPageText(
            page_number=1,
            text=(
                "食品生产许可证\n"
                "生产者名称：广州示例食品有限公司\n"
                "许可证编号：SC12345678901234\n"
                "食品类别：调味品\n"
                "许可范围：食醋、酱油\n"
                "有效期至：2027-07-24"
            ),
        ),
        MonitorPageText(
            page_number=2,
            text=(
                "检测报告\n"
                "报告编号：GZJC-2026-0018\n"
                "样品名称：大白菜\n"
                "签发日期：2026-07-20"
            ),
        ),
    ]

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=pages,
        rule_version="monitor-rules-v17",
        today=date(2026, 7, 24),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT c.certificate_type, f.field_type, f.normalized_value,
                      f.decision_status
               FROM field_candidates f
               JOIN certificate_instances c ON c.certificate_id=f.certificate_id
               WHERE f.field_type IN (
                   'license_number', 'food_category', 'licensed_scope',
                   'report_number', 'product_name'
               )
               ORDER BY c.sequence, f.field_type"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        ("food_production_license", "food_category", "调味品", "selected"),
        ("food_production_license", "license_number", "SC12345678901234", "selected"),
        ("food_production_license", "licensed_scope", "食醋、酱油", "selected"),
        ("inspection_report", "product_name", "大白菜", "selected"),
        ("inspection_report", "report_number", "GZJC-2026-0018", "selected"),
    ]


def test_license_number_case_variants_merge_into_one_selected_candidate(
    tmp_path: Path,
) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=(
                    "食品生产许可证\n"
                    "许可证编号：sC11144080300057\n"
                    "证书编号：SC11144080300057\n"
                    "生产者名称：示例食品有限公司"
                ),
            )
        ],
        rule_version="monitor-rules-v19",
        today=date(2026, 7, 28),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT normalized_value, decision_status
            FROM field_candidates
            WHERE field_type='license_number'"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        ("SC11144080300057", "selected")
    ]


def test_persists_company_roles_and_matching_ocr_boxes(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)
    text = (
        "检测报告\n"
        "委托单位：广州采购有限公司\n"
        "生产单位：佛山生产有限公司"
    )
    layout = [
        {
            "text": "检测报告",
            "confidence": 0.99,
            "box": [[10, 10], [110, 10], [110, 30], [10, 30]],
        },
        {
            "text": "委托单位：广州采购有限公司",
            "confidence": 0.96,
            "box": [[20, 50], [320, 50], [320, 80], [20, 80]],
        },
        {
            "text": "生产单位：佛山生产有限公司",
            "confidence": 0.95,
            "box": [[20, 90], [320, 90], [320, 120], [20, 120]],
        },
    ]

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=text,
                source="ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text=text,
                        source_version="PP-OCRv5_mobile",
                        confidence=0.96,
                        layout_json=json.dumps(layout, ensure_ascii=False),
                    ),
                ),
            )
        ],
        rule_version="monitor-rules-v18",
        today=date(2026, 7, 26),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT f.company_role, f.normalized_value, f.decision_status,
                      e.bounding_box_json
               FROM field_candidates f
               JOIN field_evidences e ON e.candidate_id=f.candidate_id
               WHERE f.field_type='company_name'
               ORDER BY f.company_role"""
        ).fetchall()

    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("委托单位", "广州采购有限公司", "selected"),
        ("生产单位", "佛山生产有限公司", "selected"),
    ]
    assert json.loads(rows[0][3]) == layout[1]["box"]
    assert json.loads(rows[1][3]) == layout[2]["box"]


def test_field_candidates_never_cross_certificate_sections(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=(
                    "食品生产许可证\n"
                    "许可证编号：SC12345678901234\n"
                    "发证机关：广州市市场监督管理局"
                ),
            ),
            MonitorPageText(
                page_number=2,
                text=(
                    "检测报告\n"
                    "报告编号：GZJC-2026-0018\n"
                    "委托单位：广州采购有限公司"
                ),
            ),
        ],
        rule_version="monitor-rules-v18",
        today=date(2026, 7, 26),
    )

    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT c.certificate_type, f.field_type, f.normalized_value
               FROM field_candidates f
               JOIN certificate_instances c ON c.certificate_id=f.certificate_id
               WHERE f.field_type IN (
                   'license_number', 'issuing_authority', 'report_number'
               )
               ORDER BY c.sequence, f.field_type"""
        ).fetchall()

    assert [tuple(row) for row in rows] == [
        (
            "food_production_license",
            "issuing_authority",
            "广州市市场监督管理局",
        ),
        ("food_production_license", "license_number", "SC12345678901234"),
        ("inspection_report", "report_number", "GZJC-2026-0018"),
    ]


def test_persists_dynamic_qualification_types_and_fields(tmp_path: Path) -> None:
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    document_version_id = _new_document_version(ledger)

    persist_monitor_document_evidence(
        ledger,
        document_version_id=document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text=(
                    "食品经营许可证\n"
                    "经营者名称：广州经营食品有限公司\n"
                    "许可证编号：JY14400001234567\n"
                    "发证机关：广州市市场监督管理局\n"
                    "经营项目：预包装食品销售"
                ),
            ),
            MonitorPageText(
                page_number=2,
                text=(
                    "动物防疫条件合格证\n"
                    "单位名称：佛山养殖有限公司\n"
                    "代码编号：410927505200006\n"
                    "发证机关：佛山市农业农村局\n"
                    "经营范围：生猪养殖"
                ),
            ),
            MonitorPageText(
                page_number=3,
                text=(
                    "清真食品生产经营证明\n"
                    "企业名称：广州清真食品有限公司\n"
                    "No.2025003\n"
                    "生产经营范围：肉制品加工"
                ),
            ),
            MonitorPageText(
                page_number=4,
                text=(
                    "食盐定点生产企业证书\n"
                    "企业名称：广东盐业有限公司\n"
                    "证书编号：SD-2025-001\n"
                    "生产品种：精制盐"
                ),
            ),
        ],
        rule_version="monitor-rules-v19",
        today=date(2026, 7, 26),
    )

    with ledger.connect() as connection:
        certificate_rows = connection.execute(
            """SELECT certificate_type
               FROM certificate_instances
               ORDER BY sequence"""
        ).fetchall()
        field_rows = connection.execute(
            """SELECT c.certificate_type, f.field_type, f.normalized_value
               FROM field_candidates f
               JOIN certificate_instances c ON c.certificate_id=f.certificate_id
               WHERE f.field_type IN (
                   'company_name', 'license_number', 'issuing_authority',
                   'licensed_scope', 'food_category', 'production_category'
               )
               ORDER BY c.sequence, f.field_type"""
        ).fetchall()

    assert [row[0] for row in certificate_rows] == [
        "food_business_license",
        "animal_epidemic_prevention_certificate",
        "halal_food_certificate",
        "salt_designated_production_certificate",
    ]
    assert len(field_rows) == 14
    assert all(row[2] for row in field_rows)
