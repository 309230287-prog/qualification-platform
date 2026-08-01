from __future__ import annotations

import importlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.native_tools import prime_windows_platform_cache_without_console


class MonitorOcrRuntimeError(RuntimeError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class MonitorOcrRuntime:
    runtime_root: Path
    engine: Any
    profile_id: str
    engine_version: str
    backend_version: str
    detection_model_hash: str
    recognition_model_hash: str
    dictionary_hash: str
    initialized_at: str
    runtime_session_id: str


@dataclass(frozen=True)
class MonitorOcrPageResult:
    pdf_hash: str
    page_number: int
    text_source: str
    runtime_session_id: str
    profile_id: str
    render_dpi: int
    rotation: int
    preprocess_version: str
    lines: tuple[dict[str, Any], ...]
    elapsed_ms: float
    cache_hit: bool
    cache_origin_engine: str | None
    cache_profile_id: str | None
    completed_at: str


@dataclass(frozen=True)
class MonitorOcrRuntimeStatus:
    ready: bool
    active: bool
    profile_id: str | None
    engine: str
    engine_package: str | None
    engine_version: str | None
    backend: str
    backend_version: str | None
    execution_providers: tuple[str, ...]
    detection_model_hash: str | None
    recognition_model_hash: str | None
    dictionary_hash: str | None
    network_download_allowed: bool
    fallback_allowed: bool
    initialized_at: str | None
    error_code: str | None
    error: str | None


def _read_manifest(runtime_root: Path) -> dict[str, Any]:
    manifest_path = runtime_root / "manifest.json"
    if not manifest_path.is_file():
        raise MonitorOcrRuntimeError(
            "OCR_MANIFEST_MISSING",
            f"监控OCR运行目录缺少 manifest.json：{manifest_path}",
        )
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _require_manifest_value(manifest: dict[str, Any], key: str) -> Any:
    value = manifest.get(key)
    if value in (None, ""):
        raise MonitorOcrRuntimeError(
            "OCR_MANIFEST_INVALID",
            f"监控OCR manifest 缺少必要字段：{key}",
        )
    return value


def _validate_manifest(manifest: dict[str, Any]) -> None:
    package_name = _require_manifest_value(manifest, "rapidocr_package")
    if package_name != "rapidocr":
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_PACKAGE_MISMATCH",
            f"监控OCR必须使用 rapidocr，当前 manifest 为 {package_name}",
        )

    backend_name = _require_manifest_value(manifest, "backend_package")
    if backend_name != "onnxruntime":
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_BACKEND_MISMATCH",
            f"监控OCR必须使用 onnxruntime，当前 manifest 为 {backend_name}",
        )

    if bool(manifest.get("network_download_allowed")):
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_NETWORK_DOWNLOAD_FORBIDDEN",
            "监控OCR禁止联网下载模型或依赖。",
        )

    if bool(manifest.get("fallback_allowed")):
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_FALLBACK_FORBIDDEN",
            "监控OCR禁止回退到旧OCR入口或其他引擎。",
        )


def _import_runtime_package(name: str) -> Any:
    return importlib.import_module(name)


def _now_iso8601() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_session_token() -> str:
    return str(uuid4())


def _build_runtime_session_id(profile_id: str, initialized_at: str) -> str:
    compact_timestamp = (
        initialized_at.replace("-", "").replace(":", "").replace(".", "")
    )
    return f"{profile_id}:{compact_timestamp}:{_new_session_token()}"


def _build_engine(runtime_root: Path, manifest: dict[str, Any]) -> Any:
    prime_windows_platform_cache_without_console()
    try:
        rapidocr = _import_runtime_package("rapidocr")
    except ImportError as exc:
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_DEPENDENCY_MISSING",
            "未安装 rapidocr，无法启动监控OCR运行时。",
        ) from exc

    try:
        _import_runtime_package("onnxruntime")
    except ImportError as exc:
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_DEPENDENCY_MISSING",
            "未安装 onnxruntime，无法启动监控OCR运行时。",
        ) from exc

    classification_model = manifest.get("classification_model", {})
    params = {
        "Global.model_root_dir": str(runtime_root),
        "Global.return_word_box": True,
        "Det.engine_type": rapidocr.EngineType.ONNXRUNTIME,
        "Det.lang_type": rapidocr.LangDet.CH,
        "Det.model_type": rapidocr.ModelType.MOBILE,
        "Det.ocr_version": rapidocr.OCRVersion.PPOCRV5,
        "Det.model_path": str(runtime_root / manifest["detection_model"]["path"]),
        "Rec.engine_type": rapidocr.EngineType.ONNXRUNTIME,
        "Rec.lang_type": rapidocr.LangRec.CH,
        "Rec.model_type": rapidocr.ModelType.MOBILE,
        "Rec.ocr_version": rapidocr.OCRVersion.PPOCRV5,
        "Rec.model_path": str(runtime_root / manifest["recognition_model"]["path"]),
    }
    if classification_model.get("path"):
        params["Cls.engine_type"] = rapidocr.EngineType.ONNXRUNTIME
        params["Cls.model_path"] = str(runtime_root / classification_model["path"])
    return rapidocr.RapidOCR(params=params)


def get_monitor_ocr_runtime(runtime_root: str | Path) -> MonitorOcrRuntime:
    root = Path(runtime_root).expanduser().resolve()
    manifest = _read_manifest(root)
    _validate_manifest(manifest)
    engine = _build_engine(root, manifest)
    profile_id = str(_require_manifest_value(manifest, "profile_id"))
    initialized_at = _now_iso8601()
    return MonitorOcrRuntime(
        runtime_root=root,
        engine=engine,
        profile_id=profile_id,
        engine_version=str(_require_manifest_value(manifest, "rapidocr_version")),
        backend_version=str(_require_manifest_value(manifest, "backend_version")),
        detection_model_hash=str(manifest["detection_model"]["sha256"]),
        recognition_model_hash=str(manifest["recognition_model"]["sha256"]),
        dictionary_hash=str(manifest["dictionary"]["sha256"]),
        initialized_at=initialized_at,
        runtime_session_id=_build_runtime_session_id(profile_id, initialized_at),
    )


def _collect_execution_providers(runtime: Any) -> tuple[str, ...]:
    providers: list[str] = []
    for attr_name in ("text_det", "text_cls", "text_rec"):
        component = getattr(runtime.engine, attr_name, None)
        session = getattr(component, "session", None)
        inner_session = getattr(session, "session", None)
        getter = getattr(inner_session, "get_providers", None)
        if callable(getter):
            for provider in getter():
                text = str(provider)
                if text not in providers:
                    providers.append(text)
    return tuple(providers)


def _validate_runtime_metadata(runtime: Any) -> None:
    required = {
        "profile_id": getattr(runtime, "profile_id", None),
        "runtime_session_id": getattr(runtime, "runtime_session_id", None),
        "detection_model_hash": getattr(runtime, "detection_model_hash", None),
        "recognition_model_hash": getattr(runtime, "recognition_model_hash", None),
        "dictionary_hash": getattr(runtime, "dictionary_hash", None),
    }
    missing = [name for name, value in required.items() if value in (None, "")]
    if missing:
        raise MonitorOcrRuntimeError(
            "OCR_RUNTIME_METADATA_MISSING",
            f"监控OCR运行元数据不完整：{', '.join(missing)}",
        )


def _build_status(
    manifest: dict[str, Any],
    *,
    ready: bool,
    active: bool,
    execution_providers: tuple[str, ...] = (),
    initialized_at: str | None = None,
    error_code: str | None = None,
    error: str | None = None,
) -> MonitorOcrRuntimeStatus:
    return MonitorOcrRuntimeStatus(
        ready=ready,
        active=active,
        profile_id=manifest.get("profile_id"),
        engine="RapidOCR",
        engine_package=manifest.get("rapidocr_package"),
        engine_version=manifest.get("rapidocr_version"),
        backend="ONNXRuntime-CPU",
        backend_version=manifest.get("backend_version"),
        execution_providers=execution_providers,
        detection_model_hash=manifest.get("detection_model", {}).get("sha256"),
        recognition_model_hash=manifest.get("recognition_model", {}).get("sha256"),
        dictionary_hash=manifest.get("dictionary", {}).get("sha256"),
        network_download_allowed=bool(manifest.get("network_download_allowed")),
        fallback_allowed=bool(manifest.get("fallback_allowed")),
        initialized_at=initialized_at,
        error_code=error_code,
        error=error,
    )


def _validate_trusted_manifest(
    manifest: dict[str, Any],
    trusted_manifest_path: Path | None,
) -> None:
    if trusted_manifest_path is None:
        return

    trusted = json.loads(trusted_manifest_path.read_text(encoding="utf-8"))
    for key in ("detection_model", "recognition_model", "dictionary"):
        if trusted.get(key, {}).get("sha256") != manifest.get(key, {}).get("sha256"):
            raise MonitorOcrRuntimeError(
                "OCR_RUNTIME_TRUSTED_HASH_MISMATCH",
                "监控OCR manifest 与可信哈希锚点不一致。",
            )


def inspect_monitor_ocr_runtime(
    runtime_root: str | Path,
    *,
    trusted_manifest_path: str | Path | None = None,
    runtime_factory: Any | None = None,
) -> MonitorOcrRuntimeStatus:
    root = Path(runtime_root).expanduser().resolve()
    trusted_path = (
        None
        if trusted_manifest_path is None
        else Path(trusted_manifest_path).expanduser().resolve()
    )
    manifest: dict[str, Any] = {}

    try:
        manifest = _read_manifest(root)
        _validate_manifest(manifest)
        _validate_trusted_manifest(manifest, trusted_path)
        runtime = (
            runtime_factory(root)
            if runtime_factory is not None
            else get_monitor_ocr_runtime(root)
        )
        execution_providers = _collect_execution_providers(runtime)
        if "CPUExecutionProvider" not in execution_providers:
            raise MonitorOcrRuntimeError(
                "OCR_RUNTIME_PROVIDER_MISSING",
                "监控OCR没有加载 CPUExecutionProvider。",
            )
    except MonitorOcrRuntimeError as exc:
        return _build_status(
            manifest,
            ready=False,
            active=False,
            error_code=exc.error_code,
            error=str(exc),
        )

    return _build_status(
        manifest,
        ready=True,
        active=True,
        execution_providers=execution_providers,
        initialized_at=getattr(runtime, "initialized_at", None),
    )


def recognize_monitor_page(
    *,
    runtime: MonitorOcrRuntime,
    image: Any,
    pdf_hash: str,
    page_number: int,
    render_dpi: int,
    rotation: int,
    preprocess_version: str,
) -> MonitorOcrPageResult:
    _validate_runtime_metadata(runtime)
    output = runtime.engine(image, use_cls=False, return_word_box=True)
    txts = _as_output_sequence(getattr(output, "txts", None))
    scores = _as_output_sequence(getattr(output, "scores", None))
    boxes = _as_output_sequence(getattr(output, "boxes", None))
    if not txts or not scores or not boxes or not (len(txts) == len(scores) == len(boxes)):
        raise MonitorOcrRuntimeError(
            "OCR_RESULT_INCOMPLETE",
            "RapidOCR 返回空结果，禁止回填旧缓存或 fallback 到旧OCR。",
        )

    lines = tuple(
        {
            "text": str(text),
            "score": float(score),
            "box": box.tolist() if hasattr(box, "tolist") else box,
        }
        for text, score, box in zip(txts, scores, boxes, strict=False)
    )
    return MonitorOcrPageResult(
        pdf_hash=pdf_hash,
        page_number=page_number,
        text_source="rapidocr",
        runtime_session_id=runtime.runtime_session_id,
        profile_id=runtime.profile_id,
        render_dpi=render_dpi,
        rotation=rotation,
        preprocess_version=preprocess_version,
        lines=lines,
        elapsed_ms=float(getattr(output, "elapse", 0.0)) * 1000,
        cache_hit=False,
        cache_origin_engine=None,
        cache_profile_id=None,
        completed_at=_now_iso8601(),
    )


def _as_output_sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value)
