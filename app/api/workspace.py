from pathlib import Path

from fastapi import APIRouter, status
from pydantic import BaseModel, field_validator

from app.core.config import RuntimeSettings
from app.core.errors import AppError
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths, UnsafeProjectPath
from app.services.operation_log_service import operation_log_service
from app.services.process_status_service import process_status_service
from app.services.qualification_access_service import (
    QualificationAccessError,
    assert_qualification_paths_usable,
)
from app.services.workspace_cleanup_service import (
    WorkspaceCleanupError,
    clear_workspace,
    inspect_workspace_cleanup,
)
from app.services.workspace_import_service import (
    WorkspaceImportError,
    import_premerged_pdfs,
    import_selected_premerged_pdfs,
    import_source_directory,
)

router = APIRouter()


class WorkspaceInitializationRequest(BaseModel):
    root_path: Path

    @field_validator("root_path")
    @classmethod
    def root_path_must_be_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("项目根目录必须为绝对路径。")
        return value


class WorkspaceInitializationResponse(BaseModel):
    project_root: str
    directories: list[str]


class CurrentWorkspaceResponse(BaseModel):
    project_root: str


class WorkspaceImportRequest(BaseModel):
    source_path: Path

    @field_validator("source_path")
    @classmethod
    def source_path_must_be_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("导入来源必须为绝对路径。")
        return value


class WorkspaceImportFilesRequest(BaseModel):
    file_paths: list[Path]

    @field_validator("file_paths")
    @classmethod
    def file_paths_must_be_absolute(cls, value: list[Path]) -> list[Path]:
        if not value:
            raise ValueError("请至少选择一个文件。")
        normalized: list[Path] = []
        for item in value:
            if not item.is_absolute():
                raise ValueError("导入文件必须为绝对路径。")
            normalized.append(item)
        return normalized


class WorkspaceImportResponse(BaseModel):
    source_directory: str
    destination_directory: str
    product_count: int
    file_count: int
    using_workspace_files: bool = False
    source_type: str | None = None
    source_reference: str | None = None


class WorkspaceCleanupRequest(BaseModel):
    archive_dir: Path | None = None
    confirmed: bool

    @field_validator("archive_dir")
    @classmethod
    def archive_dir_must_be_absolute(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        if not value.is_absolute():
            raise ValueError("归档目录必须为绝对路径。")
        return value


class WorkspaceCleanupDirectoryResponse(BaseModel):
    name: str
    file_count: int
    byte_count: int


class WorkspaceCleanupPreviewResponse(BaseModel):
    directories: list[WorkspaceCleanupDirectoryResponse]
    total_files: int
    total_bytes: int


class WorkspaceCleanupResponse(BaseModel):
    removed_files: int
    removed_bytes: int


def local_settings_store() -> LocalSettingsStore:
    return LocalSettingsStore(RuntimeSettings().machine_config_path)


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
            status_code=status.HTTP_404_NOT_FOUND,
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


def _cleanup_preview_response(paths: ProjectPaths) -> WorkspaceCleanupPreviewResponse:
    preview = inspect_workspace_cleanup(paths)
    return WorkspaceCleanupPreviewResponse(
        directories=[
            WorkspaceCleanupDirectoryResponse(
                name=directory.name,
                file_count=directory.file_count,
                byte_count=directory.byte_count,
            )
            for directory in preview.directories
        ],
        total_files=preview.total_files,
        total_bytes=preview.total_bytes,
    )


@router.get("/current", response_model=CurrentWorkspaceResponse)
def current_workspace() -> CurrentWorkspaceResponse:
    return CurrentWorkspaceResponse(project_root=str(_current_project_paths().root))


@router.post(
    "/initialize",
    response_model=WorkspaceInitializationResponse,
    status_code=status.HTTP_201_CREATED,
)
def initialize_workspace(
    request: WorkspaceInitializationRequest,
) -> WorkspaceInitializationResponse:
    paths = ProjectPaths(request.root_path)
    try:
        directories = paths.initialize()
    except (FileExistsError, PermissionError, UnsafeProjectPath, OSError) as exc:
        raise AppError(
            code="WORKSPACE_PATH_ERROR",
            message="项目根目录不可用，请选择可写入的文件夹。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc

    try:
        local_settings_store().save_project_root(paths.root)
    except OSError as exc:
        raise AppError(
            code="SETTINGS_WRITE_ERROR",
            message="项目已创建，但无法保存本机设置，请检查磁盘权限后重试。",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        ) from exc

    _record_operation(paths, "初始化工作区", "success", f"工作区={paths.root}")
    return WorkspaceInitializationResponse(
        project_root=str(paths.root),
        directories=[str(directory) for directory in directories],
    )


@router.post("/import/source", response_model=WorkspaceImportResponse)
def import_source_documents(request: WorkspaceImportRequest) -> WorkspaceImportResponse:
    paths = _current_project_paths()
    try:
        result = import_source_directory(paths, request.source_path)
    except (OSError, UnsafeProjectPath, WorkspaceImportError) as exc:
        _record_operation(paths, "导入待合并资料", "failed", str(exc))
        raise AppError(
            code="WORKSPACE_IMPORT_FAILED",
            message=str(exc) or "待合并资料导入未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    _record_operation(
        paths,
        "导入待合并资料",
        "success",
        f"来源={request.source_path}; 产品={result.product_count}; 文件={result.file_count}",
    )
    return WorkspaceImportResponse(
        source_directory=str(result.source_directory),
        destination_directory=str(result.destination_directory),
        product_count=result.product_count,
        file_count=result.file_count,
    )


@router.post("/import/merged", response_model=WorkspaceImportResponse)
def import_merged_documents(request: WorkspaceImportRequest) -> WorkspaceImportResponse:
    paths = _current_project_paths()
    try:
        result = import_premerged_pdfs(paths, request.source_path)
    except (OSError, UnsafeProjectPath, WorkspaceImportError) as exc:
        _record_operation(paths, "导入已合并 PDF", "failed", str(exc))
        raise AppError(
            code="WORKSPACE_IMPORT_FAILED",
            message=str(exc) or "已合并 PDF 导入未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    _record_operation(
        paths,
        "导入已合并 PDF",
        "success",
        f"来源={request.source_path}; PDF={result.file_count}; 类型={result.source_type or '-'}",
    )
    return WorkspaceImportResponse(
        source_directory=str(result.source_directory),
        destination_directory=str(result.destination_directory),
        product_count=result.product_count,
        file_count=result.file_count,
        using_workspace_files=result.using_workspace_files,
        source_type=result.source_type,
        source_reference=str(result.source_reference) if result.source_reference else None,
    )


@router.post("/import/merged-files", response_model=WorkspaceImportResponse)
def import_merged_documents_from_files(
    request: WorkspaceImportFilesRequest,
) -> WorkspaceImportResponse:
    paths = _current_project_paths()
    try:
        assert_qualification_paths_usable(paths, request.file_paths)
    except QualificationAccessError as exc:
        _record_operation(paths, "导入搜索结果 PDF", "blocked", str(exc))
        raise AppError(
            code="QUALIFICATION_ISOLATED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    try:
        result = import_selected_premerged_pdfs(paths, request.file_paths)
    except (OSError, UnsafeProjectPath, WorkspaceImportError) as exc:
        _record_operation(paths, "导入搜索结果 PDF", "failed", str(exc))
        raise AppError(
            code="WORKSPACE_IMPORT_FAILED",
            message=str(exc) or "搜索结果 PDF 导入未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None
    _record_operation(
        paths,
        "导入搜索结果 PDF",
        "success",
        (
            f"文件={result.file_count}; 来源={result.source_directory}; "
            f"类型={result.source_type or '-'}"
        ),
    )
    return WorkspaceImportResponse(
        source_directory=str(result.source_directory),
        destination_directory=str(result.destination_directory),
        product_count=result.product_count,
        file_count=result.file_count,
        using_workspace_files=result.using_workspace_files,
        source_type=result.source_type,
        source_reference=str(result.source_reference) if result.source_reference else None,
    )


@router.get("/cleanup/preview", response_model=WorkspaceCleanupPreviewResponse)
def workspace_cleanup_preview() -> WorkspaceCleanupPreviewResponse:
    try:
        return _cleanup_preview_response(_current_project_paths())
    except WorkspaceCleanupError as exc:
        raise AppError(
            code="WORKSPACE_CLEANUP_FAILED",
            message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None


@router.post("/cleanup", response_model=WorkspaceCleanupResponse)
def cleanup_workspace(request: WorkspaceCleanupRequest) -> WorkspaceCleanupResponse:
    if not request.confirmed:
        raise AppError(
            code="WORKSPACE_CLEANUP_CONFIRMATION_REQUIRED",
            message="请确认后再清空工作区。",
            status_code=status.HTTP_409_CONFLICT,
        )

    if process_status_service.snapshot().running:
        raise AppError(
            code="WORKSPACE_PROCESS_RUNNING",
            message="当前任务仍在运行，完成后才能清空工作区。",
            status_code=status.HTTP_409_CONFLICT,
        )

    paths = _current_project_paths()
    try:
        result = clear_workspace(paths, archive_dir=request.archive_dir)
    except (OSError, UnsafeProjectPath, WorkspaceCleanupError) as exc:
        _record_operation(paths, "清空工作区", "failed", str(exc))
        raise AppError(
            code="WORKSPACE_CLEANUP_FAILED",
            message=str(exc) or "工作区清空未完成。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from None

    _record_operation(
        paths,
        "清空工作区",
        "success",
        f"文件={result.removed_files}; 字节={result.removed_bytes}",
    )
    return WorkspaceCleanupResponse(
        removed_files=result.removed_files,
        removed_bytes=result.removed_bytes,
    )
