from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from app.services.monitor_ocr_smoke_service import run_monitor_ocr_smoke


def _ready_status() -> SimpleNamespace:
    return SimpleNamespace(
        ready=True,
        active=True,
        profile_id="probe-profile",
        engine="RapidOCR",
        engine_package="rapidocr",
        engine_version="3.9.1",
        backend="ONNXRuntime-CPU",
        backend_version="1.27.0",
        execution_providers=("CPUExecutionProvider",),
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        network_download_allowed=False,
        fallback_allowed=False,
        initialized_at="2026-07-31T10:00:00+08:00",
        error_code=None,
        error=None,
    )


def test_monitor_ocr_smoke_writes_runtime_and_page_evidence(tmp_path: Path) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"synthetic-pdf")
    output = tmp_path / "evidence"
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    runtime_root.mkdir(parents=True, exist_ok=True)
    runtime = SimpleNamespace(
        profile_id="probe-profile",
        runtime_session_id="session-001",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        engine=lambda *_args, **_kwargs: SimpleNamespace(
            txts=["白菜合格"],
            scores=[0.99],
            boxes=[np.array([[1, 2], [101, 2], [101, 22], [1, 22]])],
            elapse=0.01,
        ),
    )

    report = run_monitor_ocr_smoke(
        source,
        output,
        runtime_root=runtime_root,
        cache_root=tmp_path / "c",
        page_number=1,
        inspect_runtime=lambda *_args, **_kwargs: _ready_status(),
        runtime_loader=lambda *_args, **_kwargs: runtime,
        renderer=lambda *_args, **_kwargs: {
            0: np.zeros((80, 120, 3), dtype=np.uint8),
        },
    )

    assert report["status"] == "passed"
    assert report["runtime_status"]["ready"] is True
    assert report["page_results"][0]["status"] == "passed"
    assert report["page_results"][0]["line_count"] == 1
    assert (output / "report.json").is_file()
    assert (output / "summary.json").is_file()
    assert (output / "pages" / "000001.json").is_file()
    saved = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert saved["status"] == "passed"
    assert saved["runtime_status"]["initialized_at"] == "2026-07-31T10:00:00+08:00"
    assert saved["page_results"][0]["runtime_session_id"] == "session-001"
    assert saved["page_results"][0]["completed_at"]


def test_monitor_ocr_smoke_fails_fast_when_runtime_not_ready(tmp_path: Path) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"synthetic-pdf")
    output = tmp_path / "evidence"

    report = run_monitor_ocr_smoke(
        source,
        output,
        runtime_root=tmp_path / "runtime",
        page_number=1,
        inspect_runtime=lambda *_args, **_kwargs: SimpleNamespace(
            **{
                **_ready_status().__dict__,
                "ready": False,
                "active": False,
                "error_code": "OCR_MANIFEST_MISSING",
                "error": "missing manifest",
            }
        ),
    )

    assert report["status"] == "failed"
    assert report["error_code"] == "OCR_MANIFEST_MISSING"
    assert report["error_message"] == "missing manifest"
    assert (output / "report.json").is_file()
    assert not (output / "summary.json").exists()


def test_monitor_ocr_smoke_reports_invalid_pdf_when_renderer_rejects_page(
    tmp_path: Path,
) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"synthetic-pdf")
    output = tmp_path / "evidence"

    report = run_monitor_ocr_smoke(
        source,
        output,
        runtime_root=tmp_path / "runtime",
        page_number=1,
        inspect_runtime=lambda *_args, **_kwargs: _ready_status(),
        runtime_loader=lambda *_args, **_kwargs: object(),
        renderer=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("page not in document")
        ),
    )

    assert report["status"] == "failed"
    assert report["error_code"] == "PDF_INVALID"
    assert "已损坏" in report["error_message"]
    assert (output / "report.json").is_file()
    assert not (output / "summary.json").exists()


def test_monitor_ocr_smoke_reports_encrypted_pdf_when_renderer_requires_password(
    tmp_path: Path,
) -> None:
    source = tmp_path / "encrypted.pdf"
    source.write_bytes(b"synthetic-pdf")
    output = tmp_path / "evidence"

    report = run_monitor_ocr_smoke(
        source,
        output,
        runtime_root=tmp_path / "runtime",
        page_number=1,
        inspect_runtime=lambda *_args, **_kwargs: _ready_status(),
        runtime_loader=lambda *_args, **_kwargs: object(),
        renderer=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("document closed or encrypted")
        ),
    )

    assert report["status"] == "failed"
    assert report["error_code"] == "PDF_ENCRYPTED"
    assert "加密PDF" in report["error_message"]
    assert (output / "report.json").is_file()
    assert not (output / "summary.json").exists()
