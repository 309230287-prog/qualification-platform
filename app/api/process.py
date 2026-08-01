from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.services.archive_delivery_excel_service import create_archive_delivery_excel
from app.services.archive_sync_service import register_and_sync_archives
from app.services.delivery_batch_service import DeliveryBatchError, DeliveryBatchService
from app.services.merge_result_state_service import load_current_merge_result
from app.services.monitor_ingestion_service import enqueue_archive_batch_for_monitor
from app.services.operation_log_service import operation_log_service
from app.services.process_service import (
    ProcessError,
    ProcessMode,
    WorkspaceMergeResult,
    archive_current_merged_outputs,
    merge_workspace_sources,
    process_qualifications,
    retry_failed_qualifications,
    retry_failed_workspace_merges,
)
from app.services.process_status_service import (
    ProcessAlreadyRunningError,
    ProcessStatus,
    process_status_service,
)
from app.services.qualification_access_service import (
    QualificationAccessError,
    assert_process_input_usable,
)
from app.services.stamp_library_service import StampLibraryError, resolve_stamp_png
from app.services.stamp_retry_service import load_pending_stamp_retry
from app.services.sync_state_service import SyncStatus

router = APIRouter()


class ProcessRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ProcessMode
    input_dir: Path
    seal_id: str = Field(min_length=1, max_length=160)
    seal_version_id: str | None = Field(default=None, max_length=160)
    stamp_width_mm: float = Field(default=55.0, ge=10, le=100)

    @field_validator("input_dir")
    @classmethod
    def paths_must_be_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("文件路径必须为绝对路径。")
        return value


class ProcessRunResponse(BaseModel):
    mode: ProcessMode
    merged_count: int
    stamped_count: int
    failed_count: int
    batch_name: str
    report_path: str
    archive_dir: str
    archive_counts: dict[str, int]
    merged_archive_dir: str
    report_archive_dir: str
    completion_status: str
    warnings: list[str] = Field(default_factory=list)
    delivery_batch_id: str | None = None


class ProcessStatusResponse(BaseModel):
    running: bool
    operation: str
    mode: str
    stage: str
    completed: int
    total: int
    current_file: str
    percent: int
    message: str
    log_path: str | None
    started_at: datetime | None
    updated_at: datetime | None


class RetryFailedStatusResponse(BaseModel):
    pending: bool
    failure_count: int
    stamp_name: str
    stamp_width_mm: float | None
    files: list[str]
    failures: list["RetryFailureResponse"]


class RetryFailureResponse(BaseModel):
    file_name: str
    error: str
    product_name: str
    status: str
    retry_count: int
    first_failed_at: str
    last_failed_at: str


def _report_progress(
    event: tuple[str, int, int, str, str], task_id: str | None = None
) -> None:
    stage, completed, total, current_file, message = event
    process_status_service.report(
        stage,
        completed=completed,
        total=total,
        current_file=current_file,
        message=message,
        task_id=task_id,
    )


def _status_response(current: ProcessStatus) -> ProcessStatusResponse:
    payload = current.__dict__.copy()
    payload.pop("task_id", None)
    payload["log_path"] = str(current.log_path) if current.log_path else None
    return ProcessStatusResponse(**payload)


def _completion_status(result: object) -> str:
    explicit = getattr(result, "completion_status", None)
    if explicit:
        return str(explicit)
    failed_count = int(getattr(result, "failed_count", 0))
    stamped_count = int(getattr(result, "stamped_count", 0))
    if failed_count == 0:
        return "completed"
    return "partial" if stamped_count > 0 else "failed"


class ProcessMergeIssueResponse(BaseModel):
    product: str
    status: str
    reason: str
    path: str
    suggested_action: str


class ProcessMergeResponse(BaseModel):
    batch_name: str
    merged_count: int
    failed_count: int
    merged_directory: str
    report_path: str
    issues: list[ProcessMergeIssueResponse] = Field(default_factory=list)
    next_actions: list[str]


def _merge_response(result: WorkspaceMergeResult) -> ProcessMergeResponse:
    next_actions = ["archive_merged", "continue_stamping"]
    if result.failed_count:
        next_actions.append("retry_failed_merge")
    return ProcessMergeResponse(
        batch_name=result.batch_name,
        merged_count=result.merged_count,
        failed_count=result.failed_count,
        merged_directory=str(result.merged_directory),
        report_path=str(result.report_path),
        issues=[
            ProcessMergeIssueResponse(
                product=item.product,
                status=item.status,
                reason=item.reason,
                path=item.path,
                suggested_action=item.suggested_action,
            )
            for item in result.issues
        ],
        next_actions=next_actions,
    )


class MergedArchiveResponse(BaseModel):
    batch_name: str
    merged_count: int
    merged_archive_dir: str
    already_archived: bool
    warnings: list[str] = Field(default_factory=list)


class CurrentMergeResultResponse(BaseModel):
    available: bool
    batch_name: str
    merged_count: int
    failed_count: int
    merged_directory: str
    report_path: str
    archived: bool
    merged_archive_dir: str
    issues: list[ProcessMergeIssueResponse] = Field(default_factory=list)
    next_actions: list[str]


def _current_project_paths() -> ProjectPaths:
    try:
        project_root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        raise AppError(
            code="SETTINGS_READ_ERROR",
            message="无法读取本机项目设置，请重新初始化项目。",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        ) from None

    if project_root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化，请先选择项目根目录。",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ProjectPaths(project_root)


def _record_operation(paths: ProjectPaths, action: str, outcome: str, detail: str = "") -> None:
    try:
        operation_log_service.append(
            paths.root,
            action=action,
            outcome=outcome,
            detail=detail,
        )
    except OSError:
        pass


def _sync_archives_with_warning(
    paths: ProjectPaths,
    *,
    batch_name: str,
    merged_archive_dir: Path | None = None,
    stamped_archive_dir: Path | None = None,
    stamp_name: str | None = None,
) -> list[str]:
    try:
        result = register_and_sync_archives(
            paths,
            batch_name=batch_name,
            merged_archive_dir=merged_archive_dir,
            stamped_archive_dir=stamped_archive_dir,
            stamp_name=stamp_name,
        )
    except Exception as exc:
        warning = f"本地归档已完成，但资料库同步登记失败：{exc}"
        _record_operation(paths, "归档同步", "warning", warning)
        return [warning]

    failed = [task for task in result.tasks if task.status is SyncStatus.FAILED]
    if not failed:
        return []

    targets = "、".join(sorted({task.target.value for task in failed}))
    warning = f"本地归档已完成，但 {targets} 资料库同步失败，文件已保留并进入待重试队列。"
    _record_operation(
        paths,
        "归档同步",
        "warning",
        f"批次={batch_name}; 失败目标={targets}; 待重试={len(failed)}",
    )
    return [warning]


def _is_current_local_merged_archive(
    paths: ProjectPaths, archive_dir: Path, batch_name: str
) -> bool:
    expected_root = (paths.completed_archives / "合并完成").resolve()
    resolved = archive_dir.resolve()
    return resolved.name == batch_name and resolved.parent == expected_root


def _update_monitor_with_warning(
    paths: ProjectPaths,
    *,
    merged_archive_dir: Path,
    stamped_archive_dir: Path | None = None,
) -> list[str]:
    del stamped_archive_dir
    result = enqueue_archive_batch_for_monitor(
        paths,
        merged_archive_dir=merged_archive_dir,
    )
    if result.warning:
        _record_operation(paths, "写入监控登记队列", "warning", result.warning)
        return [result.warning]
    _record_operation(
        paths,
        "写入监控登记队列",
        "success",
        f"合并完成={result.queued_count}; 批次={merged_archive_dir.name}",
    )
    return []


def _complete_delivery_restamp_with_warning(
    paths: ProjectPaths,
    *,
    delivery_batch_id: str,
    stamped_archive_dir: Path,
    failed_files: dict[str, str],
) -> list[str]:
    try:
        result = DeliveryBatchService(paths).complete_restamp_delivery(
            delivery_batch_id,
            stamped_archive_directory=stamped_archive_dir,
            failed_files=failed_files,
        )
    except (DeliveryBatchError, OSError) as exc:
        warning = f"盖章归档已完成，但交付批次回写失败：{exc}"
        _record_operation(paths, "回写交付批次", "warning", warning)
        return [warning]
    _record_operation(
        paths,
        "回写交付批次",
        "success" if result.failed_selection_count == 0 else "warning",
        (
            f"批次={delivery_batch_id}; 成功={result.delivered_selection_count}; "
            f"失败={result.failed_selection_count}; 复制={result.copied_file_count}"
        ),
    )
    return []


def _create_delivery_excel_with_warning(
    paths: ProjectPaths,
    *,
    batch_name: str,
    output_dir: Path,
    source_merged_dir: Path,
) -> list[str]:
    try:
        result = create_archive_delivery_excel(
            paths,
            batch_name=batch_name,
            output_dir=output_dir,
            source_merged_dir=source_merged_dir,
        )
    except Exception as exc:
        warning = f"归档和台账已完成，但本批次客户资料清单生成失败：{exc}"
        _record_operation(paths, "生成客户资料清单", "warning", warning)
        return [warning]
    _record_operation(
        paths,
        "生成客户资料清单",
        "success",
        f"批次={batch_name}; 记录={result.record_count}; 路径={result.path}",
    )
    return []


@router.get("/status", response_model=ProcessStatusResponse)
def get_process_status() -> ProcessStatusResponse:
    return _status_response(process_status_service.snapshot())


@router.get("/retry-failed/status", response_model=RetryFailedStatusResponse)
def get_retry_failed_status() -> RetryFailedStatusResponse:
    paths = _current_project_paths()
    try:
        pending = load_pending_stamp_retry(paths)
    except (OSError, ValueError) as exc:
        raise AppError(
            code="RETRY_STATUS_READ_FAILED",
            message=str(exc) or "无法读取盖章失败记录。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    if pending is None:
        return RetryFailedStatusResponse(
            pending=False,
            failure_count=0,
            stamp_name="",
            stamp_width_mm=None,
            files=[],
            failures=[],
        )
    return RetryFailedStatusResponse(
        pending=True,
        failure_count=len(pending.failures),
        stamp_name=pending.stamp_name,
        stamp_width_mm=pending.stamp_width_mm,
        files=[item.file_name for item in pending.failures],
        failures=[
            RetryFailureResponse(
                file_name=item.file_name,
                error=item.error,
                product_name=getattr(item, "product_name", "") or Path(item.file_name).stem,
                status=getattr(item, "status", "failed"),
                retry_count=item.retry_count,
                first_failed_at=item.first_failed_at,
                last_failed_at=item.last_failed_at,
            )
            for item in pending.failures
        ],
    )


@router.post("/merge", response_model=ProcessMergeResponse)
def merge_current_workspace_sources() -> ProcessMergeResponse:
    paths = _current_project_paths()
    task_id: str | None = None
    try:
        task_id = process_status_service.start(paths.root, operation="merge").task_id
        _record_operation(paths, "开始文件合并", "started")
        result = merge_workspace_sources(
            paths, on_progress=lambda event: _report_progress(event, task_id)
        )
        completion_message = (
            f"文件合并部分完成：成功 {result.merged_count} 个，失败 {result.failed_count} 个。"
            if result.failed_count
            else f"文件合并完成：成功 {result.merged_count} 个。"
        )
        process_status_service.finish(completion_message, task_id=task_id)
        _record_operation(
            paths,
            "文件合并",
            "warning" if result.failed_count else "success",
            f"成功={result.merged_count}; 失败={result.failed_count}; 报告={result.report_path}",
        )
    except ProcessAlreadyRunningError as exc:
        raise AppError(
            code="PROCESS_ALREADY_RUNNING",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except AppError:
        raise
    except (FileExistsError, OSError, ProcessError, RuntimeError, ValueError) as exc:
        process_status_service.fail(str(exc) or "文件合并未完成。", task_id=task_id)
        _record_operation(paths, "文件合并", "failed", str(exc))
        raise AppError(
            code="MERGE_FAILED",
            message=str(exc) or "文件合并未完成，请检查工作区资料。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    except Exception as exc:
        process_status_service.fail(str(exc) or "文件合并异常中断。", task_id=task_id)
        _record_operation(paths, "文件合并", "failed", str(exc))
        raise

    return _merge_response(result)


@router.post("/merge/retry-failed", response_model=ProcessMergeResponse)
def retry_failed_workspace_merge_products() -> ProcessMergeResponse:
    paths = _current_project_paths()
    task_id: str | None = None
    try:
        task_id = process_status_service.start(paths.root, operation="retry_merge").task_id
        _record_operation(paths, "重试合并失败产品", "started")
        result = retry_failed_workspace_merges(
            paths, on_progress=lambda event: _report_progress(event, task_id)
        )
        completion_message = (
            "合并失败产品重试完成："
            f"当前成功 {result.merged_count} 个，仍失败 {result.failed_count} 个。"
        )
        process_status_service.finish(completion_message, task_id=task_id)
        _record_operation(
            paths,
            "重试合并失败产品",
            "warning" if result.failed_count else "success",
            (
                f"当前成功={result.merged_count}; 仍失败={result.failed_count}; "
                f"报告={result.report_path}"
            ),
        )
    except ProcessAlreadyRunningError as exc:
        raise AppError(
            code="PROCESS_ALREADY_RUNNING",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except (FileExistsError, OSError, ProcessError, RuntimeError, ValueError) as exc:
        process_status_service.fail(str(exc) or "合并失败产品重试未完成。", task_id=task_id)
        _record_operation(paths, "重试合并失败产品", "failed", str(exc))
        raise AppError(
            code="MERGE_RETRY_FAILED",
            message=str(exc) or "合并失败产品重试未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    except Exception as exc:
        process_status_service.fail(str(exc) or "合并失败产品重试异常中断。", task_id=task_id)
        _record_operation(paths, "重试合并失败产品", "failed", str(exc))
        raise

    return _merge_response(result)


@router.get("/merge-result", response_model=CurrentMergeResultResponse)
def get_current_merge_result() -> CurrentMergeResultResponse:
    paths = _current_project_paths()
    merged_files = sorted(paths.merged_documents.glob("*.pdf"))
    if not merged_files:
        return CurrentMergeResultResponse(
            available=False,
            batch_name="",
            merged_count=0,
            failed_count=0,
            merged_directory=str(paths.merged_documents),
            report_path="",
            archived=False,
            merged_archive_dir="",
            next_actions=[],
        )

    try:
        current = load_current_merge_result(paths)
    except (OSError, ValueError):
        current = None
    state_matches = (
        current is not None
        and current.merged_directory.resolve() == paths.merged_documents.resolve()
        and current.merged_count == len(merged_files)
    )
    return CurrentMergeResultResponse(
        available=True,
        batch_name=current.batch_name if state_matches else "",
        merged_count=len(merged_files),
        failed_count=current.failed_count if state_matches else 0,
        merged_directory=str(paths.merged_documents),
        report_path=(
            str(current.report_path) if state_matches and current.report_path is not None else ""
        ),
        archived=current.archived if state_matches else False,
        merged_archive_dir=(
            str(current.merged_archive_dir)
            if state_matches and current.merged_archive_dir is not None
            else ""
        ),
        issues=(
            [ProcessMergeIssueResponse(**item) for item in current.issues]
            if state_matches
            else []
        ),
        next_actions=(
            ["archive_merged", "continue_stamping", "retry_failed_merge"]
            if state_matches and current.failed_count
            else ["archive_merged", "continue_stamping"]
        ),
    )


@router.post("/archive-merged", response_model=MergedArchiveResponse)
def archive_current_merged() -> MergedArchiveResponse:
    paths = _current_project_paths()
    task_id: str | None = None
    try:
        task_id = process_status_service.start(
            paths.root, operation="archive_merged", mode="merged"
        ).task_id
        _record_operation(paths, "直接归档合并完成", "started")
        result = archive_current_merged_outputs(paths)
        message = "合并完成文件已经归档。" if not result.already_archived else "该合并批次已归档。"
        process_status_service.finish(message, task_id=task_id)
        warnings = _update_monitor_with_warning(
            paths,
            merged_archive_dir=result.merged_archive_dir,
        )
        if not result.already_archived:
            warnings.extend(
                _sync_archives_with_warning(
                    paths,
                    batch_name=result.batch_name,
                    merged_archive_dir=result.merged_archive_dir,
                )
            )
        _record_operation(
            paths,
            "直接归档合并完成",
            "success",
            (
                f"批次={result.batch_name}; PDF={result.merged_count}; "
                f"已存在={result.already_archived}; 路径={result.merged_archive_dir}"
            ),
        )
    except ProcessAlreadyRunningError as exc:
        raise AppError(
            code="PROCESS_ALREADY_RUNNING",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except (FileExistsError, OSError, ProcessError, RuntimeError, ValueError) as exc:
        process_status_service.fail(
            str(exc) or "合并完成文件归档未完成。", task_id=task_id
        )
        _record_operation(paths, "直接归档合并完成", "failed", str(exc))
        raise AppError(
            code="MERGED_ARCHIVE_FAILED",
            message=str(exc) or "合并完成文件归档未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    except Exception as exc:
        process_status_service.fail(
            str(exc) or "合并完成文件归档异常中断。", task_id=task_id
        )
        _record_operation(paths, "直接归档合并完成", "failed", str(exc))
        raise

    return MergedArchiveResponse(
        batch_name=result.batch_name,
        merged_count=result.merged_count,
        merged_archive_dir=str(result.merged_archive_dir),
        already_archived=result.already_archived,
        warnings=warnings,
    )


@router.post("/run", response_model=ProcessRunResponse)
def run_process(request: ProcessRunRequest) -> ProcessRunResponse:
    paths = _current_project_paths()
    task_id: str | None = None
    try:
        stamp_png = resolve_stamp_png(
            paths,
            seal_id=request.seal_id,
            seal_version_id=request.seal_version_id,
        )
        assert_process_input_usable(paths, request.input_dir)
    except StampLibraryError as exc:
        raise AppError(
            code="STAMP_NOT_AVAILABLE",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except QualificationAccessError as exc:
        _record_operation(paths, "开始盖章和归档", "blocked", str(exc))
        raise AppError(
            code="QUALIFICATION_ISOLATED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    try:
        task_id = process_status_service.start(
            paths.root, operation="run", mode=request.mode
        ).task_id
        _record_operation(
            paths,
            "开始盖章和归档",
            "started",
            (f"批次=系统自动生成; 印章={stamp_png.name}; 尺寸={request.stamp_width_mm}mm"),
        )
        result = process_qualifications(
            paths,
            request.input_dir,
            stamp_png,
            mode=request.mode,
            stamp_width_mm=request.stamp_width_mm,
            on_progress=lambda event: _report_progress(event, task_id),
        )
        completion_status = _completion_status(result)
        finish_message = {
            "completed": "处理和归档完成。",
            "partial": f"处理部分完成，{result.failed_count} 个 PDF 需要重试。",
            "failed": f"本批次盖章失败，{result.failed_count} 个 PDF 需要重试。",
        }[completion_status]
        process_status_service.finish(finish_message, task_id=task_id)
        delivery_batch_id = getattr(result, "delivery_batch_id", None)
        failed_files = getattr(result, "failed_files", {})
        if delivery_batch_id:
            monitor_warnings: list[str] = []
            warnings = _complete_delivery_restamp_with_warning(
                paths,
                delivery_batch_id=delivery_batch_id,
                stamped_archive_dir=result.archive_dir,
                failed_files=failed_files,
            )
        else:
            monitor_warnings = _update_monitor_with_warning(
                paths,
                merged_archive_dir=result.merged_archive_dir,
                stamped_archive_dir=result.archive_dir,
            )
            warnings = list(monitor_warnings)
        merged_archive_for_sync = (
            result.merged_archive_dir
            if _is_current_local_merged_archive(paths, result.merged_archive_dir, result.batch_name)
            else None
        )
        warnings.extend(
            _sync_archives_with_warning(
                paths,
                batch_name=result.batch_name,
                merged_archive_dir=merged_archive_for_sync,
                stamped_archive_dir=result.archive_dir,
                stamp_name=stamp_png.stem,
            )
        )
        if not monitor_warnings and not delivery_batch_id:
            warnings.extend(
                _create_delivery_excel_with_warning(
                    paths,
                    batch_name=result.batch_name,
                    output_dir=result.archive_dir,
                    source_merged_dir=result.merged_archive_dir,
                )
            )
        elif monitor_warnings:
            warnings.append("有效期监控台账未更新成功，本批次客户资料清单未生成。")
        _record_operation(
            paths,
            "盖章和归档",
            {"completed": "success", "partial": "warning", "failed": "failed"}[completion_status],
            (
                f"成功={result.stamped_count}; 人工处理={result.failed_count}; "
                f"批次={result.batch_name}"
            ),
        )
    except ProcessAlreadyRunningError as exc:
        raise AppError(
            code="PROCESS_ALREADY_RUNNING",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except AppError as exc:
        process_status_service.fail(exc.message, task_id=task_id)
        raise
    except (FileExistsError, OSError, ProcessError, RuntimeError, ValueError) as exc:
        process_status_service.fail(str(exc) or "处理未完成。", task_id=task_id)
        _record_operation(paths, "盖章和归档", "failed", str(exc))
        raise AppError(
            code="PROCESS_FAILED",
            message=str(exc) or "处理未完成，请检查输入文件和当前工作区后重试。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    except Exception as exc:
        process_status_service.fail(str(exc) or "处理异常中断。", task_id=task_id)
        _record_operation(paths, "盖章和归档", "failed", str(exc))
        raise

    return ProcessRunResponse(
        mode=result.mode,
        batch_name=result.batch_name,
        merged_count=result.merged_count,
        stamped_count=result.stamped_count,
        failed_count=result.failed_count,
        report_path=str(result.report_path),
        archive_dir=str(result.archive_dir),
        archive_counts=result.archive_counts,
        merged_archive_dir=str(result.merged_archive_dir),
        report_archive_dir=str(result.report_archive_dir),
        completion_status=_completion_status(result),
        warnings=warnings,
        delivery_batch_id=getattr(result, "delivery_batch_id", None),
    )


@router.post("/retry-failed", response_model=ProcessRunResponse)
def retry_failed_process() -> ProcessRunResponse:
    paths = _current_project_paths()
    pending_before = None
    task_id: str | None = None
    try:
        task_id = process_status_service.start(
            paths.root, operation="retry_failed", mode="merged"
        ).task_id
        _record_operation(paths, "重试失败文件", "started")
        pending_before = load_pending_stamp_retry(paths)
        if pending_before is not None:
            for failure in pending_before.failures:
                _record_operation(
                    paths,
                    "重试单个失败文件",
                    "started",
                    f"文件={failure.file_name}; 上次原因={failure.error}",
                )
        result = retry_failed_qualifications(
            paths, on_progress=lambda event: _report_progress(event, task_id)
        )
        finish_message = (
            f"失败文件重试完成，仍有 {result.failed_count} 个 PDF 需要处理。"
            if result.failed_count
            else "失败文件重试完成。"
        )
        process_status_service.finish(finish_message, task_id=task_id)
        delivery_batch_id = getattr(result, "delivery_batch_id", None)
        failed_files = getattr(result, "failed_files", {})
        if delivery_batch_id:
            monitor_warnings = []
            warnings = _complete_delivery_restamp_with_warning(
                paths,
                delivery_batch_id=delivery_batch_id,
                stamped_archive_dir=result.archive_dir,
                failed_files=failed_files,
            )
        else:
            monitor_warnings = _update_monitor_with_warning(
                paths,
                merged_archive_dir=result.merged_archive_dir,
                stamped_archive_dir=result.archive_dir,
            )
            warnings = list(monitor_warnings)
        warnings.extend(
            _sync_archives_with_warning(
                paths,
                batch_name=result.batch_name,
                stamped_archive_dir=result.archive_dir,
                stamp_name=(pending_before.stamp_name if pending_before is not None else None),
            )
        )
        if not monitor_warnings and not delivery_batch_id:
            warnings.extend(
                _create_delivery_excel_with_warning(
                    paths,
                    batch_name=result.batch_name,
                    output_dir=result.archive_dir,
                    source_merged_dir=result.merged_archive_dir,
                )
            )
        elif monitor_warnings:
            warnings.append("有效期监控台账未更新成功，本批次客户资料清单未生成。")
        _record_operation(
            paths,
            "重试失败文件",
            "success" if result.failed_count == 0 else "warning",
            (
                f"成功={result.stamped_count}; 仍失败={result.failed_count}; "
                f"批次={result.batch_name}"
            ),
        )
        remaining = load_pending_stamp_retry(paths) if result.failed_count else None
        remaining_by_name = (
            {item.file_name: item for item in remaining.failures} if remaining is not None else {}
        )
        if pending_before is not None:
            for failure in pending_before.failures:
                current = remaining_by_name.get(failure.file_name)
                if current is None:
                    _record_operation(
                        paths,
                        "重试单个失败文件",
                        "success",
                        f"文件={failure.file_name}",
                    )
                else:
                    _record_operation(
                        paths,
                        "重试单个失败文件",
                        "warning",
                        (
                            f"文件={current.file_name}; 原因={current.error}; "
                            f"重试次数={current.retry_count}"
                        ),
                    )
    except ProcessAlreadyRunningError as exc:
        raise AppError(
            code="PROCESS_ALREADY_RUNNING",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    except AppError as exc:
        process_status_service.fail(exc.message, task_id=task_id)
        raise
    except (FileExistsError, OSError, ProcessError, RuntimeError, ValueError) as exc:
        process_status_service.fail(
            str(exc) or "失败文件重试未完成。", task_id=task_id
        )
        _record_operation(paths, "重试失败文件", "failed", str(exc))
        if pending_before is not None:
            for failure in pending_before.failures:
                _record_operation(
                    paths,
                    "重试单个失败文件",
                    "failed",
                    f"文件={failure.file_name}; 系统错误={exc}",
                )
        raise AppError(
            code="RETRY_FAILED",
            message=str(exc) or "失败文件重试未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    except Exception as exc:
        process_status_service.fail(
            str(exc) or "失败文件重试异常中断。", task_id=task_id
        )
        _record_operation(paths, "重试失败文件", "failed", str(exc))
        raise

    return ProcessRunResponse(
        mode=result.mode,
        batch_name=result.batch_name,
        merged_count=result.merged_count,
        stamped_count=result.stamped_count,
        failed_count=result.failed_count,
        report_path=str(result.report_path),
        archive_dir=str(result.archive_dir),
        archive_counts=result.archive_counts,
        merged_archive_dir=str(result.merged_archive_dir),
        report_archive_dir=str(result.report_archive_dir),
        completion_status=_completion_status(result),
        warnings=warnings,
        delivery_batch_id=getattr(result, "delivery_batch_id", None),
    )
