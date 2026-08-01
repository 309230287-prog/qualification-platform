import json
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from app.services.local_ocr_service import OcrRecognition, OcrTextLine
from app.services.monitor_date_rule_service import (
    MonitorCertificateSection,
    MonitorPageText,
    MonitorTextEvidence,
    analyze_document_certificates,
    analyze_document_dates,
    analyze_document_parties,
    analyze_party_values,
    classify_page_text,
    extract_certificate_company_candidates,
    extract_certificate_date_candidates,
    extract_certificate_special_field_candidates,
    extract_pdf_page_texts,
    plan_key_ocr_pages,
    segment_document_certificates,
)

pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))


def _write_chinese_pdf(path: Path, pages: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.setFont("STSong-Light", 12)
    for lines in pages:
        text = pdf.beginText(72, 780)
        text.setFont("STSong-Light", 12)
        for line in lines:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


class _FakeOcrEngine:
    def __init__(self) -> None:
        self.calls = 0

    def recognize(self, image) -> str:
        self.calls += 1
        return "检测报告\n检测日期 2025年07月20日"


def _write_image_pdf(path: Path, image: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path), pagesize=(595, 842))
    pdf.drawImage(ImageReader(image), 0, 0, width=595, height=842, preserveAspectRatio=True)
    pdf.showPage()
    pdf.save()


def test_monitor_date_rule_prefers_explicit_expiry_over_other_dates(tmp_path: Path) -> None:
    pdf_path = tmp_path / "explicit-expiry.pdf"
    _write_chinese_pdf(
        pdf_path,
        [
            [
                "食品生产许可证",
                "检测日期 2025年07月01日",
                "有效期至 2026-08-10",
                "生产日期 2026-01-01",
            ]
        ],
    )

    result = analyze_document_dates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "食品生产许可证"
    assert result.key_date == "2026-08-10"
    assert result.expiry_date == "2026-08-10"
    assert result.status == "normal"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
    assert result.evidence_label == "有效期至"
    assert result.evidence_source == "text"


def test_monitor_date_rule_uses_report_date_before_inspection_date(tmp_path: Path) -> None:
    pdf_path = tmp_path / "inspection.pdf"
    _write_chinese_pdf(
        pdf_path,
        [
            [
                "检测报告",
                "收样日期 2025年07月01日",
                "检测日期：2025年07月20日",
                "报告日期 2025年07月25日",
            ]
        ],
    )

    result = analyze_document_dates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2025-07-25"
    assert result.expiry_date == "2026-07-25"
    assert result.status == "warning"
    assert result.evidence_source == "text"
    assert result.days_until_expiry == 7
    assert result.rule_code == "REPORT_DATE_PLUS_ONE_YEAR"


def test_monitor_date_rule_rejects_only_non_report_dates(tmp_path: Path) -> None:
    pdf_path = tmp_path / "excluded-only.pdf"
    _write_chinese_pdf(
        pdf_path,
        [
            [
                "检测报告",
                "收样日期 2025年07月01日",
                "委托日期 2025年07月02日",
                "抽样日期 2025年07月25日",
            ]
        ],
    )

    result = analyze_document_dates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "检测报告"
    assert result.key_date is None
    assert result.expiry_date is None
    assert result.status == "pending"
    assert result.rule_code == "DATE_CONFIRMATION_REQUIRED"


def test_monitor_date_rule_marks_same_day_as_expired(tmp_path: Path) -> None:
    pdf_path = tmp_path / "expired.pdf"
    _write_chinese_pdf(pdf_path, [["检测报告", "检验日期 2025-07-18"]])

    result = analyze_document_dates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )

    assert result.expiry_date == "2026-07-18"
    assert result.status == "expired"
    assert result.days_until_expiry == 0


def test_monitor_date_rule_uses_ocr_for_scanned_pages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "scanned.pdf"
    image = Image.new("RGB", (1200, 1700), "white")
    drawing = ImageDraw.Draw(image)
    drawing.text((80, 80), "扫描件模拟", fill="black")
    _write_image_pdf(pdf_path, image)

    engine = _FakeOcrEngine()
    page_texts = extract_pdf_page_texts(pdf_path, ocr_engine=engine)
    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert engine.calls == 1
    assert page_texts[0].source == "ocr"
    assert "检测日期 2025年07月20日" in page_texts[0].text
    assert result.certificate_type == "检测报告"
    assert result.key_date == "2025-07-20"
    assert result.expiry_date == "2026-07-20"
    assert result.status == "warning"
    assert result.evidence_source == "ocr"


def test_legacy_page_text_gets_compatible_single_evidence() -> None:
    page = MonitorPageText(page_number=1, source="ocr", text="检测报告")

    assert page.evidences == (
        MonitorTextEvidence(source_type="ocr", raw_text="检测报告"),
    )


def test_extract_pdf_page_texts_preserves_embedded_and_ocr_evidence(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed-evidence.pdf"
    _write_chinese_pdf(pdf_path, [["检测报告"]])

    page = extract_pdf_page_texts(pdf_path, ocr_engine=_FakeOcrEngine())[0]

    assert page.source == "mixed"
    assert [item.source_type for item in page.evidences] == ["pdf_text", "ocr"]
    assert page.evidences[0].raw_text.strip() == "检测报告"
    assert "检测日期 2025年07月20日" in page.evidences[1].raw_text


def test_enhanced_ocr_is_kept_as_separate_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "enhanced-evidence.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    engine = _RotatedDateOcrEngine()
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert [item.source_type for item in page.evidences] == ["ocr", "enhanced_ocr"]
    assert "2026年10月18日" in page.evidences[-1].raw_text


def test_monitor_date_rule_separates_certificate_dates_in_one_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "multiple-certificates.pdf"
    _write_chinese_pdf(
        pdf_path,
        [
            ["检测报告", "检验日期 2025年05月21日"],
            [
                "食品生产许可证",
                "发证日期 2024年07月22日",
                "有效期至 2029年07月21日",
            ],
        ],
    )

    results = analyze_document_certificates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )

    assert [(item.certificate_type, item.expiry_date) for item in results] == [
        ("检测报告", "2026-05-21"),
        ("食品生产许可证", "2029-07-21"),
    ]

    summary = analyze_document_dates(
        extract_pdf_page_texts(pdf_path),
        today=date(2026, 7, 18),
    )
    assert summary.certificate_type == "检测报告"
    assert summary.status == "expired"
    assert summary.expiry_date == "2026-05-21"


def test_monitor_date_rule_uses_end_of_inspection_date_range_across_lines() -> None:
    page_texts = [
        MonitorPageText(
            page_number=2,
            source="ocr",
            text=("检测报告\n检验日期\n2026-05-12 至 2026-05-21\n签发日期\n2026-05-21"),
        )
    ]

    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-05-21"
    assert result.expiry_date == "2027-05-21"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert result.evidence_page == 2


def test_monitor_date_rule_falls_back_to_issue_date_for_inspection_report() -> None:
    page_texts = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="检测报告\n签发日期\n2025-08-01",
        )
    ]

    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2025-08-01"
    assert result.expiry_date == "2026-08-01"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"


def test_monitor_date_rule_reads_issue_date_immediately_before_label() -> None:
    page_texts = [
        MonitorPageText(
            page_number=3,
            source="ocr",
            text="检测报告\n2026-01-20签发日期Date of issue：",
        )
    ]

    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-01-20"
    assert result.expiry_date == "2027-01-20"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert result.evidence_page == 3
    assert result.evidence_label == "签发日期"


def test_monitor_date_rule_accepts_valid_date_until_as_explicit_expiry() -> None:
    page_texts = [
        MonitorPageText(
            page_number=8,
            source="ocr",
            text=("食品生产许可证\n发证日期：2025年04月15日\n有效日期至：2030年04月14日"),
        )
    ]

    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert result.certificate_type == "食品生产许可证"
    assert result.key_date == "2030-04-14"
    assert result.expiry_date == "2030-04-14"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
    assert result.evidence_page == 8
    assert result.evidence_label == "有效日期至"


def test_food_license_uses_latest_date_without_relying_on_labels() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=3,
                source="ocr",
                text=("食品生产许可证\n发正日斯 2026年02月26日\n效日期 2031年02月25日"),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "食品生产许可证"
    assert result.key_date == "2031-02-25"
    assert result.expiry_date == "2031-02-25"
    assert result.status == "normal"
    assert result.rule_code == "FOOD_LICENSE_LATEST_DATE"


def test_food_license_reassembles_dates_split_across_lines() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=5,
                source="ocr",
                text=("食品生产许可证\n2026年\n02月\n26日\n2031年\n02月\n25日"),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.expiry_date == "2031-02-25"
    assert result.rule_code == "FOOD_LICENSE_LATEST_DATE"


def test_food_license_keeps_single_recognized_date_pending() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="食品生产许可证\n2026年02月26日",
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.status == "pending"
    assert result.expiry_date is None
    assert result.rule_code == "FOOD_LICENSE_DATE_INCOMPLETE"


def test_food_license_accepts_explicit_expiry_without_issue_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="食品生产许可证\n有效日期至：2028年02月08日",
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "食品生产许可证"
    assert result.key_date == "2028-02-08"
    assert result.expiry_date == "2028-02-08"
    assert result.status == "normal"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
    assert result.evidence_label == "有效日期至"


def test_food_license_keeps_invalid_explicit_expiry_pending() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="食品生产许可证\n有效日期至：2029年19月39日",
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.status == "pending"
    assert result.expiry_date is None
    assert result.rule_code == "FOOD_LICENSE_DATE_INCOMPLETE"


def test_monitor_date_rule_recognizes_spaced_inspection_report_title() -> None:
    page_texts = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="食品生产许可证\n发证日期 2025-04-15\n有效期至 2030-04-14",
        ),
        MonitorPageText(
            page_number=2,
            source="text",
            text="检 验 检 测 报 告\nINSPECTION AND TEST REPORT",
        ),
        MonitorPageText(
            page_number=3,
            source="text",
            text="2026-01-20签发日期Date of issue：",
        ),
    ]

    results = analyze_document_certificates(page_texts, today=date(2026, 7, 18))

    assert [(item.certificate_type, item.expiry_date) for item in results] == [
        ("食品生产许可证", "2030-04-14"),
        ("检测报告", "2027-01-20"),
    ]


def test_monitor_date_rule_monitors_business_license_expiry() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n成立日期 2020年01月01日\n营业期限至 2030年01月01日",
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "营业执照"
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_EXPIRY"
    assert result.key_date == "2020-01-01"
    assert result.expiry_date == "2030-01-01"


def test_monitor_date_rule_reads_workshop_registration_expiry() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=2,
                source="ocr",
                text=(
                    "食品生产加工小作坊登记证\n登记日期 2022年07月20日\n登记有效期至 2025年07月19日"
                ),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "食品生产加工小作坊登记证"
    assert result.key_date == "2025-07-19"
    assert result.expiry_date == "2025-07-19"
    assert result.status == "expired"
    assert result.rule_code == "EXPLICIT_EXPIRY"
    assert result.evidence_label == "登记有效期至"


def test_monitor_date_rule_prefers_issue_date_over_all_report_fallbacks() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "检测报告\n"
                    "检测日期 2025年08月01日\n"
                    "报告日期 2025年08月02日\n"
                    "完成日期 2025年08月03日\n"
                    "验讫日期 2025年08月04日\n"
                    "批准日期 2025年08月05日\n"
                    "报告签发日期 2025年08月06日"
                ),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-08-06"
    assert result.expiry_date == "2026-08-06"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert result.evidence_label == "报告签发日期"


def test_monitor_date_rule_uses_latest_date_for_same_report_field() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发日期 2024年12月01日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="检测报告\n签发日期 2025年12月01日",
            ),
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-12-01"
    assert result.expiry_date == "2026-12-01"
    assert result.status == "normal"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"


def test_monitor_date_rule_uses_verification_date_before_completion_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=8,
                source="ocr",
                text=("检测报告\n完成日期 2025年12月02日\n验讫日期 2025年12月01日"),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-12-01"
    assert result.rule_code == "VERIFICATION_DATE_PLUS_ONE_YEAR"


def test_monitor_date_rule_uses_inspection_range_end_as_last_fallback() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=3,
                source="ocr",
                text="检测报告\n检测日期 2025年05月12日至2025年05月21日",
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-05-21"
    assert result.expiry_date == "2026-05-21"
    assert result.rule_code == "INSPECTION_PLUS_ONE_YEAR"


@pytest.mark.parametrize(
    ("label", "rule_code"),
    [
        ("签发日", "ISSUE_DATE_PLUS_ONE_YEAR"),
        ("签发风期", "ISSUE_DATE_PLUS_ONE_YEAR"),
        ("签发早期", "ISSUE_DATE_PLUS_ONE_YEAR"),
        ("批准日期", "APPROVAL_DATE_PLUS_ONE_YEAR"),
        ("完成日期", "COMPLETION_DATE_PLUS_ONE_YEAR"),
        ("报告日期", "REPORT_DATE_PLUS_ONE_YEAR"),
    ],
)
def test_monitor_date_rule_supports_report_date_fallback_labels(
    label: str,
    rule_code: str,
) -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=f"检测报告\n{label} 2025年10月08日",
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-10-08"
    assert result.expiry_date == "2026-10-08"
    assert result.rule_code == rule_code


def test_report_table_layout_uses_only_unassigned_date_for_verification_field() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=3,
                source="text",
                text=(
                    "检验报告\n验讫日期\n检验结论 合格\n项目名称 鲜冻猪扇子骨\n"
                    "样品状态 正常\n检验依据 企业标准\n检验项目 感官\n"
                    "检验项目 理化指标\n检验项目 微生物\n备注 无\n"
                    "实验室地址 广州市\n复核人 张三\n批准人 李四\n"
                    "2026-01-15\n接样日期 2026-01-08 2026-01-15\n"
                    "生产日期 2026-01-03\n报告编号 WQS20260243\n第1页 共2页"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-01-15"
    assert result.expiry_date == "2027-01-15"
    assert result.rule_code == "VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR"


def test_report_table_layout_keeps_unmarked_page_pending() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=3,
                source="text",
                text=(
                    "检验报告\n验讫日期\n检验结论 合格\n项目名称 鲜冻猪扇子骨\n"
                    "样品状态 正常\n检验依据 企业标准\n检验项目 感官\n"
                    "检验项目 理化指标\n检验项目 微生物\n备注 无\n"
                    "实验室地址 广州市\n复核人 张三\n批准人 李四\n2026-01-15"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.status == "pending"
    assert result.rule_code == "DATE_CONFIRMATION_REQUIRED"


def test_report_table_layout_date_is_included_in_traceable_candidates() -> None:
    page = MonitorPageText(
        page_number=3,
        source="text",
        text=(
            "检验报告\n验讫日期\n检验结论 合格\n项目名称 鲜冻猪扇子骨\n"
            "样品状态 正常\n检验依据 企业标准\n检验项目 感官\n"
            "检验项目 水分\n检验项目 蛋白质\n检验项目 菌落总数\n"
            "检验项目 大肠菌群\n检验项目 沙门氏菌\n检验项目 金黄色葡萄球菌\n"
            "2026-01-15\n检验机构检验检测专用章\n"
            "接样日期 2026-01-08 2026-01-15\n生产日期 2026-01-03\n"
            "报告编号 BG20260115001"
        ),
    )

    candidates = extract_certificate_date_candidates(
        [page],
        certificate_type="检测报告",
        today=date(2026, 7, 22),
    )

    assert [
        (
            item.field_type,
            item.label,
            item.normalized_value,
            item.rule_code,
            item.decision_status,
        )
        for item in candidates
        if item.decision_status == "selected"
    ] == [
        (
            "key_date",
            "验讫日期",
            "2026-01-15",
            "VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR",
            "selected",
        ),
        (
            "expiry_date",
            "验讫日期",
            "2027-01-15",
            "VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR",
            "selected",
        ),
    ]


def test_monitor_date_rule_preserves_same_type_certificate_instances() -> None:
    results = analyze_document_certificates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发日期 2024年01月01日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="食品生产许可证\n有效期至 2030年01月01日",
            ),
            MonitorPageText(
                page_number=3,
                source="ocr",
                text="检测报告\n签发日期 2025年12月01日",
            ),
        ],
        today=date(2026, 7, 18),
    )

    reports = [item for item in results if item.certificate_type == "检测报告"]
    assert [(item.key_date, item.expiry_date, item.status) for item in reports] == [
        ("2024-01-01", "2025-01-01", "expired"),
        ("2025-12-01", "2026-12-01", "normal"),
    ]


@pytest.mark.parametrize(
    ("pages", "expected_type"),
    [
        (
            [
                MonitorPageText(
                    1,
                    "食品生产许可证\n许可证编号 SC11111111111111",
                ),
                MonitorPageText(
                    2,
                    "食品生产许可证\n许可证编号 SC22222222222222",
                ),
            ],
            "食品生产许可证",
        ),
        (
            [
                MonitorPageText(1, "检测报告\n报告编号 BG20260001\n样品名称 甲"),
                MonitorPageText(2, "检测报告\n报告编号 BG20260002\n样品名称 乙"),
            ],
            "检测报告",
        ),
    ],
)
def test_consecutive_same_type_certificates_split_on_different_numbers(
    pages: list[MonitorPageText],
    expected_type: str,
) -> None:
    sections = segment_document_certificates(pages)

    assert [section.certificate_type for section in sections] == [
        expected_type,
        expected_type,
    ]
    assert [[page.page_number for page in section.pages] for section in sections] == [
        [1],
        [2],
    ]


def test_food_license_continuation_page_stays_in_same_certificate() -> None:
    page_texts = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="食品生产许可证\n发证日期 2022年01月01日",
        ),
        MonitorPageText(
            page_number=2,
            source="ocr",
            text="许可证续页\n有效期至 2027年12月31日",
        ),
    ]

    sections = segment_document_certificates(page_texts)
    assert sections == [
        MonitorCertificateSection(
            sequence=1,
            certificate_type="食品生产许可证",
            pages=tuple(page_texts),
            recognition_status="recognized",
        )
    ]

    result = analyze_document_certificates(page_texts, today=date(2026, 7, 18))[0]
    assert result.expiry_date == "2027-12-31"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"


def test_report_explanation_and_numbered_pages_stay_in_same_certificate() -> None:
    page_texts = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="检测报告\n报告编号 Y202603148\n样品名称 去壳鹌鹑蛋",
        ),
        MonitorPageText(
            page_number=2,
            source="ocr",
            text=(
                "说明\n本机构保证检验检测的公正性、科学性和诚实性。\n"
                "本报告未盖本机构检验检测专用章无效。"
            ),
        ),
        MonitorPageText(
            page_number=3,
            source="ocr",
            text=(
                "报告编号 Y202603148\n第1页 共2页\n"
                "检测结论 符合要求\n签发日期 2026年04月14日"
            ),
        ),
        MonitorPageText(
            page_number=4,
            source="ocr",
            text="报告编号 Y202603148\n第2页 共2页\n检测结果 符合",
        ),
    ]

    sections = segment_document_certificates(page_texts)

    assert sections == [
        MonitorCertificateSection(
            sequence=1,
            certificate_type="检测报告",
            pages=tuple(page_texts),
            recognition_status="recognized",
        )
    ]
    result = analyze_document_dates(page_texts, today=date(2026, 7, 22))
    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-04-14"
    assert result.expiry_date == "2027-04-14"
    assert result.status == "normal"


def test_report_date_split_across_many_pdf_text_lines_is_reassembled() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="text",
                text=(
                    "检测报告\n报告编号 Y202603148\n签发日期\n：\n"
                    "2026\n年\n04\n月\n14\n日\n备注 /"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-04-14"
    assert result.expiry_date == "2027-04-14"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"


def test_report_continuation_does_not_consume_following_license_pages() -> None:
    report_pages = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text="检测报告\n报告编号 Y202603148\n样品名称 去壳鹌鹑蛋",
        ),
        MonitorPageText(
            page_number=2,
            source="ocr",
            text="报告编号 Y202603148\n第1页 共1页\n签发日期 2026年04月14日",
        ),
    ]
    license_page = MonitorPageText(
        page_number=3,
        source="ocr",
        text=(
            "金华市花花食品有限公司\nSC11933070307456\n"
            "发证日期 2022年12月06日\n有效日期至 2027年12月05日"
        ),
    )

    sections = segment_document_certificates([*report_pages, license_page])

    assert sections[0].certificate_type == "检测报告"
    assert sections[0].pages == tuple(report_pages)
    assert sections[1].certificate_type == "食品生产许可证"
    assert sections[1].pages == (license_page,)


@pytest.mark.parametrize(
    "continuation_text",
    [
        "说明\n本报告经涂改、增删或未加盖检验检测专用章均无效",
        "第1页 共1页\n本附加页检测项目仅供委托方了解产品品质之用\n附加页",
    ],
)
def test_report_statement_and_attachment_follow_recognized_report(
    continuation_text: str,
) -> None:
    first_page = MonitorPageText(
        page_number=1,
        source="text",
        text="检测报告\n报告编号 REPORT20260726001\n样品名称 示例产品",
    )
    continuation = MonitorPageText(
        page_number=2,
        source="text",
        text=continuation_text,
    )

    sections = segment_document_certificates([first_page, continuation])

    assert len(sections) == 1
    assert sections[0].certificate_type == "检测报告"
    assert sections[0].pages == (first_page, continuation)


def test_sc_number_after_ascii_line_is_not_lost_when_whitespace_is_normalized() -> None:
    result = classify_page_text(
        "QJsign\nSC12411130713063\n北京示例食品有限公司\n糕点"
    )

    assert result.certificate_type == "食品生产许可证"


def test_sc_number_before_credit_code_on_next_line_is_not_joined() -> None:
    result = classify_page_text(
        "深圳示例食品有限公司\n"
        "SC12444030700814\n"
        "91440300064950216G\n"
        "糕点;其他食品\n"
        "市场监督管理局"
    )

    assert result.certificate_type == "食品生产许可证"


def test_sc_prefix_inside_longer_same_line_is_not_a_license_number() -> None:
    result = classify_page_text("内部流水号 SC1244403070081491440300064950216G")

    assert result.certificate_type == "待确认"


def test_jy_number_with_food_sales_fields_is_food_business_license() -> None:
    result = classify_page_text(
        "深圳示例食品有限公司\n"
        "JY14403070627191\n"
        "食品销售经营者（食品贸易商）\n"
        "预包装食品销售（含冷藏冷冻食品）\n"
        "深圳市市场监督管理局"
    )

    assert result.certificate_type == "食品经营许可证"


def test_jy_number_without_license_context_remains_pending() -> None:
    result = classify_page_text("内部登记记录：JY14403070627191")

    assert result.certificate_type == "待确认"


def test_specific_numbered_report_statement_is_report_material() -> None:
    result = classify_page_text(
        "第1页 共1页\n"
        "对SP202600537检验报告的说明\n"
        "样品名称 云南单晶冰糖\n"
        "同批次、同原辅料、同工艺产品"
    )

    assert result.certificate_type == "检测报告"


def test_report_title_fragment_with_multiple_report_fields_is_report() -> None:
    result = classify_page_text(
        "产品名称 开味榨菜丝\n"
        "委托单位 重庆示例食品有限公司\n"
        "检验类别 委托检验\n"
        "检 验 报 告 重庆市计量质量检测研究院"
    )

    assert result.certificate_type == "检测报告"


def test_inspection_report_title_fragment_with_fields_is_report() -> None:
    result = classify_page_text(
        "广州检验检测认证集团有限公司 检验检测报告 No食检2025-09-1707\n"
        "样品名称 新锦记伊面\n"
        "检验结果 符合标准要求"
    )

    assert result.certificate_type == "检测报告"


def test_report_title_with_chinese_prefixed_number_is_report() -> None:
    result = classify_page_text(
        "广州检验检测认证集团有限公司 检验检测报告 No食检2025-09-1707\n"
        "检验结果 符合标准要求"
    )

    assert result.certificate_type == "检测报告"


def test_labeled_report_number_with_chinese_prefix_is_report() -> None:
    result = classify_page_text(
        "集团标识\n认证标识\n机构名称\n英文名称\n资质标识\n实验室名称\n"
        "检测专用章\n其他页眉\n检验检测报告\n"
        "报告编号：食检2025-09-0335\n委托单位：示例食品有限公司"
    )

    assert result.certificate_type == "检测报告"


def test_report_title_with_product_name_and_detection_category_is_report() -> None:
    result = classify_page_text(
        "认证标识\n实验室编号\n机构名称\n英文名称\n资质标识\n"
        "其他页眉\n检验检测专用章\n检测报告\n"
        "产品名称：鸡精调味料\n委托单位：示例食品有限公司\n"
        "检测类别：委托检测"
    )

    assert result.certificate_type == "检测报告"


def test_food_business_license_with_generic_registration_fields_wins_jy_context() -> None:
    result = classify_page_text(
        "电子证照系统\n许可证页面\n说明\n监督信息\n二维码\n"
        "经营信息\n主体信息\n登记信息\n其他页眉\n"
        "有效期至2031年04月23日\n"
        "法定代表人（负责人）：张三\n"
        "统一社会信用代码：91530100MA6PQANU18\n"
        "经营者名称：示例食品有限公司\n"
        "食品经营许可证\n"
        "食品销售经营者\n预包装食品销售\n"
        "许可证编号：JY15301010057023"
    )

    assert result.certificate_type == "食品经营许可证"


def test_ascii_no_inside_watermark_does_not_create_report_number_tie() -> None:
    result = classify_page_text(
        "食品生产许可品种明细表\n"
        "食品、食品添加剂类别\n类别编号\n品种明细\n"
        "CNAMEQEREAORADRANOAAPAAARAAAAARNLPNMAARKRAARRR"
    )

    assert result.certificate_type == "食品生产许可证"


def test_business_license_mention_in_address_change_notice_remains_pending() -> None:
    result = classify_page_text(
        "关于经营地址变更的通知\n"
        "目前公司营业执照已完成变更，公司法人、业务主体和法律关系不变。\n"
        "即日起相关文件使用公司新经营地址。"
    )

    assert result.certificate_type == "待确认"


def test_standalone_chinese_prefixed_report_number_is_report() -> None:
    result = classify_page_text("№ 食委2025-07-3611")

    assert result.certificate_type == "检测报告"


def test_haccp_certificate_title_is_other_certificate_type() -> None:
    result = classify_page_text(
        "HACCP体系认证证书\n"
        "证书编号 001HACCP1200671\n"
        "亨氏示例食品有限公司"
    )

    assert result.certificate_type == "HACCP体系认证证书"


def test_salt_production_certificate_title_is_other_certificate_type() -> None:
    result = classify_page_text(
        "食盐定点生产企业证书\n"
        "证书编号 SD-039\n"
        "企业名称 山东示例盐业有限公司"
    )

    assert result.certificate_type == "食盐定点生产企业证书"


def test_same_batch_details_follow_recognized_report() -> None:
    first_page = MonitorPageText(
        page_number=1,
        source="text",
        text="检测报告\n报告编号 A226001974410100601C\n样品名称 藤椒油",
    )
    continuation = MonitorPageText(
        page_number=2,
        source="text",
        text="委托方声称，同批次产品包括：\n测试样品名称\n样品规格",
    )

    sections = segment_document_certificates([first_page, continuation])

    assert len(sections) == 1
    assert sections[0].certificate_type == "检测报告"
    assert sections[0].pages == (first_page, continuation)


def test_report_authenticity_query_page_follows_recognized_report() -> None:
    first_page = MonitorPageText(
        page_number=1,
        source="text",
        text="检测报告\n报告编号 DQT20260726001\n样品名称 腌料",
    )
    continuation = MonitorPageText(
        page_number=2,
        source="text",
        text="温馨提示\n报告真伪查询方法\n东莞质检中心简介",
    )

    sections = segment_document_certificates([first_page, continuation])

    assert len(sections) == 1
    assert sections[0].certificate_type == "检测报告"
    assert sections[0].pages == (first_page, continuation)


def test_real_failure_obscured_business_license_title_uses_structural_fields() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "统一社会信用代码 91440000123456789X\n"
            "名称 广东示例食品有限公司\n"
            "类型 有限责任公司\n法定代表人 张三\n"
            "成立日期 2020年01月02日\n登记机关 广东省市场监督管理局"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "营业执照"
    assert sections[0].recognition_status == "recognized"


def test_real_ocr_fragmented_business_license_title_uses_registration_fields() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "营业执\n昭\n统一社会信用代码91440300VA5FBP3W9C\n"
            "名称 深圳市裕元兴商贸有限公司\n"
            "法定代表人 林大泽\n成立日期 2018年10月15日\n"
            "登记机关 深圳市市场监督管理局"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "营业执照"
    assert sections[0].recognition_status == "recognized"


def test_real_failure_report_without_title_uses_report_fields() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "报告编号 TEST20260726001\n"
            "样品名称 脱水蔬菜\n"
            "委托单位 广东示例食品有限公司\n"
            "检验类别 委托检验\n签发日期 2026年07月26日"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "检测报告"
    assert sections[0].recognition_status == "recognized"


def test_inspection_report_accepts_inspection_testing_title_and_number_symbol() -> None:
    result = classify_page_text(
        "检验检测报告\n№：SX2025SP10952\n样品名称 安琪酵母\n委托单位 示例公司"
    )

    assert result.certificate_type == "检测报告"
    assert result.confidence == "high"


def test_real_failure_two_certificate_starts_on_one_page_create_regions() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "营业执照\n统一社会信用代码 91440000123456789X\n"
            "名称 广东示例食品有限公司\n\n"
            "检测报告\n报告编号 TEST20260726001\n样品名称 脱水蔬菜"
        ),
    )

    sections = segment_document_certificates([page])

    assert [item.certificate_type for item in sections] == ["营业执照", "检测报告"]
    assert all(item.recognition_status == "region_recognized" for item in sections)


@pytest.mark.parametrize(
    ("text", "expected_type"),
    [
        (
            "动物防疫条件合格证\n代码编号 410927505200006\n发证机关\n2024年02月29日",
            "动物防疫条件合格证",
        ),
        (
            "入境货物检验检疫证明\n编号 520220251025039840001\n收货人 示例公司",
            "入境货物检验检疫证明",
        ),
        (
            "清真食品生产经营证明\nNo.2025003\n生产经营范围 动物及其产品加工",
            "清真食品生产经营证明",
        ),
        (
            "食品经营许可证\n许可证编号 JY14400001234567\n经营者名称 示例公司",
            "食品经营许可证",
        ),
    ],
)
def test_real_other_qualification_titles_are_classified(
    text: str,
    expected_type: str,
) -> None:
    page = MonitorPageText(page_number=1, source="ocr", text=text)

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == expected_type
    assert sections[0].recognition_status == "recognized"


def test_food_business_license_is_not_food_production_license() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "食品经营许可证\n许可证编号 JY14400001234567\n"
            "经营者名称 广东示例餐饮有限公司\n主体业态 食品销售经营者"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "食品经营许可证"


def test_report_body_reference_to_other_qualification_does_not_change_type() -> None:
    page = MonitorPageText(
        page_number=1,
        source="ocr",
        text=(
            "检测报告\n本页为报告说明页\n"
            "附件材料：食品经营许可证复印件由委托单位提供"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "检测报告"


def test_report_body_reference_to_food_production_license_does_not_change_type() -> None:
    page = MonitorPageText(
        page_number=1,
        source="text",
        text=(
            "报告编号 FST25122120CM\n检验结论 所检项目符合要求\n"
            "本报告根据委托方提供的食品生产许可证信息出具"
        ),
    )

    sections = segment_document_certificates([page])

    assert sections[0].certificate_type == "检测报告"


def test_report_explanation_statement_is_other_material_not_report() -> None:
    result = classify_page_text(
        "关于产品检验报告的说明\n本说明适用于不同规格的同一品种产品"
    )

    assert result.certificate_type == "产品检验报告说明"


def test_unknown_page_remains_page_assignment_pending() -> None:
    page_text = MonitorPageText(
        page_number=1,
        source="ocr",
        text="产品附件\n本页没有可确认的证件标题或连续性字段",
    )

    sections = segment_document_certificates([page_text])

    assert sections == [
        MonitorCertificateSection(
            sequence=1,
            certificate_type="待确认",
            pages=(page_text,),
            recognition_status="page_assignment_pending",
        )
    ]


def test_unassigned_page_does_not_override_recognized_report() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发日期 2026年01月20日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="产品附件\n本页没有可确认的证件标题或连续性字段",
            ),
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "检测报告"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert result.status == "normal"


def test_unassigned_page_expiry_does_not_override_recognized_certificate() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发日期 2026年01月20日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="产品附件\n有效期至 2020年01月01日",
            ),
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "检测报告"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert result.status == "normal"


def test_food_license_ignores_dates_on_following_unrelated_pages() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="食品生产许可证\n发证日期 2022年01月01日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="其他证件\n有效日期：2070年01月01日",
            ),
        ],
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "食品生产许可证"
    assert result.status == "pending"
    assert result.expiry_date is None
    assert result.rule_code == "FOOD_LICENSE_DATE_INCOMPLETE"


def test_report_date_rule_accepts_common_ocr_typo_for_issue_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发且期\n2025年12月15日",
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.key_date == "2025-12-15"
    assert result.expiry_date == "2026-12-15"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"


def test_food_license_reassembles_ocr_date_with_missing_month_marker() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=("食品生产许可证\n发证日期：2022\n年10\n28\n有效日期至：2027\n年10月27"),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.expiry_date == "2027-10-27"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"


class _RotatedDateOcrEngine:
    def __init__(self) -> None:
        self.calls = 0

    def recognize_detailed(self, image: np.ndarray) -> OcrRecognition:
        self.calls += 1
        if image.shape[1] > image.shape[0]:
            return OcrRecognition(
                text=("食品生产许可证\n发证日期：2021年11月01日\n有效日期至：2026年10月18日"),
                lines=(),
                elapsed_ms=1.0,
            )
        return OcrRecognition(
            text="食品生产许可证",
            lines=(
                OcrTextLine(
                    text="食品生产许可证",
                    confidence=0.95,
                    box=((10.0, 10.0), (25.0, 10.0), (25.0, 90.0), (10.0, 90.0)),
                ),
            ),
            elapsed_ms=1.0,
        )

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text


def test_extract_pdf_page_texts_rotates_difficult_page_for_date_ocr(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "rotated-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    engine = _RotatedDateOcrEngine()
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page_texts = extract_pdf_page_texts(pdf_path, ocr_engine=engine)
    result = analyze_document_dates(page_texts, today=date(2026, 7, 18))

    assert engine.calls == 2
    assert result.expiry_date == "2026-10-18"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"


class _FourWayOrientationOcrEngine:
    def __init__(self) -> None:
        self.calls = 0

    def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
        self.calls += 1
        if self.calls == 4:
            return OcrRecognition(
                text="营业执照\n统一社会信用代码 91371600MA3RTJ6W76",
                lines=(
                    OcrTextLine(
                        text="营业执照",
                        confidence=0.98,
                        box=((10.0, 10.0), (180.0, 10.0), (180.0, 50.0), (10.0, 50.0)),
                    ),
                ),
                elapsed_ms=1.0,
            )
        return OcrRecognition(
            text="口 2 日",
            lines=(
                OcrTextLine(
                    text="口",
                    confidence=0.2,
                    box=((10.0, 10.0), (25.0, 10.0), (25.0, 90.0), (10.0, 90.0)),
                ),
            ),
            elapsed_ms=1.0,
        )

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text


def test_extract_pdf_page_texts_compares_all_four_orientation_candidates(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "four-way-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    engine = _FourWayOrientationOcrEngine()
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert engine.calls == 4
    assert "营业执照" in page.text
    assert any(
        item.preprocessing_profile == "orientation_270"
        for item in page.evidences
    )


def test_deferred_recovery_keeps_first_pass_and_skips_all_extra_ocr(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "deferred-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    engine = _FourWayOrientationOcrEngine()
    reviewer = _DetailedOcrEngine("结构复核不应执行")
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=engine,
        structure_reviewer=reviewer,
        defer_recovery=True,
    )[0]

    assert engine.calls == 1
    assert reviewer.calls == 0
    assert page.text == "口 2 日"
    assert [item.source_type for item in page.evidences] == ["ocr"]


def test_key_page_plan_uses_titles_fields_and_continuation_markers() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "封面图片"),
            MonitorPageText(2, "检验项目 标准要求 实测值 单项判定 第2页共6页"),
            MonitorPageText(3, "食品生产许可证 SC12345678901234"),
            MonitorPageText(4, "有效期至 2028年10月20日 发证机关"),
            MonitorPageText(5, "扫描全能王"),
        ]
    )

    assert [(item.page_number, item.action) for item in decisions] == [
        (1, "full_ocr"),
        (2, "attach_continuation"),
        (3, "full_ocr"),
        (4, "attach_continuation"),
        (5, "attach_continuation"),
    ]


def test_key_page_plan_never_hides_new_title_on_continuation_page() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "检测报告 报告编号：BG2026001"),
            MonitorPageText(2, "续表 检验项目 标准要求"),
            MonitorPageText(3, "营业执照 统一社会信用代码 91370000ABC1234567"),
        ]
    )

    assert decisions[1].action == "attach_continuation"
    assert decisions[2].action == "full_ocr"


def test_key_page_plan_only_searches_later_fields_for_reports() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "营业执照 统一社会信用代码 91370000ABC1234567"),
            MonitorPageText(2, "住所 法定代表人 登记机关"),
            MonitorPageText(3, "检测报告 报告编号：BG2026001"),
            MonitorPageText(4, "委托单位：甲公司 产品名称：冻虾仁 报告日期"),
            MonitorPageText(5, "检验项目 标准要求 实测值 单项判定"),
        ]
    )

    assert [(item.page_number, item.action) for item in decisions] == [
        (1, "full_ocr"),
        (2, "attach_continuation"),
        (3, "full_ocr"),
        (4, "full_ocr"),
        (5, "attach_continuation"),
    ]


def test_key_page_plan_probes_unclassified_sideways_page() -> None:
    vertical_layout = json.dumps(
        [
            {
                "text": "乱序",
                "confidence": 0.6,
                "box": [[10, 10], [20, 10], [20, 100], [10, 100]],
            }
            for _ in range(10)
        ]
    )
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "检测报告 报告编号：BG2026001"),
            MonitorPageText(
                2,
                "乱序文字",
                source="ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="乱序文字",
                        layout_json=vertical_layout,
                    ),
                ),
            ),
        ]
    )

    assert decisions[1].action == "expanded_probe"
    assert "方向" in decisions[1].reason


def test_key_page_plan_does_not_reopen_same_license_number() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "食品生产许可证 SC12345678901234"),
            MonitorPageText(2, "品种明细 SC12345678901234 食品类别"),
            MonitorPageText(3, "食品生产许可证 SC98765432109876"),
        ]
    )

    assert [item.action for item in decisions] == [
        "full_ocr",
        "attach_continuation",
        "full_ocr",
    ]


def test_key_page_plan_stops_full_report_ocr_after_required_fields_are_complete() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(
                1,
                "检测报告 报告编号：BG2026001 产品名称：冻虾仁 "
                "委托单位：甲公司 报告日期：2026年7月20日",
            ),
            MonitorPageText(
                2,
                "报告编号：BG2026001 检验项目 标准要求 实测值 单项判定",
            ),
        ]
    )

    assert [item.action for item in decisions] == ["full_ocr", "attach_continuation"]


def test_key_page_plan_attaches_report_notice_and_numbered_later_page() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "检测报告 报告编号：BG2026001"),
            MonitorPageText(2, "注意事项 第2页共3页"),
            MonitorPageText(3, "第3页 共3页"),
        ]
    )

    assert [item.action for item in decisions] == [
        "full_ocr",
        "attach_continuation",
        "attach_continuation",
    ]


def test_report_later_page_is_key_only_when_it_contains_detection_date() -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "检测报告 报告编号：BG2026001 委托单位：甲公司"),
            MonitorPageText(2, "委托单位：甲公司 产品名称：冻虾仁"),
            MonitorPageText(3, "检测日期：2026年7月20日 检验结论：合格"),
            MonitorPageText(4, "检验项目 标准要求 实测值 单项判定"),
        ]
    )

    assert [item.action for item in decisions] == [
        "full_ocr",
        "attach_continuation",
        "full_ocr",
        "attach_continuation",
    ]


@pytest.mark.parametrize("date_label", ["完成日期", "验讫日期"])
def test_report_later_page_uses_existing_report_key_date_labels(
    date_label: str,
) -> None:
    decisions = plan_key_ocr_pages(
        [
            MonitorPageText(1, "检测报告 报告编号：BG2026001 委托单位：甲公司"),
            MonitorPageText(2, f"{date_label}：2026年7月20日 检验结论：合格"),
        ]
    )

    assert [item.action for item in decisions] == ["full_ocr", "full_ocr"]


def test_report_company_candidate_only_uses_report_home_page() -> None:
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(2, "检测报告\n委托单位：甲公司"),
            MonitorPageText(3, "检验明细\n委托单位：错误的重复单位"),
        ],
        certificate_type="检测报告",
    )

    assert [(item.page_number, item.normalized_value) for item in candidates] == [
        (2, "甲公司")
    ]


def test_sparse_unclassified_ocr_attempts_orientation_recovery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "sideways-business-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class SparseSidewaysThenLicenseOcrEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            if self.calls == 1:
                texts = (
                    "国，过一日",
                    "管理",
                    "品记中",
                    "1202",
                    "照",
                    "执",
                    "业",
                    "营",
                    "1X57090819006116",
                    "名类",
                )
                lines = tuple(
                    OcrTextLine(
                        text=value,
                        confidence=0.91,
                        box=((10.0, top), (180.0, top), (180.0, top + 20.0), (10.0, top + 20.0)),
                    )
                    for value, top in zip(texts, range(10, 210, 20), strict=True)
                )
                return OcrRecognition(text="\n".join(texts), lines=lines, elapsed_ms=1.0)
            return OcrRecognition(
                text=(
                    "营业执照\n统一社会信用代码 9144190006183632XP\n"
                    "名称 示例食品有限公司\n法定代表人 张三\n成立日期 1999年12月06日"
                ),
                lines=(),
                elapsed_ms=1.0,
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    engine = SparseSidewaysThenLicenseOcrEngine()
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.full((120, 60, 3), 255, dtype=np.uint8)},
    )
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.get_local_structure_reviewer",
        lambda: None,
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert engine.calls == 2
    assert classify_page_text(page.text).certificate_type == "营业执照"
    assert any(
        item.preprocessing_profile == "orientation_90_clockwise"
        for item in page.evidences
    )


def test_full_page_ocr_variant_replaces_instead_of_duplicating_previous_text(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "red-seal-food-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class ImprovingFullPageOcrEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            if self.calls == 1:
                return OcrRecognition(
                    text="食品生产许可证\n有效日期至",
                    lines=(
                        OcrTextLine(
                            text="有效日期至",
                            confidence=0.75,
                            box=((20.0, 20.0), (140.0, 20.0), (140.0, 40.0), (20.0, 40.0)),
                        ),
                    ),
                    elapsed_ms=1.0,
                )
            if self.calls == 2:
                return OcrRecognition(
                    text="有效日期至 2031年03月11日",
                    lines=(),
                    elapsed_ms=1.0,
                )
            return OcrRecognition(
                text=(
                    "食品生产许可证\n生产者名称 示例食品有限公司\n"
                    "发证日期 2026年03月12日\n有效日期至 2031年03月11日"
                ),
                lines=(),
                elapsed_ms=1.0,
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    engine = ImprovingFullPageOcrEngine()
    page_image = np.full((120, 180, 3), 255, dtype=np.uint8)
    page_image[30:80, 25:75] = (230, 20, 20)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert engine.calls == 3
    assert page.text.count("食品生产许可证") == 1
    assert any(
        item.preprocessing_profile == "red_seal_suppressed_v1"
        for item in page.evidences
    )


def test_difficult_page_caps_normal_ocr_at_four_attempts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "bounded-difficult-page.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class AlwaysPoorOcrEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            lines = tuple(
                OcrTextLine(
                    text="有效期至",
                    confidence=0.2,
                    box=((10.0, top), (120.0, top), (120.0, top + 20.0), (10.0, top + 20.0)),
                )
                for top in (10.0, 50.0)
            )
            return OcrRecognition(
                text="有效期至\n口 2 日",
                lines=lines,
                elapsed_ms=1.0,
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    engine = AlwaysPoorOcrEngine()
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    page_image[20:40, 20:40] = (0, 0, 220)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.get_local_structure_reviewer",
        lambda: None,
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert engine.calls == 4
    assert page.text.strip()


def test_repeated_ascii_watermark_does_not_stop_ocr_recovery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "watermark-dominated-page.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class WatermarkThenLicenseOcrEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            if self.calls == 1:
                texts = tuple("LYGZJ" for _ in range(24)) + (
                    "Manufacturer",
                    "Entrusting Unit",
                )
            else:
                texts = (
                    "食品生产许可证",
                    "许可证编号 SC12345678901234",
                    "生产者名称 示例食品有限公司",
                    "生产地址 示例工业园",
                    "发证日期 2026年01月01日",
                    "有效期至 2031年01月01日",
                )
            lines = tuple(
                OcrTextLine(
                    text=text,
                    confidence=0.97,
                    box=((10.0, top), (400.0, top), (400.0, top + 20.0), (10.0, top + 20.0)),
                )
                for text, top in zip(texts, range(10, 10 + len(texts) * 24, 24), strict=True)
            )
            return OcrRecognition(text="\n".join(texts), lines=lines, elapsed_ms=1.0)

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    engine = WatermarkThenLicenseOcrEngine()
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((240, 480, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=engine)[0]

    assert engine.calls == 2
    assert "食品生产许可证" in page.text
    assert "LYGZJ" not in page.text
    assert any(
        item.source_type == "enhanced_ocr" for item in page.evidences
    )


def test_extract_pdf_page_texts_skips_structure_review_after_quality_orientation_recovery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "quality-orientation-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    engine = _FourWayOrientationOcrEngine()

    class CountingReviewer:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            return OcrRecognition(text="不应调用", lines=(), elapsed_ms=1.0)

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    reviewer = CountingReviewer()
    page_image = np.full((120, 60, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: page_image},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=engine,
        structure_reviewer=reviewer,
    )[0]

    assert reviewer.calls == 0
    assert "营业执照" in page.text


def test_orientation_recovery_uses_improved_quality_and_coordinates(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "orientation-food-license.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class SidewaysThenClearEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            if self.calls == 1:
                return OcrRecognition(
                    text="食品生产许可证",
                    lines=(
                        OcrTextLine(
                            text="食品生产许可证",
                            confidence=0.7,
                            box=((10.0, 10.0), (30.0, 10.0), (30.0, 120.0), (10.0, 120.0)),
                        ),
                    ),
                    elapsed_ms=1.0,
                )
            texts = (
                "食品生产许可证",
                "生产者名称 示例食品有限公司",
                "生产地址 示例工业园一号",
                "食品类别 调味品",
                "发证机关 示例市场监督管理局",
                "国家市场监督管理总局监制",
            )
            lines = tuple(
                OcrTextLine(
                    text=value,
                    confidence=0.97,
                    box=((10.0, top), (400.0, top), (400.0, top + 20.0), (10.0, top + 20.0)),
                )
                for value, top in zip(texts, range(10, 130, 20), strict=True)
            )
            return OcrRecognition(text="\n".join(texts), lines=lines, elapsed_ms=1.0)

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    reviewer = _DetailedOcrEngine("不应调用")
    engine = SidewaysThenClearEngine()
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.full((120, 60, 3), 255, dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=engine,
        structure_reviewer=reviewer,
    )[0]

    enhanced = next(item for item in page.evidences if item.source_type == "enhanced_ocr")
    assert engine.calls == 2
    assert reviewer.calls == 0
    assert enhanced.preprocessing_profile == "orientation_90_clockwise"
    assert enhanced.layout_json is not None


def test_low_quality_ocr_text_remains_pending_instead_of_using_certificate_rules() -> None:
    result = classify_page_text("检测专用章\n口 2 日\n60020")

    assert result.certificate_type == "待确认"
    assert result.confidence == "low"


def test_food_license_reassembles_dates_printed_as_separate_columns() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n"
                    "2026\n02\n26\n年\n月\n日\n"
                    "2031\n02\n25\n有效日期至：\n年\n月\n日"
                ),
            )
        ],
        today=date(2026, 7, 18),
    )

    assert result.expiry_date == "2031-02-25"
    assert result.rule_code == "FOOD_LICENSE_LATEST_DATE"


def test_primary_result_prefers_monitored_certificate_over_business_license() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(page_number=1, source="ocr", text="营业执照"),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="检测报告\n签发日期 2025年09月06日",
            ),
        ],
        today=date(2026, 7, 18),
    )

    assert result.certificate_type == "检测报告"
    assert result.expiry_date == "2026-09-06"


@pytest.mark.parametrize(
    ("raw_date", "expected"),
    [
        ("2026-6-25", "2026-06-25"),
        ("2026.6.25", "2026-06-25"),
        ("2026/6/25", "2026-06-25"),
        ("2026年6月25日", "2026-06-25"),
    ],
)
def test_monitor_date_rule_normalizes_supported_date_formats(
    raw_date: str,
    expected: str,
) -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=f"检测报告\n签发日期 {raw_date}",
            )
        ],
        today=date(2026, 1, 1),
    )

    assert result.key_date == expected


def test_monitor_date_rule_repairs_ocr_characters_only_inside_labeled_date_region() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n样品编号 GOSB-12\n签发日期 202G年O7月2S日",
            )
        ],
        today=date(2026, 1, 1),
    )

    assert result.key_date == "2026-07-25"
    assert result.expiry_date == "2027-07-25"
    assert result.rule_code == "ISSUE_DATE_PLUS_ONE_YEAR"
    assert "样品编号 GOSB-12" not in (result.evidence_text or "")


def test_monitor_date_rule_keeps_invalid_repaired_date_pending() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n签发日期 202G年19月39日",
            )
        ],
        today=date(2026, 1, 1),
    )

    assert result.status == "pending"
    assert result.key_date is None


def test_business_license_with_one_date_is_treated_as_long_term() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n成立日期 2020年01月01日\n营业期限 长期",
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "营业执照"
    assert result.key_date == "2020-01-01"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_business_license_with_blank_end_date_is_long_term_even_with_approval_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n成立日期 2012年06月14日\n"
                    "营业期限 2012年06月14日至 年 月 日\n"
                    "核准日期 2021年08月23日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "营业执照"
    assert result.key_date == "2012-06-14"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_business_license_ignores_unlabeled_stamp_date_when_no_expiry_field() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n名称 广东金卖兴食品科技有限公司\n"
                    "成立日期 2023年12月13日\n住所 普宁市\n"
                    "2025年06月22日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "营业执照"
    assert result.key_date == "2023-12-13"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


@pytest.mark.parametrize(
    ("label", "raw_date"),
    [
        ("核准日期", "2021年08月23日"),
        ("备案日期", "2023-10-12"),
        ("打印日期", "2025/10/09"),
    ],
)
def test_business_license_does_not_infer_long_term_from_unrelated_single_date(
    label: str,
    raw_date: str,
) -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=f"营业执照\n{label} {raw_date}",
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "营业执照"
    assert result.key_date is None
    assert result.expiry_date is None
    assert result.status == "pending"
    assert result.rule_code == "BUSINESS_LICENSE_DATE_AMBIGUOUS"


def test_business_license_with_two_dates_uses_later_date_as_expiry() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n成立日期 2020/01/01\n营业期限 2020.01.01 至 2030-12-31",
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.certificate_type == "营业执照"
    assert result.key_date == "2020-01-01"
    assert result.expiry_date == "2030-12-31"
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_EXPIRY"


def test_business_license_uses_explicit_term_expiry_and_ignores_approval_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n成立日期 2020年01月01日\n"
                    "核准日期 2021年02月02日\n营业期限至 2030年12月31日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.key_date == "2020-01-01"
    assert result.expiry_date == "2030-12-31"
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_EXPIRY"


def test_business_license_recognizes_vertically_split_term_as_long_term() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n成营经\n立\n日\n期\n2012年08月13日\n"
                    "业\n期\n限\n2012年08月13日至长期\n"
                    "登记机关\n2017年10月20日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.key_date == "2012-08-13"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_business_license_recognizes_standalone_long_term_with_split_labels() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=7,
                source="ocr",
                text=(
                    "营业执照\n江成营经\n立\n日期\n2014年06月26日\n"
                    "业\n期限\n长期\n登记机关\n2016年12月28日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.key_date == "2014-06-26"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_business_license_without_term_ignores_later_print_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=2,
                source="ocr",
                text=(
                    "营业执照\n本营业执照于2025年10月09日留存（打印）\n"
                    "成立日期\n出资额壹拾万整\n登记机关\n"
                    "2012年06月06日\n2025年10月09日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.key_date == "2012-06-06"
    assert result.expiry_date is None
    assert result.status == "normal"
    assert result.rule_code == "BUSINESS_LICENSE_LONG_TERM"


def test_business_license_does_not_treat_scope_word_long_term_as_license_term() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n成立日期 2020年01月01日\n"
                    "营业期限 2020年01月01日至2030年12月31日\n"
                    "经营范围 与客户建立长期合作关系"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )

    assert result.expiry_date == "2030-12-31"
    assert result.rule_code == "BUSINESS_LICENSE_EXPIRY"


@pytest.mark.parametrize(
    "party_label",
    [
        "委托单位",
        "委托方",
        "委托人",
        "送样单位",
        "送检单位",
        "受检单位",
        "样品提供单位",
        "报检单位",
        "客户名称",
    ],
)
def test_document_parties_matches_report_party_to_business_license(party_label: str) -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n名称\n广州示例食品有限公司\n法定代表人 张三",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text=f"检测报告\n{party_label}：广州示例食品有限公司\n样品名称 白菜",
            ),
        ]
    )

    assert result.business_company_name == "广州示例食品有限公司"
    assert result.report_party_names == ("广州示例食品有限公司",)
    assert result.company_match_status == "matched"
    assert party_label in result.company_match_detail


def test_document_parties_keeps_all_report_party_fields_and_marks_mismatch() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n企业名称 广州甲食品有限公司\n住所 广州市",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text=(
                    "检测报告\n委托单位：广州乙食品有限公司\n"
                    "送样单位：广州丙商贸有限公司\n检测日期 2026年07月01日"
                ),
            ),
        ]
    )

    assert result.business_company_name == "广州甲食品有限公司"
    assert result.report_party_names == ("广州乙食品有限公司", "广州丙商贸有限公司")
    assert result.company_match_status == "mismatch"
    assert "未匹配" in result.company_match_detail


def test_party_values_match_the_correct_field_when_report_names_repeat() -> None:
    result = analyze_party_values(
        "广州乙食品有限公司",
        ["广州甲食品有限公司", "广州乙食品有限公司"],
        report_party_fields=[
            "委托单位=广州甲食品有限公司",
            "送检单位=广州甲食品有限公司",
            "送样单位=广州乙食品有限公司",
        ],
    )

    assert result.company_match_status == "matched"
    assert "送样单位=广州乙食品有限公司" in result.company_match_detail
    assert "送检单位=广州甲食品有限公司" not in result.company_match_detail


def test_document_parties_ignores_field_words_and_disclaimer_sentences() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n名称 广州酒家集团利口福食品有限公司\n住所 广州市",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text=(
                    "检测报告\n委托单位 广州酒家集团利口福食品有限公司\n"
                    "委托方 地址\n委托人 送样\n"
                    "样品提供单位 所提供的样品和技术资料保密\n"
                    "客户名称 提供，本院（中心、省站）不对其真实性及完整性负责\n"
                    "本报告仅对委托单位所提供的样品负责\n"
                    "不得擅自使用检验结果进行宣传"
                ),
            ),
        ]
    )

    assert result.business_company_name == "广州酒家集团利口福食品有限公司"
    assert result.report_party_names == ("广州酒家集团利口福食品有限公司",)
    assert result.report_party_fields == (
        "委托单位=广州酒家集团利口福食品有限公司",
    )
    assert result.company_match_status == "matched"


def test_document_parties_rejects_labels_embedded_inside_prose() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "检测报告\n"
                    "本报告仅对委托单位所提供的样品负责\n"
                    "相关资料由送样单位提供，本院不对其真实性负责"
                ),
            )
        ]
    )

    assert result.report_party_names == ()
    assert result.report_party_fields == ()
    assert result.company_match_status == "pending"


def test_document_parties_accepts_common_non_company_organization_suffixes() -> None:
    for organization_name in (
        "广州市白云区放心食品厂",
        "广州市绿色农业合作社",
        "广州市食品检验中心",
        "广州市越秀区放心食品店",
    ):
        result = analyze_document_parties(
            [
                MonitorPageText(
                    page_number=1,
                    source="ocr",
                    text=f"检测报告\n送检单位 {organization_name}",
                )
            ]
        )

        assert result.report_party_names == (organization_name,)


def test_document_parties_marks_missing_side_as_pending() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="检测报告\n委托单位 广州示例食品有限公司",
            )
        ]
    )

    assert result.business_company_name is None
    assert result.report_party_names == ("广州示例食品有限公司",)
    assert result.company_match_status == "pending"
    assert "缺少营业执照公司名称" in result.company_match_detail


def test_document_parties_reads_business_name_when_label_is_split_across_lines() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n企业\n名称\n广州拆行食品有限公司\n"
                    "统一社会信用代码 91440100XXXXXXXXXX\n法定代表人 张三"
                ),
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="检测报告\n委托单位 广州拆行食品有限公司",
            ),
        ]
    )

    assert result.business_company_name == "广州拆行食品有限公司"
    assert result.company_match_status == "matched"


def test_document_parties_uses_business_license_features_when_marker_is_missing() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "企业\n名称：广州特征页食品有限公司\n"
                    "统一社会信用代码 91440100YYYYYYYYYY\n"
                    "住所 广州市白云区\n经营范围 食品销售"
                ),
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="检测报告\n送检单位 广州特征页食品有限公司",
            ),
        ]
    )

    assert result.business_company_name == "广州特征页食品有限公司"
    assert result.company_match_status == "matched"



def test_document_parties_reads_business_name_without_name_label() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n统一社会信用代码 91440100AAAAAAAAAA\n"
                    "广州无标签食品有限公司\n类型 有限责任公司\n成立日期 2020年01月01日"
                ),
            )
        ]
    )

    assert result.business_company_name == "广州无标签食品有限公司"


def test_document_parties_repairs_truncated_business_company_suffix() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n统一社会信用代码\n91440100BBBBBBBBBB\n"
                    "广州截断食品有限公\n类型 有限责任公司"
                ),
            )
        ]
    )

    assert result.business_company_name == "广州截断食品有限公司"


def test_document_parties_reads_business_name_between_credit_code_and_start_date() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "统一社会信用代码\n91440100CCCCCCCCCC\n"
                    "广州结构定位食品有限公司\n成立日期 2021年06月08日\n住所 广州市"
                ),
            )
        ]
    )

    assert result.business_company_name == "广州结构定位食品有限公司"


def test_document_parties_drops_ocr_field_fragments_before_business_name() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n统一社会信用代码91440300MA5FBP3W9C\n"
                    "名类住\n称型所\n深圳市裕元兴商\n有限责任公司\n"
                    "法定代表人\n林大泽\n成立日期\n2018年10月15日"
                ),
            )
        ]
    )

    assert result.business_company_name == "深圳市裕元兴商有限责任公司"


def test_document_parties_does_not_use_food_license_name_as_business_name() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n生产者名称：广东太古可口可乐有限公司\n"
                    "统一社会信用代码：91440000617401381E"
                ),
            ),
            MonitorPageText(
                page_number=2,
                source="text",
                text="检测报告\n委托单位：广东太古可口可乐有限公司",
            ),
        ]
    )

    assert result.business_company_name is None
    assert result.report_party_names == ("广东太古可口可乐有限公司",)
    assert result.company_match_status == "pending"
    assert "缺少营业执照公司名称" in result.company_match_detail


def test_document_parties_does_not_use_report_name_as_business_name() -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="text",
                text="检测报告\n委托单位：徐州国利食品有限公司",
            )
        ]
    )

    assert result.business_company_name is None
    assert result.report_party_names == ("徐州国利食品有限公司",)
    assert result.company_match_status == "pending"
    assert "缺少营业执照公司名称" in result.company_match_detail


@pytest.mark.parametrize(
    "noisy_value",
    [
        "名称 广州示例食品有限公司",
        "(Client)：广州示例食品有限公司",
        "Applicant：广州示例食品有限公司",
        "Customer 广州示例食品有限公司",
        "INSPECTED ENTITY 广州示例食品有限公司",
        "单位名称 广州示例食品有限公司",
        "广州示例食品有限公司 标称生产者 广州示例食品有限公司",
    ],
)
def test_document_parties_removes_field_labels_stuck_to_company_name(
    noisy_value: str,
) -> None:
    result = analyze_document_parties(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n名称 广州示例食品有限公司\n法定代表人 张三",
            ),
            MonitorPageText(
                page_number=2,
                source="text",
                text=f"检测报告\n委托单位 {noisy_value}",
            ),
        ]
    )

    assert result.report_party_names == ("广州示例食品有限公司",)
    assert result.company_match_status == "matched"


def test_food_license_detail_sheet_attaches_to_preceding_license() -> None:
    page_texts = [
        MonitorPageText(
            page_number=1,
            source="ocr",
            text=(
                "食品生产许可证\n许可证编号 SC12345678901234\n"
                "发证日期 2022年10月28日\n有效期至 2027年10月27日"
            ),
        ),
        MonitorPageText(
            page_number=2,
            source="ocr",
            text="食品生产许可品种明细表\n食品类别 调味品\n品种明细 食醋",
        ),
    ]

    sections = segment_document_certificates(page_texts)

    assert len(sections) == 1
    assert sections[0].certificate_type == "食品生产许可证"
    assert sections[0].pages == tuple(page_texts)
    result = analyze_document_dates(page_texts, today=date(2026, 7, 22))
    assert result.expiry_date == "2027-10-27"
    assert result.status == "normal"


def test_document_summary_uses_newest_same_type_certificate_instance() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n许可证编号 SC11111111111111\n"
                    "发证日期 2021年03月19日\n有效期至 2026年03月18日"
                ),
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="营业执照\n名称 示例食品有限公司\n成立日期 2020年01月01日",
            ),
            MonitorPageText(
                page_number=3,
                source="ocr",
                text=(
                    "食品生产许可证\n许可证编号 SC22222222222222\n"
                    "发证日期 2026年04月10日\n有效期至 2031年04月09日"
                ),
            ),
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "食品生产许可证"
    assert result.expiry_date == "2031-04-09"
    assert result.status == "normal"


def test_pending_business_license_does_not_hide_valid_inspection_report() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n统一社会信用代码 91440100XXXXXXXXXX\n核准日期 2025年01月02日",
            ),
            MonitorPageText(
                page_number=2,
                source="ocr",
                text="检测报告\n报告签发日期 2026年03月06日",
            ),
        ],
        today=date(2026, 7, 22),
    )

    assert result.certificate_type == "检测报告"
    assert result.key_date == "2026-03-06"
    assert result.status == "normal"


def test_food_license_incomplete_expiry_label_does_not_use_issue_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n许可证编号 SC12345678901234\n"
                    "发证日期 2022年01月04日\n有效期至 年 月 日\n"
                    "生产日期 2025年06月01日"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.status == "pending"
    assert result.expiry_date is None
    assert result.rule_code == "FOOD_LICENSE_DATE_INCOMPLETE"


def test_food_license_reconstructs_split_column_expiry_by_label_context() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n发证日期 2024年01月03日\n"
                    "有效期至\n2029年\n01月\n02日"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.expiry_date == "2029-01-02"
    assert result.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"


def test_food_license_expiry_label_does_not_consume_later_issue_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n有效日期至：\n专用章\n"
                    "发证日期：2022年01月04日"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.status == "pending"
    assert result.expiry_date is None
    assert result.rule_code == "FOOD_LICENSE_DATE_INCOMPLETE"


def test_food_license_reconstructs_reordered_expiry_fragments_from_issue_date() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n发证日期：2026年04月10日\n"
                    "04月\n09\n2031\n有效日期至：\n月\n日"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.expiry_date == "2031-04-09"
    assert result.rule_code == "FOOD_LICENSE_RECONSTRUCTED_EXPIRY"


def test_food_license_reconstructs_expiry_when_ocr_drops_expected_day() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n有效日期至：\n发证日期：\n"
                    "2029\n2024\n年\n01\n01\n日\n"
                    "发证日期：\n2024\n01\n03\n年01月\n"
                    "有效日期至：\n日\n2029"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.expiry_date == "2029-01-02"
    assert result.rule_code == "FOOD_LICENSE_RECONSTRUCTED_EXPIRY"


def test_food_license_reconstructs_duplicate_two_column_layout() -> None:
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n有效日期至：\n发证日期：\n"
                    "2031\n2026\n年\n年\n03\n03\n11\n"
                    "2026\n03\n12\n发证日期：\n年月\n"
                    "2031\n03\n有效日期至：\n年\n月"
                ),
            )
        ],
        today=date(2026, 7, 22),
    )

    assert result.expiry_date == "2031-03-11"
    assert result.rule_code == "FOOD_LICENSE_RECONSTRUCTED_EXPIRY"


def test_extract_certificate_date_candidates_preserves_selected_rejected_and_conflicting_values(
) -> None:
    page = MonitorPageText(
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

    candidates = extract_certificate_date_candidates(
        [page],
        certificate_type="检测报告",
        today=date(2026, 7, 22),
    )

    assert [
        (
            item.label,
            item.normalized_value,
            item.source_type,
            item.decision_status,
            item.rejection_reason,
        )
        for item in candidates
        if item.field_type == "key_date"
    ] == [
        ("报告签发日期", "2025-07-25", "ocr", "selected", None),
        (
            "报告签发日期",
            "2025-07-26",
            "enhanced_ocr",
            "pending",
            "同优先级日期与当前采用值冲突，需人工确认。",
        ),
        (
            "报告日期",
            "2025-07-20",
            "ocr",
            "rejected",
            "已有更高优先级的签发日期。",
        ),
        (
            "打印日期",
            "2025-07-30",
            "ocr",
            "rejected",
            "打印日期不能作为检测报告有效期起算日。",
        ),
    ]
    expiry_candidates = [item for item in candidates if item.field_type == "expiry_date"]
    assert [(item.normalized_value, item.decision_status) for item in expiry_candidates] == [
        ("2026-07-25", "selected")
    ]
    assert candidates[0].raw_value == "2025年07月25日"
    assert candidates[0].page_number == 1
    assert candidates[0].source_version == "rapidocr-1"
    assert candidates[1].preprocessing_profile == "keyword_crop"


def test_report_date_label_allows_ocr_character_spacing_and_keeps_raw_evidence() -> None:
    pages = [
        MonitorPageText(
            page_number=2,
            text="检测报告\n检 验 日 期：2026年07月20日",
        )
    ]

    candidates = extract_certificate_date_candidates(
        pages,
        certificate_type="检测报告",
        today=date(2026, 7, 28),
    )

    selected = next(
        item
        for item in candidates
        if item.field_type == "key_date" and item.decision_status == "selected"
    )
    assert selected.label == "检验日期"
    assert selected.normalized_value == "2026-07-20"
    assert selected.evidence_text == "检 验 日 期：2026年07月20日"


class _DetailedOcrEngine:
    def __init__(self, text: str, *, error_message: str | None = None) -> None:
        self.text = text
        self.error_message = error_message
        self.calls = 0

    def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
        self.calls += 1
        return OcrRecognition(
            text=self.text,
            lines=(),
            elapsed_ms=1.0,
            source_version="test-ocr",
            preprocessing_profile="original",
            error_message=self.error_message,
        )

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text


def test_structure_review_is_not_called_when_normal_ocr_is_enough(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "normal-ocr-enough.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    ocr_engine = _DetailedOcrEngine(
        "食品生产许可证\n发证日期 2022年10月28日\n有效期至 2027年10月27日"
    )
    reviewer = _DetailedOcrEngine("不应调用")
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((80, 120, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=ocr_engine,
        structure_reviewer=reviewer,
    )[0]

    assert reviewer.calls == 0
    assert [item.source_type for item in page.evidences] == ["ocr"]
    assert page.evidences[0].source_version == "test-ocr"


def test_clear_report_does_not_repeat_ocr_only_because_date_is_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "clear-report-without-date.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class ClearReportOcrEngine:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            texts = (
                "检测报告",
                "样品编号 SAMPLE20260726001",
                "样品名称 黄金鱼丸",
                "委托单位 测试食品有限公司",
                "检验项目 感官理化微生物指标",
                "检验结论 所检项目符合标准要求",
            )
            lines = tuple(
                OcrTextLine(
                    text=text,
                    confidence=0.97,
                    box=((10.0, top), (400.0, top), (400.0, top + 24.0), (10.0, top + 24.0)),
                )
                for text, top in zip(texts, range(10, 190, 30), strict=True)
            )
            return OcrRecognition(
                text="\n".join(texts),
                lines=lines,
                elapsed_ms=1.0,
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    ocr_engine = ClearReportOcrEngine()
    reviewer = _DetailedOcrEngine("不应调用")
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((240, 480, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=ocr_engine,
        structure_reviewer=reviewer,
    )[0]

    assert ocr_engine.calls == 1
    assert reviewer.calls == 0
    assert [item.source_type for item in page.evidences] == ["ocr"]


def test_structure_review_runs_only_after_normal_and_enhanced_ocr_are_insufficient(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "structure-review.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    ocr_engine = _DetailedOcrEngine("食品生产许可证")
    reviewer = _DetailedOcrEngine(
        "食品生产许可证\n发证日期 2022年10月28日\n有效期至 2027年10月27日"
    )
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((80, 120, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=ocr_engine,
        structure_reviewer=reviewer,
    )[0]

    assert reviewer.calls == 1
    assert [item.source_type for item in page.evidences] == ["ocr", "structure_ocr"]
    assert "2027年10月27日" in page.text


def test_structure_review_failure_is_preserved_as_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "structure-review-failed.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    ocr_engine = _DetailedOcrEngine("食品生产许可证")
    reviewer = _DetailedOcrEngine("", error_message="版面模型推理失败")
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((80, 120, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=ocr_engine,
        structure_reviewer=reviewer,
    )[0]

    assert reviewer.calls == 1
    assert page.evidences[-1].source_type == "structure_ocr"
    assert page.evidences[-1].error_message == "版面模型推理失败"


def test_normal_ocr_failure_is_preserved_in_page_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "ocr-failed.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    ocr_engine = _DetailedOcrEngine("", error_message="主OCR推理失败")
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((80, 120, 3), dtype=np.uint8)},
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=ocr_engine)[0]

    ocr_evidence = next(item for item in page.evidences if item.source_type == "ocr")
    assert ocr_evidence.error_message == "主OCR推理失败"


def test_normal_ocr_line_coordinates_are_preserved_in_page_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "ocr-coordinates.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))

    class CoordinateEngine:
        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            return OcrRecognition(
                text="食品生产许可证",
                lines=(
                    OcrTextLine(
                        text="食品生产许可证",
                        confidence=0.98,
                        box=((10.0, 20.0), (210.0, 20.0), (210.0, 50.0), (10.0, 50.0)),
                    ),
                ),
                elapsed_ms=1.0,
                source_version="test-ocr",
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {0: np.zeros((80, 120, 3), dtype=np.uint8)},
    )
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.get_local_structure_reviewer",
        lambda: None,
    )

    page = extract_pdf_page_texts(pdf_path, ocr_engine=CoordinateEngine())[0]
    evidence = next(item for item in page.evidences if item.source_type == "ocr")
    layout = json.loads(evidence.layout_json or "null")

    assert layout == [
        {
            "text": "食品生产许可证",
            "confidence": 0.98,
            "box": [[10.0, 20.0], [210.0, 20.0], [210.0, 50.0], [10.0, 50.0]],
        }
    ]


def test_missing_local_ocr_engine_is_preserved_as_page_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "missing-ocr-engine.pdf"
    _write_image_pdf(pdf_path, Image.new("RGB", (595, 842), "white"))
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.get_local_ocr_engine",
        lambda: None,
    )
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.get_local_structure_reviewer",
        lambda: None,
    )

    page = extract_pdf_page_texts(pdf_path)[0]

    ocr_evidence = next(item for item in page.evidences if item.source_type == "ocr")
    assert "不可用" in (ocr_evidence.error_message or "")


def test_structure_review_failure_on_one_page_does_not_stop_later_pages(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pdf_path = tmp_path / "two-difficult-pages.pdf"
    pdf = canvas.Canvas(str(pdf_path), pagesize=(595, 842))
    image = Image.new("RGB", (595, 842), "white")
    for _ in range(2):
        pdf.drawImage(ImageReader(image), 0, 0, width=595, height=842)
        pdf.showPage()
    pdf.save()

    ocr_engine = _DetailedOcrEngine("食品生产许可证")

    class SequenceReviewer:
        def __init__(self) -> None:
            self.calls = 0

        def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
            self.calls += 1
            if self.calls == 1:
                return OcrRecognition(
                    text="",
                    lines=(),
                    elapsed_ms=1.0,
                    source_version="test-structure",
                    preprocessing_profile="structure_review",
                    error_message="第一页版面复核失败",
                )
            return OcrRecognition(
                text="食品生产许可证\n有效期至 2028年06月30日",
                lines=(),
                elapsed_ms=1.0,
                source_version="test-structure",
                preprocessing_profile="structure_review",
            )

        def recognize(self, image: np.ndarray) -> str:
            return self.recognize_detailed(image).text

    reviewer = SequenceReviewer()
    monkeypatch.setattr(
        "app.services.monitor_date_rule_service.render_pdf_pages_for_ocr",
        lambda *_args, **_kwargs: {
            0: np.zeros((80, 120, 3), dtype=np.uint8),
            1: np.zeros((80, 120, 3), dtype=np.uint8),
        },
    )

    pages = extract_pdf_page_texts(
        pdf_path,
        ocr_engine=ocr_engine,
        structure_reviewer=reviewer,
    )

    assert reviewer.calls == 2
    assert pages[0].evidences[-1].error_message == "第一页版面复核失败"
    assert "2028年06月30日" in pages[1].text



def test_extracts_food_license_special_fields_with_independent_cleaning() -> None:
    pages = [
        MonitorPageText(
            page_number=1,
            text=(
                "食品生产许可证\n"
                "生产者名称：广州示例食品有限公司\n"
                "许可证编号：SC12345678901234\n"
                "食品类别：调味品\n"
                "许可范围：食醋、酱油"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    assert [(item.field_type, item.normalized_value) for item in candidates] == [
        ("license_number", "SC12345678901234"),
        ("food_category", "调味品"),
        ("licensed_scope", "食醋、酱油"),
    ]
    assert all(item.decision_status == "selected" for item in candidates)
    assert all(item.page_number == 1 for item in candidates)


def test_food_license_keeps_food_and_production_categories_separate() -> None:
    pages = [
        MonitorPageText(
            page_number=1,
            text=(
                "食品生产许可证\n"
                "食品类别：食品\n"
                "生产类别：调味品"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    assert {
        (item.field_type, item.normalized_value) for item in candidates
    } == {
        ("food_category", "食品"),
        ("production_category", "调味品"),
    }


def test_food_license_detail_table_extracts_multi_value_category_and_scope() -> None:
    pages = [
        MonitorPageText(
            page_number=8,
            text=(
                "食品生产许可品种明细表\n"
                "食品、食品添加剂类别 类别编号 类别名称 品种明细\n"
                "食品 0607 饮料 植物蛋白饮料\n"
                "食品 1401 茶叶及相关制品 茶叶"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    assert [
        (item.field_type, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [
        ("production_category", "饮料；茶叶及相关制品", "selected"),
        ("licensed_scope", "植物蛋白饮料；茶叶", "selected"),
    ]


def test_food_license_detail_table_extracts_vertically_ordered_categories() -> None:
    pages = [
        MonitorPageText(
            page_number=7,
            text=(
                "食品生产许可品种明细表\n生产者名称：滕州示例食品有限公司\n"
                "序号\n食品、食品添加剂类别\n类别编号\n类别名称\n品种明细\n备注\n"
                "1\n粮食加工品\n0104\n其他粮食加工品\n玉米碴、玉米粉\n"
                "2\n调味品\n0305\n调味料\n复合调味粉\n"
                "说明：本页应与许可证同时使用"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    production = next(
        item for item in candidates if item.field_type == "production_category"
    )
    assert production.normalized_value == "粮食加工品；调味品"
    assert production.decision_status == "selected"


def test_food_license_detail_table_merges_categories_across_pages() -> None:
    pages = [
        MonitorPageText(
            page_number=7,
            text=(
                "食品生产许可品种明细表\n食品、食品添加剂类别\n"
                "类别编号\n类别名称\n品种明细\n"
                "1\n粮食加工品\n0104\n其他粮食加工品\n玉米粉"
            ),
        ),
        MonitorPageText(
            page_number=8,
            text=(
                "食品生产许可品种明细表\n食品、食品添加剂类别\n"
                "类别编号\n类别名称\n品种明细\n"
                "2\n调味品\n0305\n调味料\n复合调味粉"
            ),
        ),
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    production = [
        item for item in candidates if item.field_type == "production_category"
    ]
    assert [
        (item.normalized_value, item.decision_status) for item in production
    ] == [("粮食加工品；调味品", "selected")]


def test_food_license_table_header_does_not_create_food_additive_category() -> None:
    candidates = extract_certificate_special_field_candidates(
        [
            MonitorPageText(
                page_number=3,
                text=(
                    "食品生产许可品种明细表\n食品、食品添加剂类别\n"
                    "类别编号\n类别名称\n品种明细\n备注\n"
                    "1\n调味品\n0305\n调味料\n复合调味酱\n说明"
                ),
            )
        ],
        certificate_type="食品生产许可证",
    )

    production_values = {
        item.normalized_value
        for item in candidates
        if item.field_type == "production_category"
    }
    assert production_values == {"调味品"}


def test_classifies_food_license_detail_when_table_title_is_corrupted() -> None:
    result = classify_page_text(
        "食品生产许可品秋场表\n生产者名称 惠州示例食品有限公司\n"
        "序号\n食品、食品添加剂类别\n类别编号\n类别名称\n备注\n"
        "1\n调味品\n0305\n调味料"
    )

    assert result.certificate_type == "食品生产许可证"
    assert "生产许可标题残片 + 多个明细表头" in result.reasons


def test_food_license_detail_table_title_is_not_a_scope_value() -> None:
    candidates = extract_certificate_special_field_candidates(
        [MonitorPageText(page_number=8, text="食品生产许可品种明细表")],
        certificate_type="食品生产许可证",
    )

    assert not any(
        item.field_type == "licensed_scope" and item.normalized_value == "表"
        for item in candidates
    )


def test_extracts_inspection_report_number_and_product_name() -> None:
    pages = [
        MonitorPageText(
            page_number=3,
            text=(
                "检测报告\n"
                "报告编号：GZJC-2026-0018\n"
                "样品名称：大白菜\n"
                "委托单位：广州示例食品有限公司"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="检测报告",
    )

    assert [(item.field_type, item.normalized_value) for item in candidates] == [
        ("report_number", "GZJC-2026-0018"),
        ("product_name", "大白菜"),
    ]
    assert all(item.source_type == "pdf_text" for item in candidates)
    assert all(item.page_number == 3 for item in candidates)


def test_extracts_food_license_issuing_authority() -> None:
    pages = [
        MonitorPageText(
            page_number=2,
            text=(
                "食品生产许可证\n"
                "许可证编号：SC12345678901234\n"
                "发证机关：广州市市场监督管理局"
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    assert (
        "issuing_authority",
        "广州市市场监督管理局",
    ) in {(item.field_type, item.normalized_value) for item in candidates}


def test_report_company_candidates_keep_distinct_roles_selected() -> None:
    pages = [
        MonitorPageText(
            page_number=3,
            text=(
                "检测报告\n"
                "委托单位：广州采购有限公司\n"
                "生产单位：佛山生产有限公司"
            ),
        )
    ]

    candidates = extract_certificate_company_candidates(
        pages,
        certificate_type="检测报告",
    )

    assert [
        (item.label, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [
        ("委托单位", "广州采购有限公司", "selected"),
        ("生产单位", "佛山生产有限公司", "selected"),
    ]


def test_business_company_candidate_accepts_fragmented_name_label() -> None:
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(
                page_number=2,
                text=(
                    "营业执照\n统一社会信用代码 91441322MAE26RFE0C\n"
                    "称惠州市乐彬鲜诺农产品有限公司\n法定代表人 陈经伟"
                ),
            )
        ],
        certificate_type="营业执照",
    )

    assert [
        (item.label, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [("名称", "惠州市乐彬鲜诺农产品有限公司", "selected")]


def test_business_company_candidate_reassembles_split_name_and_suffix() -> None:
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(
                page_number=4,
                text=(
                    "营业执照\n统一社会信用代码 91440300MA5FBP3W9C\n"
                    "名类住\n称\n深圳市裕元兴商\n型\n有限责任公司\n所\n"
                    "法定代表人 林大泽\n成立日期 2018年10月15日"
                ),
            )
        ],
        certificate_type="营业执照",
    )

    assert [
        (item.label, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [("名称", "深圳市裕元兴商有限责任公司", "selected")]


def test_classifies_business_license_when_title_is_embedded_in_noisy_text() -> None:
    result = classify_page_text(
        "经营范围 食品生产\n负责人 莫世军\n统一社会信用代码 291451423199750318P\n"
        "型 有限责任公司\n称 龙州示例糖业有限公司\n"
        "业执照（副本）\n注册日期 2019年03月05日\n登记机关 市场监督管理局"
    )

    assert result.certificate_type == "营业执照"
    assert "营业执照标题碎片 + 至少两个登记字段" in result.reasons


def test_food_license_title_outranks_business_license_word_in_scope_note() -> None:
    result = classify_page_text(
        "食品生产许可证\n许可证编号 SC12345678901234\n"
        "生产者名称 广州示例食品有限公司\n"
        "经营范围 凭营业执照依法自主开展经营活动\n"
        "发证机关 广州市市场监督管理局"
    )

    assert result.certificate_type == "食品生产许可证"


def test_business_company_candidate_reads_name_before_split_name_suffix() -> None:
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(
                page_number=25,
                text=(
                    "营业执照\n统一社会信用代码 91440783MA4UN7DN7Y\n"
                    "名类\n广东圣迪乐村生态食品有限公司\n注册资本人民币陆仟万元\n"
                    "称\n型有限责任公司\n成立日期 2016年04月01日"
                ),
            )
        ],
        certificate_type="营业执照",
    )

    assert [
        (item.label, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [("名称", "广东圣迪乐村生态食品有限公司", "selected")]


def test_report_company_candidate_ignores_later_page_conflict() -> None:
    pages = [
        MonitorPageText(page_number=1, text="检测报告\n委托单位：广州甲有限公司"),
        MonitorPageText(page_number=2, text="委托单位：广州乙有限公司"),
    ]

    candidates = extract_certificate_company_candidates(
        pages,
        certificate_type="检测报告",
    )

    assert [
        (item.normalized_value, item.decision_status) for item in candidates
    ] == [("广州甲有限公司", "selected")]


def test_field_candidate_prefers_coordinate_bearing_ocr_evidence() -> None:
    text = "食品生产许可证\n许可证编号：SC12345678901234"
    pages = [
        MonitorPageText(
            page_number=1,
            text=text,
            source="mixed",
            evidences=(
                MonitorTextEvidence(
                    source_type="pdf_text",
                    raw_text=text,
                    source_version="pypdf-5",
                ),
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text=text,
                    source_version="PP-OCRv5_mobile",
                    confidence=0.95,
                    layout_json=(
                        '[{"text":"许可证编号：SC12345678901234",'
                        '"box":[[20,50],[320,50],[320,80],[20,80]]}]'
                    ),
                ),
            ),
        )
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="食品生产许可证",
    )

    number = next(item for item in candidates if item.field_type == "license_number")
    assert number.source_type == "ocr"
    assert number.source_version == "PP-OCRv5_mobile"


@pytest.mark.parametrize(
    ("certificate_type", "text", "expected_company", "expected_fields"),
    [
        (
            "食品经营许可证",
            (
                "食品经营许可证\n"
                "经营者名称：广州经营食品有限公司\n"
                "许可证编号：JY14400001234567\n"
                "发证机关：广州市市场监督管理局\n"
                "经营项目：预包装食品销售"
            ),
            ("经营者名称", "广州经营食品有限公司"),
            {
                ("license_number", "JY14400001234567"),
                ("issuing_authority", "广州市市场监督管理局"),
                ("licensed_scope", "预包装食品销售"),
            },
        ),
        (
            "动物防疫条件合格证",
            (
                "动物防疫条件合格证\n"
                "单位名称：佛山养殖有限公司\n"
                "代码编号：410927505200006\n"
                "发证机关：佛山市农业农村局\n"
                "经营范围：生猪养殖"
            ),
            ("单位名称", "佛山养殖有限公司"),
            {
                ("license_number", "410927505200006"),
                ("issuing_authority", "佛山市农业农村局"),
                ("licensed_scope", "生猪养殖"),
            },
        ),
        (
            "清真食品生产经营证明",
            (
                "清真食品生产经营证明\n"
                "企业名称：广州清真食品有限公司\n"
                "No.2025003\n"
                "发证机关：广州市民族宗教事务局\n"
                "生产经营范围：肉制品加工"
            ),
            ("企业名称", "广州清真食品有限公司"),
            {
                ("license_number", "2025003"),
                ("issuing_authority", "广州市民族宗教事务局"),
                ("licensed_scope", "肉制品加工"),
            },
        ),
        (
            "食盐定点生产企业证书",
            (
                "食盐定点生产企业证书\n"
                "企业名称：广东盐业有限公司\n"
                "证书编号：SD-2025-001\n"
                "发证机关：广东省工业和信息化厅\n"
                "生产品种：精制盐"
            ),
            ("企业名称", "广东盐业有限公司"),
            {
                ("license_number", "SD-2025-001"),
                ("issuing_authority", "广东省工业和信息化厅"),
                ("production_category", "精制盐"),
            },
        ),
    ],
)
def test_extracts_dynamic_qualification_field_templates(
    certificate_type: str,
    text: str,
    expected_company: tuple[str, str],
    expected_fields: set[tuple[str, str]],
) -> None:
    pages = [MonitorPageText(page_number=1, text=text)]

    company_candidates = extract_certificate_company_candidates(
        pages,
        certificate_type=certificate_type,
    )
    field_candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type=certificate_type,
    )

    assert [(item.label, item.normalized_value) for item in company_candidates] == [
        expected_company
    ]
    assert {
        (item.field_type, item.normalized_value) for item in field_candidates
    } == expected_fields


def test_dynamic_qualification_keeps_issue_and_expiry_dates_separate() -> None:
    pages = [
        MonitorPageText(
            page_number=1,
            text=(
                "食品经营许可证\n"
                "发证日期：2024年01月03日\n"
                "有效期至：2029年01月02日"
            ),
        )
    ]

    candidates = extract_certificate_date_candidates(
        pages,
        certificate_type="食品经营许可证",
        today=date(2026, 7, 26),
    )

    assert [
        (item.field_type, item.normalized_value, item.decision_status)
        for item in candidates
    ] == [
        ("key_date", "2024-01-03", "selected"),
        ("expiry_date", "2029-01-02", "selected"),
    ]


def test_food_production_license_explicit_expiry_candidate_is_selected() -> None:
    candidates = extract_certificate_date_candidates(
        [
            MonitorPageText(
                page_number=6,
                text=(
                    "食品生产许可证\n生产者名称：广州示例食品有限公司\n"
                    "许可证编号：SC10444011300626\n"
                    "发证日期：2025年10月10日\n有效日期至：2030年10月09日"
                ),
            )
        ],
        certificate_type="食品生产许可证",
        today=date(2026, 7, 28),
    )

    expiry = next(item for item in candidates if item.field_type == "expiry_date")
    assert expiry.normalized_value == "2030-10-09"
    assert expiry.decision_status == "selected"
    assert expiry.rejection_reason is None


def test_unknown_document_extracts_pending_date_candidates_only() -> None:
    """类型未确认页也提取日期候选（pending），供人工确认时参考，但不自动选中。"""
    candidates = extract_certificate_date_candidates(
        [
            MonitorPageText(
                page_number=1,
                text="无法确认资料类型\n有效期至：2028年12月31日",
            )
        ],
        certificate_type="待确认",
        today=date(2026, 7, 28),
    )

    assert len(candidates) == 1
    assert candidates[0].normalized_value == "2028-12-31"
    assert candidates[0].decision_status == "pending"
    assert all(c.decision_status != "selected" for c in candidates)


def test_special_field_conflicts_keep_first_tentative_and_require_review() -> None:
    pages = [
        MonitorPageText(page_number=1, text="检测报告\n报告编号：BG-001"),
        MonitorPageText(page_number=2, text="检测报告\n报告编号：BG-002"),
    ]

    candidates = extract_certificate_special_field_candidates(
        pages,
        certificate_type="检测报告",
    )

    assert [item.normalized_value for item in candidates] == ["BG-001", "BG-002"]
    assert candidates[0].decision_status == "selected"
    assert candidates[0].rejection_reason is None
    assert candidates[1].decision_status == "pending"
    assert candidates[1].rejection_reason == "识别到多个报告编号，需人工确认。"


def test_food_license_scope_rejects_table_header_remark() -> None:
    candidates = extract_certificate_special_field_candidates(
        [
            MonitorPageText(
                page_number=2,
                text=(
                    "食品生产许可证\n许可证编号：SC11644132214672\n"
                    "食品生产许可品种明细表\n类别编号\n类别名称\n"
                    "品种明细\n备注"
                ),
            )
        ],
        certificate_type="食品生产许可证",
    )

    assert not any(
        item.field_type == "licensed_scope" and item.normalized_value == "备注"
        for item in candidates
    )


def test_report_number_stops_before_commission_number_and_page_text() -> None:
    candidates = extract_certificate_special_field_candidates(
        [
            MonitorPageText(
                page_number=1,
                text=(
                    "检测报告\n报告编号：WQS20260243 "
                    "委托编号：202400716-18 第 1 页 共 2 页"
                ),
            )
        ],
        certificate_type="检测报告",
    )

    report_number = next(
        item for item in candidates if item.field_type == "report_number"
    )
    assert report_number.normalized_value == "WQS20260243"


def test_report_product_name_rejects_unfilled_english_header() -> None:
    candidates = extract_certificate_special_field_candidates(
        [MonitorPageText(page_number=1, text="检测报告\n样品名称：SampleName")],
        certificate_type="检测报告",
    )

    assert not any(item.field_type == "product_name" for item in candidates)


def test_business_license_single_date_without_long_term_goes_pending() -> None:
    """T1.1: 营业期限行只有一个日期且无长期/至/截止标记时，不再误判长期有效。"""
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "营业执照\n企业名称：北京名称科技有限公司\n"
                    "成立日期 2010年01月01日\n"
                    "营业期限 2028年06月30日\n"
                    "登记机关\n北京市市场监督管理局"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )
    assert result.status == "pending"
    assert result.rule_code == "BUSINESS_LICENSE_SINGLE_DATE_AMBIGUOUS"
    assert result.expiry_date is None


def test_food_license_ignores_far_future_ocr_noise_date() -> None:
    """T1.2: 食品证最晚日期过滤 today+20年 外的 OCR 噪点日期。"""
    result = analyze_document_dates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text=(
                    "食品生产许可证\n生产者名称：北京名称科技有限公司\n"
                    "发证日期 2021年05月10日\n"
                    "有效期至 2026年05月09日\n"
                    "2099年12月31日"
                ),
            )
        ],
        today=date(2026, 7, 21),
    )
    assert result.expiry_date == "2026-05-09"
    assert result.status == "expired"


def test_company_name_with_label_substring_not_truncated() -> None:
    """T1.3: 公司名包含'名称'等标签子串时不被截断。"""
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="营业执照\n企业名称：北京名称科技有限公司 统一社会信用代码 91110000",
            )
        ],
        certificate_type="营业执照",
    )
    selected = [c for c in candidates if c.decision_status == "selected"]
    assert any("北京名称科技有限公司" in c.raw_value for c in selected)


def test_three_category_classification_food_related_fallback() -> None:
    """T3: 细分不出的食品证件归 food_related（不丢 unknown）。"""
    result = classify_page_text("食品添加剂生产企业备案登记 备案编号 37000012345 生产者名称 某某公司 有效期至 2028年")
    assert result.certificate_type == "food_related"


def test_three_category_business_license_strong_signal() -> None:
    """T3: 营业执照强信号（信用代码+登记字段+执照字样）直接判定。"""
    result = classify_page_text(
        "营业执照 统一社会信用代码 91371600MA3C0AQD2Q "
        "名称 滨州高盛食品有限公司 成立日期 2015年11月17日 法定代表人 韩茹泰"
    )
    assert result.certificate_type == "营业执照"


def test_three_category_report_strong_signal() -> None:
    """T3: 检测报告强信号（报告编号+报告字段）直接判定。"""
    result = classify_page_text(
        "检验报告 报告编号 FQJ09005500482 样品名称 冷冻分割鸡肉 委托单位 滨州高盛食品有限公司 检测结果 合格"
    )
    assert result.certificate_type == "检测报告"


def test_bare_company_name_extraction_for_food_certificates() -> None:
    """T3b: 食品证件裸正文公司名提取（无标签格式）。"""
    candidates = extract_certificate_company_candidates(
        [
            MonitorPageText(
                page_number=1,
                source="ocr",
                text="中国商品条码系统成员证书 滨州高盛食品有限公司 有效期至 2027年02月07日",
            )
        ],
        certificate_type="商品条码系统成员证书",
    )
    selected = [c for c in candidates if c.decision_status == "selected"]
    assert any("滨州高盛食品有限公司" in c.normalized_value for c in selected)


def test_short_report_number_splits_different_reports() -> None:
    """T4: 不同报告编号（短编号）不合并。"""
    sections = segment_document_certificates(
        [
            MonitorPageText(page_number=1, source="text", text="检验报告\n报告编号 A001\n样品名称 苹果"),
            MonitorPageText(page_number=2, source="text", text="检验报告\n报告编号 B002\n样品名称 梨"),
        ]
    )
    assert len(sections) == 2


def test_rules_config_loading_and_fallback() -> None:
    """T2: 配置加载 + 回退标记。"""
    from app.services.monitor_date_rule_service import (
        _CERTIFICATE_RULES_CONFIG_PATH,
        certificate_rules_fallback_active,
        load_certificate_rules,
    )

    config = load_certificate_rules(force_reload=True)
    assert config["ruleset_version"] == "certificate-rules-v1"
    assert "food_related" in config["categories"]
    assert _CERTIFICATE_RULES_CONFIG_PATH.exists()
    # 正常加载时回退标记为 False
    assert certificate_rules_fallback_active() is False
