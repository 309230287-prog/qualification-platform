import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.services.monitor_ocr import runtime as runtime_module
from app.services.monitor_ocr.runtime import (
    MonitorOcrRuntimeError,
    get_monitor_ocr_runtime,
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


def test_get_monitor_ocr_runtime_rejects_legacy_package_identity(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root, rapidocr_package="rapidocr_onnxruntime")

    with pytest.raises(MonitorOcrRuntimeError, match="rapidocr"):
        get_monitor_ocr_runtime(runtime_root=runtime_root)


def test_get_monitor_ocr_runtime_rejects_network_enabled_manifest(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root, network_download_allowed=True)

    with pytest.raises(MonitorOcrRuntimeError, match="下载|network"):
        get_monitor_ocr_runtime(runtime_root=runtime_root)


def test_recognize_monitor_page_does_not_fall_back_to_legacy_engine_on_blank_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BlankRapidEngine:
        def __call__(self, *_args, **_kwargs):
            return SimpleNamespace(
                txts=[],
                scores=[],
                boxes=[],
                word_results=[],
                elapse=0.05,
            )

    runtime = SimpleNamespace(
        engine=BlankRapidEngine(),
        profile_id="probe-profile",
        runtime_session_id="session-001",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
    )

    monkeypatch.setattr(
        "app.services.local_ocr_service.get_local_ocr_engine",
        lambda: (_ for _ in ()).throw(AssertionError("legacy fallback should remain disabled")),
    )

    with pytest.raises(MonitorOcrRuntimeError, match="空结果|回填|fallback"):
        recognize_monitor_page(
            runtime=runtime,
            image=np.zeros((48, 160, 3), dtype=np.uint8),
            pdf_hash="abc123",
            page_number=1,
            render_dpi=200,
            rotation=0,
            preprocess_version="monitor-page-v1",
        )


def test_recognize_monitor_page_accepts_numpy_output_sequences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        runtime_module,
        "_now_iso8601",
        lambda: "2026-07-31T10:00:01+08:00",
        raising=False,
    )
    runtime = SimpleNamespace(
        engine=lambda *_args, **_kwargs: SimpleNamespace(
            txts=np.array(["营业执照"], dtype=object),
            scores=np.array([0.98], dtype=np.float32),
            boxes=np.array([[[1, 2], [101, 2], [101, 22], [1, 22]]], dtype=np.int32),
            elapse=0.02,
        ),
        profile_id="probe-profile",
        runtime_session_id="session-001",
        detection_model_hash="det-sha",
        recognition_model_hash="rec-sha",
        dictionary_hash="dict-sha",
    )

    result = recognize_monitor_page(
        runtime=runtime,
        image=np.zeros((48, 160, 3), dtype=np.uint8),
        pdf_hash="abc123",
        page_number=1,
        render_dpi=200,
        rotation=0,
        preprocess_version="monitor-page-v1",
    )

    assert result.text_source == "rapidocr"
    assert result.lines[0]["text"] == "营业执照"
    assert result.lines[0]["box"] == [[1, 2], [101, 2], [101, 22], [1, 22]]
    assert result.completed_at == "2026-07-31T10:00:01+08:00"


def test_get_monitor_ocr_runtime_primes_windows_platform_cache_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = tmp_path / "runtime" / "ocr" / "rapidocr-ppocrv5"
    _write_manifest(runtime_root)
    calls: list[str] = []
    monkeypatch.setattr(
        runtime_module,
        "_now_iso8601",
        lambda: "2026-07-31T10:00:00+08:00",
        raising=False,
    )
    monkeypatch.setattr(
        runtime_module,
        "_new_session_token",
        lambda: "session-001",
        raising=False,
    )

    class FakeRapidModule:
        class EngineType:
            ONNXRUNTIME = "onnxruntime"

        class LangDet:
            CH = "ch"

        class LangRec:
            CH = "ch"

        class ModelType:
            MOBILE = "mobile"

        class OCRVersion:
            PPOCRV5 = "ppocrv5"

        @staticmethod
        def RapidOCR(*, params):
            calls.append(f"rapidocr:{sorted(params)}")
            return object()

    monkeypatch.setattr(
        "app.services.monitor_ocr.runtime.prime_windows_platform_cache_without_console",
        lambda: calls.append("prime"),
    )

    def fake_import(name: str):
        calls.append(f"import:{name}")
        if name == "rapidocr":
            return FakeRapidModule
        if name == "onnxruntime":
            return object()
        raise AssertionError(f"unexpected import: {name}")

    monkeypatch.setattr("app.services.monitor_ocr.runtime._import_runtime_package", fake_import)

    runtime = get_monitor_ocr_runtime(runtime_root=runtime_root)

    assert runtime.profile_id == "probe-profile"
    assert runtime.engine_version == "3.9.1"
    assert runtime.backend_version == "1.27.0"
    assert runtime.initialized_at == "2026-07-31T10:00:00+08:00"
    assert runtime.runtime_session_id == "probe-profile:20260731T100000+0800:session-001"
    assert runtime.runtime_session_id != "probe-profile:active"
    assert calls[:3] == ["prime", "import:rapidocr", "import:onnxruntime"]
