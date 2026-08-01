from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.core.resources import resource_path
from app.services.local_ocr_service import render_pdf_pages_for_ocr
from app.services.monitor_ocr import (
    MonitorOcrCacheService,
    MonitorOcrExecutionConfig,
    MonitorOcrPageTask,
    get_monitor_ocr_runtime,
    inspect_monitor_ocr_runtime,
    recognize_monitor_page_cached,
    run_monitor_ocr_page_tasks,
)


def default_monitor_ocr_runtime_root(*, frozen: bool, install_directory: Path) -> Path:
    if frozen:
        return install_directory / "工作区" / "runtime" / "ocr" / "rapidocr-ppocrv5"
    return install_directory / "runtime" / "ocr" / "rapidocr-ppocrv5"


def default_monitor_ocr_trusted_manifest_path() -> Path:
    return resource_path(Path("app") / "services" / "monitor_ocr" / "trusted_manifest.json")


def run_monitor_ocr_smoke(
    pdf_path: str | Path,
    output_dir: str | Path,
    *,
    runtime_root: str | Path,
    trusted_manifest_path: str | Path | None = None,
    cache_root: str | Path | None = None,
    page_number: int = 1,
    render_dpi: int = 200,
    preprocess_version: str = "monitor-page-v1",
    inspect_runtime: Any = inspect_monitor_ocr_runtime,
    runtime_loader: Any = get_monitor_ocr_runtime,
    renderer: Any = render_pdf_pages_for_ocr,
) -> dict[str, Any]:
    source = Path(pdf_path).expanduser().resolve()
    output = Path(output_dir).expanduser().resolve()
    report_path = output / "report.json"
    runtime_path = Path(runtime_root).expanduser().resolve()
    cache_path = (
        Path(cache_root).expanduser().resolve()
        if cache_root is not None
        else output.parent / "c"
    )
    report: dict[str, Any] = {
        "status": "failed",
        "pdf_path": str(source),
        "runtime_root": str(runtime_path),
        "cache_root": str(cache_path),
        "page_number": int(page_number),
        "trusted_manifest_path": (
            None
            if trusted_manifest_path is None
            else str(Path(trusted_manifest_path).expanduser().resolve())
        ),
    }

    if not source.is_file():
        report.update(
            {
                "error_code": "INPUT_NOT_FOUND",
                "error_message": "监控OCR烟测输入PDF不存在。",
            }
        )
        _write_report(report_path, report)
        return report
    if source.suffix.casefold() != ".pdf":
        report.update(
            {
                "error_code": "INPUT_NOT_PDF",
                "error_message": "监控OCR烟测只接受PDF文件。",
            }
        )
        _write_report(report_path, report)
        return report
    if page_number < 1:
        report.update(
            {
                "error_code": "PAGE_OUT_OF_RANGE",
                "error_message": "监控OCR烟测页码必须从1开始。",
            }
        )
        _write_report(report_path, report)
        return report

    pdf_hash = _sha256(source)
    report["pdf_sha256"] = pdf_hash
    cache_pdf_key = pdf_hash[:16]
    runtime_status = inspect_runtime(
        runtime_path,
        trusted_manifest_path=trusted_manifest_path,
    )
    report["runtime_status"] = {
        "ready": runtime_status.ready,
        "active": runtime_status.active,
        "profile_id": runtime_status.profile_id,
        "engine": runtime_status.engine,
        "engine_package": runtime_status.engine_package,
        "engine_version": runtime_status.engine_version,
        "backend": runtime_status.backend,
        "backend_version": runtime_status.backend_version,
        "execution_providers": list(runtime_status.execution_providers),
        "detection_model_hash": runtime_status.detection_model_hash,
        "recognition_model_hash": runtime_status.recognition_model_hash,
        "dictionary_hash": runtime_status.dictionary_hash,
        "network_download_allowed": runtime_status.network_download_allowed,
        "fallback_allowed": runtime_status.fallback_allowed,
        "initialized_at": runtime_status.initialized_at,
        "error_code": runtime_status.error_code,
        "error": runtime_status.error,
    }
    if not runtime_status.ready:
        report.update(
            {
                "error_code": runtime_status.error_code or "OCR_RUNTIME_UNAVAILABLE",
                "error_message": runtime_status.error or "监控OCR运行时未就绪。",
            }
        )
        _write_report(report_path, report)
        return report

    runtime = runtime_loader(runtime_path)
    try:
        rendered_pages = renderer(source, [page_number - 1], max_long_side=1900)
    except Exception as exc:
        error_code, error_message = _classify_render_error(exc)
        report.update(
            {
                "error_code": error_code,
                "error_message": error_message,
            }
        )
        _write_report(report_path, report)
        return report
    image = rendered_pages.get(page_number - 1)
    if image is None:
        report.update(
            {
                "error_code": "PAGE_RENDER_FAILED",
                "error_message": "监控OCR烟测未能渲染指定页面。",
            }
        )
        _write_report(report_path, report)
        return report

    cache_service = MonitorOcrCacheService(cache_path)
    # Keep the temporary cache filename short enough for Windows path limits.
    writer_token = f"s{page_number}"

    def processor(task: MonitorOcrPageTask) -> dict[str, object]:
        full_cache_profile_id = _build_cache_profile_id(
            runtime_status=runtime_status,
            pdf_hash=pdf_hash,
            page_number=task.page_number,
            render_dpi=render_dpi,
            preprocess_version=preprocess_version,
        )
        cache_profile_id = full_cache_profile_id[:16]
        try:
            result = recognize_monitor_page_cached(
                cache_service=cache_service,
                runtime=runtime,
                image=image,
                pdf_hash=cache_pdf_key,
                page_number=task.page_number,
                render_dpi=render_dpi,
                rotation=0,
                preprocess_version=preprocess_version,
                cache_profile_id=cache_profile_id,
                writer_token=writer_token,
            )
        except Exception as exc:
            return {
                "status": "failed",
                "page_number": task.page_number,
                "error_code": getattr(exc, "error_code", type(exc).__name__),
                "error_message": str(exc) or type(exc).__name__,
                "cache_profile_id": cache_profile_id,
                "cache_profile_id_full": full_cache_profile_id,
            }
        return {
            "status": "passed",
            "page_number": result.page_number,
            "text_source": result.text_source,
            "profile_id": result.profile_id,
            "runtime_session_id": result.runtime_session_id,
            "completed_at": result.completed_at,
            "render_dpi": result.render_dpi,
            "rotation": result.rotation,
            "preprocess_version": result.preprocess_version,
            "elapsed_ms": result.elapsed_ms,
            "line_count": len(result.lines),
            "cache_hit": result.cache_hit,
            "cache_origin_engine": result.cache_origin_engine,
            "cache_profile_id": cache_profile_id,
            "cache_profile_id_full": full_cache_profile_id,
            "lines": list(result.lines),
        }

    page_results = run_monitor_ocr_page_tasks(
        tasks=(MonitorOcrPageTask(page_number=page_number),),
        output_dir=output,
        processor=processor,
        config=MonitorOcrExecutionConfig(max_workers=1, memory_budget_gb=3.5),
    )
    failures = [item for item in page_results if item.get("status") != "passed"]
    report.update(
        {
            "status": "passed" if not failures else "failed",
            "page_results": list(page_results),
            "error_code": None if not failures else failures[0].get("error_code"),
            "error_message": None if not failures else failures[0].get("error_message"),
        }
    )
    _write_report(report_path, report)
    return report


def _build_cache_profile_id(
    *,
    runtime_status: Any,
    pdf_hash: str,
    page_number: int,
    render_dpi: int,
    preprocess_version: str,
) -> str:
    payload = {
        "backend_version": runtime_status.backend_version,
        "cache_format_version": "monitor-ocr-cache-v1",
        "color_mode": "rgb",
        "detection_model_hash": runtime_status.detection_model_hash,
        "dictionary_hash": runtime_status.dictionary_hash,
        "page_number": int(page_number),
        "pdf_hash": pdf_hash,
        "preprocess_version": preprocess_version,
        "rapidocr_version": runtime_status.engine_version,
        "recognition_model_hash": runtime_status.recognition_model_hash,
        "render_dpi": int(render_dpi),
        "rotation": 0,
        "text_source": "rapidocr",
    }
    canonical = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _classify_render_error(exc: Exception) -> tuple[str, str]:
    message = str(exc) or type(exc).__name__
    normalized = message.casefold()
    if "encrypted" in normalized:
        return "PDF_ENCRYPTED", f"监控OCR烟测无法渲染加密PDF：{message}"
    if (
        "page not in document" in normalized
        or "cannot open broken document" in normalized
        or "no pages" in normalized
    ):
        return "PDF_INVALID", f"监控OCR烟测输入PDF无有效页面或已损坏：{message}"
    return "PAGE_RENDER_FAILED", f"监控OCR烟测未能渲染指定页面：{message}"


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
