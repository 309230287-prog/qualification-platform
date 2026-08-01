from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib import metadata
from numbers import Real
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import uuid4

import cv2
import fitz
import numpy as np


class LocalOcrEngine(Protocol):
    def recognize(self, image: np.ndarray) -> str: ...


@dataclass(frozen=True)
class OcrTextLine:
    text: str
    confidence: float
    box: tuple[tuple[float, float], ...]

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        xs = [point[0] for point in self.box]
        ys = [point[1] for point in self.box]
        return min(xs), min(ys), max(xs), max(ys)


@dataclass(frozen=True)
class OcrRecognition:
    text: str
    lines: tuple[OcrTextLine, ...]
    elapsed_ms: float
    source_version: str = "legacy"
    preprocessing_profile: str = "default"
    error_message: str | None = None


@dataclass(frozen=True)
class OcrRuntimeConfig:
    worker_count: int
    threads_per_worker: int


def recommended_ocr_runtime(cpu_count: int | None = None) -> OcrRuntimeConfig:
    logical_cpus = max(1, int(cpu_count or os.cpu_count() or 1))
    worker_count = 2 if logical_cpus >= 8 else 1
    threads_per_worker = max(1, min(4, logical_cpus // worker_count))
    return OcrRuntimeConfig(
        worker_count=worker_count,
        threads_per_worker=threads_per_worker,
    )


PaddlePipelineFactory = Callable[..., object]


@dataclass(frozen=True)
class PaddleOcrV5ModelPaths:
    text_detection: Path
    text_recognition: Path

    @classmethod
    def from_root(cls, root: str | Path) -> PaddleOcrV5ModelPaths:
        root_path = Path(root).expanduser()
        canonical_detection = root_path / "ppocrv5" / "detection"
        canonical_recognition = root_path / "ppocrv5" / "recognition"
        downloaded_detection = root_path / "PP-OCRv5_mobile_det"
        downloaded_recognition = root_path / "PP-OCRv5_mobile_rec"
        return cls(
            text_detection=(
                downloaded_detection
                if downloaded_detection.exists() and not canonical_detection.exists()
                else canonical_detection
            ),
            text_recognition=(
                downloaded_recognition
                if downloaded_recognition.exists() and not canonical_recognition.exists()
                else canonical_recognition
            ),
        )


class PaddleOcrV5Engine:
    """CPU-only PP-OCRv5 mobile adapter that never downloads models at runtime."""

    source_version = "PP-OCRv5_mobile"
    preprocessing_profile = "original"

    def __init__(
        self,
        *,
        paths: PaddleOcrV5ModelPaths,
        pipeline_factory: PaddlePipelineFactory | None = None,
    ) -> None:
        self._paths = paths
        self._pipeline_factory = pipeline_factory
        self._pipeline: object | None = None

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text

    def recognize_detailed(self, image: object) -> OcrRecognition:
        self._reject_network_source(image)
        pipeline = self._load_pipeline()
        started_at = time.perf_counter()
        try:
            raw_results = pipeline.predict(image)  # type: ignore[attr-defined]
            lines = tuple(self._parse_lines(raw_results))
            return OcrRecognition(
                text="\n".join(line.text for line in lines),
                lines=lines,
                elapsed_ms=(time.perf_counter() - started_at) * 1000,
                source_version=self.source_version,
                preprocessing_profile=self.preprocessing_profile,
            )
        except Exception as exc:
            return OcrRecognition(
                text="",
                lines=(),
                elapsed_ms=(time.perf_counter() - started_at) * 1000,
                source_version=self.source_version,
                preprocessing_profile=self.preprocessing_profile,
                error_message=str(exc) or type(exc).__name__,
            )

    def _load_pipeline(self) -> object:
        if self._pipeline is not None:
            return self._pipeline
        detection = self._require_local(self._paths.text_detection, "文字检测")
        recognition = self._require_local(self._paths.text_recognition, "文字识别")
        factory = self._pipeline_factory or self._default_pipeline_factory()
        self._pipeline = factory(
            text_detection_model_name="PP-OCRv5_mobile_det",
            text_detection_model_dir=str(detection),
            text_recognition_model_name="PP-OCRv5_mobile_rec",
            text_recognition_model_dir=str(recognition),
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            device="cpu",
            enable_mkldnn=False,
        )
        return self._pipeline

    @staticmethod
    def _default_pipeline_factory() -> PaddlePipelineFactory:
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise RuntimeError("未安装PP-OCRv5运行依赖，请重新安装完整版本") from exc
        return PaddleOCR

    @staticmethod
    def _require_local(path: Path, purpose: str) -> Path:
        resolved = path.expanduser().resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(f"PP-OCRv5{purpose}本地模型不存在：{resolved}")
        return resolved

    @staticmethod
    def _reject_network_source(source: object) -> None:
        if isinstance(source, str) and urlparse(source).scheme.lower() in {"http", "https"}:
            raise ValueError("OCR禁止使用网络输入或云API，请提供本地文件或图像")

    @classmethod
    def _parse_lines(cls, raw_results: Iterable[object]) -> list[OcrTextLine]:
        lines: list[OcrTextLine] = []
        for raw in raw_results:
            data = cls._result_mapping(raw)
            texts = cls._sequence_or_empty(data.get("rec_texts"))
            scores = cls._sequence_or_empty(data.get("rec_scores"))
            polygons = cls._sequence_or_empty(data.get("rec_polys"))
            if not polygons:
                polygons = cls._sequence_or_empty(data.get("dt_polys"))
            if not polygons:
                polygons = cls._sequence_or_empty(data.get("rec_boxes"))
            for text, score, polygon in zip(texts, scores, polygons, strict=False):
                normalized_text = str(text).strip()
                if not normalized_text:
                    continue
                lines.append(
                    OcrTextLine(
                        text=normalized_text,
                        confidence=float(score),
                        box=cls._polygon(polygon),
                    )
                )
        return lines

    @staticmethod
    def _result_mapping(result: object) -> dict[str, Any]:
        if isinstance(result, dict):
            data = result
        else:
            json_value = getattr(result, "json", None)
            if callable(json_value):
                json_value = json_value()
            if not isinstance(json_value, dict):
                raise TypeError("PP-OCRv5结果格式无效")
            data = json_value
        wrapped = data.get("res")
        return wrapped if isinstance(wrapped, dict) else data

    @staticmethod
    def _sequence_or_empty(value: Any) -> Sequence[Any]:
        return () if value is None else value

    @staticmethod
    def _polygon(value: Sequence[object]) -> tuple[tuple[float, float], ...]:
        if len(value) == 4 and all(isinstance(item, Real) for item in value):
            left, top, right, bottom = (float(item) for item in value)
            return ((left, top), (right, top), (right, bottom), (left, bottom))
        return tuple((float(point[0]), float(point[1])) for point in value)  # type: ignore[index]


@dataclass(frozen=True)
class PaddleStructureV3ModelPaths:
    text_detection: Path
    text_recognition: Path
    layout_detection: Path

    @classmethod
    def from_root(cls, root: str | Path) -> PaddleStructureV3ModelPaths:
        root_path = Path(root).expanduser()
        ocr_paths = PaddleOcrV5ModelPaths.from_root(root_path)
        canonical_layout = root_path / "ppstructurev3" / "layout_detection"
        downloaded_layout = root_path / "PP-DocLayout_plus-L"
        return cls(
            text_detection=ocr_paths.text_detection,
            text_recognition=ocr_paths.text_recognition,
            layout_detection=(
                downloaded_layout
                if downloaded_layout.exists() and not canonical_layout.exists()
                else canonical_layout
            ),
        )


class PaddleStructureV3Reviewer:
    """Lazy layout reviewer for pages that normal OCR cannot confirm."""

    source_version = "PP-StructureV3_layout_review"
    preprocessing_profile = "structure_review"

    def __init__(
        self,
        *,
        paths: PaddleStructureV3ModelPaths,
        pipeline_factory: PaddlePipelineFactory | None = None,
    ) -> None:
        self._paths = paths
        self._pipeline_factory = pipeline_factory
        self._pipeline: object | None = None

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text

    def recognize_detailed(self, image: object) -> OcrRecognition:
        PaddleOcrV5Engine._reject_network_source(image)
        pipeline = self._load_pipeline()
        started_at = time.perf_counter()
        try:
            raw_results = pipeline.predict(image)  # type: ignore[attr-defined]
            lines: list[OcrTextLine] = []
            for raw in raw_results:
                data = PaddleOcrV5Engine._result_mapping(raw)
                overall = data.get("overall_ocr_res")
                lines.extend(
                    PaddleOcrV5Engine._parse_lines(
                        [overall if overall is not None else data]
                    )
                )
            return OcrRecognition(
                text="\n".join(line.text for line in lines),
                lines=tuple(lines),
                elapsed_ms=(time.perf_counter() - started_at) * 1000,
                source_version=self.source_version,
                preprocessing_profile=self.preprocessing_profile,
            )
        except Exception as exc:
            return OcrRecognition(
                text="",
                lines=(),
                elapsed_ms=(time.perf_counter() - started_at) * 1000,
                source_version=self.source_version,
                preprocessing_profile=self.preprocessing_profile,
                error_message=str(exc) or type(exc).__name__,
            )

    def _load_pipeline(self) -> object:
        if self._pipeline is not None:
            return self._pipeline
        layout = PaddleOcrV5Engine._require_local(
            self._paths.layout_detection, "版面检测"
        )
        detection = PaddleOcrV5Engine._require_local(
            self._paths.text_detection, "文字检测"
        )
        recognition = PaddleOcrV5Engine._require_local(
            self._paths.text_recognition, "文字识别"
        )
        factory = self._pipeline_factory or self._default_pipeline_factory()
        self._pipeline = factory(
            layout_detection_model_name="PP-DocLayout_plus-L",
            layout_detection_model_dir=str(layout),
            text_detection_model_name="PP-OCRv5_mobile_det",
            text_detection_model_dir=str(detection),
            text_recognition_model_name="PP-OCRv5_mobile_rec",
            text_recognition_model_dir=str(recognition),
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            use_seal_recognition=False,
            use_table_recognition=False,
            use_formula_recognition=False,
            use_chart_recognition=False,
            use_region_detection=False,
            device="cpu",
            enable_mkldnn=False,
        )
        return self._pipeline

    @staticmethod
    def _default_pipeline_factory() -> PaddlePipelineFactory:
        try:
            from paddleocr import PPStructureV3
        except ImportError as exc:
            raise RuntimeError("未安装PP-StructureV3运行依赖，请重新安装完整版本") from exc
        return PPStructureV3


class RapidOcrEngine:
    def __init__(self, *, threads: int | None = None) -> None:
        from rapidocr_onnxruntime import RapidOCR

        runtime = recommended_ocr_runtime()
        self._engine = RapidOCR(
            intra_op_num_threads=threads or runtime.threads_per_worker,
            inter_op_num_threads=1,
        )

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text

    def recognize_detailed(self, image: np.ndarray) -> OcrRecognition:
        started_at = time.perf_counter()
        result = self._engine(image, use_cls=False)
        items = result[0] if isinstance(result, tuple) else result
        if not items:
            return OcrRecognition(
                text="",
                lines=(),
                elapsed_ms=(time.perf_counter() - started_at) * 1000,
            )

        lines: list[OcrTextLine] = []
        for item in items:
            if not item or len(item) < 2:
                continue
            text = str(item[1]).strip()
            if not text:
                continue
            raw_box = item[0] if item else ()
            box = tuple(
                (float(point[0]), float(point[1]))
                for point in raw_box
                if point is not None and len(point) >= 2
            )
            confidence = float(item[2]) if len(item) >= 3 else 0.0
            lines.append(
                OcrTextLine(
                    text=text,
                    confidence=confidence,
                    box=box,
                )
            )
        return OcrRecognition(
            text="\n".join(line.text for line in lines),
            lines=tuple(lines),
            elapsed_ms=(time.perf_counter() - started_at) * 1000,
        )


_OCR_PREPROCESSING_VERSION = "difficult-page-v1"
_OCR_RENDER_PROFILE = "fitz-rgb-long-side-1900-v1"
_OCR_STRUCTURE_PROFILE = "pp-structure-v3-layout-plus-l-cpu-v1"


def _installed_package_version(package_name: str) -> str:
    try:
        return metadata.version(package_name)
    except metadata.PackageNotFoundError:
        return "missing"


def _model_directory_signature(path: Path | None) -> str:
    if path is None or not path.is_dir():
        return "missing"
    entries: list[str] = []
    for item in sorted(candidate for candidate in path.rglob("*") if candidate.is_file()):
        stat = item.stat()
        entries.append(
            f"{item.relative_to(path).as_posix()}:{stat.st_size}:{stat.st_mtime_ns}"
        )
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def build_monitor_ocr_environment_fingerprint() -> str:
    ocr_paths = find_paddle_ocr_v5_model_paths()
    structure_paths = find_paddle_structure_v3_model_paths()
    payload = {
        "preprocessing": _OCR_PREPROCESSING_VERSION,
        "render": _OCR_RENDER_PROFILE,
        "structure": _OCR_STRUCTURE_PROFILE,
        "paddleocr": _installed_package_version("paddleocr"),
        "paddlex": _installed_package_version("paddlex"),
        "paddlepaddle": _installed_package_version("paddlepaddle"),
        "ocr_detection": _model_directory_signature(
            ocr_paths.text_detection if ocr_paths else None
        ),
        "ocr_recognition": _model_directory_signature(
            ocr_paths.text_recognition if ocr_paths else None
        ),
        "structure_layout": _model_directory_signature(
            structure_paths.layout_detection if structure_paths else None
        ),
    }
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def recognize_with_details(
    engine: LocalOcrEngine,
    image: np.ndarray,
) -> OcrRecognition:
    detailed = getattr(engine, "recognize_detailed", None)
    if callable(detailed):
        return detailed(image)
    started_at = time.perf_counter()
    return OcrRecognition(
        text=engine.recognize(image),
        lines=(),
        elapsed_ms=(time.perf_counter() - started_at) * 1000,
    )


def is_orientation_suspicious(recognition: OcrRecognition) -> bool:
    measurable = [line for line in recognition.lines if len(line.box) >= 4]
    if not measurable:
        return False
    vertical_lines = 0
    for line in measurable:
        left, top, right, bottom = line.bounds
        if bottom - top > (right - left) * 1.6:
            vertical_lines += 1
    return vertical_lines / len(measurable) >= 0.45


def build_keyword_crops(
    image: np.ndarray,
    recognition: OcrRecognition,
    *,
    keywords: tuple[str, ...],
    max_crops: int = 2,
    max_long_side: int = 1900,
) -> list[np.ndarray]:
    image_height, image_width = image.shape[:2]
    crops: list[np.ndarray] = []
    for line in recognition.lines:
        if not any(keyword in line.text for keyword in keywords):
            continue
        if len(line.box) < 4:
            continue
        left, top, right, bottom = line.bounds
        line_height = max(1.0, bottom - top)
        crop_left = max(0, round(left - image_width * 0.15))
        crop_right = min(image_width, round(right + image_width * 0.35))
        crop_top = max(0, round(top - line_height * 3))
        crop_bottom = min(image_height, round(bottom + line_height * 6))
        if crop_right <= crop_left or crop_bottom <= crop_top:
            continue
        crop = image[crop_top:crop_bottom, crop_left:crop_right]
        crops.append(_resize_long_side(crop, max_long_side=max_long_side))
        if len(crops) >= max_crops:
            break
    return crops


def build_difficult_ocr_variants(
    image: np.ndarray,
    *,
    max_long_side: int = 1900,
) -> list[tuple[str, np.ndarray]]:
    """Build temporary OCR-only images; the caller-owned image is never mutated."""
    if max_long_side <= 0:
        raise ValueError("max_long_side must be positive")
    source = np.asarray(image)
    if source.ndim == 2:
        rgb = cv2.cvtColor(source.copy(), cv2.COLOR_GRAY2RGB)
    elif source.ndim == 3 and source.shape[2] == 4:
        rgb = cv2.cvtColor(source.copy(), cv2.COLOR_RGBA2RGB)
    elif source.ndim == 3 and source.shape[2] >= 3:
        rgb = source[:, :, :3].copy()
    else:
        raise ValueError("OCR image must be a grayscale, RGB, or RGBA array")

    resized = _resize_long_side(rgb, max_long_side=max_long_side)
    grayscale = cv2.cvtColor(resized, cv2.COLOR_RGB2GRAY)
    contrast = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(grayscale)
    _, binary = cv2.threshold(contrast, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    variants = [
        ("contrast_binary_v1", cv2.cvtColor(binary, cv2.COLOR_GRAY2RGB)),
    ]

    first = resized[:, :, 0].astype(np.int16)
    green = resized[:, :, 1].astype(np.int16)
    last = resized[:, :, 2].astype(np.int16)
    first_red_mask = (first >= 120) & (first - green >= 35) & (first - last >= 35)
    last_red_mask = (last >= 120) & (last - green >= 35) & (last - first >= 35)
    red_mask = first_red_mask | last_red_mask
    if float(np.count_nonzero(red_mask)) / max(1, red_mask.size) >= 0.0005:
        red_channel = np.where(last_red_mask, resized[:, :, 2], resized[:, :, 0]).astype(
            np.uint8
        )
        red_contrast = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(
            red_channel
        )
        _, red_binary = cv2.threshold(
            red_contrast,
            0,
            255,
            cv2.THRESH_BINARY + cv2.THRESH_OTSU,
        )
        variants.insert(
            0,
            (
                "red_seal_suppressed_v1",
                cv2.cvtColor(red_binary, cv2.COLOR_GRAY2RGB),
            ),
        )
    return variants


def _resize_long_side(image: np.ndarray, *, max_long_side: int) -> np.ndarray:
    height, width = image.shape[:2]
    long_side = max(height, width)
    if long_side <= 0 or long_side == max_long_side:
        return image
    scale = max_long_side / long_side
    return cv2.resize(
        image,
        (max(1, round(width * scale)), max(1, round(height * scale))),
        interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA,
    )


def _paddle_ocr_model_candidates() -> tuple[Path, ...]:
    candidates: list[Path] = []
    configured = os.getenv("QUALIFICATION_OCR_MODEL_ROOT", "").strip()
    if configured:
        candidates.append(Path(configured))
    bundled_root = getattr(sys, "_MEIPASS", None)
    if bundled_root:
        packaged_models = Path(bundled_root) / "native" / "ocr"
        candidates.append(_stage_packaged_models_for_paddle(packaged_models))
    candidates.append(Path(__file__).resolve().parents[2] / "runtime" / "ocr")
    if not bundled_root:
        candidates.append(Path.home() / ".paddlex" / "official_models")
    return tuple(dict.fromkeys(path.expanduser() for path in candidates))


def _stage_packaged_models_for_paddle(source: Path) -> Path:
    resolved_source = source.expanduser().resolve()
    if not resolved_source.is_dir() or str(resolved_source).isascii():
        return resolved_source

    signature = _model_directory_signature(resolved_source)
    cache_root = _ascii_ocr_cache_root()
    cache_key = signature[:16]
    target = cache_root / cache_key
    if target.is_dir() and _model_directory_signature(target) == signature:
        return target

    staging = cache_root / f".{cache_key}.{uuid4().hex[:8]}.partial"
    shutil.copytree(resolved_source, staging)
    if _model_directory_signature(staging) != signature:
        raise RuntimeError("OCR模型复制到英文缓存后校验失败，请检查磁盘空间。")

    if target.exists():
        target.replace(cache_root / f".{cache_key}.{uuid4().hex[:8]}.invalid")
    os.replace(staging, target)
    return target


def _ascii_ocr_cache_root() -> Path:
    configured = os.getenv("QUALIFICATION_OCR_RUNTIME_ROOT", "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured))
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "QualificationPlatformRuntime")
    temporary = os.getenv("TEMP", "").strip()
    if temporary:
        candidates.append(Path(temporary) / "QualificationPlatformRuntime")
    program_data = os.getenv("PROGRAMDATA", "").strip()
    if program_data:
        candidates.append(Path(program_data) / "QualificationPlatformRuntime")
    executable_drive = Path(sys.executable).anchor
    if executable_drive:
        candidates.append(Path(executable_drive) / "QualificationPlatformRuntime")

    for candidate in dict.fromkeys(candidates):
        resolved = candidate.expanduser().resolve()
        if not str(resolved).isascii():
            continue
        try:
            model_cache = resolved / "ocr-models"
            model_cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        return model_cache
    raise RuntimeError("找不到可写的英文OCR模型缓存目录。")


def find_paddle_ocr_v5_model_paths() -> PaddleOcrV5ModelPaths | None:
    for root in _paddle_ocr_model_candidates():
        paths = PaddleOcrV5ModelPaths.from_root(root)
        if paths.text_detection.is_dir() and paths.text_recognition.is_dir():
            return paths
    return None


@lru_cache(maxsize=1)
def get_local_ocr_engines() -> tuple[LocalOcrEngine, ...]:
    paths = find_paddle_ocr_v5_model_paths()
    if paths is None:
        return ()
    return (PaddleOcrV5Engine(paths=paths),)


@lru_cache(maxsize=1)
def get_local_ocr_engine() -> LocalOcrEngine | None:
    engines = get_local_ocr_engines()
    return engines[0] if engines else None


def find_paddle_structure_v3_model_paths() -> PaddleStructureV3ModelPaths | None:
    for root in _paddle_ocr_model_candidates():
        paths = PaddleStructureV3ModelPaths.from_root(root)
        if (
            paths.text_detection.is_dir()
            and paths.text_recognition.is_dir()
            and paths.layout_detection.is_dir()
        ):
            return paths
    return None


@lru_cache(maxsize=1)
def get_local_structure_reviewer() -> LocalOcrEngine | None:
    paths = find_paddle_structure_v3_model_paths()
    if paths is None:
        return None
    return PaddleStructureV3Reviewer(paths=paths)


def render_pdf_pages_for_ocr(
    pdf_path: Path,
    page_indexes: list[int],
    *,
    max_long_side: int = 1900,
) -> dict[int, np.ndarray]:
    if max_long_side <= 0:
        raise ValueError("max_long_side must be positive")

    images: dict[int, np.ndarray] = {}
    with fitz.open(str(pdf_path)) as document:
        for page_index in dict.fromkeys(page_indexes):
            page = document.load_page(page_index)
            rectangle = page.rect
            zoom = max_long_side / max(rectangle.width, rectangle.height)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                pixmap.height, pixmap.width, pixmap.n
            )
            if pixmap.n == 4:
                image = cv2.cvtColor(image, cv2.COLOR_RGBA2BGR)
            else:
                image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
            images[page_index] = image
    return images


def render_pdf_page_for_ocr(pdf_path: Path, page_index: int, *, zoom: float = 2.5) -> np.ndarray:
    with fitz.open(str(pdf_path)) as document:
        page = document.load_page(page_index)
        long_side = max(page.rect.width, page.rect.height)
    return render_pdf_pages_for_ocr(
        pdf_path,
        [page_index],
        max_long_side=max(1, round(long_side * zoom)),
    )[page_index]
