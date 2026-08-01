from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from app.core.paths import ProjectPaths


@dataclass(frozen=True)
class RetryFailure:
    file_name: str
    error: str
    product_name: str = ""
    status: str = "failed"
    retry_count: int = 0
    first_failed_at: str = ""
    last_failed_at: str = ""


@dataclass(frozen=True)
class PendingStampRetry:
    original_batch_name: str
    merged_archive_dir: Path
    stamp_name: str
    stamp_png: Path
    stamp_width_mm: float
    failures: tuple[RetryFailure, ...]
    delivery_batch_id: str | None = None
    source_files: dict[str, str] | None = None


def pending_stamp_retry_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "pending-stamp-retry.json"


def save_pending_stamp_retry(paths: ProjectPaths, pending: PendingStampRetry) -> PendingStampRetry:
    _validate_pending(paths, pending)
    stable_stamp = _copy_stable_stamp(paths, pending)
    saved = replace(
        pending,
        merged_archive_dir=pending.merged_archive_dir.resolve(),
        stamp_png=stable_stamp.resolve(),
    )
    target = pending_stamp_retry_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 2,
        "status": "partial_completed",
        "original_batch_name": saved.original_batch_name,
        "merged_archive_dir": str(saved.merged_archive_dir),
        "stamp_name": saved.stamp_name,
        "stamp_png": str(saved.stamp_png),
        "stamp_width_mm": saved.stamp_width_mm,
        "failures": [failure.__dict__ for failure in saved.failures],
    }
    if saved.delivery_batch_id is not None:
        payload["delivery_batch_id"] = saved.delivery_batch_id
    if saved.source_files:
        payload["source_files"] = saved.source_files
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return saved


def load_pending_stamp_retry(paths: ProjectPaths) -> PendingStampRetry | None:
    target = pending_stamp_retry_path(paths)
    if not target.is_file():
        return None
    payload = json.loads(target.read_text(encoding="utf-8"))
    pending = PendingStampRetry(
        original_batch_name=payload["original_batch_name"],
        merged_archive_dir=Path(payload["merged_archive_dir"]),
        stamp_name=payload["stamp_name"],
        stamp_png=Path(payload["stamp_png"]),
        stamp_width_mm=float(payload["stamp_width_mm"]),
        failures=tuple(
            RetryFailure(
                file_name=item["file_name"],
                error=item["error"],
                product_name=str(item.get("product_name") or Path(item["file_name"]).stem),
                status=str(item.get("status", "failed")),
                retry_count=max(int(item.get("retry_count", 0)), 0),
                first_failed_at=str(item.get("first_failed_at", "")),
                last_failed_at=str(item.get("last_failed_at", "")),
            )
            for item in payload["failures"]
        ),
        delivery_batch_id=payload.get("delivery_batch_id"),
        source_files=(
            {
                str(name): str(path)
                for name, path in dict(payload.get("source_files") or {}).items()
            }
            or None
        ),
    )
    _validate_pending(paths, pending)
    return pending


def clear_pending_stamp_retry(paths: ProjectPaths) -> None:
    pending_stamp_retry_path(paths).unlink(missing_ok=True)


def _copy_stable_stamp(paths: ProjectPaths, pending: PendingStampRetry) -> Path:
    stamp_directory = paths.system_data / "stamps" / pending.stamp_name
    stamp_directory.mkdir(parents=True, exist_ok=True)
    target = stamp_directory / f"{pending.original_batch_name}.png"
    if pending.stamp_png.resolve() == target.resolve():
        return target
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(pending.stamp_png, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _validate_pending(paths: ProjectPaths, pending: PendingStampRetry) -> None:
    if Path(pending.original_batch_name).name != pending.original_batch_name:
        raise ValueError("失败重试批次名称不可用。")
    if Path(pending.stamp_name).name != pending.stamp_name:
        raise ValueError("失败重试印章名称不可用。")
    if not pending.stamp_png.is_file() or pending.stamp_png.suffix.casefold() != ".png":
        raise ValueError("失败重试印章文件不可用。")
    if not 10 <= pending.stamp_width_mm <= 100:
        raise ValueError("失败重试印章尺寸不可用。")
    merged_root = (paths.completed_archives / "合并完成").resolve()
    try:
        pending.merged_archive_dir.resolve().relative_to(merged_root)
    except ValueError as exc:
        raise ValueError("失败重试引用的合并母版不属于当前工作区归档。") from exc
    if not pending.merged_archive_dir.is_dir():
        raise ValueError("失败重试引用的合并母版不存在。")
    if not pending.failures:
        raise ValueError("失败重试清单为空。")
    if pending.delivery_batch_id is not None:
        if not pending.delivery_batch_id.strip() or not pending.source_files:
            raise ValueError("交付批次失败重试上下文不完整。")
        merged_root = (paths.completed_archives / "合并完成").resolve()
        for file_name, raw_path in pending.source_files.items():
            source_path = Path(raw_path).resolve()
            if Path(file_name).name != file_name or source_path.name != file_name:
                raise ValueError("交付批次失败重试文件名不可用。")
            try:
                source_path.relative_to(merged_root)
            except ValueError as exc:
                raise ValueError("交付批次失败重试来源不属于合并完成归档。") from exc
            if not source_path.is_file():
                raise ValueError(f"交付批次失败重试来源不存在：{file_name}")
    for failure in pending.failures:
        if Path(
            failure.file_name
        ).name != failure.file_name or not failure.file_name.lower().endswith(".pdf"):
            raise ValueError("失败重试文件名不可用。")
        if failure.retry_count < 0:
            raise ValueError("失败重试次数不可用。")
        if failure.status != "failed":
            raise ValueError("失败重试状态不可用。")
