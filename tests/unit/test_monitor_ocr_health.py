import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.monitor_ocr.runtime import (
    inspect_monitor_ocr_runtime,
    recognize_monitor_page,
)


def _write_manifest(runtime_root: Path, **overrides: object) -> Path:
    runtime_root.mkdir(parents=True, exist_ok=True)
    payload = {
        "profile_id": "probe-profile",
        "rapidocr_package": "rapidocr",
        "rapidocr_version": "3.9.1",
        "backend_package": "onnxruntime",
        "backend_version": "1.27.0",
        "python_runtime": "3.11-x64",
        "ocr_version": "PP-OCRv5",
        "model_type": "mobile",
        "detection_model": {"path": "detection/model.onnx", "sha256": "det-sha"},
        "recognition_model": {"path": "recognition/model.onnx", "sha256": "rec-sha"},
        "dictionary": {"path": "dictionary/ppocrv5_dict.txt", "sha256": "dict-sha"},
        "network_download_allowed": False,
        "fallback_allowed": False,
    }
    payload.update(overrides)
    manifest_path = runtime_root / "manifest.json"
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest_path


def test_runtime_status_reports_dependency_failure_with_stable_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root)

    def fake_import(name: str):
        if name == "rapidocr":
            raise ImportError("missing rapidocr")
        raise AssertionError(f"unexpected import: {name}")

    monkeypatch.setattr("app.services.monitor_ocr.runtime._import_runtime_package", fake_import)

    status = inspect_monitor_ocr_runtime(runtime_root=runtime_root)

    assert status.ready is False
    assert status.error_code == "OCR_RUNTIME_DEPENDENCY_MISSING"


def test_runtime_status_reports_missing_manifest_as_not_ready(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    runtime_root.mkdir(parents=True, exist_ok=True)

    status = inspect_monitor_ocr_runtime(runtime_root=runtime_root)

    assert status.ready is False
    assert status.active is False
    assert status.error_code == "OCR_MANIFEST_MISSING"


def test_runtime_status_requires_cpu_execution_provider(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root)
    azure_provider = SimpleNamespace(
        session=SimpleNamespace(
            session=SimpleNamespace(get_providers=lambda: ["AzureExecutionProvider"])
        )
    )
    fake_runtime = SimpleNamespace(
        profile_id="probe-profile",
        initialized_at="2026-07-31T10:00:00+08:00",
        runtime_session_id="session-001",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        engine=SimpleNamespace(
            text_det=azure_provider,
            text_cls=azure_provider,
            text_rec=azure_provider,
        ),
    )

    status = inspect_monitor_ocr_runtime(
        runtime_root=runtime_root,
        runtime_factory=lambda _root: fake_runtime,
    )

    assert status.ready is False
    assert status.error_code == "OCR_RUNTIME_PROVIDER_MISSING"


def test_runtime_status_uses_runtime_initialized_at(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root)
    fake_runtime = SimpleNamespace(
        profile_id="probe-profile",
        initialized_at="2026-07-31T10:00:00+08:00",
        runtime_session_id="probe-profile:20260731T100000+0800:session-001",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
        engine=SimpleNamespace(
            text_det=SimpleNamespace(
                session=SimpleNamespace(
                    session=SimpleNamespace(
                        get_providers=lambda: ["CPUExecutionProvider"]
                    )
                )
            ),
            text_cls=SimpleNamespace(
                session=SimpleNamespace(
                    session=SimpleNamespace(
                        get_providers=lambda: ["CPUExecutionProvider"]
                    )
                )
            ),
            text_rec=SimpleNamespace(
                session=SimpleNamespace(
                    session=SimpleNamespace(
                        get_providers=lambda: ["CPUExecutionProvider"]
                    )
                )
            ),
        ),
    )

    status = inspect_monitor_ocr_runtime(
        runtime_root=runtime_root,
        runtime_factory=lambda _root: fake_runtime,
    )

    assert status.ready is True
    assert status.initialized_at == "2026-07-31T10:00:00+08:00"


def test_runtime_status_rejects_trusted_hash_conflict(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root)
    trusted_anchor = tmp_path / "trusted-manifest.json"
    trusted_anchor.write_text(
        json.dumps(
            {
                "detection_model": {"sha256": "other-det"},
                "recognition_model": {"sha256": "other-rec"},
                "dictionary": {"sha256": "other-dict"},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    status = inspect_monitor_ocr_runtime(
        runtime_root=runtime_root,
        trusted_manifest_path=trusted_anchor,
    )

    assert status.ready is False
    assert status.error_code == "OCR_RUNTIME_TRUSTED_HASH_MISMATCH"


def test_recognize_monitor_page_requires_runtime_metadata() -> None:
    runtime = SimpleNamespace(
        engine=lambda *_args, **_kwargs: SimpleNamespace(
            txts=["营业执照"],
            scores=[0.99],
            boxes=[[[1, 2], [3, 2], [3, 4], [1, 4]]],
            word_results=[],
            elapse=0.01,
        ),
        profile_id="probe-profile",
        runtime_session_id="",
        detection_model_hash="det-sha",
        recognition_model_hash="",
        dictionary_hash="dict-sha",
    )

    with pytest.raises(Exception, match="元数据|metadata"):
        recognize_monitor_page(
            runtime=runtime,
            image=[[0]],
            pdf_hash="abc123",
            page_number=1,
            render_dpi=200,
            rotation=0,
            preprocess_version="monitor-page-v1",
        )
