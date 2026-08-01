from __future__ import annotations

from fastapi import APIRouter, status
from pydantic import BaseModel

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.core.repository_adapter import LanFileRepositoryAdapter, WeComDriveRepositoryAdapter
from app.services.archive_sync_service import retry_pending_archive_sync
from app.services.operation_log_service import operation_log_service
from app.services.repository_config_store import load_repository_config
from app.services.sync_execution_service import retry_sync_task
from app.services.sync_state_service import SyncStatus, SyncTarget, load_sync_tasks

router = APIRouter()


class SyncTaskResponse(BaseModel):
    sync_id: str
    archive_id: str
    archive_kind: str
    batch_name: str
    stamp_name: str | None
    target: str
    status: str
    files_completed: int
    files_total: int
    bytes_completed: int
    bytes_total: int
    retry_count: int
    error: str
    updated_at: str


class SyncTaskListResponse(BaseModel):
    tasks: list[SyncTaskResponse]


class SyncRetryAllResponse(BaseModel):
    total: int
    uploaded: int
    failed: int
    pending: int


def _paths() -> ProjectPaths:
    try:
        root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        root = None
    if root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化，请先选择项目根目录。",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ProjectPaths(root)


def _log_operation(
    paths: ProjectPaths,
    *,
    action: str,
    outcome: str,
    detail: str = "",
) -> None:
    try:
        operation_log_service.append(
            paths.root, action=action, outcome=outcome, detail=detail
        )
    except OSError:
        pass


def _response(task) -> SyncTaskResponse:
    return SyncTaskResponse(
        sync_id=task.sync_id,
        archive_id=task.archive_id,
        archive_kind=task.archive_kind.value,
        batch_name=task.batch_name,
        stamp_name=task.stamp_name,
        target=task.target.value,
        status=task.status.value,
        files_completed=task.files_completed,
        files_total=len(task.files),
        bytes_completed=task.bytes_completed,
        bytes_total=sum(item.size for item in task.files),
        retry_count=task.retry_count,
        error=task.error,
        updated_at=task.updated_at,
    )


def _adapter(paths: ProjectPaths, target: SyncTarget):
    config = load_repository_config(paths)
    if target is SyncTarget.LAN:
        if not config.lan.enabled:
            raise AppError(
                code="SYNC_TARGET_DISABLED", message="局域网资料库未启用。", status_code=409
            )
        return LanFileRepositoryAdapter(config.lan.archive_root)
    if not config.wecom.enabled:
        raise AppError(code="SYNC_TARGET_DISABLED", message="企业微信微盘未启用。", status_code=409)
    return WeComDriveRepositoryAdapter(config.wecom.archive_root)


@router.get("/tasks", response_model=SyncTaskListResponse)
def list_tasks() -> SyncTaskListResponse:
    paths = _paths()
    tasks = sorted(load_sync_tasks(paths).values(), key=lambda item: item.created_at, reverse=True)
    return SyncTaskListResponse(tasks=[_response(item) for item in tasks])


@router.post("/tasks/{sync_id}/retry", response_model=SyncTaskResponse)
def retry_task(sync_id: str) -> SyncTaskResponse:
    paths = _paths()
    task = load_sync_tasks(paths).get(sync_id)
    if task is None:
        _log_operation(
            paths,
            action="重试资料库同步",
            outcome="failed",
            detail=f"sync_id={sync_id}; reason=同步任务不存在",
        )
        raise AppError(code="SYNC_TASK_NOT_FOUND", message="同步任务不存在。", status_code=404)
    detail = (
        f"sync_id={sync_id}; target={task.target.value}; batch={task.batch_name}"
    )
    _log_operation(paths, action="重试资料库同步", outcome="started", detail=detail)
    try:
        result = retry_sync_task(paths, sync_id, _adapter(paths, task.target))
    except (OSError, RuntimeError, ValueError, AppError) as exc:
        _log_operation(
            paths,
            action="重试资料库同步",
            outcome="failed",
            detail=f"{detail}; reason={str(exc) or '同步重试失败'}",
        )
        if isinstance(exc, AppError):
            raise
        raise AppError(
            code="SYNC_RETRY_FAILED", message=str(exc) or "同步重试失败。", status_code=400
        ) from None
    _log_operation(
        paths,
        action="重试资料库同步",
        outcome="success" if result.status is SyncStatus.UPLOADED else "warning",
        detail=f"{detail}; status={result.status.value}",
    )
    return _response(result)


@router.post("/retry", response_model=SyncRetryAllResponse)
def retry_all() -> SyncRetryAllResponse:
    paths = _paths()
    _log_operation(paths, action="重试全部资料库同步", outcome="started")
    try:
        result = retry_pending_archive_sync(paths)
    except (OSError, RuntimeError, ValueError) as exc:
        _log_operation(
            paths,
            action="重试全部资料库同步",
            outcome="failed",
            detail=f"reason={str(exc) or '同步重试失败'}",
        )
        raise AppError(
            code="SYNC_RETRY_FAILED", message=str(exc) or "同步重试失败。", status_code=400
        ) from None
    statuses = [item.status for item in result.tasks]
    response = SyncRetryAllResponse(
        total=len(statuses),
        uploaded=sum(item is SyncStatus.UPLOADED for item in statuses),
        failed=sum(item is SyncStatus.FAILED for item in statuses),
        pending=sum(item in {SyncStatus.PENDING, SyncStatus.IN_PROGRESS} for item in statuses),
    )
    _log_operation(
        paths,
        action="重试全部资料库同步",
        outcome="warning" if response.failed else "success",
        detail=(
            f"total={response.total}; uploaded={response.uploaded}; "
            f"failed={response.failed}; pending={response.pending}"
        ),
    )
    return response
