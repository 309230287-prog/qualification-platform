from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .runtime import MonitorOcrPageResult, MonitorOcrRuntime, recognize_monitor_page


class MonitorOcrCacheConflictError(RuntimeError):
    """Raised when another writer already owns the same cache slot."""


def build_cache_profile_id(
    *,
    pdf_hash: str,
    page_number: int,
    text_source: str,
    rapidocr_version: str,
    backend_version: str,
    detection_model_hash: str,
    recognition_model_hash: str,
    dictionary_hash: str,
    render_dpi: int,
    color_mode: str,
    rotation: int,
    preprocess_version: str,
    cache_format_version: str,
) -> str:
    identity = {
        "backend_version": backend_version,
        "cache_format_version": cache_format_version,
        "color_mode": color_mode,
        "detection_model_hash": detection_model_hash,
        "dictionary_hash": dictionary_hash,
        "page_number": int(page_number),
        "pdf_hash": pdf_hash,
        "preprocess_version": preprocess_version,
        "rapidocr_version": rapidocr_version,
        "recognition_model_hash": recognition_model_hash,
        "render_dpi": int(render_dpi),
        "rotation": int(rotation),
        "text_source": text_source,
    }
    canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MonitorOcrCacheService:
    def __init__(self, cache_root: str | Path) -> None:
        self.cache_root = Path(cache_root).expanduser().resolve()

    def cache_path(self, pdf_hash: str, page_number: int, cache_profile_id: str) -> Path:
        return self.cache_root / pdf_hash / str(page_number) / f"{cache_profile_id}.json"

    def lock_path(self, pdf_hash: str, page_number: int, cache_profile_id: str) -> Path:
        return self.cache_root / pdf_hash / str(page_number) / f"{cache_profile_id}.lock"

    def read_page_cache(
        self,
        pdf_hash: str,
        page_number: int,
        cache_profile_id: str,
    ) -> dict[str, Any] | None:
        path = self.cache_path(pdf_hash, page_number, cache_profile_id)
        if not path.is_file():
            return None

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            self._isolate_corrupt_file(path)
            return None

        if not self._is_valid_payload(payload, cache_profile_id):
            return None
        return payload

    def write_page_cache_atomic(
        self,
        *,
        pdf_hash: str,
        page_number: int,
        cache_profile_id: str,
        payload: dict[str, Any],
        writer_token: str,
    ) -> Path:
        cache_path = self.cache_path(pdf_hash, page_number, cache_profile_id)
        lock_path = self.lock_path(pdf_hash, page_number, cache_profile_id)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._acquire_lock(lock_path, writer_token)

        temp_path = cache_path.parent / (
            f"{cache_profile_id}.{writer_token}.{uuid4()}.tmp"
        )
        try:
            serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
            temp_path.write_text(serialized, encoding="utf-8")
            json.loads(temp_path.read_text(encoding="utf-8"))
            os.replace(temp_path, cache_path)
            return cache_path
        finally:
            if temp_path.exists():
                temp_path.unlink()
            if lock_path.exists():
                lock_path.unlink()

    def _acquire_lock(self, lock_path: Path, writer_token: str) -> None:
        try:
            with lock_path.open("x", encoding="utf-8") as handle:
                handle.write(writer_token)
        except FileExistsError as exc:
            # 陈旧锁检测：锁文件超过10分钟视为崩溃残留，移除后重试
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > 600:
                    lock_path.unlink(missing_ok=True)
                    with lock_path.open("x", encoding="utf-8") as handle:
                        handle.write(writer_token)
                    return
            except OSError:
                pass
            raise MonitorOcrCacheConflictError("监控OCR缓存写入冲突：目标缓存已被占用。") from exc

    def _isolate_corrupt_file(self, cache_path: Path) -> None:
        corrupt_path = cache_path.with_name(f"{cache_path.stem}.{uuid4()}.corrupt")
        os.replace(cache_path, corrupt_path)

    def _is_valid_payload(self, payload: Any, expected_profile_id: str) -> bool:
        if not isinstance(payload, dict):
            return False
        if payload.get("text_source") != "rapidocr":
            return False
        if not payload.get("profile_id"):
            return False
        if payload.get("profile_id") != expected_profile_id:
            return False
        if not payload.get("runtime_session_id"):
            return False
        if not payload.get("completed_at"):
            return False
        return True


def recognize_monitor_page_cached(
    *,
    cache_service: MonitorOcrCacheService,
    runtime: MonitorOcrRuntime,
    image: Any,
    pdf_hash: str,
    page_number: int,
    render_dpi: int,
    rotation: int,
    preprocess_version: str,
    cache_profile_id: str,
    writer_token: str,
) -> MonitorOcrPageResult:
    cached_payload = cache_service.read_page_cache(pdf_hash, page_number, cache_profile_id)
    if cached_payload is not None:
        return MonitorOcrPageResult(
            pdf_hash=str(cached_payload["pdf_hash"]),
            page_number=int(cached_payload["page_number"]),
            text_source=str(cached_payload["text_source"]),
            runtime_session_id=str(cached_payload["runtime_session_id"]),
            profile_id=str(cached_payload["profile_id"]),
            render_dpi=int(cached_payload["render_dpi"]),
            rotation=int(cached_payload["rotation"]),
            preprocess_version=str(cached_payload["preprocess_version"]),
            lines=tuple(cached_payload["lines"]),
            elapsed_ms=float(cached_payload["elapsed_ms"]),
            cache_hit=True,
            cache_origin_engine="rapidocr",
            cache_profile_id=cache_profile_id,
            completed_at=str(cached_payload["completed_at"]),
        )

    result = recognize_monitor_page(
        runtime=runtime,
        image=image,
        pdf_hash=pdf_hash,
        page_number=page_number,
        render_dpi=render_dpi,
        rotation=rotation,
        preprocess_version=preprocess_version,
    )
    cache_service.write_page_cache_atomic(
        pdf_hash=pdf_hash,
        page_number=page_number,
        cache_profile_id=cache_profile_id,
        payload={
            "pdf_hash": result.pdf_hash,
            "page_number": result.page_number,
            "text_source": result.text_source,
            "runtime_session_id": result.runtime_session_id,
            "profile_id": result.profile_id,
            "render_dpi": result.render_dpi,
            "rotation": result.rotation,
            "preprocess_version": result.preprocess_version,
            "lines": list(result.lines),
            "elapsed_ms": result.elapsed_ms,
            "cache_hit": result.cache_hit,
            "cache_origin_engine": result.cache_origin_engine,
            "cache_profile_id": result.cache_profile_id,
            "completed_at": result.completed_at,
        },
        writer_token=writer_token,
    )
    return result
