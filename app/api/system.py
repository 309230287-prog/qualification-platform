from datetime import datetime
from io import BytesIO
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.native_tools import open_local_path
from app.core.paths import ProjectPaths
from app.core.version import APP_VERSION
from app.services.native_picker_service import (
    NativePickerError,
    PickerBusyError,
    native_picker_service,
)
from app.services.operation_log_service import operation_log_service
from app.services.stamp_library_service import (
    StampLibraryError,
    StampLibraryItem,
    delete_stamp,
    import_stamp_png,
    list_stamp_pngs,
    resolve_stamp_png,
    stamp_library_path,
)
from app.services.stamp_service import load_visible_stamp_image

router = APIRouter()


class PathSelectionResponse(BaseModel):
    selected: str | None


class OperationLogRequest(BaseModel):
    action: str = Field(min_length=1, max_length=120)
    outcome: str = Field(default="clicked", max_length=40)
    detail: str = Field(default="", max_length=1000)


class OperationLogResponse(BaseModel):
    path: str
    content: str


class OpenPathRequest(BaseModel):
    path: str = Field(min_length=1)


class OpenPathResponse(BaseModel):
    path: str
    opened: bool


class StampImportRequest(BaseModel):
    source_path: Path


class StampItemResponse(BaseModel):
    seal_id: str
    seal_version_id: str
    name: str
    filename: str
    path: str
    sha256: str
    status: str
    archive_batch_count: int
    usage_count: int
    last_used_at: str | None


class StampLibraryResponse(BaseModel):
    library_path: str
    total: int
    items: list[StampItemResponse]


def _current_workspace_root() -> Path:
    try:
        project_root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        project_root = None
    if project_root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未初始化工作区，请先完成初始化设置。",
            status_code=409,
        )
    return project_root


def _stamp_item_response(item: StampLibraryItem) -> StampItemResponse:
    return StampItemResponse(
        seal_id=item.seal_id,
        seal_version_id=item.seal_version_id,
        name=item.name,
        filename=item.filename,
        path=str(item.path),
        sha256=item.sha256,
        status=item.status,
        archive_batch_count=item.archive_batch_count,
        usage_count=item.usage_count,
        last_used_at=item.last_used_at,
    )


def _stamp_library_response(paths: ProjectPaths) -> StampLibraryResponse:
    items = list_stamp_pngs(paths)
    return StampLibraryResponse(
        library_path=str(stamp_library_path(paths)),
        total=len(items),
        items=[_stamp_item_response(item) for item in items],
    )


@router.post("/operation-log", response_model=OperationLogResponse)
def append_operation_log(request: OperationLogRequest) -> OperationLogResponse:
    workspace_root = _current_workspace_root()
    log_path = operation_log_service.append(
        workspace_root,
        action=request.action,
        outcome=request.outcome,
        detail=request.detail,
    )
    _, content = operation_log_service.read(workspace_root)
    return OperationLogResponse(path=str(log_path), content=content)


@router.get("/operation-log", response_model=OperationLogResponse)
def get_operation_log() -> OperationLogResponse:
    workspace_root = _current_workspace_root()
    log_path, content = operation_log_service.read(workspace_root)
    return OperationLogResponse(path=str(log_path), content=content)


@router.get("/operation-log/download")
def download_operation_log() -> Response:
    workspace_root = _current_workspace_root()
    _, content = operation_log_service.read(workspace_root)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="operation-log-{timestamp}.log"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/open-path", response_model=OpenPathResponse)
def open_path(request: OpenPathRequest) -> OpenPathResponse:
    target = Path(request.path)
    if not target.is_absolute():
        raise AppError(
            code="INVALID_OPEN_PATH",
            message="只能打开本机绝对路径。",
            status_code=400,
        )
    if not target.exists():
        raise AppError(
            code="OPEN_PATH_NOT_FOUND",
            message="要打开的路径不存在。",
            status_code=404,
        )
    open_local_path(target)
    return OpenPathResponse(path=str(target), opened=True)


@router.get("/stamps", response_model=StampLibraryResponse)
def get_stamp_library() -> StampLibraryResponse:
    paths = ProjectPaths(_current_workspace_root())
    paths.initialize()
    return _stamp_library_response(paths)


@router.post("/stamps/import", response_model=StampItemResponse)
def upload_stamp_to_library(request: StampImportRequest) -> StampItemResponse:
    paths = ProjectPaths(_current_workspace_root())
    paths.initialize()
    try:
        item = import_stamp_png(paths, request.source_path)
    except StampLibraryError as exc:
        raise AppError(
            code="STAMP_IMPORT_FAILED",
            message=str(exc),
            status_code=400,
        ) from exc
    operation_log_service.append(
        paths.root,
        action="上传新印章",
        outcome="success",
        detail=f"来源={request.source_path}; 入库={item.path}",
    )
    return _stamp_item_response(item)


@router.get("/stamps/{seal_id}/preview")
def preview_library_stamp(seal_id: str, seal_version_id: str | None = None) -> Response:
    paths = ProjectPaths(_current_workspace_root())
    paths.initialize()
    try:
        stamp_png = resolve_stamp_png(
            paths, seal_id=seal_id, seal_version_id=seal_version_id
        )
        visible_stamp = load_visible_stamp_image(stamp_png)
    except (OSError, ValueError, StampLibraryError) as exc:
        raise AppError(
            code="STAMP_PREVIEW_FAILED",
            message=str(exc) or "电子章预览失败。",
            status_code=400,
        ) from None
    output = BytesIO()
    visible_stamp.save(output, format="PNG")
    return Response(
        content=output.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/stamps/{seal_id}", response_model=StampItemResponse)
def remove_stamp_from_library(seal_id: str, operator: str) -> StampItemResponse:
    paths = ProjectPaths(_current_workspace_root())
    paths.initialize()
    try:
        item = delete_stamp(paths, seal_id=seal_id, operator=operator)
    except StampLibraryError as exc:
        raise AppError(
            code="STAMP_DELETE_FAILED",
            message=str(exc),
            status_code=409,
        ) from None
    operation_log_service.append(
        paths.root,
        action="删除印章",
        outcome="success",
        detail=f"seal_id={seal_id}; 历史文件={item.path}; 操作人={operator}",
    )
    return _stamp_item_response(item)


@router.post("/stamps/open-library", response_model=OpenPathResponse)
def open_stamp_library() -> OpenPathResponse:
    paths = ProjectPaths(_current_workspace_root())
    directory = stamp_library_path(paths)
    open_local_path(directory)
    return OpenPathResponse(path=str(directory), opened=True)


@router.get("/version")
def version() -> dict[str, str]:
    return {"version": APP_VERSION}


@router.get("/png-preview")
def png_preview(path: str) -> Response:
    stamp_png = Path(path)
    if not stamp_png.is_absolute() or stamp_png.suffix.lower() != ".png":
        raise AppError(
            code="INVALID_PNG_PREVIEW",
            message="只能预览本机绝对路径下的 PNG 印章文件。",
            status_code=400,
        )
    if not stamp_png.is_file():
        raise AppError(
            code="PNG_PREVIEW_NOT_FOUND",
            message="选择的电子章 PNG 文件不存在。",
            status_code=404,
        )

    try:
        visible_stamp = load_visible_stamp_image(stamp_png)
    except (OSError, ValueError) as exc:
        raise AppError(
            code="INVALID_PNG_PREVIEW",
            message="选择的电子章 PNG 无法读取或没有可见内容。",
            status_code=400,
        ) from exc

    output = BytesIO()
    visible_stamp.save(output, format="PNG")
    return Response(
        content=output.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


def _picker_response(selector) -> PathSelectionResponse:
    try:
        selected = selector()
    except PickerBusyError as exc:
        raise AppError(
            code="FILE_PICKER_BUSY",
            message=str(exc),
            status_code=409,
        ) from None
    except NativePickerError as exc:
        raise AppError(
            code="FILE_PICKER_FAILED",
            message=str(exc),
            status_code=500,
        ) from None
    return PathSelectionResponse(selected=str(selected) if selected else None)


@router.post("/select-directory", response_model=PathSelectionResponse)
def pick_directory() -> PathSelectionResponse:
    return _picker_response(select_directory)


@router.post("/select-png", response_model=PathSelectionResponse)
def pick_png_file() -> PathSelectionResponse:
    return _picker_response(select_png_file)


def select_directory() -> Path | None:
    return native_picker_service.select_directory()


def select_png_file() -> Path | None:
    return native_picker_service.select_png_file()
