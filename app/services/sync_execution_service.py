from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app.core.config import RuntimeSettings
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    PublishResult,
    RepositoryAdapter,
    RepositoryStatus,
    SyncFileItem,
    SyncPackage,
)
from app.services.operation_log_service import operation_log_service
from app.services.sync_state_service import (
    ArchiveKind,
    SyncStatus,
    SyncTarget,
    SyncTask,
    load_sync_tasks,
    update_sync_task,
)
from app.services.unified_ledger_service import (
    create_archive_change_package,
    merge_repository_change_packages,
)


@dataclass(frozen=True)
class SyncProgress:
    sync_id: str
    target: SyncTarget
    batch_name: str
    archive_kind: ArchiveKind
    stage: str
    files_completed: int
    files_total: int
    bytes_completed: int
    bytes_total: int
    current_file: str = ""
    message: str = ""


ProgressCallback = Callable[[SyncProgress], None]


def execute_ready_sync_tasks(
    paths: ProjectPaths,
    adapters: Mapping[SyncTarget, RepositoryAdapter],
    *,
    on_progress: ProgressCallback | None = None,
    retry_failed: bool = True,
    terminal_settings_store: LocalSettingsStore | None = None,
) -> dict[SyncTarget, SyncTask]:
    results: dict[SyncTarget, SyncTask] = {}
    for task in sorted(load_sync_tasks(paths).values(), key=lambda item: item.created_at):
        if task.target not in adapters:
            continue
        if task.status is SyncStatus.UPLOADED:
            results[task.target] = task
            continue
        if task.status is SyncStatus.FAILED and not retry_failed:
            results[task.target] = task
            continue
        if task.status not in {SyncStatus.PENDING, SyncStatus.FAILED, SyncStatus.IN_PROGRESS}:
            continue
        results[task.target] = retry_sync_task(
            paths,
            task.sync_id,
            adapters[task.target],
            on_progress=on_progress,
            terminal_settings_store=terminal_settings_store,
        )
    return results


def retry_sync_task(
    paths: ProjectPaths,
    sync_id: str,
    adapter: RepositoryAdapter,
    *,
    on_progress: ProgressCallback | None = None,
    terminal_settings_store: LocalSettingsStore | None = None,
) -> SyncTask:
    task = load_sync_tasks(paths).get(sync_id)
    if task is None:
        raise ValueError(f"同步任务不存在：{sync_id}")
    if task.status is SyncStatus.UPLOADED:
        return task

    total_files = len(task.files)
    total_bytes = sum(item.size for item in task.files)
    is_retry = task.status in {SyncStatus.FAILED, SyncStatus.IN_PROGRESS}
    task = update_sync_task(
        paths,
        task.sync_id,
        status=SyncStatus.IN_PROGRESS,
        bytes_completed=0,
        files_completed=0,
        error="",
        increment_retry=is_retry,
    )
    _report(
        task,
        "uploading",
        files_completed=0,
        bytes_completed=0,
        message="正在上传到资料库暂存区",
        callback=on_progress,
    )
    _log(paths, task, "uploading", "started", f"文件={total_files}; 字节={total_bytes}")

    try:
        health = adapter.health()
    except OSError as exc:
        return _fail(
            paths, task, "connecting", RepositoryStatus.IO_ERROR, str(exc), on_progress
        )
    if health.status is not RepositoryStatus.AVAILABLE:
        return _fail(paths, task, "connecting", health.status, health.message, on_progress)

    package = SyncPackage(
        sync_id=_attempt_sync_id(task),
        files=tuple(
            SyncFileItem(
                local_path=item.local_path,
                target_relative_path=_target_relative_path(task, item.relative_path),
                size=item.size,
                sha256=item.sha256,
            )
            for item in task.files
        ),
    )
    try:
        staged = adapter.stage_upload(package)
    except OSError as exc:
        return _fail(
            paths, task, "uploading", RepositoryStatus.IO_ERROR, str(exc), on_progress
        )
    if staged.status is not RepositoryStatus.OK:
        return _fail(paths, task, "uploading", staged.status, staged.message, on_progress)

    _report(
        task,
        "verifying",
        files_completed=total_files,
        bytes_completed=total_bytes,
        message="暂存完成，正在复验文件",
        callback=on_progress,
    )
    _log(paths, task, "verifying", "started", f"文件={total_files}; 字节={total_bytes}")
    try:
        verification = adapter.verify_upload(staged)
    except OSError as exc:
        return _fail(
            paths, task, "verifying", RepositoryStatus.IO_ERROR, str(exc), on_progress
        )
    if verification.status is not RepositoryStatus.OK:
        return _fail(
            paths,
            task,
            "verifying",
            verification.status,
            verification.message,
            on_progress,
        )

    _report(
        task,
        "publishing",
        files_completed=total_files,
        bytes_completed=total_bytes,
        message="校验通过，正在发布正式归档",
        callback=on_progress,
    )
    _log(paths, task, "publishing", "started", f"文件={total_files}; 字节={total_bytes}")
    try:
        published = adapter.publish(staged)
    except OSError as exc:
        return _fail(
            paths, task, "publishing", RepositoryStatus.IO_ERROR, str(exc), on_progress
        )
    if published.status is not RepositoryStatus.OK:
        detail = published.message
        if published.conflicts:
            detail = f"{detail} 冲突文件={','.join(published.conflicts)}".strip()
        return _fail(paths, task, "publishing", published.status, detail, on_progress)

    try:
        ledger_result = _publish_ledger_package(
            paths,
            task,
            adapter,
            terminal_settings_store=terminal_settings_store,
        )
    except OSError as exc:
        return _fail(
            paths, task, "ledger_package", RepositoryStatus.IO_ERROR, str(exc), on_progress
        )
    if ledger_result.status is not RepositoryStatus.OK:
        return _fail(
            paths,
            task,
            "ledger_package",
            ledger_result.status,
            ledger_result.message,
            on_progress,
        )

    completed = update_sync_task(
        paths,
        task.sync_id,
        status=SyncStatus.UPLOADED,
        bytes_completed=total_bytes,
        files_completed=total_files,
        error="",
    )
    _report(
        completed,
        "published",
        files_completed=total_files,
        bytes_completed=total_bytes,
        message="资料库归档发布完成",
        callback=on_progress,
    )
    _log(paths, completed, "published", "success", f"文件={total_files}; 字节={total_bytes}")
    return completed


def _publish_ledger_package(
    paths: ProjectPaths,
    task: SyncTask,
    adapter: RepositoryAdapter,
    *,
    terminal_settings_store: LocalSettingsStore | None,
):
    store = terminal_settings_store or LocalSettingsStore(RuntimeSettings().machine_config_path)
    settings = store.load()
    if not settings.terminal_id:
        store.save(settings)
        settings = store.load()
    package_path = create_archive_change_package(
        paths,
        task,
        terminal_id=settings.terminal_id,
    )
    package = SyncPackage(
        sync_id=f"LEDGER-{uuid4().hex}",
        files=(
            SyncFileItem(
                local_path=package_path,
                target_relative_path=f"数据库/台账变更包/{package_path.name}",
                size=package_path.stat().st_size,
                sha256=_file_sha256(package_path),
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    if staged.status is not RepositoryStatus.OK:
        return staged
    verified = adapter.verify_upload(staged)
    if verified.status is not RepositoryStatus.OK:
        return verified
    published = adapter.publish(staged)
    if published.status is not RepositoryStatus.OK:
        return published
    if adapter.root is None:
        return PublishResult(
            status=RepositoryStatus.UNAVAILABLE,
            message="资料库根目录不可用，无法发布统一台账。",
        )
    try:
        merge_repository_change_packages(
            Path(adapter.root) / "数据库",
            paths.system_data / "ledger" / "merge-work" / task.target.value,
        )
    except (OSError, ValueError) as exc:
        return PublishResult(
            status=RepositoryStatus.IO_ERROR,
            message=f"统一台账发布失败：{exc}",
        )
    return published


def _file_sha256(path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _target_relative_path(task: SyncTask, relative_path: str) -> str:
    if task.archive_kind is ArchiveKind.MERGED:
        prefix = f"合并完成/{task.batch_name}"
    else:
        if not task.stamp_name:
            raise ValueError("已盖章同步任务缺少印章名称。")
        prefix = f"已盖章的/{task.stamp_name}/{task.batch_name}"
    return f"{prefix}/{relative_path}"


def _attempt_sync_id(task: SyncTask) -> str:
    base = task.sync_id[:80]
    return f"{base}-{uuid4().hex[:16]}"


def _fail(
    paths: ProjectPaths,
    task: SyncTask,
    stage: str,
    status: RepositoryStatus,
    message: str,
    callback: ProgressCallback | None,
) -> SyncTask:
    detail = _failure_message(status, message)
    failed = update_sync_task(
        paths,
        task.sync_id,
        status=SyncStatus.FAILED,
        error=detail,
    )
    _report(
        failed,
        "failed",
        files_completed=failed.files_completed,
        bytes_completed=failed.bytes_completed,
        message=f"{stage}失败：{detail}",
        callback=callback,
    )
    _log(paths, failed, stage, "failed", detail)
    return failed


def _failure_message(status: RepositoryStatus, message: str) -> str:
    labels = {
        RepositoryStatus.UNAVAILABLE: "资料库不可用",
        RepositoryStatus.NOT_FOUND: "文件或目录不存在",
        RepositoryStatus.PERMISSION_DENIED: "没有访问权限",
        RepositoryStatus.CONFLICT: "同名文件内容冲突",
        RepositoryStatus.VERIFICATION_FAILED: "文件完整性校验失败",
        RepositoryStatus.INVALID_PATH: "资料库路径无效",
        RepositoryStatus.IO_ERROR: "资料库读写失败",
    }
    prefix = labels.get(status, f"资料库返回 {status.value}")
    return f"{prefix}：{message}" if message else prefix


def _report(
    task: SyncTask,
    stage: str,
    *,
    files_completed: int,
    bytes_completed: int,
    message: str,
    callback: ProgressCallback | None,
) -> None:
    if callback is None:
        return
    callback(
        SyncProgress(
            sync_id=task.sync_id,
            target=task.target,
            batch_name=task.batch_name,
            archive_kind=task.archive_kind,
            stage=stage,
            files_completed=files_completed,
            files_total=len(task.files),
            bytes_completed=bytes_completed,
            bytes_total=sum(item.size for item in task.files),
            message=message,
        )
    )


def _log(
    paths: ProjectPaths,
    task: SyncTask,
    stage: str,
    outcome: str,
    detail: str,
) -> None:
    safe_detail = _sanitize_log_detail(detail)
    try:
        operation_log_service.append(
            paths.root,
            action="资料库同步",
            outcome=outcome,
            detail=(
                f"目标={task.target.value}; 批次={task.batch_name}; "
                f"归档类型={task.archive_kind.value}; 阶段={stage}; {safe_detail}"
            ),
        )
    except OSError:
        pass


_SENSITIVE_LOG_VALUE = re.compile(
    r"(?i)(password|token|secret|recovery(?:[_ -]?key)?|密码|密钥|恢复码)"
    r"(\s*[=:：]\s*|\s+)([^;；,，\s]+)"
)


def _sanitize_log_detail(detail: object) -> str:
    normalized = " ".join(str(detail).split())
    return _SENSITIVE_LOG_VALUE.sub(lambda match: f"{match.group(1)}=[敏感字段]", normalized)
