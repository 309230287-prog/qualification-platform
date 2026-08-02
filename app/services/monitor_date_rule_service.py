from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import cv2
from pypdf import PdfReader

logger = logging.getLogger(__name__)

from app.services.local_ocr_service import (
    LocalOcrEngine,
    OcrRecognition,
    RapidOcrEngine,
    build_difficult_ocr_variants,
    build_keyword_crops,
    get_local_ocr_engine,
    get_local_ocr_engines,
    get_local_structure_reviewer,
    is_orientation_suspicious,
    recognize_with_details,
    render_pdf_pages_for_ocr,
)

_EXPLICIT_EXPIRY_LABELS = (
    "登记有效期至",
    "有效截止日期",
    "有效期截止",
    "有效日期至",
    "有效期至",
    "有效截止",
)
_ISSUE_DATE_LABELS = (
    "报告签发日期",
    "签发日期",
    "签发且期",
    "签发风期",
    "签发早期",
    "签发日",
)
_CERTIFICATE_ISSUE_DATE_LABELS = ("发证日期", "颁发日期", "签发日期")
_APPROVAL_DATE_LABELS = ("批准日期",)
_VERIFICATION_DATE_LABELS = ("验讫日期",)
_COMPLETION_DATE_LABELS = ("完成日期",)
_REPORT_DATE_LABELS = ("报告日期",)
_INSPECTION_LABELS = (
    "样品检测日期",
    "检测日期",
    "检验日期",
    "检测周期",
    "检验周期",
)
_REPORT_DATE_RULES = (
    ("ISSUE_DATE_PLUS_ONE_YEAR", _ISSUE_DATE_LABELS, False),
    ("APPROVAL_DATE_PLUS_ONE_YEAR", _APPROVAL_DATE_LABELS, False),
    ("VERIFICATION_DATE_PLUS_ONE_YEAR", _VERIFICATION_DATE_LABELS, False),
    ("COMPLETION_DATE_PLUS_ONE_YEAR", _COMPLETION_DATE_LABELS, False),
    ("REPORT_DATE_PLUS_ONE_YEAR", _REPORT_DATE_LABELS, False),
    ("INSPECTION_PLUS_ONE_YEAR", _INSPECTION_LABELS, True),
)
_EXCLUDED_LABELS = (
    "生产日期",
    "抽送样日期",
    "抽样日期",
    "送样日期",
    "委托日期",
    "样品接收日期",
    "收样日期",
    "接样日期",
    "受理日期",
    "打印日期",
)
_CERTIFICATE_MARKERS = (
    ("检测报告", ("检验检测报告", "检测报告", "检验报告")),
    ("入境货物检验检疫证明", ("入境货物检验检疫证明",)),
    ("动物防疫条件合格证", ("动物防疫条件合格证",)),
    ("清真食品生产经营证明", ("清真食品生产经营证明", "清真食品生产经营证")),
    ("食品生产加工小作坊登记证", ("食品生产加工小作坊登记证", "小作坊登记证")),
    ("食品经营许可证", ("食品经营许可证",)),
    ("食品生产许可证", ("食品生产许可证",)),
    ("HACCP体系认证证书", ("HACCP体系认证证书",)),
    ("食品安全管理体系认证证书", ("食品安全管理体系认证证书", "食品安全管理体系", "ISO22000", "ISO 22000")),
    ("商品条码系统成员证书", ("商品条码系统成员证书", "条码系统成员证书", "GS1 China", "GS1")),
    ("产品检验报告说明", ("关于产品检验报告的说明",)),
    ("食盐定点生产企业证书", ("食盐定点生产企业证书",)),
    ("营业执照", ("营业执照",)),
    ("授权书", ("授权书",)),
)
_STANDALONE_TITLE_CERTIFICATE_TYPES = {
    "检测报告",
    "入境货物检验检疫证明",
    "动物防疫条件合格证",
    "清真食品生产经营证明",
    "食品经营许可证",
    "食品生产许可证",
    "HACCP体系认证证书",
    "产品检验报告说明",
    "食盐定点生产企业证书",
    "营业执照",
}
_STATUS_SEVERITY = {"normal": 0, "pending": 1, "warning": 2, "expired": 3}
_DATE_PATTERN = re.compile(
    r"(?<!\d)(20\d{2}|19\d{2})\s*[年\-\./]\s*(\d{1,2})\s*[月\-\./]"
    r"\s*(\d{1,2})\s*日?"
)
_LOOSE_OCR_DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2}|19\d{2})\s*年\s*(\d{1,2})\s+(\d{1,2})\s*日?")
_SEPARATED_OCR_DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2}|19\d{2})\s+(\d{1,2})\s+(\d{1,2})(?!\d)")
_OCR_DATE_CHARACTER_PATTERN = re.compile(
    r"(?<![0-9A-Za-z])([0-9GgbOoIl|ZSBs]{4})\s*[年\-\./]\s*"
    r"([0-9GgbOoIl|ZSBs]{1,2})\s*[月\-\./]\s*"
    r"([0-9GgbOoIl|ZSBs]{1,2})\s*日?"
)
_OCR_DATE_CHARACTER_MAP = str.maketrans(
    {
        "G": "6",
        "g": "6",
        "b": "6",
        "O": "0",
        "o": "0",
        "I": "1",
        "l": "1",
        "|": "1",
        "Z": "2",
        "S": "5",
        "s": "5",
        "B": "8",
    }
)
_OCR_TEXT_THRESHOLD = 32
_LABELED_DATE_LOOKAHEAD_LINES = 10
_REPORT_TABLE_DATE_LOOKAHEAD_LINES = 32
_BUSINESS_NAME_LABELS = ("企业名称", "公司名称", "名称")
_REGULATED_OPERATOR_LABELS = (
    "生产者名称",
    "食品经营者名称",
    "经营者名称",
)

_MAX_NORMAL_OCR_ATTEMPTS_PER_PAGE = 4
_REPORT_PARTY_LABELS = (
    "样品提供单位",
    "标称生产单位",
    "生产单位",
    "生产企业",
    "委托单位",
    "送样单位",
    "送检单位",
    "受检单位",
    "报检单位",
    "客户名称",
    "委托方",
    "委托人",
)
_FOOD_LICENSE_NUMBER_LABELS = (
    "食品生产许可证编号",
    "许可证编号",
    "证书编号",
)
_GENERIC_QUALIFICATION_NUMBER_LABELS = (
    "许可证编号",
    "证书编号",
    "代码编号",
    "备案编号",
    "编号",
    "No.",
    "NO.",
)
_FOOD_CATEGORY_LABELS = ("食品类别名称", "食品类别", "产品类别")
_PRODUCTION_CATEGORY_LABELS = ("生产类别", "产品类别", "生产品种")
_LICENSED_SCOPE_LABELS = (
    "许可范围",
    "生产范围",
    "品种明细",
)
FOOD_PRODUCTION_CATEGORY_NAMES = (
    "食用油、油脂及其制品",
    "可可及焙烤咖啡产品",
    "炒货食品及坚果制品",
    "茶叶及相关制品",
    "淀粉及淀粉制品",
    "薯类和膨化食品",
    "特殊医学用途配方食品",
    "婴幼儿配方食品",
    "特殊膳食食品",
    "粮食加工品",
    "糖果制品",
    "蔬菜制品",
    "水果制品",
    "水产制品",
    "食品添加剂",
    "冷冻饮品",
    "速冻食品",
    "方便食品",
    "肉制品",
    "乳制品",
    "调味品",
    "饮料",
    "罐头",
    "饼干",
    "酒类",
    "蛋制品",
    "豆制品",
    "蜂产品",
    "糕点",
    "食糖",
    "保健食品",
    "其他食品",
)
_QUALIFICATION_SCOPE_LABELS = (
    "生产经营范围",
    "经营项目",
    "经营范围",
    "许可范围",
    "生产范围",
)
_ISSUING_AUTHORITY_LABELS = (
    "发证机关",
    "登记机关",
    "颁发机关",
    "签发机关",
)
_REPORT_NUMBER_LABELS = ("检验报告编号", "检测报告编号", "报告编号", "报告号", "№")
_REPORT_PRODUCT_NAME_LABELS = (
    "样品/产品名称",
    "产品/样品名称",
    "受检样品名称",
    "样品名称",
    "产品名称",
)
_SPECIAL_FIELD_SPECS = {
    "营业执照": (
        ("issuing_authority", "登记/发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "食品生产许可证": (
        ("license_number", "许可证编号", _FOOD_LICENSE_NUMBER_LABELS),
        ("food_category", "食品类别", _FOOD_CATEGORY_LABELS),
        ("production_category", "生产类别", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "许可范围", _LICENSED_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "食品生产加工小作坊登记证": (
        ("license_number", "许可证编号", _FOOD_LICENSE_NUMBER_LABELS),
        ("food_category", "食品类别", _FOOD_CATEGORY_LABELS),
        ("production_category", "生产类别", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "许可范围", _LICENSED_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "食品经营许可证": (
        ("license_number", "许可证编号", _GENERIC_QUALIFICATION_NUMBER_LABELS),
        ("production_category", "生产类别", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "经营项目", _QUALIFICATION_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "动物防疫条件合格证": (
        ("license_number", "代码编号", _GENERIC_QUALIFICATION_NUMBER_LABELS),
        ("production_category", "生产类别", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "经营范围", _QUALIFICATION_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "清真食品生产经营证明": (
        ("license_number", "证明编号", _GENERIC_QUALIFICATION_NUMBER_LABELS),
        ("production_category", "生产类别", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "生产经营范围", _QUALIFICATION_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "食盐定点生产企业证书": (
        ("license_number", "证书编号", _GENERIC_QUALIFICATION_NUMBER_LABELS),
        ("production_category", "生产品种", _PRODUCTION_CATEGORY_LABELS),
        ("licensed_scope", "生产范围", _QUALIFICATION_SCOPE_LABELS),
        ("issuing_authority", "发证机关", _ISSUING_AUTHORITY_LABELS),
    ),
    "检测报告": (
        ("report_number", "报告编号", _REPORT_NUMBER_LABELS),
        ("product_name", "产品/样品名称", _REPORT_PRODUCT_NAME_LABELS),
    ),
}
_QUALIFICATION_CERTIFICATE_TYPES = {
    "食品生产许可证",
    "食品生产加工小作坊登记证",
    "食品经营许可证",
    "动物防疫条件合格证",
    "清真食品生产经营证明",
    "食盐定点生产企业证书",
}
_FIELD_STOP_LABELS = (
    "统一社会信用代码",
    "法定代表人",
    "负责人",
    "经营者",
    "住所",
    "注册地址",
    "经营场所",
    "样品名称",
    "样品编号",
    "规格型号",
    "检测日期",
    "检验日期",
    "报告日期",
    "签发日期",
    "标称生产者",
    "地址",
)
_ORGANIZATION_NAME_SUFFIXES = (
    "有限责任公司",
    "股份有限公司",
    "有限公司",
    "公司",
    "合作社",
    "经营部",
    "服务部",
    "销售部",
    "门市部",
    "研究院",
    "研究所",
    "检验所",
    "检测站",
    "学校",
    "学院",
    "大学",
    "医院",
    "中心",
    "商行",
    "超市",
    "餐厅",
    "酒店",
    "饭店",
    "工场",
    "作坊",
    "厂",
    "店",
)
_INVALID_PARTY_VALUES = {
    "地址",
    "送样",
    "送检",
    "受检",
    "报检",
    "委托",
    "客户",
    "样品",
    "单位",
    "名称",
    "无",
}
_INVALID_SPECIAL_FIELD_VALUES = {
    "备注",
    "品种明细",
    "类别名称",
    "类别编号",
    "食品、食品添加剂类别",
    "食品食品添加剂类别",
    "samplename",
    "sample name",
    "productname",
    "product name",
}
_INVALID_PARTY_PHRASES = (
    "所提供的样品",
    "提供的样品",
    "技术资料保密",
    "真实性",
    "完整性",
    "不对其",
    "本报告",
    "检验结果进行宣传",
    "检测结果进行宣传",
    "不得擅自",
    "仅对",
)
_DATE_CROP_KEYWORDS = (
    "有效日期至",
    "有效期至",
    "有效截止",
    "签发日期",
    "签发且期",
    "签发日",
    "验讫日期",
    "批准日期",
    "报告日期",
    "检测日期",
    "检验日期",
    "发证日期",
)

_CONTINUATION_PAGE_MARKERS = (
    "注意事项",
    "续表",
    "检验项目",
    "检测项目",
    "标准要求",
    "技术要求",
    "实测值",
    "检验结果",
    "检测结果",
    "单项判定",
    "附件",
    "附页",
    "品种明细",
)


@dataclass(frozen=True)
class MonitorTextEvidence:
    source_type: str
    raw_text: str
    source_version: str = "legacy"
    preprocessing_profile: str = "default"
    confidence: float | None = None
    layout_json: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class MonitorPageText:
    page_number: int
    text: str
    source: str = "text"
    evidences: tuple[MonitorTextEvidence, ...] = ()

    def __post_init__(self) -> None:
        if self.evidences:
            return
        source_type = "pdf_text" if self.source == "text" else self.source
        object.__setattr__(
            self,
            "evidences",
            (MonitorTextEvidence(source_type=source_type, raw_text=self.text),),
        )


@dataclass(frozen=True)
class MonitorCertificateSection:
    sequence: int
    certificate_type: str
    pages: tuple[MonitorPageText, ...]
    recognition_status: str


@dataclass(frozen=True)
class MonitorPageClassification:
    certificate_type: str
    confidence: str
    score: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class MonitorOcrPageDecision:
    page_number: int
    action: str
    reason: str


@dataclass(frozen=True)
class MonitorDateAnalysis:
    certificate_type: str
    key_date: str | None
    expiry_date: str | None
    status: str
    days_until_expiry: int | None
    rule_code: str
    evidence_page: int | None
    evidence_label: str | None
    evidence_text: str | None
    evidence_source: str | None


@dataclass(frozen=True)
class MonitorDocumentPartyAnalysis:
    business_company_name: str | None
    report_party_names: tuple[str, ...]
    report_party_fields: tuple[str, ...]
    company_match_status: str
    company_match_detail: str


@dataclass(frozen=True)
class _LabeledDateEvidence:
    label: str
    matched_date: date
    page_number: int
    line_text: str
    occurrence: str


@dataclass(frozen=True)
class MonitorDateCandidate:
    field_type: str
    label: str
    raw_value: str
    normalized_value: str
    page_number: int
    evidence_text: str
    source_type: str
    source_version: str
    preprocessing_profile: str
    confidence: float | None
    rule_code: str
    decision_status: str
    rejection_reason: str | None


@dataclass(frozen=True)
class MonitorFieldCandidate:
    field_type: str
    label: str
    raw_value: str
    normalized_value: str
    page_number: int
    evidence_text: str
    source_type: str
    source_version: str
    preprocessing_profile: str
    confidence: float | None
    rule_code: str
    decision_status: str
    rejection_reason: str | None



def extract_pdf_page_texts(
    pdf_path: Path,
    *,
    ocr_engine: LocalOcrEngine | None = None,
    structure_reviewer: LocalOcrEngine | None = None,
    ocr_zoom: float = 2.5,
    defer_recovery: bool = False,
    forced_ocr_page_numbers: set[int] | frozenset[int] = frozenset(),
    ocr_page_numbers: set[int] | frozenset[int] | None = None,
) -> list[MonitorPageText]:
    reader = PdfReader(Path(pdf_path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:
            # 解密失败可能是非预期原因（非"不加密"），记录供诊断
            logger.warning("PDF空密码解密失败: %s", exc)

    page_texts: list[str] = []
    page_sources: list[str] = []
    page_evidences: list[list[MonitorTextEvidence]] = []
    ocr_pages: list[int] = []
    for index, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        page_texts.append(text)
        page_sources.append("text")
        page_evidences.append(
            [MonitorTextEvidence(source_type="pdf_text", raw_text=text)]
            if text.strip()
            else []
        )
        should_ocr = (
            index + 1 in ocr_page_numbers
            if ocr_page_numbers is not None
            else _should_use_ocr(text) or index + 1 in forced_ocr_page_numbers
        )
        if should_ocr:
            ocr_pages.append(index)

    engine = ocr_engine if ocr_engine is not None else get_local_ocr_engine()
    if engine is not None and ocr_pages:
        max_long_side = min(1900, max(1200, round(842 * ocr_zoom)))
        images = render_pdf_pages_for_ocr(
            Path(pdf_path),
            ocr_pages,
            max_long_side=max_long_side,
        )
        engines: tuple[LocalOcrEngine, ...] = (engine,)
        if ocr_engine is None and isinstance(engine, RapidOcrEngine):
            engines = get_local_ocr_engines() or engines

        def recognize(item: tuple[int, object]) -> tuple[int, OcrRecognition]:
            position, (page_index, page_image) = item
            selected_engine = engines[position % len(engines)]
            try:
                return page_index, recognize_with_details(selected_engine, page_image)
            except Exception as exc:
                return page_index, OcrRecognition(
                    text="",
                    lines=(),
                    elapsed_ms=0.0,
                    source_version=type(selected_engine).__name__,
                    error_message=str(exc) or type(exc).__name__,
                )

        image_items = list(images.items())
        if len(engines) > 1 and len(image_items) > 1:
            with ThreadPoolExecutor(max_workers=len(engines)) as executor:
                ocr_results = list(executor.map(recognize, enumerate(image_items)))
        else:
            ocr_results = [recognize(item) for item in enumerate(image_items)]

        reviewer = structure_reviewer
        for position, (index, recognition) in enumerate(ocr_results):
            selected_engine = engines[position % len(engines)]
            review_image = images[index]
            ocr_text = recognition.text.strip()
            # 无论 OCR 是否有文字，都保留运行证据——上层需要区分
            # "OCR 执行过但结果是空"与"页面根本没 OCR"，空结果证据不能丢。
            page_evidences[index].append(
                _recognition_evidence("ocr", recognition, selected_engine)
            )
            if ocr_text:
                extracted_text = page_texts[index]
                page_texts[index] = _merge_page_text(extracted_text, ocr_text)
                page_sources[index] = "ocr" if not extracted_text.strip() else "mixed"

            if defer_recovery:
                continue

            if ocr_text:
                if _needs_enhanced_ocr(page_texts[index], recognition):
                    (
                        enhanced_text,
                        enhanced_recognitions,
                        recognition,
                        review_image,
                    ) = _enhance_difficult_page_text(
                        selected_engine, images[index], recognition, page_texts[index]
                    )
                    page_texts[index] = enhanced_text
                    page_evidences[index].extend(
                        _recognition_evidence(
                            "enhanced_ocr",
                            enhanced_recognition,
                            selected_engine,
                        )
                        for enhanced_recognition in enhanced_recognitions
                    )

            if _page_text_quality_sufficient(page_texts[index]):
                continue
            if _ocr_recognition_legible(page_texts[index], recognition):
                continue
            if ocr_text and not _needs_structure_review(page_texts[index]):
                continue
            if reviewer is None:
                reviewer = get_local_structure_reviewer()
            if reviewer is None:
                continue
            try:
                reviewed = recognize_with_details(reviewer, review_image)
            except Exception as exc:
                reviewed = OcrRecognition(
                    text="",
                    lines=(),
                    elapsed_ms=0.0,
                    source_version=type(reviewer).__name__,
                    preprocessing_profile="structure_review",
                    error_message=str(exc) or type(exc).__name__,
                )
            if reviewed.text.strip() or reviewed.error_message:
                page_evidences[index].append(
                    _recognition_evidence("structure_ocr", reviewed, reviewer)
                )
            if reviewed.text.strip():
                had_text = bool(page_texts[index].strip())
                page_texts[index] = _merge_page_text(page_texts[index], reviewed.text)
                page_sources[index] = "mixed" if had_text else "ocr"
    elif ocr_pages:
        for index in ocr_pages:
            page_evidences[index].append(
                MonitorTextEvidence(
                    source_type="ocr",
                    raw_text="",
                    source_version="unavailable",
                    preprocessing_profile="default",
                    error_message="本地OCR引擎不可用，请检查运行依赖和模型文件。",
                )
            )


    return [
        MonitorPageText(
            page_number=index + 1,
            text=text,
            source=page_sources[index],
            evidences=tuple(page_evidences[index]),
        )
        for index, text in enumerate(page_texts)
    ]


def _recognition_source_version(
    recognition: OcrRecognition,
    engine: LocalOcrEngine,
) -> str:
    if recognition.source_version != "legacy":
        return recognition.source_version
    return str(getattr(engine, "source_version", type(engine).__name__))


def _recognition_evidence(
    source_type: str,
    recognition: OcrRecognition,
    engine: LocalOcrEngine,
) -> MonitorTextEvidence:
    confidences = [line.confidence for line in recognition.lines]
    confidence = sum(confidences) / len(confidences) if confidences else None
    layout_json = (
        json.dumps(
            [
                {
                    "text": line.text,
                    "confidence": line.confidence,
                    "box": [[x, y] for x, y in line.box],
                }
                for line in recognition.lines
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if recognition.lines
        else None
    )
    return MonitorTextEvidence(
        source_type=source_type,
        raw_text=recognition.text.strip(),
        source_version=_recognition_source_version(recognition, engine),
        preprocessing_profile=recognition.preprocessing_profile,
        confidence=confidence,
        layout_json=layout_json,
        error_message=recognition.error_message,
    )


def _needs_structure_review(text: str) -> bool:
    if _has_dominant_repeated_ocr_token(text):
        return True
    certificate_type = _certificate_type_for_text(text)
    dates = _extract_dates(text)
    if certificate_type == "食品生产许可证":
        return len(set(dates)) < 2
    page = [MonitorPageText(page_number=1, text=text, source="ocr")]
    if certificate_type == "检测报告":
        return not any(
            _collect_labeled_dates(page, labels)
            for _, labels, _ in _REPORT_DATE_RULES
        )
    return not text.strip() or (
        any(keyword in text for keyword in _DATE_CROP_KEYWORDS) and not dates
    )


def _needs_enhanced_ocr(text: str, recognition: OcrRecognition) -> bool:
    if _should_try_orientation_recovery(text, recognition):
        return True
    if _has_dominant_repeated_ocr_token(text):
        return True
    if _ocr_recognition_legible(text, recognition):
        return False
    certificate_type = _certificate_type_for_text(text)
    dates = _extract_dates(text)
    if certificate_type == "食品生产许可证":
        return len(set(dates)) < 2
    page = [MonitorPageText(page_number=1, text=text, source="ocr")]
    if certificate_type == "检测报告":
        return not any(_collect_labeled_dates(page, labels) for _, labels, _ in _REPORT_DATE_RULES)
    return any(keyword in text for keyword in _DATE_CROP_KEYWORDS) and not dates


def _should_try_orientation_recovery(
    text: str,
    recognition: OcrRecognition,
) -> bool:
    if is_orientation_suspicious(recognition):
        return True
    compact = re.sub(r"\s+", "", text)
    measurable = [line for line in recognition.lines if len(line.box) >= 4]
    return (
        len(compact) < 120
        and len(measurable) >= 8
        and _certificate_type_for_text(text) == "待确认"
    )


def _ocr_recognition_legible(text: str, recognition: OcrRecognition) -> bool:
    compact = re.sub(r"\s+", "", text)
    if (
        len(compact) < 60
        or _has_dominant_repeated_ocr_token(text)
        or _certificate_type_for_text(text) == "待确认"
    ):
        return False
    measurable = [line for line in recognition.lines if len(line.box) >= 4]
    if len(measurable) < 5:
        return False
    confidences = [line.confidence for line in measurable]
    if sum(confidences) / len(confidences) < 0.85:
        return False
    horizontal = 0
    for line in measurable:
        left, top, right, bottom = line.bounds
        if right - left >= bottom - top:
            horizontal += 1
    return horizontal / len(measurable) >= 0.8


def _enhance_difficult_page_text(
    engine: LocalOcrEngine,
    image,
    recognition: OcrRecognition,
    initial_text: str,
) -> tuple[str, tuple[OcrRecognition, ...], OcrRecognition, object]:
    if _should_try_orientation_recovery(initial_text, recognition):
        variants = [
            ("orientation_90_clockwise", cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)),
            ("orientation_180", cv2.rotate(image, cv2.ROTATE_180)),
            (
                "orientation_270",
                cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE),
            ),
        ]
    else:
        variants = [
            ("keyword_crop", crop)
            for crop in build_keyword_crops(
                image,
                recognition,
                keywords=_DATE_CROP_KEYWORDS,
                max_crops=2,
                max_long_side=1900,
            )
        ]
    variants.extend(build_difficult_ocr_variants(image, max_long_side=1900))

    best_text = initial_text
    best_quality = _ocr_text_quality(best_text, recognition)
    best_recognition = recognition
    best_image = image
    accepted_recognitions: list[OcrRecognition] = []
    recovery_attempts = _MAX_NORMAL_OCR_ATTEMPTS_PER_PAGE - 1
    for profile, variant in variants[:recovery_attempts]:
        try:
            enhanced = recognize_with_details(engine, variant)
        except Exception as exc:
            # 单个增强变体失败不影响其他变体，但记录原因供识别质量诊断
            logger.warning("OCR增强变体[%s]识别失败: %s", profile, exc)
            continue
        enhanced_text = enhanced.text.strip()
        if not enhanced_text:
            continue
        candidate_text = (
            enhanced_text
            if profile != "keyword_crop"
            or _has_dominant_repeated_ocr_token(best_text)
            else _merge_page_text(best_text, enhanced_text)
        )
        candidate_quality = _ocr_text_quality(candidate_text, enhanced)
        if candidate_quality > best_quality:
            profiled = OcrRecognition(
                text=enhanced.text,
                lines=enhanced.lines,
                elapsed_ms=enhanced.elapsed_ms,
                source_version=enhanced.source_version,
                preprocessing_profile=profile,
                error_message=enhanced.error_message,
            )
            best_text = candidate_text
            best_quality = candidate_quality
            best_recognition = profiled
            best_image = variant
            accepted_recognitions.append(profiled)
        if not _needs_enhanced_ocr(best_text, enhanced):
            break
    return best_text, tuple(accepted_recognitions), best_recognition, best_image


def _date_text_quality(text: str) -> tuple[int, int, int]:
    dates = set(_extract_dates(text))
    certificate_type = _certificate_type_for_text(text)
    page = [MonitorPageText(page_number=1, text=text, source="ocr")]
    if certificate_type == "食品生产许可证":
        usable = len(dates) >= 2
    elif certificate_type == "检测报告":
        usable = any(_collect_labeled_dates(page, labels) for _, labels, _ in _REPORT_DATE_RULES)
    else:
        usable = bool(dates)
    label_count = sum(text.count(keyword) for keyword in _DATE_CROP_KEYWORDS)
    return int(usable), len(dates), label_count


def _ocr_text_quality(text: str, recognition: OcrRecognition) -> tuple[int, ...]:
    compact = re.sub(r"\s+", "", text)
    repetition_quality = int(not _has_dominant_repeated_ocr_token(text))
    date_quality = _date_text_quality(text)
    markers = (
        "检测报告",
        "检验报告",
        "食品生产许可证",
        "营业执照",
        "统一社会信用代码",
        "报告编号",
        "样品名称",
        "生产者名称",
    )
    marker_score = sum(1 for marker in markers if marker in compact)
    confidences = [line.confidence for line in recognition.lines if line.confidence is not None]
    average_confidence = int(
        round((sum(confidences) / len(confidences)) * 1000)
    ) if confidences else 0
    measurable = [line for line in recognition.lines if len(line.box) >= 4]
    horizontal = 0
    for line in measurable:
        left, top, right, bottom = line.bounds
        if right - left >= bottom - top:
            horizontal += 1
    horizontal_ratio = int(round(horizontal / max(1, len(measurable)) * 100))
    return (
        repetition_quality,
        *date_quality,
        marker_score,
        average_confidence,
        horizontal_ratio,
        len(compact),
    )


def _has_dominant_repeated_ocr_token(text: str) -> bool:
    tokens = re.findall(
        r"(?<![A-Z0-9])[A-Z0-9]{3,12}(?![A-Z0-9])",
        text.upper(),
    )
    if len(tokens) < 12:
        return False
    most_common_count = max(Counter(tokens).values(), default=0)
    return most_common_count >= 8 and most_common_count / len(tokens) >= 0.3


def _page_text_quality_sufficient(text: str) -> bool:
    if _has_dominant_repeated_ocr_token(text):
        return False
    compact = re.sub(r"\s+", "", text)
    # 有足量正常文字（≥32字符、非乱码）即视为可用，不再因缺证件编号
    # 就把封面页/目录页/普通表格页全部送去 OCR——避免全量重扫变几小时。
    if len(compact) >= _OCR_TEXT_THRESHOLD:
        return True
    if "营业执照" in compact and re.search(
        r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{18}(?![0-9A-Z])",
        compact,
        re.I,
    ):
        return True
    if "检测报告" in compact or "检验报告" in compact:
        return bool(
            re.search(
                r"(?:报告编号|报告号|NO\.?|№)[：:]?[A-Z0-9][A-Z0-9\-/]{5,}",
                compact,
                re.I,
            )
        )
    if "食品生产许可证" in compact:
        return bool(
            re.search(r"SC[0-9A-Z]{14}(?![0-9A-Z])", compact, re.I)
        ) or len(set(_extract_dates(text))) >= 2
    return False


def page_text_needs_ocr(text: str) -> bool:
    """Return whether a key page lacks field-grade reusable text."""
    return not _page_text_quality_sufficient(text)


def analyze_document_parties(
    page_texts: list[MonitorPageText],
) -> MonitorDocumentPartyAnalysis:
    sections = _split_certificate_sections(page_texts)
    business_pages: list[MonitorPageText] = []
    report_fields: list[tuple[str, str]] = []
    for certificate_type, section_pages in sections:
        if certificate_type == "营业执照":
            business_pages.extend(section_pages)
        elif certificate_type == "检测报告":
            report_fields.extend(_extract_all_labeled_values(section_pages, _REPORT_PARTY_LABELS))

    # OCR 经常漏掉“营业执照”标题，不能因为分段失败就放弃提取公司名称。
    if not business_pages:
        business_pages = _find_business_license_feature_pages(page_texts)
    business_name = _extract_business_license_name(business_pages)

    unique_fields: list[tuple[str, str]] = []
    seen_fields: set[tuple[str, str]] = set()
    for label, value in report_fields:
        key = (label, _normalize_company_name(value))
        if not key[1] or key in seen_fields:
            continue
        seen_fields.add(key)
        unique_fields.append((label, value))

    report_names: list[str] = []
    seen_names: set[str] = set()
    for _, value in unique_fields:
        normalized = _normalize_company_name(value)
        if normalized in seen_names:
            continue
        seen_names.add(normalized)
        report_names.append(value)

    field_descriptions = tuple(f"{label}={value}" for label, value in unique_fields)
    return analyze_party_values(
        business_name,
        report_names,
        report_party_fields=field_descriptions,
    )


def _find_business_license_feature_pages(
    page_texts: list[MonitorPageText],
) -> list[MonitorPageText]:
    feature_markers = (
        "统一社会信用代码",
        "法定代表人",
        "经营范围",
        "登记机关",
        "成立日期",
        "住所",
    )
    result: list[MonitorPageText] = []
    for page_text in page_texts:
        compact = re.sub(r"\s+", "", page_text.text)
        marker_count = sum(marker in compact for marker in feature_markers)
        if "营业执照" in compact or marker_count >= 2:
            result.append(page_text)
    return result


def _extract_business_license_name(page_texts: list[MonitorPageText]) -> str | None:
    if not page_texts:
        return None

    labeled_values = _extract_all_labeled_values(page_texts, _BUSINESS_NAME_LABELS)
    if labeled_values:
        return labeled_values[0][1]

    # 部分营业执照 OCR 会把“名称”识别成单独的“称”，只在营业执照特征页内启用这个兜底。
    labels = tuple(sorted((*_BUSINESS_NAME_LABELS, "称"), key=len, reverse=True))
    for page_text in page_texts:
        lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
        compact_lines = [re.sub(r"[\s:：,，;；|。]+", "", line) for line in lines]
        for index in range(len(compact_lines)):
            for span in range(1, 4):
                joined = "".join(compact_lines[index : index + span])
                if not joined:
                    continue
                label = next((item for item in labels if joined.startswith(item)), None)
                if label is None:
                    continue
                raw_candidate = joined[len(label) :]
                if label == "称":
                    raw_candidate = re.sub(r"^(?:(?:类?型)|(?:住?所)|型所)+", "", raw_candidate)
                candidate = _clean_party_value(raw_candidate)
                if candidate:
                    return candidate

    return _extract_structured_business_name(page_texts)


def _extract_structured_business_name(page_texts: list[MonitorPageText]) -> str | None:
    stop_markers = (
        "类型",
        "成立日期",
        "住所",
        "法定代表人",
        "经营范围",
        "注册资本",
        "营业期限",
        "登记机关",
    )
    for page_text in page_texts:
        lines = [re.sub(r"[\s:：,，;；|。]+", "", line) for line in page_text.text.splitlines()]
        for index, line in enumerate(lines):
            if not line:
                continue
            candidate = line + "司" if line.endswith("有限公") else line
            cleaned = _clean_party_value(candidate)
            if not cleaned:
                continue
            preceding = "".join(lines[max(0, index - 3) : index])
            following = "".join(lines[index + 1 : index + 4])
            has_credit_anchor = "统一社会信用代码" in preceding or any(
                re.fullmatch(r"[0-9A-Z]{15,18}", value)
                for value in lines[max(0, index - 3) : index]
            )
            if has_credit_anchor and any(marker in following for marker in stop_markers):
                return cleaned
    return None


def analyze_party_values(
    business_company_name: str | None,
    report_party_names: list[str] | tuple[str, ...],
    *,
    report_party_fields: list[str] | tuple[str, ...] = (),
) -> MonitorDocumentPartyAnalysis:
    business_name = (business_company_name or "").strip() or None
    unique_names: list[str] = []
    seen_names: set[str] = set()
    for value in report_party_names:
        cleaned = str(value).strip()
        normalized = _normalize_company_name(cleaned)
        if not normalized or normalized in seen_names:
            continue
        seen_names.add(normalized)
        unique_names.append(cleaned)

    field_descriptions = tuple(
        str(value).strip() for value in report_party_fields if str(value).strip()
    )
    if not field_descriptions:
        field_descriptions = tuple(f"人工确认={value}" for value in unique_names)

    if not business_name or not unique_names:
        missing = "营业执照公司名称" if not business_name else "检测报告单位名称"
        return MonitorDocumentPartyAnalysis(
            business_company_name=business_name,
            report_party_names=tuple(unique_names),
            report_party_fields=field_descriptions,
            company_match_status="pending",
            company_match_detail=f"缺少{missing}，需人工确认。",
        )

    business_normalized = _normalize_company_name(business_name)
    matched_fields = [
        field
        for field in field_descriptions
        if _normalize_company_name(field.partition("=")[2] or field) == business_normalized
    ]
    if matched_fields:
        return MonitorDocumentPartyAnalysis(
            business_company_name=business_name,
            report_party_names=tuple(unique_names),
            report_party_fields=field_descriptions,
            company_match_status="matched",
            company_match_detail=f"公司名称一致：{'；'.join(matched_fields)}",
        )
    return MonitorDocumentPartyAnalysis(
        business_company_name=business_name,
        report_party_names=tuple(unique_names),
        report_party_fields=field_descriptions,
        company_match_status="mismatch",
        company_match_detail=(
            f"营业执照={business_name}；检测报告单位={'；'.join(field_descriptions)}；未匹配。"
        ),
    )


def _extract_first_labeled_value(
    page_texts: list[MonitorPageText],
    labels: tuple[str, ...],
) -> str | None:
    values = _extract_all_labeled_values(page_texts, labels)
    return values[0][1] if values else None


def _extract_all_labeled_values(
    page_texts: list[MonitorPageText],
    labels: tuple[str, ...],
) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    known_labels = tuple(sorted(labels + _FIELD_STOP_LABELS, key=len, reverse=True))
    for page_text in page_texts:
        lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
        for index, line in enumerate(lines):
            if not line:
                continue
            for label in sorted(labels, key=len, reverse=True):
                field_line = line.lstrip(" :：,，;；|。-—_·•")
                if not field_line.startswith(label):
                    continue
                candidate = field_line[len(label) :].strip(" :：,，;；|。")
                candidate = _cut_at_next_field(candidate, known_labels)
                if not candidate:
                    candidate = _next_value_line(lines, index, known_labels)
                cleaned = _clean_party_value(candidate)
                if cleaned:
                    results.append((label, cleaned))
                break
    return results


def extract_certificate_company_candidates(
    page_texts: list[MonitorPageText],
    *,
    certificate_type: str,
) -> tuple[MonitorFieldCandidate, ...]:
    labels = _company_labels_for_certificate(certificate_type)
    if not labels:
        return ()
    candidates: list[MonitorFieldCandidate] = []
    selected_values_by_role: dict[str, str] = {}
    seen: set[tuple[str, str, int, str]] = set()
    selected_pages = page_texts[:1] if certificate_type == "检测报告" else page_texts
    for page_text in selected_pages:
        matches = _extract_labeled_value_matches(page_text, labels)
        if certificate_type == "营业执照" and not matches:
            fragmented = _extract_fragmented_business_name(page_text)
            if fragmented is not None:
                value, evidence = fragmented
                matches = [("名称", value, evidence)]
        if not matches and certificate_type != "营业执照":
            # T3b: 食品相关证件公司名常为裸正文（无"企业名称:"标签格式），
            # 用组织后缀启发式提取（如"滨州高盛食品有限公司"）。
            bare = _extract_bare_company_name(page_text)
            if bare is not None:
                value, evidence = bare
                matches = [("名称", value, evidence)]
        for label, value, evidence in matches:
            role_label = (
                "名称"
                if certificate_type == "营业执照"
                and label in ("称", "名称", "企业名称")
                else label
            )
            identity = (
                role_label,
                _normalize_company_name(value),
                page_text.page_number,
                evidence,
            )
            if identity in seen:
                continue
            seen.add(identity)
            evidence_source = _best_evidence_for_text(page_text, evidence)
            normalized_value = _normalize_company_name(value)
            selected_value = selected_values_by_role.get(role_label)
            is_conflict = (
                selected_value is not None and selected_value != normalized_value
            )
            if selected_value is None:
                selected_values_by_role[role_label] = normalized_value
            candidates.append(
                MonitorFieldCandidate(
                    field_type="company_name",
                    label=role_label,
                    raw_value=value,
                    normalized_value=value,
                    page_number=page_text.page_number,
                    evidence_text=evidence,
                    source_type=evidence_source.source_type,
                    source_version=evidence_source.source_version,
                    preprocessing_profile=evidence_source.preprocessing_profile,
                    confidence=evidence_source.confidence,
                    rule_code=f"{_certificate_company_rule_prefix(certificate_type)}_COMPANY_NAME",
                    decision_status="pending" if is_conflict else "selected",
                    rejection_reason=(
                        f"识别到多个{role_label}，需人工确认。"
                        if is_conflict
                        else None
                    ),
                )
            )
    return tuple(candidates)


def extract_certificate_special_field_candidates(
    page_texts: list[MonitorPageText],
    *,
    certificate_type: str,
) -> tuple[MonitorFieldCandidate, ...]:
    """Extract certificate-specific fields without applying company-name rules."""
    specs = _SPECIAL_FIELD_SPECS.get(certificate_type, ())
    if not specs:
        return ()

    all_labels = tuple(label for _, _, labels in specs for label in labels)
    known_labels = tuple(
        sorted(all_labels + _FIELD_STOP_LABELS, key=len, reverse=True)
    )
    candidates: list[MonitorFieldCandidate] = []
    selected_values: dict[str, str] = {}
    seen: set[tuple[str, str, int, str]] = set()

    for field_type, display_name, labels in specs:
        merge_table_values = certificate_type in {
            "食品生产许可证",
            "食品生产加工小作坊登记证",
        } and field_type in {"production_category", "licensed_scope"}
        table_matches: list[tuple[str, str, str, MonitorPageText]] = []
        for page_text in page_texts:
            field_matches = _extract_generic_labeled_value_matches(
                page_text,
                labels,
                known_labels=known_labels,
            )
            if merge_table_values:
                table_matches.extend(
                    (label, value, evidence, page_text)
                    for label, value, evidence in
                    _extract_food_license_table_field_matches(
                        page_text,
                        field_type=field_type,
                    )
                )
            for label, raw_value, evidence_text in field_matches:
                normalized_value = _normalize_special_field_value(field_type, raw_value)
                if not normalized_value:
                    continue
                identity = (
                    field_type,
                    normalized_value.casefold(),
                    page_text.page_number,
                    evidence_text,
                )
                if identity in seen:
                    continue
                seen.add(identity)

                selected_value = selected_values.get(field_type)
                is_conflict = (
                    selected_value is not None
                    and selected_value.casefold() != normalized_value.casefold()
                )
                if selected_value is None:
                    selected_values[field_type] = normalized_value
                evidence_source = _best_evidence_for_text(page_text, evidence_text)
                candidates.append(
                    MonitorFieldCandidate(
                        field_type=field_type,
                        label=label,
                        raw_value=raw_value,
                        normalized_value=normalized_value,
                        page_number=page_text.page_number,
                        evidence_text=evidence_text,
                        source_type=evidence_source.source_type,
                        source_version=evidence_source.source_version,
                        preprocessing_profile=evidence_source.preprocessing_profile,
                        confidence=evidence_source.confidence,
                        rule_code=(
                            f"{_certificate_company_rule_prefix(certificate_type)}_"
                            f"{field_type.upper()}"
                        ),
                        decision_status="pending" if is_conflict else "selected",
                        rejection_reason=(
                            f"识别到多个{display_name}，需人工确认。"
                            if is_conflict
                            else None
                        ),
                    )
                )
        if merge_table_values and table_matches:
            merged_values: list[str] = []
            for _label, raw_value, _evidence, _page in table_matches:
                for value in raw_value.split("；"):
                    clean_value = value.strip()
                    if clean_value and clean_value not in merged_values:
                        merged_values.append(clean_value)
            merged_value = "；".join(merged_values)
            if merged_value:
                label = table_matches[0][0]
                page_text = table_matches[0][3]
                evidence_text = "\n".join(
                    f"第{source_page.page_number}页：{evidence}"
                    for _label, _value, evidence, source_page in table_matches
                )
                evidence_source = _best_evidence_for_text(
                    page_text,
                    table_matches[0][2],
                )
                candidates.append(
                    MonitorFieldCandidate(
                        field_type=field_type,
                        label=label,
                        raw_value=merged_value,
                        normalized_value=merged_value,
                        page_number=page_text.page_number,
                        evidence_text=evidence_text,
                        source_type=evidence_source.source_type,
                        source_version=evidence_source.source_version,
                        preprocessing_profile=evidence_source.preprocessing_profile,
                        confidence=evidence_source.confidence,
                        rule_code=(
                            f"{_certificate_company_rule_prefix(certificate_type)}_"
                            f"{field_type.upper()}_TABLE_MERGED"
                        ),
                        decision_status="selected",
                        rejection_reason=None,
                    )
                )
                selected_values[field_type] = merged_value
    return tuple(candidates)


def _extract_food_license_table_field_matches(
    page_text: MonitorPageText,
    *,
    field_type: str,
) -> list[tuple[str, str, str]]:
    lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
    compact_lines = [re.sub(r"\s+", "", line) for line in lines]
    header_markers = ("类别编号", "类别编码", "类别名称", "品种明细")
    header_indexes = {
        marker: next(
            (index for index, line in enumerate(compact_lines) if marker in line),
            None,
        )
        for marker in header_markers
    }
    found_header_indexes = [
        index for index in header_indexes.values() if index is not None
    ]
    if len(found_header_indexes) < 2:
        return []
    header_index = max(found_header_indexes)

    categories: list[str] = []
    scopes: list[str] = []
    evidence_lines: list[str] = []
    category_names = sorted(FOOD_PRODUCTION_CATEGORY_NAMES, key=len, reverse=True)
    body_lines = lines[header_index + 1 :]
    for body_index, line in enumerate(body_lines):
        row = re.match(r"^(?:食品添加剂|食品)?\s*(\d{4})\s+(.+)$", line)
        category = None
        scope = ""
        if row is not None:
            body = row.group(2).strip()
            category = next(
                (name for name in category_names if body.startswith(name)),
                None,
            )
            if category is not None:
                scope = body[len(category) :].strip(" :：,，;；|。")
        if category is None:
            code = re.search(r"(?<!\d)\d{4}(?!\d)", line)
            if code is None:
                continue
            before_code = line[: code.start()].strip(" :：,，;；|。0123456789")
            after_code = line[code.end() :].strip(" :：,，;；|。")
            category = next(
                (name for name in category_names if after_code.startswith(name)),
                None,
            )
            if category is not None:
                scope = after_code[len(category) :].strip(" :：,，;；|。")
            if category is None:
                category = next(
                    (name for name in category_names if before_code.endswith(name)),
                    None,
                )
            if category is None:
                preceding = [
                    compact
                    for compact in reversed(
                        compact_lines[
                            header_index + 1 + max(0, body_index - 3) :
                            header_index + 1 + body_index
                        ]
                    )
                    if compact and not compact.isdigit()
                ]
                category = next(
                    (
                        name
                        for compact in preceding
                        for name in category_names
                        if compact == name
                    ),
                    None,
                )
        if category is None:
            continue
        if category not in categories:
            categories.append(category)
        if scope and scope not in scopes:
            scopes.append(scope)
        evidence_parts = [category, line]
        if scope:
            evidence_parts.append(scope)
        evidence_lines.append("\n".join(dict.fromkeys(evidence_parts)))

    values = categories if field_type == "production_category" else scopes
    if not values:
        return []
    label = "类别名称" if field_type == "production_category" else "品种明细"
    return [(label, "；".join(values), "\n".join(evidence_lines))]


def _extract_generic_labeled_value_matches(
    page_text: MonitorPageText,
    labels: tuple[str, ...],
    *,
    known_labels: tuple[str, ...],
) -> list[tuple[str, str, str]]:
    matches: list[tuple[str, str, str]] = []
    lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
    for index, line in enumerate(lines):
        if not line:
            continue
        for label in sorted(labels, key=len, reverse=True):
            field_line = line.lstrip(" :：,，;；|。-—_·•")
            if not field_line.startswith(label):
                continue
            candidate = field_line[len(label) :].strip(" :：,，;；|。")
            candidate = _cut_at_next_field(candidate, known_labels)
            if not candidate:
                candidate = _next_value_line(lines, index, known_labels)
            cleaned = _clean_special_field_value(candidate)
            if cleaned:
                matches.append((label, cleaned, line))
            break
    return matches


def _clean_special_field_value(value: str) -> str:
    cleaned = re.sub(r"^[：:、,，;；|\s]+|[：:、,，;；|\s]+$", "", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > 500 or cleaned in _INVALID_PARTY_VALUES:
        return ""
    return cleaned


def _normalize_special_field_value(field_type: str, value: str) -> str:
    cleaned = _clean_special_field_value(value)
    if not cleaned:
        return ""
    if field_type in {"license_number", "report_number"}:
        if field_type == "report_number":
            cleaned = re.split(
                r"(?:委托编号|客户编号|第\s*\d+\s*页|共\s*\d+\s*页)",
                cleaned,
                maxsplit=1,
            )[0].strip(" :：,，;；|。")
        return re.sub(r"\s+", "", cleaned).upper()
    compact = re.sub(r"\s+", "", cleaned).casefold()
    if compact in _INVALID_SPECIAL_FIELD_VALUES:
        return ""
    return cleaned


def _company_labels_for_certificate(certificate_type: str) -> tuple[str, ...]:
    # 配置优先：company_labels 三组配置覆盖执照/报告/食品相关；
    # 具体细分类型（食品生产/清真等）按映射归属大类取配置。
    config = load_certificate_rules()
    company_labels = config.get("company_labels", {})
    if certificate_type == "营业执照":
        labels = company_labels.get("business_license") or _BUSINESS_NAME_LABELS
        return tuple(labels) + ("称",)
    if certificate_type == "检测报告":
        labels = company_labels.get("inspection_report") or _REPORT_PARTY_LABELS
        return tuple(labels)
    if certificate_type in {
        "食品生产许可证",
        "食品生产加工小作坊登记证",
        "食品经营许可证",
        "动物防疫条件合格证",
        "清真食品生产经营证明",
        "食盐定点生产企业证书",
        "HACCP体系认证证书",
        "食品安全管理体系认证证书",
        "商品条码系统成员证书",
        "food_related",
    }:
        # 食品相关大类通用标签（配置优先，硬编码作 fallback）
        food_labels = company_labels.get("food_related") or (
            _REGULATED_OPERATOR_LABELS + _BUSINESS_NAME_LABELS
        )
        return tuple(food_labels)
    return ()


def _certificate_company_rule_prefix(certificate_type: str) -> str:
    if certificate_type == "营业执照":
        return "BUSINESS_LICENSE"
    if certificate_type in {"食品生产许可证", "食品生产加工小作坊登记证"}:
        return "FOOD_LICENSE"
    if certificate_type == "食品经营许可证":
        return "FOOD_BUSINESS_LICENSE"
    if certificate_type == "动物防疫条件合格证":
        return "ANIMAL_EPIDEMIC_PREVENTION"
    if certificate_type == "清真食品生产经营证明":
        return "HALAL_FOOD_CERTIFICATE"
    if certificate_type == "食盐定点生产企业证书":
        return "SALT_DESIGNATED_PRODUCTION"
    if certificate_type == "检测报告":
        return "INSPECTION_REPORT"
    return "UNKNOWN"


def _extract_labeled_value_matches(
    page_text: MonitorPageText,
    labels: tuple[str, ...],
) -> list[tuple[str, str, str]]:
    matches: list[tuple[str, str, str]] = []
    known_labels = tuple(sorted(labels + _FIELD_STOP_LABELS, key=len, reverse=True))
    lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
    for index, line in enumerate(lines):
        if not line:
            continue
        for label in sorted(labels, key=len, reverse=True):
            field_line = line.lstrip(" :：,，;；|。-—_·•")
            if not field_line.startswith(label):
                continue
            candidate = field_line[len(label) :].strip(" :：,，;；|。")
            candidate = _cut_at_next_field(candidate, known_labels)
            if not candidate:
                candidate = _next_value_line(lines, index, known_labels)
            cleaned = _clean_party_value(candidate)
            if cleaned:
                matches.append((label, cleaned, line))
            break
    return matches


def _extract_bare_company_name(
    page_text: MonitorPageText,
) -> tuple[str, str] | None:
    """从裸正文提取公司名（无"企业名称:"标签格式，如条码证书/FSMS 证书）。

    找含组织后缀（有限公司/公司/厂/合作社等）的连续片段。
    """
    text = page_text.text
    for match in re.finditer(
        r"[一-鿿A-Za-z0-9（）()]{2,40}?(?:有限公司|股份有限公司|有限责任公司|公司|合作社|厂|中心|研究院|研究所|检测站|门市部|经营部|服务部|商行|超市)",
        text,
    ):
        value = match.group(0).strip()
        if not value or len(value) < 4:
            continue
        if value in _INVALID_PARTY_VALUES:
            continue
        return value, match.group(0)
    return None


def _extract_fragmented_business_name(
    page_text: MonitorPageText,
) -> tuple[str, str] | None:
    lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
    compact_lines = [re.sub(r"[\s:：,，;；|。]+", "", line) for line in lines]
    name_labels = tuple(sorted((*_BUSINESS_NAME_LABELS, "称"), key=len, reverse=True))
    layout_fragments = {
        "名",
        "称",
        "类",
        "型",
        "住",
        "所",
        "名类",
        "名类住",
        "称型",
        "称型所",
    }
    stop_markers = (
        "统一社会信用代码",
        "注册资本",
        "成立日期",
        "注册日期",
        "法定代表人",
        "负责人",
        "经营范围",
        "营业期限",
        "经营期限",
        "登记机关",
    )
    anchor_indexes = [
        index
        for index, line in enumerate(compact_lines)
        if any(line == label or line.startswith(label) for label in name_labels)
    ]
    for anchor_index in anchor_indexes:
        nearby_indexes = range(
            max(0, anchor_index - 3),
            min(len(lines), anchor_index + 6),
        )
        for index in nearby_indexes:
            compact = compact_lines[index]
            if compact in layout_fragments:
                continue
            cleaned = _clean_party_value(lines[index])
            if cleaned:
                return cleaned, lines[index]

        anchor_line = compact_lines[anchor_index]
        label = next(
            (item for item in name_labels if anchor_line.startswith(item)),
            "",
        )
        fragments = [anchor_line[len(label) :]] if label else []
        evidence = [lines[anchor_index]]
        for index in range(anchor_index + 1, min(len(lines), anchor_index + 7)):
            compact = compact_lines[index]
            if not compact or compact in layout_fragments:
                continue
            if any(compact.startswith(marker) for marker in stop_markers):
                break
            fragment = re.sub(r"^(?:类?型|住?所)+", "", compact)
            if not fragment:
                continue
            fragments.append(fragment)
            evidence.append(lines[index])
            cleaned = _clean_party_value("".join(fragments))
            if cleaned:
                return cleaned, "\n".join(evidence)
    return None


def _best_evidence_for_text(
    page_text: MonitorPageText,
    evidence_text: str,
) -> MonitorTextEvidence:
    compact_evidence = re.sub(r"\s+", "", evidence_text)
    matching = [
        evidence
        for evidence in page_text.evidences
        if evidence_text in evidence.raw_text
        or (
            compact_evidence
            and compact_evidence in re.sub(r"\s+", "", evidence.raw_text)
        )
    ]
    if matching:
        return max(
            matching,
            key=lambda evidence: (
                evidence.raw_text == page_text.text,
                evidence.error_message is None,
                bool(evidence.layout_json),
                evidence.confidence if evidence.confidence is not None else -1.0,
            ),
        )
    return page_text.evidences[0]


def _next_value_line(lines: list[str], index: int, known_labels: tuple[str, ...]) -> str:
    for candidate in lines[index + 1 : index + 3]:
        cleaned = candidate.strip(" :：,，;；|。")
        if not cleaned:
            continue
        if any(cleaned.startswith(label) for label in known_labels):
            return ""
        return _cut_at_next_field(cleaned, known_labels)
    return ""


def _cut_at_next_field(value: str, labels: tuple[str, ...]) -> str:
    """在标签作为独立词出现处截断，避免误伤公司名中的标签子串。

    例如"北京名称科技有限公司 统一社会信用代码"中的"名称"前后都是汉字，
    不是独立词，不截断；"统一社会信用代码"前是空格，是独立词，正确截断。
    """
    best_pos = -1
    for label in labels:
        for match in re.finditer(re.escape(label), value):
            start = match.start()
            if start <= 0:
                continue
            prev_char = value[start - 1]
            if prev_char.isspace() or prev_char in "：:、,，;；|（）()。·":
                if best_pos == -1 or start < best_pos:
                    best_pos = start
                break
    if best_pos > 0:
        return value[:best_pos].strip()
    return value.strip()


def _clean_party_value(value: str) -> str:
    cleaned = re.sub(r"^[：:、,，;；|\s]+|[：:、,，;；|\s]+$", "", value or "")
    cleaned = re.sub(
        r"^(?:(?:生产者名称|食品经营者名称|经营者名称|企业名称|公司名称|"
        r"单位名称|客户名称|名称)\s*[：:]?\s*|"
        r"\(?(?:client|applicant|customer|inspected\s*entit\s*y)\)?\s*[：:]?\s*)+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"\s+", "", cleaned)
    organization_type_only = re.fullmatch(
        r"(?:型)?(?:有限责任公司|股份有限公司|有限公司|公司|"
        r"个体工商户|普通合伙企业|股份合作企业)",
        compact,
    )
    if (
        not compact
        or len(compact) < 3
        or len(compact) > 60
        or _extract_dates(compact)
        or compact in _INVALID_PARTY_VALUES
        or any(phrase in compact for phrase in _INVALID_PARTY_PHRASES)
        or organization_type_only is not None
        or not compact.endswith(_ORGANIZATION_NAME_SUFFIXES)
    ):
        return ""
    return cleaned


def _normalize_company_name(value: str) -> str:
    normalized = value.casefold().replace("（", "(").replace("）", ")")
    return re.sub(r"[\s\-—_·•,，.。()（）]+", "", normalized)


def analyze_document_dates(
    page_texts: list[MonitorPageText], *, today: date | None = None
) -> MonitorDateAnalysis:
    analyses = analyze_document_certificates(page_texts, today=today)
    recognized = [item for item in analyses if item.certificate_type != "待确认"]
    current = _latest_certificate_instances(recognized or analyses)
    usable = [item for item in current if item.status != "pending"]
    return max(usable or current, key=_primary_analysis_priority)


def _latest_certificate_instances(
    analyses: list[MonitorDateAnalysis],
) -> list[MonitorDateAnalysis]:
    latest_by_type: dict[str, MonitorDateAnalysis] = {}
    for item in analyses:
        current = latest_by_type.get(item.certificate_type)
        if current is None or _certificate_instance_recency(item) >= _certificate_instance_recency(
            current
        ):
            latest_by_type[item.certificate_type] = item
    return list(latest_by_type.values())


def _certificate_instance_recency(item: MonitorDateAnalysis) -> tuple[bool, int, int]:
    selected_date = item.expiry_date or item.key_date
    selected_ordinal = date.fromisoformat(selected_date).toordinal() if selected_date else 0
    evidence_page = item.evidence_page or 0
    return item.status != "pending", selected_ordinal, evidence_page


def _primary_analysis_priority(item: MonitorDateAnalysis) -> tuple[int, bool, int]:
    expiry_ordinal = date.fromisoformat(item.expiry_date).toordinal() if item.expiry_date else 0
    severity = _STATUS_SEVERITY.get(item.status, 1)
    if item.rule_code == "BUSINESS_LICENSE_DATE_MISSING":
        severity = -1
    return (
        severity,
        item.expiry_date is not None,
        -expiry_ordinal,
    )


def analyze_document_certificates(
    page_texts: list[MonitorPageText], *, today: date | None = None
) -> list[MonitorDateAnalysis]:
    effective_today = today or date.today()
    return [
        _analyze_certificate_section(
            list(section.pages),
            certificate_type=section.certificate_type,
            effective_today=effective_today,
        )
        for section in segment_document_certificates(page_texts)
    ]


def _analyze_certificate_section(
    page_texts: list[MonitorPageText],
    *,
    certificate_type: str,
    effective_today: date,
) -> MonitorDateAnalysis:
    if certificate_type == "营业执照":
        return _analyze_business_license(page_texts, effective_today=effective_today)

    if certificate_type == "食品生产许可证":
        return _analyze_food_license(page_texts, effective_today=effective_today)

    explicit_expiry = _pick_evidence(_collect_labeled_dates(page_texts, _EXPLICIT_EXPIRY_LABELS))
    if explicit_expiry is not None:
        return _build_result(
            certificate_type=certificate_type,
            key_date=explicit_expiry.matched_date,
            expiry_date=explicit_expiry.matched_date,
            effective_today=effective_today,
            rule_code="EXPLICIT_EXPIRY",
            evidence=explicit_expiry,
            page_texts=page_texts,
        )

    if certificate_type == "检测报告":
        for rule_code, labels, use_latest_in_occurrence in _REPORT_DATE_RULES:
            evidence = _pick_evidence(
                _collect_labeled_dates(page_texts, labels),
                use_latest_in_occurrence=use_latest_in_occurrence,
            )
            if evidence is None:
                continue
            return _build_result(
                certificate_type=certificate_type,
                key_date=evidence.matched_date,
                expiry_date=_add_one_year(evidence.matched_date),
                effective_today=effective_today,
                rule_code=rule_code,
                evidence=evidence,
                page_texts=page_texts,
            )

        table_evidence = _find_report_table_verification_date(page_texts)
        if table_evidence is not None:
            return _build_result(
                certificate_type=certificate_type,
                key_date=table_evidence.matched_date,
                expiry_date=_add_one_year(table_evidence.matched_date),
                effective_today=effective_today,
                rule_code="VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR",
                evidence=table_evidence,
                page_texts=page_texts,
            )

    return MonitorDateAnalysis(
        certificate_type=certificate_type,
        key_date=None,
        expiry_date=None,
        status="pending",
        days_until_expiry=None,
        rule_code="DATE_CONFIRMATION_REQUIRED",
        evidence_page=None,
        evidence_label=None,
        evidence_text="未识别到可用于判断有效期的明确日期。",
        evidence_source=_summary_source(page_texts),
    )


def _analyze_business_license(
    page_texts: list[MonitorPageText],
    *,
    effective_today: date,
) -> MonitorDateAnalysis:
    dated_pages: list[tuple[date, MonitorPageText]] = []
    for page_text in page_texts:
        dated_pages.extend((value, page_text) for value in _extract_dates(page_text.text))

    start_evidence = _pick_evidence(
        _collect_labeled_dates(page_texts, ("成立日期", "注册日期"))
    )
    distinct_dates = sorted({value for value, _ in dated_pages})
    fallback_start = (
        start_evidence.matched_date
        if start_evidence is not None
        else distinct_dates[0]
        if distinct_dates
        else None
    )
    fallback_page = (
        next(
            (page for value, page in dated_pages if value == fallback_start),
            page_texts[0] if page_texts else None,
        )
        if fallback_start is not None
        else None
    )

    def long_term_result(
        start_date: date,
        evidence_page: MonitorPageText,
        evidence_text: str,
    ) -> MonitorDateAnalysis:
        return MonitorDateAnalysis(
            certificate_type="营业执照",
            key_date=start_date.isoformat(),
            expiry_date=None,
            status="normal",
            days_until_expiry=None,
            rule_code="BUSINESS_LICENSE_LONG_TERM",
            evidence_page=evidence_page.page_number,
            evidence_label="营业执照长期",
            evidence_text=evidence_text,
            evidence_source=_source_for_page(page_texts, evidence_page.page_number),
        )

    def expiry_result(
        start_date: date,
        expiry_date: date,
        evidence_page: MonitorPageText,
        evidence_text: str,
    ) -> MonitorDateAnalysis:
        days_until_expiry = (expiry_date - effective_today).days
        status = (
            "expired"
            if days_until_expiry <= 0
            else "warning"
            if days_until_expiry <= 15
            else "normal"
        )
        return MonitorDateAnalysis(
            certificate_type="营业执照",
            key_date=start_date.isoformat(),
            expiry_date=expiry_date.isoformat(),
            status=status,
            days_until_expiry=days_until_expiry,
            rule_code="BUSINESS_LICENSE_EXPIRY",
            evidence_page=evidence_page.page_number,
            evidence_label="营业期限到期日",
            evidence_text=evidence_text,
            evidence_source=_source_for_page(page_texts, evidence_page.page_number),
        )

    # 全文搜索"长期"标记（处理竖排/拆分标签场景），但必须与"期限"区域关联：
    # - 行含"至长期/至永久/营业期限长期/经营期限长期/无固定期限"等显式标记；
    # - 或整行恰为"长期/永久/无固定期限"，且前 5 行内出现"期限"相关字样。
    # 约束防止把经营范围等其他区域的"长期"误判为营业期限长期。
    explicit_long_term_markers = (
        "至长期",
        "至永久",
        "营业期限长期",
        "经营期限长期",
        "无固定期限",
    )
    long_term_evidence = None
    for page_text in page_texts:
        lines = page_text.text.splitlines()
        for index, line in enumerate(lines):
            compact = re.sub(r"\s+", "", line)
            if any(marker in compact for marker in explicit_long_term_markers):
                long_term_evidence = (page_text, line.strip())
                break
            if compact in {"长期", "永久", "无固定期限"}:
                preceding = "".join(
                    re.sub(r"\s+", "", item)
                    for item in lines[max(0, index - 5) : index]
                )
                if any(
                    label in preceding for label in ("营业期限", "经营期限", "期限")
                ):
                    long_term_evidence = (page_text, line.strip())
                    break
        if long_term_evidence is not None:
            break
    if fallback_start is not None and long_term_evidence is not None:
        long_term_page, evidence_text = long_term_evidence
        return long_term_result(fallback_start, long_term_page, evidence_text)

    term_contexts: list[tuple[MonitorPageText, str]] = []
    stop_labels = (
        "核准日期",
        "成立日期",
        "注册资本",
        "住所",
        "法定代表人",
        "登记机关",
        "发证日期",
    )
    for page_text in page_texts:
        lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
        for index, line in enumerate(lines):
            if not any(label in line for label in ("营业期限", "经营期限")):
                continue
            context = line
            if not _extract_dates_in_labeled_context(context) and "长期" not in context:
                for next_line in lines[index + 1 : index + 3]:
                    if any(label in next_line for label in stop_labels):
                        break
                    context = f"{context} {next_line}".strip()
                    if _extract_dates_in_labeled_context(next_line):
                        break
            term_contexts.append((page_text, context))

    for evidence_page, context in term_contexts:
        context_dates = _extract_dates_in_labeled_context(context)
        if any(marker in context for marker in ("长期", "永久", "无固定期限")):
            start_date = context_dates[0] if context_dates else fallback_start
            if start_date is not None:
                return long_term_result(start_date, evidence_page, context)

        if "至" in context:
            before_text, _, after_text = context.partition("至")
            before_dates = _extract_dates_in_labeled_context(before_text)
            after_dates = _extract_dates_in_labeled_context(after_text)
            if after_dates:
                start_date = before_dates[0] if before_dates else fallback_start
                if start_date is not None:
                    return expiry_result(start_date, after_dates[-1], evidence_page, context)
            if before_dates:
                return long_term_result(before_dates[0], evidence_page, context)

        if len(context_dates) >= 2:
            return expiry_result(
                context_dates[0], context_dates[-1], evidence_page, context
            )
        if len(context_dates) == 1:
            if any(marker in context for marker in ("截止", "到期")):
                start_date = fallback_start or context_dates[0]
                return expiry_result(
                    start_date, context_dates[0], evidence_page, context
                )
            # 只有一个日期，无长期/至/截止标记——无法确认是否长期，进入人工确认，
            # 避免把实际有到期日的执照误判为长期有效。
            return MonitorDateAnalysis(
                certificate_type="营业执照",
                key_date=context_dates[0].isoformat(),
                expiry_date=None,
                status="pending",
                days_until_expiry=None,
                rule_code="BUSINESS_LICENSE_SINGLE_DATE_AMBIGUOUS",
                evidence_page=evidence_page.page_number,
                evidence_label="营业期限",
                evidence_text="营业期限仅识别到一个日期且无长期或截止标记，需人工确认。",
                evidence_source=_source_for_page(page_texts, evidence_page.page_number),
            )
        if fallback_start is not None and all(marker in context for marker in ("年", "月", "日")):
            return long_term_result(fallback_start, evidence_page, context)

    compact_text = re.sub(r"\s+", "", "\n".join(page.text for page in page_texts))
    has_start_label = any(label in compact_text for label in ("成立日期", "注册日期"))
    if not term_contexts and fallback_start is not None and (
        start_evidence is not None or has_start_label
    ):
        evidence_page = (
            next(
                page
                for page in page_texts
                if page.page_number == start_evidence.page_number
            )
            if start_evidence is not None
            else fallback_page
        )
        assert evidence_page is not None
        evidence_text = (
            start_evidence.line_text
            if start_evidence is not None
            else _line_containing_date(evidence_page.text, fallback_start)
        )
        return long_term_result(fallback_start, evidence_page, evidence_text)

    if not distinct_dates:
        return MonitorDateAnalysis(
            certificate_type="营业执照",
            key_date=None,
            expiry_date=None,
            status="pending",
            days_until_expiry=None,
            rule_code="BUSINESS_LICENSE_DATE_MISSING",
            evidence_page=None,
            evidence_label="营业执照日期",
            evidence_text="未识别到营业执照日期，需人工确认。",
            evidence_source=_summary_source(page_texts),
        )
    return MonitorDateAnalysis(
        certificate_type="营业执照",
        key_date=None,
        expiry_date=None,
        status="pending",
        days_until_expiry=None,
        rule_code="BUSINESS_LICENSE_DATE_AMBIGUOUS",
        evidence_page=None,
        evidence_label="营业执照日期",
        evidence_text="识别到多个日期，但未能确认营业期限字段，需人工确认。",
        evidence_source=_summary_source(page_texts),
    )


def _analyze_food_license(
    page_texts: list[MonitorPageText],
    *,
    effective_today: date,
) -> MonitorDateAnalysis:
    explicit_expiry = _pick_evidence(
        _collect_labeled_dates(page_texts, _EXPLICIT_EXPIRY_LABELS)
    )
    if explicit_expiry is not None:
        return _build_result(
            certificate_type="食品生产许可证",
            key_date=explicit_expiry.matched_date,
            expiry_date=explicit_expiry.matched_date,
            effective_today=effective_today,
            rule_code="FOOD_LICENSE_EXPLICIT_EXPIRY",
            evidence=explicit_expiry,
            page_texts=page_texts,
        )

    # 全局按值排除（供表格列上下文使用，见 _columnar_expiry_before_label）
    excluded_dates = {
        evidence.matched_date
        for evidence in _collect_labeled_dates(page_texts, _EXCLUDED_LABELS)
    }
    # 按页隔离排除：某页"生产日期"标签下的日期只排除该页同值日期，
    # 不影响其他页"有效期至"等标签下的同值日期。
    excluded_dates_by_page: dict[int, set[date]] = {}
    for evidence in _collect_labeled_dates(page_texts, _EXCLUDED_LABELS):
        excluded_dates_by_page.setdefault(evidence.page_number, set()).add(
            evidence.matched_date
        )
    incomplete_expiry = next(
        (
            (page_text, line.strip(), label)
            for page_text in page_texts
            for line in page_text.text.splitlines()
            for label in _EXPLICIT_EXPIRY_LABELS
            if label in re.sub(r"\s+", "", line)
        ),
        None,
    )
    if incomplete_expiry is not None:
        evidence_page, evidence_text, evidence_label = incomplete_expiry
        columnar_expiry = _columnar_expiry_before_label(
            evidence_page.text,
            evidence_label,
            excluded_dates=excluded_dates,
        )
        if columnar_expiry is not None:
            evidence = _LabeledDateEvidence(
                label=evidence_label,
                matched_date=columnar_expiry,
                page_number=evidence_page.page_number,
                line_text=evidence_text or columnar_expiry.isoformat(),
                occurrence=f"page:{evidence_page.page_number}:columnar:{evidence_label}",
            )
            return _build_result(
                certificate_type="食品生产许可证",
                key_date=columnar_expiry,
                expiry_date=columnar_expiry,
                effective_today=effective_today,
                rule_code="FOOD_LICENSE_LATEST_DATE",
                evidence=evidence,
                page_texts=page_texts,
            )
        reconstructed_expiry = _reconstruct_food_license_expiry(page_texts)
        if reconstructed_expiry is not None:
            expiry_date, expiry_page = reconstructed_expiry
            evidence = _LabeledDateEvidence(
                label=evidence_label,
                matched_date=expiry_date,
                page_number=expiry_page.page_number,
                line_text="食品生产许可证到期栏按发证日和五年有效期重组。",
                occurrence=f"page:{expiry_page.page_number}:reconstructed:{evidence_label}",
            )
            return _build_result(
                certificate_type="食品生产许可证",
                key_date=expiry_date,
                expiry_date=expiry_date,
                effective_today=effective_today,
                rule_code="FOOD_LICENSE_RECONSTRUCTED_EXPIRY",
                evidence=evidence,
                page_texts=page_texts,
            )
        return MonitorDateAnalysis(
            certificate_type="食品生产许可证",
            key_date=None,
            expiry_date=None,
            status="pending",
            days_until_expiry=None,
            rule_code="FOOD_LICENSE_DATE_INCOMPLETE",
            evidence_page=evidence_page.page_number,
            evidence_label=evidence_label,
            evidence_text=evidence_text or "有效期字段未识别完整。",
            evidence_source=_source_for_page(page_texts, evidence_page.page_number),
        )
    dated_pages: list[tuple[date, MonitorPageText]] = []
    for page_text in page_texts:
        page_excluded = excluded_dates_by_page.get(page_text.page_number, frozenset())
        dated_pages.extend(
            (value, page_text)
            for value in _extract_dates(page_text.text)
            if value not in page_excluded
        )

    # 过滤明显超出合理范围的日期（OCR 噪点如 2099-12-31），避免到期日虚高
    far_future = date.today().replace(year=date.today().year + 20)
    plausible_dates = sorted(
        {value for value, _ in dated_pages if value <= far_future}
    )
    distinct_dates = plausible_dates
    has_credible_date_pair = (
        len(distinct_dates) >= 2
        and (distinct_dates[-1] - distinct_dates[0]).days >= 300
    )
    if not has_credible_date_pair:
        return MonitorDateAnalysis(
            certificate_type="食品生产许可证",
            key_date=None,
            expiry_date=None,
            status="pending",
            days_until_expiry=None,
            rule_code="FOOD_LICENSE_DATE_INCOMPLETE",
            evidence_page=(dated_pages[0][1].page_number if dated_pages else None),
            evidence_label="许可证日期不完整",
            evidence_text="未识别到可信的发证日期和到期日期组合，需人工确认。",
            evidence_source=_summary_source(page_texts),
        )

    expiry_date = distinct_dates[-1]
    evidence_page = next(page for value, page in dated_pages if value == expiry_date)
    evidence = _LabeledDateEvidence(
        label="许可证最晚日期",
        matched_date=expiry_date,
        page_number=evidence_page.page_number,
        line_text=_line_containing_date(evidence_page.text, expiry_date),
        occurrence=f"page:{evidence_page.page_number}",
    )
    return _build_result(
        certificate_type="食品生产许可证",
        key_date=expiry_date,
        expiry_date=expiry_date,
        effective_today=effective_today,
        rule_code="FOOD_LICENSE_LATEST_DATE",
        evidence=evidence,
        page_texts=page_texts,
    )



def _reconstruct_food_license_expiry(
    page_texts: list[MonitorPageText],
) -> tuple[date, MonitorPageText] | None:
    candidates: list[tuple[date, MonitorPageText]] = []
    for page_text in page_texts:
        issue_dates = _extract_dates(page_text.text)
        for issue_date in issue_dates:
            expected_expiry = _food_license_expiry_from_issue_date(issue_date)
            if _has_expected_expiry_fragments(page_text.text, expected_expiry):
                candidates.append((expected_expiry, page_text))
    return max(candidates, key=lambda item: item[0]) if candidates else None


def _food_license_expiry_from_issue_date(issue_date: date) -> date:
    try:
        anniversary = issue_date.replace(year=issue_date.year + 5)
    except ValueError:
        anniversary = issue_date.replace(year=issue_date.year + 5, day=28)
    return anniversary - timedelta(days=1)


def _has_expected_expiry_fragments(text: str, expected_expiry: date) -> bool:
    lines = [re.sub(r"\s+", "", line) for line in text.splitlines() if line.strip()]
    expiry_label_indexes = [
        index
        for index, line in enumerate(lines)
        if any(label in line for label in _EXPLICIT_EXPIRY_LABELS)
    ]
    if not expiry_label_indexes:
        return False

    expected_year = str(expected_expiry.year)
    for year_index, line in enumerate(lines):
        if expected_year not in line:
            continue
        if min(abs(year_index - index) for index in expiry_label_indexes) > 12:
            continue

        start = year_index
        while start > 0 and not re.search(r"(?:19|20)\d{2}", lines[start - 1]):
            start -= 1
        end = year_index + 1
        while end < len(lines) and not re.search(r"(?:19|20)\d{2}", lines[end]):
            end += 1
        context_lines = lines[start:end]
        if _contains_month_fragment(context_lines, expected_expiry.month):
            return True
    return False


def _contains_month_fragment(lines: list[str], month: int) -> bool:
    values = {str(month), f"{month:02d}"}
    for line in lines:
        if line in values:
            return True
        if any(f"{value}月" in line for value in values):
            return True
    return False


def _columnar_expiry_before_label(
    text: str,
    label: str,
    *,
    excluded_dates: set[date],
) -> date | None:
    label_index = text.find(label)
    if label_index < 0:
        return None
    preceding_text = text[:label_index]
    candidates = [value for value in _extract_dates(preceding_text) if value not in excluded_dates]
    distinct_dates = sorted(set(candidates))
    if len(distinct_dates) < 2 or (distinct_dates[-1] - distinct_dates[0]).days < 300:
        return None
    nearby_dates = _extract_dates(preceding_text[-48:])
    return distinct_dates[-1] if distinct_dates[-1] in nearby_dates else None


def _line_containing_date(text: str, target: date) -> str:
    for line in text.splitlines():
        if target in _extract_dates(line):
            return line.strip()
    return target.isoformat()


def _should_use_ocr(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", text)
    return len(cleaned) < _OCR_TEXT_THRESHOLD


def _merge_page_text(extracted_text: str, ocr_text: str) -> str:
    extracted = extracted_text.strip()
    ocr_clean = ocr_text.strip()
    if not extracted:
        return ocr_clean
    if ocr_clean in extracted:
        return extracted
    return f"{extracted}\n{ocr_clean}"


def _detect_certificate_type(page_texts: list[MonitorPageText]) -> str:
    full_text = "\n".join(item.text for item in page_texts)
    return _certificate_type_for_text(full_text)


def _certificate_type_for_text(text: str) -> str:
    return classify_page_text(text).certificate_type


def classify_page_text(text: str) -> MonitorPageClassification:
    # 真实样本：PDF 文字层常夹杂零字节控制字符（如 SC 编号逐字符间插
    # NULL），只清空白会让编号正则全失配。空白与 NULL 一起清除。
    compact_text = re.sub(r"[\s\x00]+", "", text)
    scores: dict[str, int] = defaultdict(int)
    reasons: dict[str, list[str]] = defaultdict(list)

    def add(certificate_type: str, points: int, reason: str) -> None:
        scores[certificate_type] += points
        reasons[certificate_type].append(reason)

    # T3: 三分类精确匹配——强信号直接判定（配置驱动）
    config = load_certificate_rules()
    categories = config["categories"]
    # 配置驱动: exact_features 提供标题/编号特征
    business_exact = categories["business_license"].get("exact_features", ())
    social_code = re.search(
        r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{18}(?![0-9A-Z])",
        compact_text,
        re.I,
    )
    registration_hits = sum(
        marker in compact_text
        for marker in categories["business_license"].get("registration_fields", ())
    )
    if (
        social_code
        and registration_hits >= 2
        and any(marker in compact_text for marker in business_exact)
    ):
        return MonitorPageClassification(
            "营业执照", "high", 30, ("三分类: 营业执照强信号",)
        )
    report_exact = categories["inspection_report"].get("exact_features", ())
    report_number_hit = re.search(
        r"(?:报告编号|报告号)[：:]?[A-Z0-9][A-Z0-9\-/]{3,}",
        compact_text,
        re.I,
    )
    report_title_hit = any(marker in compact_text for marker in report_exact)
    report_fields_hit = sum(
        marker in compact_text
        for marker in categories["inspection_report"].get("report_fields", ())
    )
    if report_number_hit and report_title_hit and report_fields_hit >= 2:
        return MonitorPageClassification(
            "检测报告", "high", 30, ("三分类: 检测报告强信号",)
        )

    for certificate_type, markers in _CERTIFICATE_MARKERS:
        matched = next(
            (
                marker
                for marker in markers
                if (
                    _has_standalone_title_line(text, marker)
                    if certificate_type in _STANDALONE_TITLE_CERTIFICATE_TYPES
                    else re.sub(r"\s+", "", marker) in compact_text
                )
            ),
            None,
        )
        if matched is not None:
            add(certificate_type, 100, f"完整标题：{matched}")

    # 真实样本里 SC 编号逐字符间插 NULL/空格（如 S C 1 1 1...），
    # 用原始文本匹配并允许控制字符间隔；编号后常为空格+年份，
    # 后瞻不跳过空格（区分"SC+14位 空格 2031"与流水号"SC+14位 连数字"）
    if re.search(
        r"S[ \t\x00]*C[ \t\x00]*[0-9A-Z](?:[ \t\x00]*[0-9A-Z]){13}(?![0-9A-Z])",
        text,
        re.I,
    ):
        add("食品生产许可证", 12, "SC许可编号")
    if any(
        marker in compact_text
        for marker in (
            "食品生产许可品种明细表",
            "食品生产许可明细",
            "食品类别编号",
            "品种明细",
        )
    ):
        add("食品生产许可证", 8, "生产许可明细特征")
    # 食品经营许可证内容特征（OCR 常识别不出完整标题，
    # 但"主体业态/食品经营者"等表格内容特征明确）
    if any(
        marker in compact_text
        for marker in (
            "主体业态",
            "食品销售经营者",
            "食品经营者名称",
            "食品经营许可",
            "预包装食品单位备案凭证",
        )
    ):
        add("食品经营许可证", 10, "食品经营内容特征")
    # 营业执照 OCR 残缺容错：标题常被识别成"营业执"等残片，
    # 配合统一社会信用代码可确认是营业执照。
    if (
        "营业执" in compact_text
        and "统一社会信用代码" in compact_text
    ):
        add("营业执照", 12, "营业执照残片+统一社会信用代码")
    detail_header_count = sum(
        marker in compact_text
        for marker in (
            "食品、食品添加剂类别",
            "类别编号",
            "类别编码",
            "类别名称",
            "品种明细",
        )
    )
    if "食品生产许可" in compact_text and detail_header_count >= 2:
        add("食品生产许可证", 12, "生产许可标题残片 + 多个明细表头")
    for marker in ("生产者名称", "食品类别", "生产地址", "有效日期至"):
        if marker in compact_text:
            add("食品生产许可证", 2, f"许可字段：{marker}")

    jy_number = re.search(
        r"J[ \t\x00]*Y[ \t\x00]*[0-9A-Z](?:[ \t\x00]*[0-9A-Z]){13}(?![0-9A-Z])",
        text,
        re.I,
    )
    if jy_number:
        add("食品经营许可证", 6, "JY许可编号")
        food_business_markers = (
            "食品销售经营者",
            "预包装食品销售",
            "散装食品销售",
            "市场监督管理局",
        )
        matched_food_business_markers = [
            marker for marker in food_business_markers if marker in compact_text
        ]
        for marker in matched_food_business_markers:
            add("食品经营许可证", 2, f"经营许可字段：{marker}")
        if len(matched_food_business_markers) >= 2:
            add("食品经营许可证", 4, "JY许可编号 + 多个经营许可字段")

    social_credit_code = re.search(
        r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{18}(?![0-9A-Z])",
        compact_text,
        re.I,
    )
    # 统一社会信用代码是所有企业证件(营业执照/QMS/FSMS/清真证/条码证书等)
    # 的通用标识，只能作辅助分(3)，不能单独(8)触发营业执照判定——
    # 否则认证证书页会被误判为营业执照（真实样本: 1高盛 QMS 页）。
    if "统一社会信用代码" in compact_text and social_credit_code:
        add("营业执照", 3, "统一社会信用代码(辅助)")
    registration_markers = ("法定代表人", "成立日期", "登记机关", "经营范围", "注册资本")
    registration_marker_count = sum(
        marker in compact_text for marker in registration_markers
    )
    for marker in registration_markers:
        if marker in compact_text:
            add("营业执照", 2, f"登记字段：{marker}")
    if (
        any(marker in compact_text for marker in ("营业执照", "营业执", "业执照"))
        and registration_marker_count >= 2
    ):
        add("营业执照", 12, "营业执照标题碎片 + 至少两个登记字段")

    labeled_report_number = re.search(
        r"(?:报告编号|报告号)[：:]?(?:[\u4e00-\u9fff]{1,8})?"
        r"[A-Z0-9][A-Z0-9\-/]{5,}(?![A-Z0-9])",
        compact_text,
        re.I,
    )
    standalone_report_number = re.search(
        r"(?<![A-Z0-9])(?:NO\.?|№)[：:]?(?:[\u4e00-\u9fff]{1,8})?"
        r"[A-Z0-9][A-Z0-9\-/]{5,}(?![A-Z0-9])",
        compact_text,
        re.I,
    )
    report_number = labeled_report_number or standalone_report_number
    if report_number:
        add("检测报告", 8, "报告编号")
    if any(
        re.fullmatch(
            r"№[：:]?[\u4e00-\u9fff]{1,8}[A-Z0-9][A-Z0-9\-/]{5,}",
            re.sub(r"\s+", "", line),
            re.I,
        )
        for line in text.splitlines()[:8]
    ):
        add("检测报告", 8, "独立中文前缀报告编号")
    report_field_markers = (
        "样品名称",
        "产品名称",
        "委托单位",
        "检验类别",
        "检测类别",
        "检测结果",
        "检验结果",
        "检验结论",
        "签发日期",
    )
    report_field_count = sum(
        marker in compact_text for marker in report_field_markers
    )
    for marker in report_field_markers:
        if marker in compact_text:
            add("检测报告", 2, f"报告字段：{marker}")
    has_report_title_fragment = any(
        marker in compact_text
        for marker in ("检验检测报告", "检测报告", "检验报告")
    )
    if has_report_title_fragment and report_field_count >= 2:
        add("检测报告", 8, "报告标题片段 + 至少两个报告字段")
    if has_report_title_fragment and standalone_report_number:
        add("检测报告", 8, "报告标题片段 + 中文前缀报告编号")
    if re.search(
        r"(?:对|关于)[A-Z0-9-]{6,}(?:检验|检测)报告的说明",
        compact_text,
        re.I,
    ) and any(marker in compact_text for marker in ("样品名称", "同批次产品")):
        add("检测报告", 8, "具体编号报告说明 + 样品特征")

    # 续页特征（续页/续表/共M页等）不触发大类兜底，保持并入当前证件
    is_continuation_page = any(
        marker in compact_text for marker in ("续页", "续表", "共", "页共")
    )
    # 其他资料精确特征（授权书等，配置驱动）
    other_exact = categories["other_materials"].get("exact_features", ())
    other_hit = any(marker in compact_text for marker in other_exact)
    if not scores:
        # T3: 大类兜底——细分不出但命中食品领域特征 → 食品相关证件
        food_domain = categories["food_related"].get("domain_features", ())
        food_markers = categories["food_related"].get("document_markers", ())
        domain_hits = sum(marker in compact_text for marker in food_domain)
        marker_hits = sum(marker in compact_text for marker in food_markers)
        if other_hit:
            return MonitorPageClassification(
                "其他资料", "medium", 8, ("三分类: 其他资料特征",)
            )
        if domain_hits >= 1 and marker_hits >= 1 and not is_continuation_page:
            return MonitorPageClassification(
                "food_related",
                "medium",
                10,
                ("三分类: 食品领域特征",),
            )
        return MonitorPageClassification("待确认", "low", 0, ())
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    certificate_type, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if score < 8 or score - runner_up < 3:
        # T3: 细分不确定但命中食品领域特征 → 食品相关证件（不丢 unknown）；
        # 其他资料特征（授权书/公司关系证明/承诺达标合格证等，配置驱动）→ 其他资料；
        # 续页保持待确认以并入当前证件。
        food_domain = categories["food_related"].get("domain_features", ())
        food_markers = categories["food_related"].get("document_markers", ())
        domain_hits = sum(marker in compact_text for marker in food_domain)
        marker_hits = sum(marker in compact_text for marker in food_markers)
        if domain_hits >= 1 and marker_hits >= 1 and not is_continuation_page:
            return MonitorPageClassification(
                "food_related",
                "medium",
                10,
                ("三分类: 食品领域特征",),
            )
        if other_hit:
            return MonitorPageClassification(
                "其他资料", "medium", 8, ("三分类: 其他资料特征",)
            )
        return MonitorPageClassification(
            "待确认",
            "low",
            score,
            tuple(reasons[certificate_type]),
        )
    confidence = "high" if score >= 12 else "medium"
    return MonitorPageClassification(
        certificate_type,
        confidence,
        score,
        tuple(reasons[certificate_type]),
    )


def plan_key_ocr_pages(
    page_texts: list[MonitorPageText],
) -> tuple[MonitorOcrPageDecision, ...]:
    decisions: list[MonitorOcrPageDecision] = []
    current_certificate_type: str | None = None
    current_identity: str | None = None
    report_date_found = False
    for position, page in enumerate(page_texts):
        classification = classify_page_text(page.text)
        page_identity = _key_page_identity(page.text, classification.certificate_type)
        page_has_report_date = _report_date_present(page.text)
        boundary_reasons = tuple(
            reason
            for reason in classification.reasons
            if reason.startswith("完整标题：")
            or reason
            in {
                "SC许可编号",
                "JY许可编号 + 多个经营许可字段",
                "统一社会信用代码(辅助)",
                "报告编号",
                "独立中文前缀报告编号",
            }
        )
        if position == 0:
            if classification.certificate_type != "待确认":
                current_certificate_type = classification.certificate_type
                current_identity = page_identity
                if current_certificate_type == "检测报告":
                    report_date_found = page_has_report_date
            decisions.append(
                MonitorOcrPageDecision(page.page_number, "full_ocr", "文档首页")
            )
            continue
        if _page_orientation_needs_probe(page):
            decisions.append(
                MonitorOcrPageDecision(
                    page.page_number,
                    "expanded_probe",
                    "文字框方向异常，需要先纠偏确认是否为新证件首页",
                )
            )
            continue
        same_identity = bool(
            page_identity
            and current_identity
            and page_identity == current_identity
            and classification.certificate_type == current_certificate_type
        )
        if classification.certificate_type != "待确认" and boundary_reasons:
            if not same_identity:
                current_certificate_type = classification.certificate_type
                current_identity = page_identity
                report_date_found = (
                    page_has_report_date
                    if current_certificate_type == "检测报告"
                    else False
                )
                decisions.append(
                    MonitorOcrPageDecision(
                        page.page_number,
                        "full_ocr",
                        f"识别到{classification.certificate_type}起始特征",
                    )
                )
                continue
        if (
            current_certificate_type == "检测报告"
            and not report_date_found
            and page_has_report_date
        ):
            report_date_found = True
            decisions.append(
                MonitorOcrPageDecision(
                    page.page_number,
                    "full_ocr",
                    "检测报告后续页包含检测日期",
                )
            )
            continue
        continuation_markers = tuple(
            marker for marker in _CONTINUATION_PAGE_MARKERS if marker in page.text
        )
        explicit_continuation = len(continuation_markers) >= 2 or any(
            marker in page.text
            for marker in ("注意事项", "续表", "附件", "附页", "品种明细")
        )
        if current_certificate_type == "检测报告" and re.search(
            r"第\s*(?:[2-9]|[1-9]\d+)\s*页", page.text
        ):
            explicit_continuation = True
        if (
            same_identity
            or explicit_continuation
            or (
                current_certificate_type == "检测报告"
                and classification.certificate_type in {"检测报告", "待确认"}
            )
            or (
                current_certificate_type is not None
                and current_certificate_type != "检测报告"
            )
        ):
            decisions.append(
                MonitorOcrPageDecision(
                    page.page_number,
                    "attach_continuation",
                    "命中连续页特征",
                )
            )
            continue
        decisions.append(
            MonitorOcrPageDecision(
                page.page_number,
                "expanded_probe",
                "轻量文字不足以判断页面用途",
            )
        )
    return tuple(decisions)


def _key_page_identity(text: str, certificate_type: str) -> str | None:
    compact = re.sub(r"\s+", "", text).upper()
    if certificate_type == "食品生产许可证":
        matched = re.search(r"(?<![0-9A-Z])SC[0-9A-Z]{14}(?![0-9A-Z])", compact)
    elif certificate_type == "食品经营许可证":
        matched = re.search(r"(?<![0-9A-Z])JY[0-9A-Z]{14}(?![0-9A-Z])", compact)
    elif certificate_type == "营业执照":
        matched = re.search(
            r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{18}(?![0-9A-Z])",
            compact,
        )
    elif certificate_type == "检测报告":
        matched = re.search(
            r"(?:报告编号|报告号|NO\.?|№)[：:]?"
            r"(?:[\u4e00-\u9fff]{1,8})?([A-Z0-9][A-Z0-9\-/]{3,})",
            compact,
        )
        return matched.group(1) if matched else None
    else:
        return None
    return matched.group(0) if matched else None


def _report_date_present(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    return any(
        label in compact
        for _, labels, _ in _REPORT_DATE_RULES
        for label in labels
    )


def _page_orientation_needs_probe(page: MonitorPageText) -> bool:
    measurable = 0
    vertical = 0
    for evidence in page.evidences:
        if not evidence.layout_json:
            continue
        try:
            lines = json.loads(evidence.layout_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(lines, list):
            continue
        for line in lines:
            if not isinstance(line, dict):
                continue
            box = line.get("box")
            if not isinstance(box, list) or len(box) < 4:
                continue
            xs = [float(point[0]) for point in box if len(point) >= 2]
            ys = [float(point[1]) for point in box if len(point) >= 2]
            if len(xs) < 4 or len(ys) < 4:
                continue
            measurable += 1
            if max(ys) - min(ys) > max(xs) - min(xs):
                vertical += 1
    return measurable >= 8 and vertical / measurable >= 0.45


def _has_standalone_title_line(text: str, marker: str) -> bool:
    normalized_marker = re.sub(r"\s+", "", marker)
    for line in text.splitlines()[:8]:
        normalized_line = re.sub(r"[\s:：,，;；。·•_-]+", "", line)
        if normalized_line == normalized_marker:
            return True
    return False


def _split_page_certificate_regions(
    page_text: MonitorPageText,
) -> tuple[MonitorPageText, ...]:
    blocks = [block.strip() for block in re.split(r"\n\s*\n+", page_text.text) if block.strip()]
    if len(blocks) < 2:
        return (page_text,)
    classifications = [classify_page_text(block) for block in blocks]
    types = [item.certificate_type for item in classifications]
    if "待确认" in types or len(set(types)) < 2:
        return (page_text,)
    return tuple(
        MonitorPageText(
            page_number=page_text.page_number,
            text=block,
            source=page_text.source,
        )
        for block in blocks
    )


def segment_document_certificates(
    page_texts: list[MonitorPageText],
) -> list[MonitorCertificateSection]:
    if not page_texts:
        return [
            MonitorCertificateSection(
                sequence=1,
                certificate_type="待确认",
                pages=(),
                recognition_status="page_assignment_pending",
            )
        ]

    raw_sections: list[tuple[str, list[MonitorPageText], str]] = []
    current_type: str | None = None
    current_identity: str | None = None
    current_pages: list[MonitorPageText] = []
    current_status = "page_assignment_pending"

    def finish_current() -> None:
        nonlocal current_type, current_identity, current_pages, current_status
        if current_type is not None:
            raw_sections.append((current_type, current_pages, current_status))
        current_type = None
        current_identity = None
        current_pages = []
        current_status = "page_assignment_pending"

    for source_page in page_texts:
        region_pages = _split_page_certificate_regions(source_page)
        for page_text in region_pages:
            detected_type = _certificate_type_for_text(page_text.text)
            recognized_status = (
                "region_recognized" if len(region_pages) > 1 else "recognized"
            )
            if detected_type != "待确认":
                detected_identity = _key_page_identity(page_text.text, detected_type)
                if current_type == detected_type:
                    if (
                        current_identity is not None
                        and detected_identity is not None
                        and current_identity != detected_identity
                    ):
                        finish_current()
                        current_type = detected_type
                        current_identity = detected_identity
                        current_pages = [page_text]
                        current_status = recognized_status
                        continue
                    current_pages.append(page_text)
                    if current_identity is None:
                        current_identity = detected_identity
                    if recognized_status == "region_recognized":
                        current_status = recognized_status
                    continue
                finish_current()
                current_type = detected_type
                current_identity = detected_identity
                current_pages = [page_text]
                current_status = recognized_status
                continue

            if current_type not in (None, "待确认") and _is_certificate_continuation(
                current_type,
                page_text,
            ):
                current_pages.append(page_text)
                continue

            if current_type != "待确认":
                finish_current()
                current_type = "待确认"
                current_status = "page_assignment_pending"
            current_pages.append(page_text)

    finish_current()
    return [
        MonitorCertificateSection(
            sequence=index,
            certificate_type=certificate_type,
            pages=tuple(section_pages),
            recognition_status=recognition_status,
        )
        for index, (certificate_type, section_pages, recognition_status) in enumerate(
            raw_sections,
            start=1,
        )
    ]


def _is_certificate_continuation(
    certificate_type: str,
    page_text: MonitorPageText,
) -> bool:
    compact_text = re.sub(r"\s+", "", page_text.text)
    if any(marker in compact_text for marker in ("续页", "附页", "第2页", "第二页")):
        return True
    if re.search(r"第[2-9]\d*页(?:共\d+页)?", compact_text):
        return True
    if certificate_type == "食品生产许可证":
        return any(
            marker in compact_text
            for marker in (
                "许可证续页",
                "食品类别明细",
                "生产许可明细",
                "食品生产许可品种明细表",
                "食品生产许可证品种明细表",
                "食品生产许可明细",
            )
        )
    if certificate_type == "检测报告":
        report_continuation_markers = (
            "本机构保证检验检测",
            "本报告经涂改",
            "本报告未盖",
            "本报告未经",
            "本报告不得用于",
            "本附加页",
            "附加页",
            "同批次产品包括",
            "测试样品名称",
            "报告真伪查询",
            "签发日期",
            "批准日期",
            "验讫日期",
            "完成日期",
            "报告日期",
            "检测日期",
            "检验日期",
            "检验结果",
            "检测结果",
            "检验结论",
            "检测结论",
            "报告编号",
        )
        return any(marker in compact_text for marker in report_continuation_markers)
    return False


def _split_certificate_sections(
    page_texts: list[MonitorPageText],
) -> list[tuple[str, list[MonitorPageText]]]:
    return [
        (section.certificate_type, list(section.pages))
        for section in segment_document_certificates(page_texts)
    ]


def extract_certificate_date_candidates(
    page_texts: list[MonitorPageText],
    *,
    certificate_type: str,
    today: date | None = None,
) -> tuple[MonitorDateCandidate, ...]:
    """Return every traceable date candidate without changing legacy rule results."""
    if certificate_type == "待确认":
        # 类型未确认的页面也提取全部日期作为候选（pending），
        # 供人工确认类型时参考，避免"类型未知→字段全空→全要补录"。
        effective_today = today or date.today()
        pending_candidates: list[MonitorDateCandidate] = []
        seen_values: set[tuple[int, date]] = set()
        for page in page_texts:
            for matched_date in _extract_dates(page.text):
                identity = (page.page_number, matched_date)
                if identity in seen_values:
                    continue
                seen_values.add(identity)
                pending_candidates.append(
                    MonitorDateCandidate(
                        field_type="key_date",
                        label="日期",
                        raw_value=matched_date.isoformat(),
                        normalized_value=matched_date.isoformat(),
                        page_number=page.page_number,
                        evidence_text=_line_containing_date(page.text, matched_date),
                        source_type=page.source,
                        source_version="",
                        preprocessing_profile="",
                        confidence=None,
                        rule_code="DATE_CANDIDATE_UNCLASSIFIED",
                        decision_status="pending",
                        rejection_reason="证件类型未确认，日期仅作参考，需人工确认。",
                    )
                )
        return tuple(pending_candidates)
    effective_today = today or date.today()
    analysis = _analyze_certificate_section(
        page_texts,
        certificate_type=certificate_type,
        effective_today=effective_today,
    )
    collected: list[tuple[int, str, _LabeledDateEvidence, MonitorTextEvidence]] = []

    if certificate_type == "检测报告":
        for priority, (rule_code, labels, _use_latest) in enumerate(_REPORT_DATE_RULES):
            collected.extend(
                (priority, rule_code, match, evidence)
                for match, evidence in _collect_source_labeled_dates(page_texts, labels)
            )
        verification_priority = next(
            priority
            for priority, (_rule_code, labels, _use_latest) in enumerate(_REPORT_DATE_RULES)
            if labels == _VERIFICATION_DATE_LABELS
        )
        collected.extend(
            (
                verification_priority,
                "VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR",
                match,
                evidence,
            )
            for match, evidence in _collect_source_report_table_verification_dates(page_texts)
        )
        excluded_priority = len(_REPORT_DATE_RULES) + 100
        collected.extend(
            (excluded_priority, "EXCLUDED_REPORT_DATE", match, evidence)
            for match, evidence in _collect_source_labeled_dates(page_texts, _EXCLUDED_LABELS)
        )
    else:
        collected.extend(
            (0, "EXPLICIT_EXPIRY", match, evidence)
            for match, evidence in _collect_source_labeled_dates(
                page_texts,
                _EXPLICIT_EXPIRY_LABELS,
            )
        )

    selected_rule_code = (
        "EXPLICIT_EXPIRY"
        if analysis.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
        else analysis.rule_code
    )
    selected_priority = next(
        (
            priority
            for priority, rule_code, _match, _evidence in collected
            if rule_code == selected_rule_code
        ),
        None,
    )
    selected_value = analysis.key_date
    candidates: list[MonitorDateCandidate] = []
    seen: set[tuple[object, ...]] = set()

    for priority, rule_code, match, evidence in collected:
        occurrence_base = match.occurrence.rsplit(":", 1)[0]
        identity = (
            match.page_number,
            occurrence_base,
            match.matched_date,
            rule_code,
            evidence.source_type,
            evidence.source_version,
            evidence.preprocessing_profile,
        )
        if identity in seen:
            continue
        seen.add(identity)
        normalized_value = match.matched_date.isoformat()
        decision_status, rejection_reason = _date_candidate_decision(
            certificate_type=certificate_type,
            label=match.label,
            rule_code=rule_code,
            priority=priority,
            selected_priority=selected_priority,
            normalized_value=normalized_value,
            selected_value=selected_value,
        )
        candidates.append(
            MonitorDateCandidate(
                field_type="expiry_date" if rule_code == "EXPLICIT_EXPIRY" else "key_date",
                label=match.label,
                raw_value=_raw_date_value(match.line_text, match.matched_date),
                normalized_value=normalized_value,
                page_number=match.page_number,
                evidence_text=match.line_text,
                source_type=evidence.source_type,
                source_version=evidence.source_version,
                preprocessing_profile=evidence.preprocessing_profile,
                confidence=evidence.confidence,
                rule_code=rule_code,
                decision_status=decision_status,
                rejection_reason=rejection_reason,
            )
        )

    # 兜底：规则分析得出了关键日期（如营业执照成立日期/长期），
    # 但没有命中任何标签候选（营业执照通常无"有效期至"字样）——
    # 此时把分析结果补为候选，避免日期字段永远为空导致待确认。
    if not candidates:
        if analysis.key_date is not None:
            candidates.append(
                MonitorDateCandidate(
                    field_type="key_date",
                    label=analysis.evidence_label or "关键日期",
                    raw_value=analysis.key_date,
                    normalized_value=analysis.key_date,
                    page_number=analysis.evidence_page or 1,
                    evidence_text=analysis.evidence_text or "",
                    source_type=analysis.evidence_source or "embedded_text",
                    source_version="",
                    preprocessing_profile="",
                    confidence=None,
                    rule_code=analysis.rule_code,
                    decision_status="selected",
                    rejection_reason=None,
                )
            )
        if analysis.expiry_date is not None:
            candidates.append(
                MonitorDateCandidate(
                    field_type="expiry_date",
                    label=analysis.evidence_label or "到期日",
                    raw_value=analysis.expiry_date,
                    normalized_value=analysis.expiry_date,
                    page_number=analysis.evidence_page or 1,
                    evidence_text=analysis.evidence_text or "",
                    source_type=analysis.evidence_source or "embedded_text",
                    source_version="",
                    preprocessing_profile="",
                    confidence=None,
                    rule_code=analysis.rule_code,
                    decision_status="selected",
                    rejection_reason=None,
                )
            )

    if certificate_type in _QUALIFICATION_CERTIFICATE_TYPES:
        selected_issue_date: str | None = None
        issue_seen: set[tuple[object, ...]] = set()
        for match, evidence in _collect_source_labeled_dates(
            page_texts,
            _CERTIFICATE_ISSUE_DATE_LABELS,
        ):
            issue_identity = (
                match.page_number,
                match.occurrence.rsplit(":", 1)[0],
                match.matched_date,
                evidence.source_type,
                evidence.source_version,
                evidence.preprocessing_profile,
            )
            if issue_identity in issue_seen:
                continue
            issue_seen.add(issue_identity)
            normalized_value = match.matched_date.isoformat()
            is_conflict = (
                selected_issue_date is not None
                and selected_issue_date != normalized_value
            )
            if selected_issue_date is None:
                selected_issue_date = normalized_value
            candidates.append(
                MonitorDateCandidate(
                    field_type="key_date",
                    label=match.label,
                    raw_value=_raw_date_value(match.line_text, match.matched_date),
                    normalized_value=normalized_value,
                    page_number=match.page_number,
                    evidence_text=match.line_text,
                    source_type=evidence.source_type,
                    source_version=evidence.source_version,
                    preprocessing_profile=evidence.preprocessing_profile,
                    confidence=evidence.confidence,
                    rule_code="CERTIFICATE_ISSUE_DATE",
                    decision_status="pending" if is_conflict else "selected",
                    rejection_reason=(
                        "同一证件识别到多个发证日期，需人工确认。"
                        if is_conflict
                        else None
                    ),
                )
            )

    selected_key_candidates = [
        item
        for item in candidates
        if item.field_type == "key_date" and item.decision_status == "selected"
    ]
    has_selected_expiry = any(
        item.field_type == "expiry_date"
        and item.normalized_value == analysis.expiry_date
        and item.decision_status == "selected"
        for item in candidates
    )
    if analysis.expiry_date and not has_selected_expiry:
        for base_candidate in selected_key_candidates:
            candidates.append(
                MonitorDateCandidate(
                    field_type="expiry_date",
                    label=base_candidate.label,
                    raw_value=base_candidate.raw_value,
                    normalized_value=analysis.expiry_date,
                    page_number=base_candidate.page_number,
                    evidence_text=base_candidate.evidence_text,
                    source_type=base_candidate.source_type,
                    source_version=base_candidate.source_version,
                    preprocessing_profile=base_candidate.preprocessing_profile,
                    confidence=base_candidate.confidence,
                    rule_code=analysis.rule_code,
                    decision_status="selected",
                    rejection_reason=None,
                )
            )

    return tuple(
        sorted(
            candidates,
            key=lambda item: (
                1 if item.field_type == "expiry_date" else 0,
                _candidate_rule_priority(item.rule_code),
                item.normalized_value,
                item.source_type,
            ),
        )
    )


def _collect_source_labeled_dates(
    page_texts: list[MonitorPageText],
    labels: tuple[str, ...],
) -> list[tuple[_LabeledDateEvidence, MonitorTextEvidence]]:
    matches: list[tuple[_LabeledDateEvidence, MonitorTextEvidence]] = []
    for page in page_texts:
        for evidence in page.evidences:
            evidence_page = MonitorPageText(
                page_number=page.page_number,
                text=evidence.raw_text,
                source=evidence.source_type,
                evidences=(evidence,),
            )
            matches.extend(
                (match, evidence) for match in _collect_labeled_dates([evidence_page], labels)
            )
    return matches


def _collect_source_report_table_verification_dates(
    page_texts: list[MonitorPageText],
) -> list[tuple[_LabeledDateEvidence, MonitorTextEvidence]]:
    matches: list[tuple[_LabeledDateEvidence, MonitorTextEvidence]] = []
    for page in page_texts:
        for evidence in page.evidences:
            evidence_page = MonitorPageText(
                page_number=page.page_number,
                text=evidence.raw_text,
                source=evidence.source_type,
                evidences=(evidence,),
            )
            match = _find_report_table_verification_date([evidence_page])
            if match is not None:
                matches.append((match, evidence))
    return matches


def _date_candidate_decision(
    *,
    certificate_type: str,
    label: str,
    rule_code: str,
    priority: int,
    selected_priority: int | None,
    normalized_value: str,
    selected_value: str | None,
) -> tuple[str, str | None]:
    if rule_code == "EXCLUDED_REPORT_DATE":
        return "rejected", f"{label}不能作为检测报告有效期起算日。"
    if selected_value is None or selected_priority is None:
        return "pending", "当前规则未形成可靠结论，需人工确认。"
    if priority == selected_priority and normalized_value == selected_value:
        return "selected", None
    if priority == selected_priority:
        return "pending", "同优先级日期与当前采用值冲突，需人工确认。"
    if priority > selected_priority:
        return "rejected", f"已有更高优先级的{_report_rule_display_name(selected_priority)}。"
    return "pending", "识别来源出现更高优先级候选，需人工确认。"


def _candidate_rule_priority(rule_code: str) -> int:
    for priority, (candidate_rule, _labels, _use_latest) in enumerate(_REPORT_DATE_RULES):
        if rule_code == candidate_rule:
            return priority
    if rule_code == "EXPLICIT_EXPIRY":
        return 0
    if rule_code == "VERIFICATION_DATE_TABLE_LAYOUT_PLUS_ONE_YEAR":
        return next(
            priority
            for priority, (_candidate_rule, labels, _use_latest) in enumerate(
                _REPORT_DATE_RULES
            )
            if labels == _VERIFICATION_DATE_LABELS
        )
    return len(_REPORT_DATE_RULES) + 100


def _report_rule_display_name(priority: int) -> str:
    names = ("签发日期", "批准日期", "验讫日期", "完成日期", "报告日期", "检测日期")
    return names[priority] if 0 <= priority < len(names) else "有效日期"


def _raw_date_value(text: str, target: date) -> str:
    for pattern in (
        _DATE_PATTERN,
        _LOOSE_OCR_DATE_PATTERN,
        _SEPARATED_OCR_DATE_PATTERN,
        _OCR_DATE_CHARACTER_PATTERN,
    ):
        for match in pattern.finditer(text):
            if target in _extract_dates_in_labeled_context(match.group(0)):
                return match.group(0)
    return target.isoformat()


def _find_report_table_verification_date(
    page_texts: list[MonitorPageText],
) -> _LabeledDateEvidence | None:
    """Use a distant table cell only when the page is unmistakably a report."""
    report_field_labels = tuple(
        label
        for _rule_code, labels, _use_latest in _REPORT_DATE_RULES
        for label in labels
        if label not in _VERIFICATION_DATE_LABELS
    )
    for page_text in page_texts:
        compact_text = re.sub(r"\s+", "", page_text.text)
        if "报告编号" not in compact_text:
            continue
        if not any(marker in compact_text for marker in ("检测报告", "检验报告")):
            continue

        lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
        for line_index, clean_line in enumerate(lines):
            is_verification_field = any(
                _find_label_ignoring_whitespace(clean_line, label) is not None
                for label in _VERIFICATION_DATE_LABELS
            )
            if not clean_line or not is_verification_field:
                continue

            candidates: list[date] = []
            for next_line in lines[
                line_index + 1 : line_index + 1 + _REPORT_TABLE_DATE_LOOKAHEAD_LINES
            ]:
                if not next_line:
                    continue
                if any(label in next_line for label in report_field_labels):
                    break
                if any(label in next_line for label in _EXCLUDED_LABELS):
                    continue
                candidates.extend(_extract_dates_in_labeled_context(next_line))

            distinct_dates = sorted(set(candidates))
            if len(distinct_dates) != 1:
                continue
            matched_date = distinct_dates[0]
            return _LabeledDateEvidence(
                label="验讫日期",
                matched_date=matched_date,
                page_number=page_text.page_number,
                line_text=f"验讫日期（报告表格） {matched_date.isoformat()}",
                occurrence=f"{page_text.page_number}:{line_index}:验讫日期:table",
            )
    return None


def _collect_labeled_dates(
    page_texts: list[MonitorPageText], labels: tuple[str, ...]
) -> list[_LabeledDateEvidence]:
    matches: list[_LabeledDateEvidence] = []
    report_labels = tuple(label for _, labels, _ in _REPORT_DATE_RULES for label in labels)
    all_labels = tuple(
        sorted(
            _EXPLICIT_EXPIRY_LABELS
            + report_labels
            + _EXCLUDED_LABELS
            + _CERTIFICATE_ISSUE_DATE_LABELS,
            key=len,
            reverse=True,
        )
    )
    for page_text in page_texts:
        lines = [" ".join(line.split()) for line in page_text.text.splitlines()]
        for line_index, clean_line in enumerate(lines):
            if not clean_line:
                continue
            compact_line = re.sub(r"\s+", "", clean_line)
            if any(excluded in compact_line for excluded in _EXCLUDED_LABELS):
                if not any(label in compact_line for label in labels):
                    continue
            for label in sorted(labels, key=len, reverse=True):
                label_span = _find_label_ignoring_whitespace(clean_line, label)
                if label_span is None:
                    continue
                label_index, label_end = label_span
                label_text = clean_line[label_index:]
                later_label_positions = [
                    span[0]
                    for other_label in all_labels
                    if other_label != label
                    and (span := _find_label_ignoring_whitespace(label_text, other_label))
                    is not None
                    and span[0] >= label_end - label_index
                ]
                if later_label_positions:
                    label_text = label_text[: min(later_label_positions)]
                context_parts = [label_text]
                if (
                    not _extract_dates_in_labeled_context(label_text)
                    and label in _ISSUE_DATE_LABELS
                ):
                    preceding_date = _date_immediately_before_label(clean_line[:label_index])
                    if preceding_date is not None:
                        context_parts.insert(0, preceding_date)
                if not any(_extract_dates_in_labeled_context(part) for part in context_parts):
                    for next_line in lines[
                        line_index + 1 : line_index + 1 + _LABELED_DATE_LOOKAHEAD_LINES
                    ]:
                        if not next_line:
                            continue
                        if any(other_label in next_line for other_label in all_labels):
                            break
                        context_parts.append(next_line)
                        if _extract_dates_in_labeled_context(" ".join(context_parts)):
                            break
                evidence_text = " ".join(context_parts)
                occurrence = f"{page_text.page_number}:{line_index}:{label}"
                for matched_date in _extract_dates_in_labeled_context(evidence_text):
                    matches.append(
                        _LabeledDateEvidence(
                            label=label,
                            matched_date=matched_date,
                            page_number=page_text.page_number,
                            line_text=evidence_text,
                            occurrence=occurrence,
                        )
                    )
    return matches


def _find_label_ignoring_whitespace(
    text: str,
    label: str,
) -> tuple[int, int] | None:
    pattern = r"\s*".join(re.escape(character) for character in label)
    match = re.search(pattern, text)
    return None if match is None else match.span()


def _date_immediately_before_label(text: str) -> str | None:
    matches = list(_DATE_PATTERN.finditer(text))
    if not matches:
        return None
    latest = matches[-1]
    trailing_text = text[latest.end() :].strip(" :：,，;；/|")
    if trailing_text:
        return None
    return latest.group(0)


def _extract_dates(text: str) -> list[date]:
    results: list[date] = []
    seen_spans: list[tuple[int, int]] = []
    for pattern in (
        _DATE_PATTERN,
        _LOOSE_OCR_DATE_PATTERN,
        _SEPARATED_OCR_DATE_PATTERN,
    ):
        for match in pattern.finditer(text):
            if any(match.start() < end and match.end() > start for start, end in seen_spans):
                continue
            year = int(match.group(1))
            month = int(match.group(2))
            day = int(match.group(3))
            try:
                results.append(date(year, month, day))
                seen_spans.append(match.span())
            except ValueError:
                continue
    return results


def _extract_dates_in_labeled_context(text: str) -> list[date]:
    results = _extract_dates(text)
    seen = set(results)
    for match in _OCR_DATE_CHARACTER_PATTERN.finditer(text):
        corrected = [group.translate(_OCR_DATE_CHARACTER_MAP) for group in match.groups()]
        if not all(value.isdigit() for value in corrected):
            continue
        try:
            parsed = date(int(corrected[0]), int(corrected[1]), int(corrected[2]))
        except ValueError:
            continue
        if parsed not in seen:
            results.append(parsed)
            seen.add(parsed)
    return results


def _pick_evidence(
    matches: list[_LabeledDateEvidence],
    *,
    use_latest_in_occurrence: bool = False,
) -> _LabeledDateEvidence | None:
    if not matches:
        return None
    candidates = _occurrence_candidates(
        matches,
        use_latest_in_occurrence=use_latest_in_occurrence,
    )
    return max(
        candidates,
        key=lambda item: (item.matched_date, len(item.label), item.page_number),
    )


def _has_conflicting_occurrences(
    matches: list[_LabeledDateEvidence],
    *,
    use_latest_in_occurrence: bool = False,
) -> bool:
    candidates = _occurrence_candidates(
        matches,
        use_latest_in_occurrence=use_latest_in_occurrence,
    )
    return len({item.matched_date for item in candidates}) > 1


def _occurrence_candidates(
    matches: list[_LabeledDateEvidence],
    *,
    use_latest_in_occurrence: bool,
) -> list[_LabeledDateEvidence]:
    grouped: dict[str, list[_LabeledDateEvidence]] = {}
    for item in matches:
        grouped.setdefault(item.occurrence, []).append(item)
    candidates: list[_LabeledDateEvidence] = []
    for items in grouped.values():
        candidates.append(
            max(items, key=lambda item: item.matched_date) if use_latest_in_occurrence else items[0]
        )
    return candidates


def _ambiguous_result(
    certificate_type: str,
    page_texts: list[MonitorPageText],
    evidence_label: str,
) -> MonitorDateAnalysis:
    return MonitorDateAnalysis(
        certificate_type=certificate_type,
        key_date=None,
        expiry_date=None,
        status="pending",
        days_until_expiry=None,
        rule_code="DATE_AMBIGUOUS",
        evidence_page=None,
        evidence_label=evidence_label,
        evidence_text=f"检测到多个不同的{evidence_label}，需人工确认。",
        evidence_source=_summary_source(page_texts),
    )


def _add_one_year(value: date) -> date:
    try:
        return value.replace(year=value.year + 1)
    except ValueError:
        return value.replace(year=value.year + 1, day=28)


def _source_for_page(page_texts: list[MonitorPageText], page_number: int) -> str | None:
    matched_page = next(
        (item for item in page_texts if item.page_number == page_number),
        None,
    )
    if matched_page is None:
        return None
    source = matched_page.source.strip().lower()
    return source or None


def _summary_source(page_texts: list[MonitorPageText]) -> str | None:
    sources = {item.source.strip().lower() for item in page_texts if item.source.strip()}
    if not sources:
        return None
    if "ocr" in sources and len(sources) > 1:
        return "mixed"
    if len(sources) == 1:
        return next(iter(sources))
    return "mixed"


def _build_result(
    *,
    certificate_type: str,
    key_date: date,
    expiry_date: date,
    effective_today: date,
    rule_code: str,
    evidence: _LabeledDateEvidence,
    page_texts: list[MonitorPageText],
) -> MonitorDateAnalysis:
    days_until_expiry = (expiry_date - effective_today).days
    if days_until_expiry <= 0:
        status = "expired"
    elif days_until_expiry <= 15:
        status = "warning"
    else:
        status = "normal"
    return MonitorDateAnalysis(
        certificate_type=certificate_type,
        key_date=key_date.isoformat(),
        expiry_date=expiry_date.isoformat(),
        status=status,
        days_until_expiry=days_until_expiry,
        rule_code=rule_code,
        evidence_page=evidence.page_number,
        evidence_label=evidence.label,
        evidence_text=evidence.line_text,
        evidence_source=_source_for_page(page_texts, evidence.page_number),
    )


# ============ T2: 三分类规则配置加载器 ============

_CERTIFICATE_RULES_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "certificate_rules.json"
)
_rules_config_cache: dict | None = None
_rules_config_fallback = False


def _default_rules_config() -> dict:
    """配置缺失/损坏时的内置默认（与现有硬编码等价的三分类规则）。"""
    return {
        "ruleset_version": "certificate-rules-v1",
        "categories": {
            "business_license": {
                "name": "营业执照",
                "slot": "business_license",
                "exact_features": ["统一社会信用代码", "营业执照", "营业执", "业执照"],
                "registration_fields": ["成立日期", "法定代表人", "登记机关", "经营范围", "注册资本"],
            },
            "inspection_report": {
                "name": "检测报告",
                "slot": "inspection_report",
                "exact_features": ["报告编号", "报告号", "检验检测报告", "检测报告", "检验报告"],
                "report_fields": ["样品名称", "产品名称", "委托单位", "检测结果", "检验结果", "检验结论"],
            },
            "food_related": {
                "name": "食品相关证件",
                "slot": "food_related",
                "domain_features": ["食品生产", "食品经营", "生产许可", "经营许可", "许可", "认证", "防疫", "清真", "食盐", "条码", "ISO", "HACCP", "小作坊", "备案"],
                "document_markers": ["证", "证书", "证明", "许可", "登记", "备案"],
            },
            "other_materials": {
                "name": "其他资料",
                "slot": "other_materials",
                "exact_features": ["授权书"],
            },
        },
        "display_names": {
            "business_license": "营业执照",
            "inspection_report": "检测报告",
            "food_production_license": "食品生产许可证",
            "food_business_license": "食品经营许可证",
            "halal_food_certificate": "清真食品生产经营证明",
            "barcode_membership_certificate": "商品条码系统成员证书",
            "food_safety_management_certificate": "食品安全管理体系认证证书",
            "animal_epidemic_prevention_certificate": "动物防疫条件合格证",
            "haccp_certificate": "HACCP体系认证证书",
            "salt_designated_production_certificate": "食盐定点生产企业证书",
            "small_workshop_registration": "食品生产加工小作坊登记证",
            "authorization": "授权书",
            "other_materials": "其他资料",
            "unknown_document": "待确认",
        },
    }


def _validate_rules_config(config: dict) -> bool:
    """校验配置结构完整性。"""
    if not isinstance(config, dict):
        return False
    if not isinstance(config.get("ruleset_version"), str) or not config["ruleset_version"]:
        return False
    categories = config.get("categories")
    if not isinstance(categories, dict) or not categories:
        return False
    for category in categories.values():
        if not isinstance(category, dict):
            return False
        if "name" not in category or "slot" not in category:
            return False
    return True


def load_certificate_rules(*, force_reload: bool = False) -> dict:
    """加载三分类规则配置；失败回退内置默认并标记 fallback。"""
    global _rules_config_cache, _rules_config_fallback
    if _rules_config_cache is not None and not force_reload:
        return _rules_config_cache
    config: dict | None = None
    try:
        if _CERTIFICATE_RULES_CONFIG_PATH.is_file():
            parsed = json.loads(_CERTIFICATE_RULES_CONFIG_PATH.read_text(encoding="utf-8"))
            if _validate_rules_config(parsed):
                config = parsed
    except Exception as exc:
        logger.warning("证书规则配置加载失败，回退内置默认: %s", exc)
    if config is None:
        config = _default_rules_config()
        _rules_config_fallback = True
    else:
        _rules_config_fallback = False
    _rules_config_cache = config
    _apply_date_labels_from_config(config)
    return config


_DATE_LABEL_CONSTANTS = {
    "explicit_expiry": "_EXPLICIT_EXPIRY_LABELS",
    "certificate_issue": "_CERTIFICATE_ISSUE_DATE_LABELS",
    "issue_date": "_ISSUE_DATE_LABELS",
    "approval_date": "_APPROVAL_DATE_LABELS",
    "verification_date": "_VERIFICATION_DATE_LABELS",
    "completion_date": "_COMPLETION_DATE_LABELS",
    "report_date": "_REPORT_DATE_LABELS",
    "inspection_dates": "_INSPECTION_LABELS",
    "excluded": "_EXCLUDED_LABELS",
}


def _apply_date_labels_from_config(config: dict) -> None:
    """配置 date_labels 覆盖全局日期标签常量（配置优先，硬编码作 fallback）。"""
    labels = config.get("date_labels") or {}
    for config_key, constant_name in _DATE_LABEL_CONSTANTS.items():
        values = labels.get(config_key)
        if not values:
            continue
        globals()[constant_name] = tuple(str(item) for item in values)


def certificate_rules_fallback_active() -> bool:
    """配置是否处于内置默认回退状态（供状态接口标记）。"""
    return _rules_config_fallback


def display_name_for_type(certificate_type: str) -> str:
    """证件类型 → 显示名（配置驱动）。"""
    config = load_certificate_rules()
    names = config.get("display_names") or {}
    return str(names.get(certificate_type) or certificate_type)
