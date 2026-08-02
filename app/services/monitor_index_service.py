from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import psutil
from pypdf import PdfReader

from app.core.paths import ProjectPaths
from app.services.local_ocr_service import (
    build_monitor_ocr_environment_fingerprint,
    render_pdf_pages_for_ocr,
)
from app.services.monitor_date_rule_service import (
    MonitorPageText,
    MonitorTextEvidence,
    analyze_document_certificates,
    analyze_document_dates,
    analyze_document_parties,
    classify_page_text,
    extract_certificate_date_candidates,
    page_text_needs_ocr,
    plan_key_ocr_pages,
)
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.monitor_ocr import (
    MonitorOcrCacheService,
    recognize_monitor_page_cached,
)
from app.services.monitor_ocr.runtime import (
    MonitorOcrRuntime,
    get_monitor_ocr_runtime,
)
from app.services.monitor_repository import MonitorRecord, MonitorRepository
from app.services.monitor_status_service import monitor_status_service
from app.services.ocr_rescan_batch_service import (
    OcrRescanResult,
    OcrRescanTask,
    default_ocr_worker_count,
    run_ocr_rescan_tasks,
)
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


@dataclass(frozen=True)
class MonitorMergedDocument:
    batch_name: str
    file_name: str
    display_name: str
    normalized_name: str
    product_code: str | None
    file_path: str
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
    certificate_details: tuple[MonitorCertificateDetail, ...] = field(default_factory=tuple)
    business_company_name: str | None = None
    report_party_names: tuple[str, ...] = field(default_factory=tuple)
    report_party_fields: tuple[str, ...] = field(default_factory=tuple)
    company_match_status: str = "pending"
    company_match_detail: str = ""


@dataclass(frozen=True)
class MonitorCertificateDetail:
    sequence: int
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
class MonitorStampedLink:
    merged_file_path: str
    stamp_name: str
    batch_name: str
    file_path: str


@dataclass(frozen=True)
class MonitorSourceLink:
    merged_file_path: str
    batch_name: str
    file_path: str


@dataclass(frozen=True)
class MonitorUnresolvedPath:
    path: str
    reason: str


@dataclass(frozen=True)
class MonitorSnapshot:
    merged_documents: list[MonitorMergedDocument] = field(default_factory=list)
    stamped_links: list[MonitorStampedLink] = field(default_factory=list)
    source_links: list[MonitorSourceLink] = field(default_factory=list)
    unresolved_paths: list[MonitorUnresolvedPath] = field(default_factory=list)


def monitor_database_path(paths: ProjectPaths) -> Path:
    return paths.data / "qualification_monitor_preview.sqlite3"


def _iter_archive_pdfs(paths: ProjectPaths) -> list[Path]:
    return sorted(path for path in paths.completed_archives.rglob("*.pdf") if path.is_file())


def monitor_archive_pdf_count(paths: ProjectPaths) -> int:
    return len(_iter_archive_pdfs(paths))


@dataclass(frozen=True)
class MonitorCertificatePageHint:
    certificate_type: str
    page_numbers: tuple[int, ...]


@dataclass
class _MonitorRescanContext:
    record: object
    pdf_path: Path
    sha256: str
    document_version_id: str | None
    page_texts: list[MonitorPageText]
    certificate_hints: tuple[MonitorCertificatePageHint, ...]


def plan_monitor_key_page_rescan(
    page_texts: list[MonitorPageText],
    *,
    certificate_hints: tuple[MonitorCertificatePageHint, ...] = (),
    already_scanned: set[int] | frozenset[int] = frozenset(),
) -> tuple[int, ...]:
    """Select missing certificate covers and report date candidates for OCR."""
    by_number = {page.page_number: page for page in page_texts}
    selected: set[int] = set()
    if (
        not certificate_hints
        and page_texts
        and page_texts[0].page_number not in already_scanned
        and page_text_needs_ocr(page_texts[0].text)
    ):
        selected.add(page_texts[0].page_number)

    for hint in certificate_hints:
        hinted_pages = [
            by_number[number]
            for number in hint.page_numbers
            if number in by_number
        ]
        if not hinted_pages:
            continue
        hinted_pages.sort(key=lambda page: page.page_number)
        for page in hinted_pages[:3]:
            if (
                not page_text_needs_ocr(page.text)
                and classify_page_text(page.text).certificate_type
                == hint.certificate_type
            ):
                break
            if page.page_number not in already_scanned:
                selected.add(page.page_number)
                break
    return tuple(sorted(selected))


def plan_monitor_report_date_probe(
    page_texts: list[MonitorPageText],
    *,
    certificate_hints: tuple[MonitorCertificatePageHint, ...] = (),
    already_scanned: set[int] | frozenset[int] = frozenset(),
) -> tuple[int, ...]:
    """Schedule every missing date candidate in one OCR batch."""
    by_number = {page.page_number: page for page in page_texts}
    report_ranges = [
        tuple(number for number in hint.page_numbers if number in by_number)
        for hint in certificate_hints
        if hint.certificate_type == "检测报告"
    ]
    if not report_ranges and page_texts:
        first_page = page_texts[0]
        if classify_page_text(first_page.text).certificate_type == "检测报告":
            report_ranges = [tuple(page.page_number for page in page_texts)]

    selected: set[int] = set()
    for page_numbers in report_ranges:
        pages = [by_number[number] for number in page_numbers]
        if not pages or extract_certificate_date_candidates(
            pages,
            certificate_type="检测报告",
        ):
            continue
        cover_page = min(page_numbers)
        selected.update(
            number
            for number in sorted(page_numbers)
            if number != cover_page
            and number not in already_scanned
            and page_text_needs_ocr(by_number[number].text)
        )
    return tuple(sorted(selected))


_CERTIFICATE_TYPE_FROM_LEDGER = {
    "business_license": "营业执照",
    "food_production_license": "食品生产许可证",
    "small_workshop_registration": "食品生产加工小作坊登记证",
    "food_business_license": "食品经营许可证",
    "animal_epidemic_prevention_certificate": "动物防疫条件合格证",
    "halal_food_certificate": "清真食品生产经营证明",
    "salt_designated_production_certificate": "食盐定点生产企业证书",
    "inspection_report": "检测报告",
    "authorization": "授权书",
}


def _load_ledger_rescan_evidence(
    ledger: UnifiedLedger,
    pdf_path: Path,
    *,
    sha256: str | None = None,
) -> tuple[
    str | None,
    list[MonitorPageText],
    tuple[MonitorCertificatePageHint, ...],
]:
    resolved_path = str(pdf_path.resolve())
    with ledger.connect() as connection:
        document = connection.execute(
            """SELECT dv.document_version_id, dv.page_count
            FROM documents d
            JOIN document_versions dv ON dv.document_id=d.document_id
            WHERE d.file_path=?
            ORDER BY dv.version_number DESC
            LIMIT 1""",
            (resolved_path,),
        ).fetchone()
        if document is None and sha256 is not None:
            candidates = connection.execute(
                """SELECT dv.document_version_id, dv.page_count, d.file_name
                FROM document_versions dv
                JOIN documents d ON d.document_id=dv.document_id
                WHERE dv.sha256=?
                ORDER BY dv.updated_at DESC, dv.document_version_id""",
                (sha256,),
            ).fetchall()
            same_name = [row for row in candidates if str(row["file_name"]) == pdf_path.name]
            if len(same_name) == 1:
                document = same_name[0]
            elif len(candidates) == 1:
                document = candidates[0]
        if document is None:
            return None, [], ()
        document_version_id = str(document["document_version_id"])
        evidence_rows = connection.execute(
            """SELECT page_number, source_type, source_version,
                      preprocessing_profile, raw_text, layout_json,
                      confidence, error_message
            FROM page_extractions
            WHERE document_version_id=?
            ORDER BY page_number, created_at, extraction_id""",
            (document_version_id,),
        ).fetchall()
        hint_rows = connection.execute(
            """SELECT c.certificate_id, c.certificate_type, s.page_number
            FROM certificate_instances c
            JOIN certificate_page_segments s ON s.certificate_id=c.certificate_id
            WHERE c.document_version_id=?
            ORDER BY c.sequence, s.segment_order, s.page_number""",
            (document_version_id,),
        ).fetchall()

    evidences_by_page: dict[int, list[MonitorTextEvidence]] = {}
    for row in evidence_rows:
        evidences_by_page.setdefault(int(row["page_number"]), []).append(
            MonitorTextEvidence(
                source_type=str(row["source_type"]),
                raw_text=str(row["raw_text"]),
                source_version=str(row["source_version"]),
                preprocessing_profile=str(row["preprocessing_profile"]),
                confidence=(
                    None if row["confidence"] is None else float(row["confidence"])
                ),
                layout_json=(
                    None if row["layout_json"] is None else str(row["layout_json"])
                ),
                error_message=(
                    None
                    if row["error_message"] is None
                    else str(row["error_message"])
                ),
            )
        )
    page_count = int(document["page_count"] or 0)
    if page_count <= 0:
        page_count = max(evidences_by_page, default=0)
    page_texts: list[MonitorPageText] = []
    for page_number in range(1, page_count + 1):
        evidences = tuple(evidences_by_page.get(page_number, ()))
        nonempty = [item for item in evidences if item.raw_text.strip()]
        best = (
            max(
                nonempty,
                key=_stored_page_evidence_quality,
            )
            if nonempty
            else None
        )
        page_texts.append(
            MonitorPageText(
                page_number=page_number,
                text="" if best is None else best.raw_text,
                source="replay",
                evidences=evidences,
            )
        )

    hints_by_certificate: dict[str, tuple[str, list[int]]] = {}
    for row in hint_rows:
        certificate_id = str(row["certificate_id"])
        certificate_type = _CERTIFICATE_TYPE_FROM_LEDGER.get(
            str(row["certificate_type"]),
            str(row["certificate_type"]),
        )
        entry = hints_by_certificate.setdefault(
            certificate_id,
            (certificate_type, []),
        )
        entry[1].append(int(row["page_number"]))
    hints = tuple(
        MonitorCertificatePageHint(
            certificate_type=certificate_type,
            page_numbers=tuple(dict.fromkeys(page_numbers)),
        )
        for certificate_type, page_numbers in hints_by_certificate.values()
    )
    return document_version_id, page_texts, hints


def _stored_page_evidence_quality(evidence: MonitorTextEvidence) -> tuple[object, ...]:
    classification = classify_page_text(evidence.raw_text)
    return (
        classification.score,
        len(evidence.raw_text),
        bool(evidence.layout_json and evidence.layout_json.strip()),
        evidence.confidence if evidence.confidence is not None else -1.0,
    )


def extract_pdf_text_layer(pdf_path: Path) -> list[MonitorPageText]:
    reader = PdfReader(pdf_path)
    return [
        MonitorPageText(
            page_number=index,
            text=page.extract_text() or "",
            source="embedded_text",
        )
        for index, page in enumerate(reader.pages, start=1)
    ]


def extract_product_bag_pages(
    pdf_path: Path,
    *,
    ledger: UnifiedLedger,
    text_extractor: Callable[[Path], list[MonitorPageText]] = extract_pdf_text_layer,
    historical_page_loader: Callable[[UnifiedLedger, Path], list[MonitorPageText]] | None = None,
    ocr_extractor: Callable[..., list[MonitorPageText]] | None = None,
    monitor_ocr_runtime_root: Path | None = None,
    monitor_ocr_cache_root: Path | None = None,
    monitor_ocr_runtime_loader: Callable[[str | Path], MonitorOcrRuntime] = get_monitor_ocr_runtime,
) -> list[MonitorPageText]:
    """Reuse stored OCR first, then OCR only the pages still needed by the rules."""
    from app.services.monitor_date_rule_service import extract_pdf_page_texts

    path = Path(pdf_path)
    lightweight_pages = text_extractor(path)
    if historical_page_loader is None:
        digest = CachedMonitorPageTextProvider._sha256(path)
        _document_version_id, historical_pages, _hints = _load_ledger_rescan_evidence(
            ledger,
            path,
            sha256=digest,
        )
    else:
        historical_pages = historical_page_loader(ledger, path)
    merged_pages = _merge_preferred_page_evidence(lightweight_pages, historical_pages)

    # 全页质量门禁: 所有文字质量不合格的页面都进入 OCR,
    # 不再只依赖 plan_key_ocr_pages 的 full_ocr 分类——
    # 续页(attach_continuation)若内嵌文字质量差, 此前被跳过导致
    # 公司名/日期/编号丢失(漏扫)。page_text_needs_ocr 已包含
    # 非乱码、文字量、覆盖等质量检查, 首页文字合格时仍不会浪费 OCR。
    forced_pages = {
        page.page_number
        for page in merged_pages
        if page_text_needs_ocr(page.text)
    }
    if not forced_pages:
        return merged_pages

    if monitor_ocr_runtime_root is not None and monitor_ocr_cache_root is not None:
        ocr_pages = _extract_monitor_ocr_pages(
            path,
            ocr_page_numbers=forced_pages,
            runtime_root=monitor_ocr_runtime_root,
            cache_root=monitor_ocr_cache_root,
            runtime_loader=monitor_ocr_runtime_loader,
        )
    else:
        selected_ocr_extractor = ocr_extractor or extract_pdf_page_texts
        ocr_pages = selected_ocr_extractor(
            path,
            ocr_page_numbers=forced_pages,
        )
    return _merge_preferred_page_evidence(merged_pages, ocr_pages)


def _extract_monitor_ocr_pages(
    pdf_path: Path,
    *,
    ocr_page_numbers: set[int] | frozenset[int],
    runtime_root: Path,
    cache_root: Path,
    runtime_loader: Callable[[str | Path], MonitorOcrRuntime],
) -> list[MonitorPageText]:
    path = Path(pdf_path)
    runtime = runtime_loader(runtime_root)
    cache_service = MonitorOcrCacheService(cache_root)
    page_numbers = tuple(sorted(int(item) for item in ocr_page_numbers if int(item) > 0))
    if not page_numbers:
        return []

    images = render_pdf_pages_for_ocr(
        path,
        [page_number - 1 for page_number in page_numbers],
        max_long_side=1900,
    )
    pdf_hash = CachedMonitorPageTextProvider._sha256(path)[:16]
    pages: list[MonitorPageText] = []
    for page_number in page_numbers:
        image = images.get(page_number - 1)
        if image is None:
            pages.append(
                MonitorPageText(
                    page_number=page_number,
                    text="",
                    source="rapidocr",
                    evidences=(
                        MonitorTextEvidence(
                            source_type="rapidocr",
                            raw_text="",
                            source_version=runtime.profile_id,
                            preprocessing_profile="monitor-page-v1",
                            error_message="监控OCR未能渲染指定页面。",
                        ),
                    ),
                )
            )
            continue
        # 单页 OCR 失败不崩溃整体：记录错误证据后继续其他页
        try:
            result = recognize_monitor_page_cached(
                cache_service=cache_service,
                runtime=runtime,
                image=image,
                pdf_hash=pdf_hash,
                page_number=page_number,
                render_dpi=200,
                rotation=0,
                preprocess_version="monitor-page-v1",
                cache_profile_id=_build_monitor_ocr_cache_profile_id(
                    runtime=runtime,
                    pdf_hash=pdf_hash,
                    page_number=page_number,
                ),
                writer_token=f"monitor-{page_number}",
            )
        except Exception as exc:
            logger.warning(
                "监控OCR第%d页失败，保留错误证据: %s", page_number, exc
            )
            pages.append(
                MonitorPageText(
                    page_number=page_number,
                    text="",
                    source="ocr",
                    evidences=(
                        MonitorTextEvidence(
                            source_type="rapidocr",
                            raw_text="",
                            source_version=runtime.profile_id,
                            preprocessing_profile="monitor-page-v1",
                            error_message=str(exc)[:200],
                        ),
                    ),
                )
            )
            continue
        text = "\n".join(
            str(item.get("text", "")).strip()
            for item in result.lines
            if str(item.get("text", "")).strip()
        )
        scores = [
            float(item["score"])
            for item in result.lines
            if item.get("score") is not None
        ]
        pages.append(
            MonitorPageText(
                page_number=page_number,
                text=text,
                source="rapidocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="rapidocr",
                        raw_text=text,
                        source_version=runtime.profile_id,
                        preprocessing_profile=result.preprocess_version,
                        confidence=(sum(scores) / len(scores) if scores else None),
                        layout_json=json.dumps(list(result.lines), ensure_ascii=False),
                    ),
                ),
            )
        )
    return pages


def _build_monitor_ocr_cache_profile_id(
    *,
    runtime: MonitorOcrRuntime,
    pdf_hash: str,
    page_number: int,
) -> str:
    identity = {
        "backend_version": runtime.backend_version,
        "cache_format_version": "monitor-ocr-cache-v1",
        "color_mode": "rgb",
        "detection_model_hash": runtime.detection_model_hash,
        "dictionary_hash": runtime.dictionary_hash,
        "page_number": int(page_number),
        "pdf_hash": pdf_hash,
        "preprocess_version": "monitor-page-v1",
        "rapidocr_version": runtime.engine_version,
        "recognition_model_hash": runtime.recognition_model_hash,
        "render_dpi": 200,
        "rotation": 0,
        "text_source": "rapidocr",
    }
    canonical = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _merge_preferred_page_evidence(
    base_pages: list[MonitorPageText],
    preferred_pages: list[MonitorPageText],
) -> list[MonitorPageText]:
    """Keep all evidence while making coordinate-bearing OCR the analysis text."""
    base_by_page = {page.page_number: page for page in base_pages}
    preferred_by_page = {page.page_number: page for page in preferred_pages}
    merged: list[MonitorPageText] = []
    for page_number in sorted(set(base_by_page) | set(preferred_by_page)):
        base = base_by_page.get(page_number)
        preferred = preferred_by_page.get(page_number)
        if base is None:
            merged.append(preferred)  # type: ignore[arg-type]
            continue
        if preferred is None or not preferred.text.strip():
            merged.append(base)
            continue
        all_evidences = tuple(
            dict.fromkeys((*base.evidences, *preferred.evidences))
        )
        texts = tuple(
            dict.fromkeys(
                text.strip() for text in (preferred.text, base.text) if text.strip()
            )
        )
        merged.append(
            MonitorPageText(
                page_number=page_number,
                text="\n".join(texts),
                source=(
                    preferred.source
                    if not base.text.strip() or preferred.source == base.source
                    else "mixed"
                ),
                evidences=all_evidences,
            )
        )
    return merged


def _rescan_result_page(result: OcrRescanResult) -> MonitorPageText | None:
    if result.status != "passed" or not result.text.strip():
        return None
    return MonitorPageText(
        page_number=result.page_number,
        text=result.text,
        source="ocr",
        evidences=tuple(
            MonitorTextEvidence(
                source_type=item.source_type,
                raw_text=item.raw_text,
                source_version=item.source_version,
                preprocessing_profile=item.preprocessing_profile,
                confidence=item.confidence,
                layout_json=item.layout_json,
                error_message=item.error_message,
            )
            for item in result.evidences
        ),
    )


def _merge_rescan_pages(
    current: list[MonitorPageText],
    results: list[OcrRescanResult],
) -> list[MonitorPageText]:
    by_number = {page.page_number: page for page in current}
    for result in results:
        replacement = _rescan_result_page(result)
        if replacement is not None:
            by_number[replacement.page_number] = replacement
    return [by_number[number] for number in sorted(by_number)]


class CachedMonitorPageTextProvider:
    EXTRACTOR_VERSION = "monitor-page-text-v7-full-page-quality-gate"

    def __init__(
        self,
        repository: MonitorRepository,
        *,
        extractor: Callable[[Path], list[MonitorPageText]] = extract_pdf_text_layer,
        environment_fingerprint: str | None = None,
        force_refresh: bool = False,
        reuse_same_hash_across_versions: bool = False,
    ) -> None:
        self.repository = repository
        self.extractor = extractor
        fingerprint = (
            environment_fingerprint
            if environment_fingerprint is not None
            else getattr(extractor, "environment_fingerprint", None)
            if extractor is not None
            else None
        )
        fingerprint = (
            fingerprint
            if fingerprint is not None
            else build_monitor_ocr_environment_fingerprint()
        )
        self.extractor_version = f"{self.EXTRACTOR_VERSION}:{fingerprint}"
        self.force_refresh = force_refresh
        self.reuse_same_hash_across_versions = reuse_same_hash_across_versions
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_miss_paths: list[str] = []
        self.extraction_failures = 0
        self.protected_results = 0

    def __call__(self, pdf_path: Path) -> list[MonitorPageText]:
        path = Path(pdf_path)
        stat = path.stat()
        file_path = str(path.resolve())
        cached = None
        if not self.force_refresh:
            cached = self.repository.load_page_text_cache(
                file_path=file_path,
                file_size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                extractor_version=self.extractor_version,
            )
        sha256: str | None = None
        if cached is None and not self.force_refresh:
            sha256 = self._sha256(path)
            cached = self.repository.load_page_text_cache(
                file_path=file_path,
                file_size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                extractor_version=self.extractor_version,
                sha256=sha256,
            )
            if cached is None and self.reuse_same_hash_across_versions:
                cached = self.repository.load_latest_page_text_cache(
                    file_path=file_path,
                    sha256=sha256,
                )
        if cached is not None:
            self.cache_hits += 1
            page_texts = self._deserialize(cached)
            if sha256 is not None:
                self.repository.save_page_text_cache(
                    file_path=file_path,
                    file_size=stat.st_size,
                    modified_ns=stat.st_mtime_ns,
                    sha256=sha256,
                    extractor_version=self.extractor_version,
                    page_text_json=cached,
                )
            return page_texts

        self.cache_misses += 1
        self.cache_miss_paths.append(file_path)
        sha256 = sha256 or self._sha256(path)
        previous_payload = self.repository.load_latest_page_text_cache(
            file_path=file_path,
            sha256=sha256,
        )
        page_texts = self.extractor(path)
        if previous_payload is not None:
            previous_page_texts = self._deserialize(previous_payload)
            page_texts, protected_pages = self._protect_degraded_pages(
                page_texts,
                previous_page_texts,
            )
            if protected_pages:
                self.extraction_failures += 1
                self.protected_results += 1
                self.repository.record_event(
                    file_path=file_path,
                    action="OCR识别结果保护",
                    outcome="warning",
                    detail=(
                        "新识别结果存在空白或明显退化页面，已逐页保留原可信识别结果："
                        + ",".join(str(page_number) for page_number in protected_pages)
                    ),
                )
        elif self._meaningful_character_count(page_texts) == 0:
            self.extraction_failures += 1
            self.repository.record_event(
                file_path=file_path,
                action="OCR识别",
                outcome="failed",
                detail="OCR未返回有效文字，本次空结果未写入缓存。",
            )
            return page_texts
        self.repository.save_page_text_cache(
            file_path=file_path,
            file_size=stat.st_size,
            modified_ns=stat.st_mtime_ns,
            sha256=sha256,
            extractor_version=self.extractor_version,
            page_text_json=self._serialize(page_texts),
        )
        return page_texts

    @classmethod
    def _is_extraction_degraded(
        cls,
        current: list[MonitorPageText],
        previous: list[MonitorPageText],
    ) -> bool:
        current_count = cls._meaningful_character_count(current)
        previous_count = cls._meaningful_character_count(previous)
        if previous_count == 0:
            return False
        if current_count == 0:
            return True
        return previous_count >= 100 and current_count < previous_count * 0.3

    @classmethod
    def _protect_degraded_pages(
        cls,
        current: list[MonitorPageText],
        previous: list[MonitorPageText],
    ) -> tuple[list[MonitorPageText], tuple[int, ...]]:
        current_by_page = {page.page_number: page for page in current}
        protected_pages: list[int] = []
        for previous_page in previous:
            current_page = current_by_page.get(previous_page.page_number)
            if current_page is None or cls._is_extraction_degraded(
                [current_page],
                [previous_page],
            ):
                current_by_page[previous_page.page_number] = previous_page
                protected_pages.append(previous_page.page_number)
        return (
            [current_by_page[number] for number in sorted(current_by_page)],
            tuple(protected_pages),
        )

    @staticmethod
    def _meaningful_character_count(page_texts: list[MonitorPageText]) -> int:
        return sum(len("".join(item.text.split())) for item in page_texts)

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _serialize(page_texts: list[MonitorPageText]) -> str:
        return json.dumps(
            [
                {
                    "page_number": item.page_number,
                    "text": item.text,
                    "source": item.source,
                    "evidences": [
                        {
                            "source_type": evidence.source_type,
                            "raw_text": evidence.raw_text,
                            "source_version": evidence.source_version,
                            "preprocessing_profile": evidence.preprocessing_profile,
                            "confidence": evidence.confidence,
                            "layout_json": evidence.layout_json,
                            "error_message": evidence.error_message,
                        }
                        for evidence in item.evidences
                    ],
                }
                for item in page_texts
            ],
            ensure_ascii=False,
        )

    @staticmethod
    def _deserialize(payload: str) -> list[MonitorPageText]:
        pages: list[MonitorPageText] = []
        for raw_page in json.loads(payload):
            raw_evidences = raw_page.get("evidences", [])
            evidences = tuple(
                MonitorTextEvidence(
                    source_type=str(item["source_type"]),
                    raw_text=str(item["raw_text"]),
                    source_version=str(item.get("source_version", "legacy")),
                    preprocessing_profile=str(item.get("preprocessing_profile", "default")),
                    confidence=(
                        float(item["confidence"])
                        if item.get("confidence") is not None
                        else None
                    ),
                    layout_json=(
                        str(item["layout_json"])
                        if item.get("layout_json") is not None
                        else None
                    ),
                    error_message=(
                        str(item["error_message"])
                        if item.get("error_message") is not None
                        else None
                    ),
                )
                for item in raw_evidences
                if isinstance(item, dict)
            )
            pages.append(
                MonitorPageText(
                    page_number=int(raw_page["page_number"]),
                    text=str(raw_page["text"]),
                    source=str(raw_page.get("source", "text")),
                    evidences=evidences,
                )
            )
        return pages


def build_monitor_snapshot(
    paths: ProjectPaths,
    *,
    today: date | None = None,
    archive_pdfs: list[Path] | None = None,
    progress_callback: Callable[[int, int, Path], None] | None = None,
    page_text_provider: Callable[[Path], list[MonitorPageText]] | None = None,
) -> MonitorSnapshot:
    effective_today = today or date.today()
    pdf_paths = archive_pdfs if archive_pdfs is not None else _iter_archive_pdfs(paths)
    merged_documents: list[MonitorMergedDocument] = []
    stamped_candidates: list[tuple[str, str, str, str]] = []
    source_candidates: list[tuple[str, str, str]] = []
    unresolved_paths: list[MonitorUnresolvedPath] = []
    known_paths: set[Path] = set()

    for batch_dir in sorted(paths.completed_archives.iterdir()):
        if not batch_dir.is_dir():
            continue
        for source_name in ("源文件", "原始资料文档", "原始资质文档"):
            source_root = batch_dir / source_name
            if not source_root.is_dir():
                continue
            for product_dir in sorted(source_root.iterdir()):
                if not product_dir.is_dir():
                    continue
                normalized = normalize_product_name(product_dir.name)
                source_candidates.append(
                    (batch_dir.name, normalized.normalized_name, str(product_dir))
                )
                known_paths.update(path for path in product_dir.rglob("*.pdf") if path.is_file())

    total = len(pdf_paths)
    for index, pdf_path in enumerate(pdf_paths, start=1):
        relative_parts = pdf_path.relative_to(paths.completed_archives).parts
        if len(relative_parts) == 3 and relative_parts[0] == "合并完成":
            merged_documents.append(
                _build_merged_document(
                    pdf_path,
                    relative_parts[1],
                    effective_today,
                    page_text_provider=page_text_provider,
                )
            )
            known_paths.add(pdf_path)
            if progress_callback is not None:
                progress_callback(index, total, pdf_path)
            continue

        if len(relative_parts) == 3 and relative_parts[1] in {"合并完成", "已合并"}:
            merged_documents.append(
                _build_merged_document(
                    pdf_path,
                    relative_parts[0],
                    effective_today,
                    page_text_provider=page_text_provider,
                )
            )
            known_paths.add(pdf_path)
            if progress_callback is not None:
                progress_callback(index, total, pdf_path)
            continue

        if len(relative_parts) == 4 and relative_parts[0] == "已盖章的":
            normalized = normalize_product_name(pdf_path.name)
            stamped_candidates.append(
                (
                    relative_parts[2],
                    relative_parts[1],
                    normalized.normalized_name,
                    str(pdf_path),
                )
            )
            known_paths.add(pdf_path)
            if progress_callback is not None:
                progress_callback(index, total, pdf_path)
            continue

        if len(relative_parts) == 4 and relative_parts[1] == "已盖章的":
            normalized = normalize_product_name(pdf_path.name)
            stamped_candidates.append(
                (
                    relative_parts[0],
                    relative_parts[2],
                    normalized.normalized_name,
                    str(pdf_path),
                )
            )
            known_paths.add(pdf_path)
            if progress_callback is not None:
                progress_callback(index, total, pdf_path)
            continue

        if progress_callback is not None:
            progress_callback(index, total, pdf_path)

    merged_by_batch_and_name = {
        (record.batch_name, record.normalized_name): record for record in merged_documents
    }
    merged_by_name: dict[str, list[MonitorMergedDocument]] = {}
    for record in merged_documents:
        merged_by_name.setdefault(record.normalized_name, []).append(record)

    stamped_links: list[MonitorStampedLink] = []
    for batch_name, stamp_name, normalized_name, file_path in stamped_candidates:
        matched = merged_by_batch_and_name.get((batch_name, normalized_name))
        if matched is None:
            candidates = merged_by_name.get(normalized_name, [])
            if len(candidates) == 1:
                matched = candidates[0]
        if matched is None:
            unresolved_paths.append(
                MonitorUnresolvedPath(path=file_path, reason="ORPHAN_STAMPED_FILE")
            )
            continue
        stamped_links.append(
            MonitorStampedLink(
                merged_file_path=matched.file_path,
                stamp_name=stamp_name,
                batch_name=batch_name,
                file_path=file_path,
            )
        )

    source_links: list[MonitorSourceLink] = []
    for batch_name, normalized_name, directory_path in source_candidates:
        matched = merged_by_batch_and_name.get((batch_name, normalized_name))
        if matched is None:
            candidates = merged_by_name.get(normalized_name, [])
            if len(candidates) == 1:
                matched = candidates[0]
        if matched is None:
            unresolved_paths.append(
                MonitorUnresolvedPath(
                    path=directory_path,
                    reason="ORPHAN_SOURCE_DIRECTORY",
                )
            )
            continue
        source_links.append(
            MonitorSourceLink(
                merged_file_path=matched.file_path,
                batch_name=batch_name,
                file_path=directory_path,
            )
        )

    for pdf_path in pdf_paths:
        if pdf_path in known_paths:
            continue
        unresolved_paths.append(
            MonitorUnresolvedPath(path=str(pdf_path), reason="UNKNOWN_ARCHIVE_LAYOUT")
        )

    merged_documents.sort(key=lambda item: (item.display_name, item.batch_name, item.file_name))
    stamped_links.sort(key=lambda item: (item.stamp_name, item.batch_name, item.file_path))
    source_links.sort(key=lambda item: (item.batch_name, item.file_path))
    unresolved_paths.sort(key=lambda item: (item.reason, item.path))
    return MonitorSnapshot(
        merged_documents=merged_documents,
        stamped_links=stamped_links,
        source_links=source_links,
        unresolved_paths=unresolved_paths,
    )


def _build_merged_document(
    pdf_path: Path,
    batch_name: str,
    today: date,
    *,
    page_text_provider: Callable[[Path], list[MonitorPageText]] | None = None,
) -> MonitorMergedDocument:
    normalized = normalize_product_name(pdf_path.name)
    page_texts = (page_text_provider or extract_pdf_text_layer)(pdf_path)
    certificate_analyses = analyze_document_certificates(page_texts, today=today)
    analysis = analyze_document_dates(page_texts, today=today)
    party_analysis = analyze_document_parties(page_texts)
    certificate_details = tuple(
        MonitorCertificateDetail(
            sequence=index,
            certificate_type=item.certificate_type,
            key_date=item.key_date,
            expiry_date=item.expiry_date,
            status=item.status,
            days_until_expiry=item.days_until_expiry,
            rule_code=item.rule_code,
            evidence_page=item.evidence_page,
            evidence_label=item.evidence_label,
            evidence_text=item.evidence_text,
            evidence_source=item.evidence_source,
        )
        for index, item in enumerate(certificate_analyses, start=1)
    )
    return MonitorMergedDocument(
        batch_name=batch_name,
        file_name=pdf_path.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=str(pdf_path),
        certificate_type=analysis.certificate_type,
        key_date=analysis.key_date,
        expiry_date=analysis.expiry_date,
        status=analysis.status,
        days_until_expiry=analysis.days_until_expiry,
        rule_code=analysis.rule_code,
        evidence_page=analysis.evidence_page,
        evidence_label=analysis.evidence_label,
        evidence_text=analysis.evidence_text,
        evidence_source=analysis.evidence_source,
        certificate_details=certificate_details,
        business_company_name=party_analysis.business_company_name,
        report_party_names=party_analysis.report_party_names,
        report_party_fields=party_analysis.report_party_fields,
        company_match_status=party_analysis.company_match_status,
        company_match_detail=party_analysis.company_match_detail,
    )


def rebuild_monitor_index(
    paths: ProjectPaths,
    task_id: str,
    *,
    finish_status: bool = True,
) -> MonitorSnapshot:
    archive_pdfs = _iter_archive_pdfs(paths)
    total = len(archive_pdfs)

    def report_progress(index: int, item_total: int, pdf_path: Path) -> None:
        monitor_status_service.report(
            task_id,
            stage="扫描归档",
            completed=index,
            total=item_total,
            message=f"已检查 {pdf_path.name}",
        )

    if total == 0:
        monitor_status_service.report(
            task_id,
            stage="扫描归档",
            completed=0,
            total=0,
            message="归档中没有 PDF，正在建立空台账。",
        )

    repository = MonitorRepository(monitor_database_path(paths))
    page_text_provider = CachedMonitorPageTextProvider(repository)
    snapshot = build_monitor_snapshot(
        paths,
        archive_pdfs=archive_pdfs,
        progress_callback=report_progress,
        page_text_provider=page_text_provider,
    )
    repository.replace_snapshot(snapshot)
    source_stats: dict[str, int] = {}
    for record in snapshot.merged_documents:
        source = (record.evidence_source or "unknown").lower()
        source_stats[source] = source_stats.get(source, 0) + 1
    source_text = (
        ", ".join(f"{key}:{value}" for key, value in sorted(source_stats.items())) or "none"
    )
    if finish_status:
        monitor_status_service.finish(
            task_id,
            (
                "监控台账已更新，"
                f"合并完成 {len(snapshot.merged_documents)} 份，"
                f"已盖章关联 {len(snapshot.stamped_links)} 份，"
                f"待处理路径 {len(snapshot.unresolved_paths)} 个，"
                f"识别来源 {source_text}，"
                f"缓存命中 {page_text_provider.cache_hits}，"
                f"新识别 {page_text_provider.cache_misses}。"
            ),
        )
    return snapshot


@dataclass(frozen=True)
class MonitorRefreshResult:
    snapshot: MonitorSnapshot
    changed_count: int
    cache_hits: int
    unresolved_count: int
    changed_file_paths: tuple[str, ...] = ()


def refresh_monitor_index_incremental(
    paths: ProjectPaths,
    task_id: str,
    *,
    extractor: Callable[[Path], list[MonitorPageText]] = extract_pdf_text_layer,
    finish_status: bool = True,
) -> MonitorRefreshResult:
    archive_pdfs = _iter_archive_pdfs(paths)
    # 先报告总数，让界面显示真实进度分母（此前扫描过程无进度报告，一直 0%）
    monitor_status_service.report(
        task_id,
        stage="扫描归档",
        completed=0,
        total=len(archive_pdfs),
        message=f"正在扫描 {len(archive_pdfs)} 份归档文件。",
    )
    repository = MonitorRepository(monitor_database_path(paths))
    repository.create_online_backup("before-refresh")
    page_text_provider = CachedMonitorPageTextProvider(repository, extractor=extractor)

    def report_progress(index: int, item_total: int, pdf_path: Path) -> None:
        monitor_status_service.report(
            task_id,
            stage="扫描归档",
            completed=index,
            total=item_total,
            message=f"已检查 {pdf_path.name}",
        )

    snapshot = build_monitor_snapshot(
        paths,
        archive_pdfs=archive_pdfs,
        progress_callback=report_progress,
        page_text_provider=page_text_provider,
    )
    repository.apply_archive_update(snapshot)
    # 先补注册上次台账更新失败的文档（监控库与台账库无法原子提交，靠幂等注册补偿）
    _sync_pending_ledger_registrations(paths, page_text_provider)
    changed_paths = set(page_text_provider.cache_miss_paths)
    changed_documents = [
        document for document in snapshot.merged_documents
        if str(Path(document.file_path).resolve()) in changed_paths
    ]
    if changed_documents:
        try:
            _update_unified_ledger_after_archive(
                paths,
                merged_documents=changed_documents,
                page_text_provider=page_text_provider,
                today=date.today(),
            )
        except Exception as exc:
            # 失败可见并记录待补偿；重跑刷新时由 _sync_pending_ledger_registrations 补上
            _record_ledger_pending_sync(
                paths,
                [document.file_path for document in changed_documents],
            )
            logging.error("台账更新失败，已记录待补偿: %s", exc)
            raise
    repository.remove_missing_completed_archive_records(
        current_file_paths={record.file_path for record in snapshot.merged_documents},
        completed_archive_root=paths.completed_archives,
    )
    changed_count = page_text_provider.cache_misses
    monitor_status_service.report(
        task_id,
        stage="增量扫描归档",
        completed=len(archive_pdfs),
        total=len(archive_pdfs),
        message=(
            "没有发现新增或变化的合并 PDF。"
            if changed_count == 0
            else f"已扫描 {len(archive_pdfs)} 份，其中变化 {changed_count} 份。"
        ),
    )
    if finish_status:
        monitor_status_service.finish(
            task_id,
            (
                "增量刷新完成，"
                f"合并完成 {len(snapshot.merged_documents)} 份，"
                f"本次变化 {changed_count} 份，"
                f"缓存命中 {page_text_provider.cache_hits}，"
                f"待处理路径 {len(snapshot.unresolved_paths)} 个。"
            ),
        )
    return MonitorRefreshResult(
        snapshot=snapshot,
        changed_count=changed_count,
        cache_hits=page_text_provider.cache_hits,
        unresolved_count=len(snapshot.unresolved_paths),
        changed_file_paths=tuple(page_text_provider.cache_miss_paths),
    )


@dataclass(frozen=True)
class MonitorRescanResult:
    total: int
    auto_confirmed: int
    still_pending: int
    failed: int
    skipped: int
    cancelled: bool
    remaining: int


def rescan_monitor_records(
    paths: ProjectPaths,
    task_id: str,
    *,
    record_ids: list[int],
    finish_status: bool = True,
) -> MonitorRescanResult:
    repository = MonitorRepository(monitor_database_path(paths))
    repository.create_online_backup("before-rescan")
    records = repository.list_records(record_ids)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    cache_metadata = CachedMonitorPageTextProvider(repository)
    total = len(records)
    auto_confirmed = 0
    still_pending = 0
    failed = 0
    skipped = 0
    completed = 0
    cancelled = False

    contexts: list[_MonitorRescanContext] = []
    first_pass_tasks: list[OcrRescanTask] = []
    task_context: dict[str, _MonitorRescanContext] = {}
    tasks_by_context: dict[int, set[str]] = {}
    for record in records:
        if record.confirmed_at is not None:
            skipped += 1
            continue
        pdf_path = Path(record.file_path)
        try:
            sha256 = CachedMonitorPageTextProvider._sha256(pdf_path)
            document_version_id, ledger_pages, hints = _load_ledger_rescan_evidence(
                ledger,
                pdf_path,
                sha256=sha256,
            )
            cached_payload = repository.load_latest_page_text_cache(
                file_path=str(pdf_path.resolve()),
                sha256=sha256,
            )
            cached_pages = (
                CachedMonitorPageTextProvider._deserialize(cached_payload)
                if cached_payload is not None
                else []
            )
            cached_by_page = {page.page_number: page for page in cached_pages}
            ledger_by_page = {page.page_number: page for page in ledger_pages}
            page_numbers = sorted(cached_by_page.keys() | ledger_by_page.keys())
            page_texts = []
            for number in page_numbers:
                cached_page = cached_by_page.get(number)
                ledger_page = ledger_by_page.get(number)
                selected_page = (
                    cached_page
                    if cached_page is not None and cached_page.text.strip()
                    else ledger_page or cached_page
                )
                if selected_page is not None:
                    page_texts.append(selected_page)
            if not page_texts:
                page_texts = extract_pdf_text_layer(pdf_path)
            context = _MonitorRescanContext(
                record=record,
                pdf_path=pdf_path,
                sha256=sha256,
                document_version_id=document_version_id,
                page_texts=page_texts,
                certificate_hints=hints,
            )
            contexts.append(context)
            selected_pages = plan_monitor_key_page_rescan(
                page_texts,
                certificate_hints=hints,
            )
            for page_number in selected_pages:
                page_task_id = f"{record.record_id}-{page_number}"
                task = OcrRescanTask(
                    task_id=page_task_id,
                    source_path=pdf_path,
                    page_number=page_number,
                    expected_sha256=sha256,
                    defer_recovery=True,
                    document_version_id=document_version_id,
                )
                first_pass_tasks.append(task)
                task_context[page_task_id] = context
                tasks_by_context.setdefault(id(context), set()).add(page_task_id)
        except Exception as exc:
            failed += 1
            repository.record_event(
                file_path=record.file_path,
                action="按最新规则重新扫描",
                outcome="failed",
                detail=f"产品={record.display_name}; 批次={record.batch_name}; 错误={exc}",
            )

    completed = skipped + failed
    output_root = paths.system_data / "monitor" / "ocr-rescan" / task_id
    worker_count = default_ocr_worker_count(
        cpu_count=os.cpu_count() or 1,
        available_memory_gb=psutil.virtual_memory().available / (1024**3),
    )

    def report_ocr_progress(
        result: OcrRescanResult,
        page_completed: int,
        page_total: int,
    ) -> None:
        monitor_status_service.report(
            task_id,
            stage="关键页纯OCR",
            completed=page_completed,
            total=page_total,
            message=f"已识别 {result.source_path.name} 第 {result.page_number} 页",
        )

    first_results: tuple[OcrRescanResult, ...] = ()
    if first_pass_tasks and not monitor_status_service.is_cancel_requested(task_id):
        first_results = run_ocr_rescan_tasks(
            first_pass_tasks,
            output_dir=output_root / "first-pass",
            max_workers=worker_count,
            progress_callback=report_ocr_progress,
            should_cancel=lambda: monitor_status_service.is_cancel_requested(task_id),
        )
    results_by_context: dict[int, list[OcrRescanResult]] = {}
    for result in first_results:
        context = task_context[result.task_id]
        results_by_context.setdefault(id(context), []).append(result)
    for context in contexts:
        context.page_texts = _merge_rescan_pages(
            context.page_texts,
            results_by_context.get(id(context), []),
        )

    followup_tasks: list[OcrRescanTask] = []
    followup_context: dict[str, _MonitorRescanContext] = {}
    if not monitor_status_service.is_cancel_requested(task_id):
        for result in first_results:
            context = task_context[result.task_id]
            decision_by_page = {
                decision.page_number: decision
                for decision in plan_key_ocr_pages(context.page_texts)
            }
            decision = decision_by_page.get(result.page_number)
            if result.status == "passed" and (
                decision is None or decision.action != "expanded_probe"
            ):
                continue
            followup_id = f"RECOVERY-{result.task_id}"
            followup_tasks.append(
                OcrRescanTask(
                    task_id=followup_id,
                    source_path=context.pdf_path,
                    page_number=result.page_number,
                    expected_sha256=context.sha256,
                    defer_recovery=False,
                    document_version_id=context.document_version_id,
                )
            )
            followup_context[followup_id] = context

    followup_results: tuple[OcrRescanResult, ...] = ()
    if followup_tasks and not monitor_status_service.is_cancel_requested(task_id):
        followup_results = run_ocr_rescan_tasks(
            followup_tasks,
            output_dir=output_root / "followup",
            max_workers=worker_count,
            progress_callback=report_ocr_progress,
            should_cancel=lambda: monitor_status_service.is_cancel_requested(task_id),
        )
    for result in followup_results:
        context = followup_context[result.task_id]
        results_by_context.setdefault(id(context), []).append(result)
        context.page_texts = _merge_rescan_pages(context.page_texts, [result])

    key_fallback_round = 0
    while not monitor_status_service.is_cancel_requested(task_id):
        fallback_tasks: list[OcrRescanTask] = []
        fallback_context: dict[str, _MonitorRescanContext] = {}
        for context in contexts:
            scanned_pages = {
                result.page_number
                for result in results_by_context.get(id(context), ())
            }
            for page_number in plan_monitor_key_page_rescan(
                context.page_texts,
                certificate_hints=context.certificate_hints,
                already_scanned=scanned_pages,
            ):
                fallback_id = (
                    f"KEY-{context.record.record_id}-{page_number}-"
                    f"{key_fallback_round}"
                )
                fallback_tasks.append(
                    OcrRescanTask(
                        task_id=fallback_id,
                        source_path=context.pdf_path,
                        page_number=page_number,
                        expected_sha256=context.sha256,
                        defer_recovery=False,
                        document_version_id=context.document_version_id,
                    )
                )
                fallback_context[fallback_id] = context
        if not fallback_tasks:
            break
        fallback_results = run_ocr_rescan_tasks(
            fallback_tasks,
            output_dir=output_root / f"key-fallback-{key_fallback_round}",
            max_workers=worker_count,
            progress_callback=report_ocr_progress,
            should_cancel=lambda: monitor_status_service.is_cancel_requested(task_id),
        )
        if not fallback_results:
            break
        for result in fallback_results:
            context = fallback_context[result.task_id]
            results_by_context.setdefault(id(context), []).append(result)
            context.page_texts = _merge_rescan_pages(context.page_texts, [result])
        key_fallback_round += 1

    probe_round = 0
    while not monitor_status_service.is_cancel_requested(task_id):
        probe_tasks: list[OcrRescanTask] = []
        probe_context: dict[str, _MonitorRescanContext] = {}
        for context in contexts:
            scanned_pages = {
                result.page_number
                for result in results_by_context.get(id(context), ())
            }
            for page_number in plan_monitor_report_date_probe(
                context.page_texts,
                certificate_hints=context.certificate_hints,
                already_scanned=scanned_pages,
            ):
                probe_id = (
                    f"REPORT-{context.record.record_id}-{page_number}-{probe_round}"
                )
                probe_tasks.append(
                    OcrRescanTask(
                        task_id=probe_id,
                        source_path=context.pdf_path,
                        page_number=page_number,
                        expected_sha256=context.sha256,
                        defer_recovery=False,
                        document_version_id=context.document_version_id,
                    )
                )
                probe_context[probe_id] = context
        if not probe_tasks:
            break
        probe_round += 1
        probe_results = run_ocr_rescan_tasks(
            probe_tasks,
            output_dir=output_root / f"report-date-{probe_round}",
            max_workers=worker_count,
            progress_callback=report_ocr_progress,
            should_cancel=lambda: monitor_status_service.is_cancel_requested(task_id),
        )
        if not probe_results:
            break
        for result in probe_results:
            context = probe_context[result.task_id]
            results_by_context.setdefault(id(context), []).append(result)
            context.page_texts = _merge_rescan_pages(context.page_texts, [result])

    cancelled = monitor_status_service.is_cancel_requested(task_id)
    completed_task_ids = {result.task_id for result in first_results}

    for context in contexts:
        record = context.record
        planned_for_context = tasks_by_context.get(id(context), set())
        if cancelled and not (planned_for_context & completed_task_ids):
            continue
        current_records = repository.list_records([record.record_id])
        if not current_records or current_records[0].confirmed_at is not None:
            skipped += 1
            completed += 1
            monitor_status_service.report(
                task_id,
                stage="按0.1.19规则写回",
                completed=completed,
                total=total,
                message=f"已保留人工确认：{record.file_name}",
            )
            continue
        try:
            stat = context.pdf_path.stat()
            repository.save_page_text_cache(
                file_path=str(context.pdf_path.resolve()),
                file_size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                sha256=context.sha256,
                extractor_version=cache_metadata.extractor_version,
                page_text_json=CachedMonitorPageTextProvider._serialize(
                    context.page_texts
                )
            )
            if (
                context.document_version_id is not None
                and results_by_context.get(id(context))
            ):
                persist_monitor_document_evidence(
                    ledger,
                    document_version_id=context.document_version_id,
                    page_texts=context.page_texts,
                    rule_version=cache_metadata.extractor_version,
                )
            document = _build_merged_document(
                context.pdf_path,
                record.batch_name,
                date.today(),
                page_text_provider=lambda _path, pages=context.page_texts: pages,
            )
            updated = repository.apply_rescan_result(record.record_id, document)
            if updated is not None and updated.status != "expired":
                from app.services.isolation_cleanup_service import (
                    restore_corrected_archive_record,
                )

                updated = restore_corrected_archive_record(
                    paths, record.record_id
                ).record
            if updated is None:
                skipped += 1
            elif updated.status == "pending" or updated.company_match_status == "pending":
                still_pending += 1
            else:
                auto_confirmed += 1
        except Exception as exc:
            failed += 1
            repository.record_event(
                file_path=record.file_path,
                action="按最新规则重新扫描",
                outcome="failed",
                detail=f"产品={record.display_name}; 批次={record.batch_name}; 错误={exc}",
            )
        completed += 1
        monitor_status_service.report(
            task_id,
            stage="按0.1.19规则写回",
            completed=completed,
            total=total,
            message=f"已更新 {record.file_name}",
        )

    remaining = max(total - completed, 0)
    result = MonitorRescanResult(
        total=total,
        auto_confirmed=auto_confirmed,
        still_pending=still_pending,
        failed=failed,
        skipped=skipped,
        cancelled=cancelled,
        remaining=remaining,
    )
    summary = (
        f"共 {total} 份，已完成 {completed} 份，自动确认 {auto_confirmed} 份，"
        f"仍待确认 {still_pending} 份，失败 {failed} 份，跳过 {skipped} 份，"
        f"剩余 {remaining} 份。"
    )
    if finish_status:
        if cancelled:
            monitor_status_service.cancel(task_id, f"扫描已停止：{summary}")
        else:
            monitor_status_service.finish(task_id, f"重新扫描完成：{summary}")
    return result


def rescan_pending_monitor_records(
    paths: ProjectPaths,
    task_id: str,
    *,
    record_ids: list[int] | None = None,
) -> MonitorRescanResult:
    repository = MonitorRepository(monitor_database_path(paths))
    records = repository.list_pending_records(record_ids)
    return rescan_monitor_records(
        paths,
        task_id,
        record_ids=[record.record_id for record in records],
    )


def update_monitor_after_archive(
    paths: ProjectPaths,
    *,
    merged_archive_dir: Path,
    stamped_archive_dir: Path | None = None,
) -> MonitorSnapshot:
    """Index only the archive files published by the completed operation."""
    merged_archive_dir = Path(merged_archive_dir)
    if not merged_archive_dir.is_dir():
        raise FileNotFoundError(f"合并完成归档不存在：{merged_archive_dir}")

    batch_name = merged_archive_dir.name
    repository = MonitorRepository(monitor_database_path(paths))
    page_text_provider = CachedMonitorPageTextProvider(repository)
    merged_documents = [
        _build_merged_document(
            pdf_path,
            batch_name,
            date.today(),
            page_text_provider=page_text_provider,
        )
        for pdf_path in sorted(merged_archive_dir.glob("*.pdf"))
        if pdf_path.is_file()
    ]
    if not merged_documents:
        raise ValueError("合并完成归档中没有可登记的 PDF。")

    merged_by_name = {record.normalized_name: record for record in merged_documents}
    stamped_links: list[MonitorStampedLink] = []
    if stamped_archive_dir is not None:
        stamped_archive_dir = Path(stamped_archive_dir)
        if stamped_archive_dir.is_dir():
            stamp_name = stamped_archive_dir.parent.name
            for pdf_path in sorted(stamped_archive_dir.glob("*.pdf")):
                normalized = normalize_product_name(pdf_path.name)
                matched = merged_by_name.get(normalized.normalized_name)
                if matched is None:
                    continue
                stamped_links.append(
                    MonitorStampedLink(
                        merged_file_path=matched.file_path,
                        stamp_name=stamp_name,
                        batch_name=stamped_archive_dir.name,
                        file_path=str(pdf_path),
                    )
                )

    snapshot = MonitorSnapshot(
        merged_documents=merged_documents,
        stamped_links=stamped_links,
    )
    repository.apply_archive_update(snapshot)
    # 先补注册上次台账更新失败的文档（监控库与台账库无法原子提交，靠幂等注册补偿）
    _sync_pending_ledger_registrations(paths, page_text_provider)
    try:
        _update_unified_ledger_after_archive(
            paths,
            merged_documents=merged_documents,
            page_text_provider=page_text_provider,
            today=date.today(),
        )
    except Exception as exc:
        # 失败可见并记录待补偿；下次刷新时由 _sync_pending_ledger_registrations 补上
        _record_ledger_pending_sync(
            paths,
            [document.file_path for document in merged_documents],
        )
        logging.error("台账更新失败，已记录待补偿: %s", exc)
        raise
    return snapshot


def _update_unified_ledger_after_archive(
    paths: ProjectPaths,
    *,
    merged_documents: list[MonitorMergedDocument],
    page_text_provider: Callable[[Path], list[MonitorPageText]],
    today: date,
) -> None:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    for document in merged_documents:
        pdf_path = Path(document.file_path)
        stat = pdf_path.stat()
        page_texts = page_text_provider(pdf_path)
        registration = ledger.register_archived_document(
            repository_id="local",
            batch_name=document.batch_name,
            archive_kind="merged",
            file_name=document.file_name,
            display_name=document.display_name,
            normalized_name=document.normalized_name,
            product_code=document.product_code,
            file_path=str(pdf_path.resolve()),
            relative_path=pdf_path.relative_to(paths.completed_archives).as_posix(),
            sha256=_sha256(pdf_path),
            file_size=stat.st_size,
            page_count=len(page_texts),
            document_role="merged_archive",
        )
        persist_monitor_document_evidence(
            ledger,
            document_version_id=registration.document_version_id,
            page_texts=page_texts,
            rule_version=(
                page_text_provider.extractor_version
                if isinstance(page_text_provider, CachedMonitorPageTextProvider)
                else CachedMonitorPageTextProvider.EXTRACTOR_VERSION
            ),
            today=today,
        )


_LEDGER_PENDING_META_KEY = "ledger_pending_sync"


def _merged_document_from_record(record: MonitorRecord) -> MonitorMergedDocument:
    """把监控快照记录转换为台账注册所需的合并文档结构。"""
    return MonitorMergedDocument(
        batch_name=record.batch_name,
        file_name=record.file_name,
        display_name=record.display_name,
        normalized_name=record.normalized_name,
        product_code=record.product_code,
        file_path=record.file_path,
        certificate_type=record.certificate_type,
        key_date=record.key_date,
        expiry_date=record.expiry_date,
        status=record.status,
        days_until_expiry=record.days_until_expiry,
        rule_code=record.rule_code,
        evidence_page=record.evidence_page,
        evidence_label=record.evidence_label,
        evidence_text=record.evidence_text,
        evidence_source=record.evidence_source,
        business_company_name=record.business_company_name,
        report_party_names=record.report_party_names,
        report_party_fields=record.report_party_fields,
        company_match_status=record.company_match_status,
        company_match_detail=record.company_match_detail,
    )


def _load_ledger_pending(paths: ProjectPaths) -> list[str]:
    """读取待补偿的台账注册路径列表；元数据缺失或损坏时视为空。"""
    repository = MonitorRepository(monitor_database_path(paths))
    raw = repository.get_meta(_LEDGER_PENDING_META_KEY)
    if not raw:
        return []
    try:
        values = json.loads(raw)
        return [str(value) for value in values if isinstance(value, str)]
    except (TypeError, ValueError):
        logging.warning("台账待补偿元数据损坏，忽略: %s", raw[:200])
        return []


def _save_ledger_pending(paths: ProjectPaths, file_paths: list[str]) -> None:
    repository = MonitorRepository(monitor_database_path(paths))
    repository.set_meta(_LEDGER_PENDING_META_KEY, json.dumps(file_paths, ensure_ascii=False))


def _record_ledger_pending_sync(paths: ProjectPaths, file_paths: list[str]) -> None:
    """台账注册失败时记录待补偿路径，与既有列表合并去重。"""
    pending = _load_ledger_pending(paths)
    merged = list(dict.fromkeys([*pending, *file_paths]))
    _save_ledger_pending(paths, merged)


def _sync_pending_ledger_registrations(
    paths: ProjectPaths,
    page_text_provider: Callable[[Path], list[MonitorPageText]],
) -> None:
    """补注册上次台账更新失败的文档；成功移除，失败保留并警告。

    监控库与台账库是两个数据库，无法原子提交，只能靠幂等注册（稳定ID +
    INSERT OR IGNORE）在此补偿，保证重跑刷新后两边一致。
    """
    pending = _load_ledger_pending(paths)
    if not pending:
        return
    repository = MonitorRepository(monitor_database_path(paths))
    records = {record.file_path: record for record in repository.list_merged_documents()}
    remaining: list[str] = []
    for file_path in pending:
        record = records.get(file_path)
        if record is None:
            # 文档已不在监控快照（可能已被移除），无需补注册
            continue
        try:
            _update_unified_ledger_after_archive(
                paths,
                merged_documents=[_merged_document_from_record(record)],
                page_text_provider=page_text_provider,
                today=date.today(),
            )
        except Exception as exc:
            logging.warning("台账补注册失败，保留待重试: %s %s", file_path, exc)
            remaining.append(file_path)
    _save_ledger_pending(paths, remaining)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()



