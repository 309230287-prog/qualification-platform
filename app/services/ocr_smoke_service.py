from __future__ import annotations

import hashlib
import json
import os
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np

from app.core.version import APP_VERSION
from app.services.local_ocr_service import (
    LocalOcrEngine,
    build_monitor_ocr_environment_fingerprint,
    get_local_ocr_engine,
    recognize_with_details,
    render_pdf_pages_for_ocr,
)

PageRenderer = Callable[..., dict[int, np.ndarray]]


class OcrSmokeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def run_ocr_bundle_smoke(
    pdf_path: str | Path,
    output_path: str | Path,
    *,
    page_number: int = 1,
    engine: LocalOcrEngine | None = None,
    renderer: PageRenderer = render_pdf_pages_for_ocr,
) -> dict[str, Any]:
    source = Path(pdf_path).expanduser().resolve()
    output = Path(output_path).expanduser().resolve()
    input_sha256 = _sha256(source) if source.is_file() else None
    report: dict[str, Any] = {
        "status": "failed",
        "app_version": APP_VERSION,
        "ocr_environment": build_monitor_ocr_environment_fingerprint(),
        "page_number": page_number,
        "input_sha256": input_sha256,
    }
    stage = "input_validation"
    try:
        if not source.is_file():
            raise OcrSmokeError("INPUT_NOT_FOUND", "OCR诊断输入文件不存在。")
        if source.suffix.casefold() != ".pdf":
            raise OcrSmokeError("INPUT_NOT_PDF", "OCR诊断只接受本地PDF文件。")
        if page_number < 1:
            raise OcrSmokeError("PAGE_OUT_OF_RANGE", "OCR诊断页码必须从1开始。")
        stage = "engine_initialization"
        selected_engine = engine if engine is not None else get_local_ocr_engine()
        if selected_engine is None:
            raise OcrSmokeError(
                "OCR_ENGINE_UNAVAILABLE",
                "本地OCR引擎不可用，请检查运行依赖和模型文件。",
            )
        page_index = page_number - 1
        stage = "page_render"
        images = renderer(source, [page_index], max_long_side=1900)
        image = images.get(page_index)
        if image is None:
            raise OcrSmokeError("PAGE_RENDER_FAILED", "指定页面未能渲染为OCR图像。")
        stage = "recognition"
        recognition = recognize_with_details(selected_engine, image)
        if recognition.error_message:
            raise OcrSmokeError("OCR_RUNTIME_FAILED", recognition.error_message)
        text = recognition.text.strip()
        if not text:
            raise OcrSmokeError("OCR_EMPTY_RESULT", "OCR没有返回有效文字。")
        coordinate_line_count = sum(len(line.box) >= 4 for line in recognition.lines)
        if coordinate_line_count == 0:
            raise OcrSmokeError("OCR_COORDINATES_MISSING", "OCR没有返回文字行坐标。")
        if _sha256(source) != input_sha256:
            raise OcrSmokeError("INPUT_CHANGED", "OCR诊断期间输入PDF发生变化。")
        report.update(
            {
                "status": "passed",
                "source_version": recognition.source_version,
                "preprocessing_profile": recognition.preprocessing_profile,
                "text_char_count": len(text),
                "line_count": len(recognition.lines),
                "coordinate_line_count": coordinate_line_count,
                "elapsed_ms": round(recognition.elapsed_ms, 3),
            }
        )
    except OcrSmokeError as exc:
        report.update(
            {
                "error_code": exc.code,
                "error_message": str(exc),
                "error_stage": stage,
            }
        )
    except Exception as exc:
        report.update(
            {
                "error_code": "OCR_SMOKE_FAILED",
                "error_message": str(exc) or type(exc).__name__,
                "error_stage": stage,
                "error_type": type(exc).__name__,
                "traceback": "".join(traceback.format_exception(exc)),
            }
        )
    _write_report(output, report)
    return report


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
