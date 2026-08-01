from __future__ import annotations

from threading import Thread
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.services.catalog_export_service import (
    CatalogExportError,
    create_catalog_export,
    remove_catalog_export,
)
from app.services.catalog_index_service import catalog_database_path, rebuild_catalog
from app.services.catalog_repository import CatalogRepository
from app.services.catalog_search_service import search_catalog_documents
from app.services.catalog_status_service import CatalogTaskStatus, catalog_status_service
from app.services.data_scope_service import DataScopeError, ResolvedDataScope, resolve_data_scope
from app.services.official_ledger_query_service import (
    OfficialLedgerCatalogRepository,
    resolve_formal_data_source_mode,
)
from app.services.operation_log_service import operation_log_service
from app.services.qualification_access_service import (
    QualificationAccessError,
    assert_qualification_paths_usable,
)
from app.services.remote_ledger_query_service import RemoteLedgerCatalogRepository

router = APIRouter()


class CatalogTaskResponse(BaseModel):
    task_id: str
    running: bool
    state: str
    stage: str
    completed: int
    total: int
    percent: int
    message: str
    started_at: str | None = None
    updated_at: str | None = None


class CatalogStatusResponse(BaseModel):
    repository_scope: str = "local"
    repository_names: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    offline: bool = False
    available: bool
    state: str
    document_count: int
    merged_count: int
    stamped_count: int
    product_count: int
    last_indexed_at: str | None = None
    stamp_names: list[str] = Field(default_factory=list)
    task: CatalogTaskResponse | None = None


class CatalogRebuildAcceptedResponse(BaseModel):
    task_id: str


class CatalogSearchRequest(BaseModel):
    repository_scope: str | None = None
    source_type: Literal["merged", "stamped"]
    stamp_name: str | None = None
    queries: list[str] = Field(default_factory=list)


class CatalogExportRequest(BaseModel):
    repository_scope: str | None = None
    document_ids: list[int | str] = Field(min_length=1, max_length=1000)


class CatalogSearchCandidateResponse(BaseModel):
    document_id: int | str
    display_name: str
    file_name: str
    source_type: Literal["merged", "stamped"]
    stamp_name: str | None = None
    batch_name: str
    file_path: str
    score: int
    status: str
    isolation_state: str
    selectable: bool
    restriction_message: str
    expiry_date: str | None = None
    certificate_type: str | None = None
    repository_ids: list[str] = Field(default_factory=list)


class CatalogSearchResultResponse(BaseModel):
    query: str
    normalized_query: str
    candidate_count: int
    candidates: list[CatalogSearchCandidateResponse]


class CatalogSearchResponse(BaseModel):
    repository_scope: str = "local"
    repository_names: list[str] = Field(default_factory=list)
    last_synced_at: str | None = None
    offline: bool = False
    source_type: Literal["merged", "stamped"]
    stamp_name: str | None = None
    query_count: int
    matched_query_count: int
    missing_queries: list[str] = Field(default_factory=list)
    results: list[CatalogSearchResultResponse] = Field(default_factory=list)


def _current_project_paths() -> ProjectPaths:
    try:
        project_root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        project_root = None
    if project_root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化，请先选择项目根目录。",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ProjectPaths(project_root)


def _task_response(task: CatalogTaskStatus | None) -> CatalogTaskResponse | None:
    if task is None:
        return None
    return CatalogTaskResponse(**task.__dict__)


def _resolve_scope(paths: ProjectPaths, requested_scope: str | None = None) -> ResolvedDataScope:
    selected_scope = requested_scope
    if selected_scope is None:
        machine_scope = local_settings_store().load().active_repository
        selected_scope = None if machine_scope == "local" else machine_scope
    try:
        return resolve_data_scope(paths, selected_scope)
    except (DataScopeError, ValueError) as exc:
        raise AppError(
            code="REPOSITORY_SCOPE_UNAVAILABLE",
            message=str(exc),
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from None


def _catalog_repository(paths: ProjectPaths, scope: ResolvedDataScope):
    if scope.mode == "standalone":
        if resolve_formal_data_source_mode(paths) == "shadow_official":
            return OfficialLedgerCatalogRepository(paths)
        return CatalogRepository(catalog_database_path(paths))
    return RemoteLedgerCatalogRepository(scope)


def _summary_response(paths: ProjectPaths) -> CatalogStatusResponse:
    scope = _resolve_scope(paths)
    repository = _catalog_repository(paths, scope)
    if scope.mode == "standalone":
        summary = repository.summary()
        values = dict(
            available=summary.available,
            state=summary.state,
            document_count=summary.document_count,
            merged_count=summary.merged_count,
            stamped_count=summary.stamped_count,
            product_count=summary.product_count,
            last_indexed_at=summary.last_indexed_at,
            stamp_names=summary.stamp_names,
        )
    else:
        documents = repository.list_documents("merged") + repository.list_documents("stamped")
        values = dict(
            available=bool(documents),
            state="ready" if documents else "empty",
            document_count=len(documents),
            merged_count=sum(item.source_type == "merged" for item in documents),
            stamped_count=sum(item.source_type == "stamped" for item in documents),
            product_count=len({item.normalized_name for item in documents}),
            last_indexed_at=scope.synced_at,
            stamp_names=repository.list_stamp_names(),
        )
    return CatalogStatusResponse(
        repository_scope=scope.effective_scope,
        repository_names=[item.display_name for item in scope.repositories],
        last_synced_at=scope.synced_at,
        offline=scope.offline,
        **values,
        task=_task_response(catalog_status_service.latest()),
    )


@router.get("/status", response_model=CatalogStatusResponse)
def catalog_status() -> CatalogStatusResponse:
    return _summary_response(_current_project_paths())


@router.post(
    "/rebuild", response_model=CatalogRebuildAcceptedResponse, status_code=status.HTTP_202_ACCEPTED
)
def catalog_rebuild() -> CatalogRebuildAcceptedResponse:
    paths = _current_project_paths()
    task_id = uuid4().hex
    catalog_status_service.start(task_id, 0)

    def worker() -> None:
        try:
            operation_log_service.append(
                paths.root,
                action="更新资质库索引",
                outcome="started",
                detail=f"task_id={task_id}",
            )
            rebuild_catalog(paths, task_id)
            operation_log_service.append(
                paths.root,
                action="更新资质库索引",
                outcome="success",
                detail=f"task_id={task_id}",
            )
        except Exception as exc:
            catalog_status_service.fail(task_id, str(exc) or "资质库索引更新失败。")
            try:
                operation_log_service.append(
                    paths.root,
                    action="更新资质库索引",
                    outcome="failed",
                    detail=f"task_id={task_id}; error={exc}",
                )
            except OSError:
                pass

    Thread(target=worker, daemon=True).start()
    return CatalogRebuildAcceptedResponse(task_id=task_id)


@router.get("/tasks/{task_id}", response_model=CatalogTaskResponse)
def catalog_task(task_id: str) -> CatalogTaskResponse:
    task = catalog_status_service.get(task_id)
    if task is None:
        raise AppError(
            code="CATALOG_TASK_NOT_FOUND",
            message="没有找到对应的资质库任务。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return CatalogTaskResponse(**task.__dict__)


@router.post("/search", response_model=CatalogSearchResponse)
def catalog_search(request: CatalogSearchRequest) -> CatalogSearchResponse:
    paths = _current_project_paths()
    scope = _resolve_scope(paths, request.repository_scope)
    repository = _catalog_repository(paths, scope)
    if scope.mode == "standalone" and not repository.summary().available:
        raise AppError(
            code="CATALOG_NOT_READY",
            message="请先更新资质库索引后再搜索。",
            status_code=status.HTTP_409_CONFLICT,
        )

    payload = search_catalog_documents(
        repository,
        paths=paths,
        source_type=request.source_type,
        stamp_name=request.stamp_name,
        queries=request.queries,
    )
    payload.update(
        {
            "repository_scope": scope.effective_scope,
            "repository_names": [item.display_name for item in scope.repositories],
            "last_synced_at": scope.synced_at,
            "offline": scope.offline,
        }
    )
    return CatalogSearchResponse(**payload)


@router.post("/export", response_class=FileResponse)
def catalog_export(request: CatalogExportRequest) -> FileResponse:
    paths = _current_project_paths()
    scope = _resolve_scope(paths, request.repository_scope)
    repository = _catalog_repository(paths, scope)
    requested_ids = list(dict.fromkeys(request.document_ids))
    documents = repository.get_documents_by_ids(requested_ids)
    found_ids = {document.document_id for document in documents}
    missing_ids = [document_id for document_id in requested_ids if document_id not in found_ids]
    if missing_ids:
        raise AppError(
            code="CATALOG_DOCUMENT_NOT_FOUND",
            message="部分已选资质不在当前索引中，请更新索引后重新选择。",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    try:
        assert_qualification_paths_usable(paths, [document.file_path for document in documents])
    except QualificationAccessError as exc:
        raise AppError(
            code="QUALIFICATION_ISOLATED",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None

    try:
        export = create_catalog_export(
            paths,
            documents,
            allowed_archive_roots=tuple(item.archive_root for item in scope.repositories),
        )
    except CatalogExportError as exc:
        raise AppError(code=exc.code, message=exc.message, status_code=exc.status_code) from exc

    operation_log_service.append(
        paths.root,
        action="导出已选资质",
        outcome="success",
        detail=f"file_count={export.file_count}; archive={export.download_name}",
    )
    return FileResponse(
        export.path,
        media_type="application/zip",
        filename=export.download_name,
        background=BackgroundTask(remove_catalog_export, export.path),
    )
