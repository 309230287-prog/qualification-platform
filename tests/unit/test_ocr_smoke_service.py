from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from app.services.local_ocr_service import OcrRecognition, OcrTextLine
from app.services.ocr_smoke_service import run_ocr_bundle_smoke


class _WorkingEngine:
    def recognize_detailed(self, _image: np.ndarray) -> OcrRecognition:
        return OcrRecognition(
            text="OCR SMOKE 2026",
            lines=(
                OcrTextLine(
                    text="OCR SMOKE 2026",
                    confidence=0.99,
                    box=((1.0, 2.0), (101.0, 2.0), (101.0, 22.0), (1.0, 22.0)),
                ),
            ),
            elapsed_ms=12.5,
            source_version="test-ocr",
        )

    def recognize(self, image: np.ndarray) -> str:
        return self.recognize_detailed(image).text


def test_ocr_bundle_smoke_writes_non_sensitive_pass_report(tmp_path: Path) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"immutable-pdf")
    output = tmp_path / "smoke.json"
    before = hashlib.sha256(source.read_bytes()).hexdigest()

    result = run_ocr_bundle_smoke(
        source,
        output,
        page_number=1,
        engine=_WorkingEngine(),
        renderer=lambda *_args, **_kwargs: {
            0: np.zeros((80, 120, 3), dtype=np.uint8)
        },
    )

    assert result["status"] == "passed"
    assert result["text_char_count"] == 14
    assert result["line_count"] == 1
    assert result["coordinate_line_count"] == 1
    assert result["input_sha256"] == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved == result
    assert "OCR SMOKE 2026" not in output.read_text(encoding="utf-8")


def test_ocr_bundle_smoke_records_runtime_failure_without_raw_document_text(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"immutable-pdf")
    output = tmp_path / "smoke.json"
    monkeypatch.setattr(
        "app.services.ocr_smoke_service.get_local_ocr_engine",
        lambda: None,
    )

    result = run_ocr_bundle_smoke(
        source,
        output,
        page_number=1,
        engine=None,
        renderer=lambda *_args, **_kwargs: {},
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "OCR_ENGINE_UNAVAILABLE"
    assert "raw_text" not in result
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_ocr_bundle_smoke_records_unexpected_failure_stage_and_traceback(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"immutable-pdf")
    output = tmp_path / "smoke.json"

    def fail_render(*_args, **_kwargs):
        raise RuntimeError("diagnostic-render-failure")

    result = run_ocr_bundle_smoke(
        source,
        output,
        page_number=1,
        engine=_WorkingEngine(),
        renderer=fail_render,
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "OCR_SMOKE_FAILED"
    assert result["error_stage"] == "page_render"
    assert result["error_type"] == "RuntimeError"
    assert "diagnostic-render-failure" in result["traceback"]
    assert "raw_text" not in result
