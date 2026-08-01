from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.workspace import local_settings_store
from app.core.errors import AppError
from app.core.paths import ProjectPaths
from app.services.delivery_batch_service import (
    DeliveryBatch,
    DeliveryBatchError,
    DeliveryBatchService,
)
from app.services.delivery_excel_import_service import (
    DeliveryExcelImportError,
    parse_delivery_excel,
)
from app.services.delivery_package_service import (
    DeliveryPackageError,
    generate_delivery_package,
    get_delivery_package_preview,
    regenerate_delivery_artifact,
    save_delivery_field_overrides,
    save_formal_delivery_field_correction,
)
from app.services.operation_log_service import operation_log_service

router = APIRouter()


class DeliveryRequestItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    request_item_id: str
    batch_id: str
    original_name: str
    normalized_search_text: str
    brand: str | None = None
    specification: str | None = None
    source_row_number: int | None = None
    request_order: int
    match_status: str
    created_at: str


class DeliverySelectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    selection_id: str
    batch_id: str
    request_item_id: str
    product_id: str
    document_id: str
    document_version_id: str
    merged_document_version_id: str
    archive_name: str
    source_type: str
    processing_route: str
    archive_batch_name: str
    stamp_name: str | None = None
    archive_file_path: str
    status: str
    failure_reason: str | None = None
    created_at: str


class DeliveryNotDeliveredResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    not_delivered_id: str
    batch_id: str
    request_item_id: str | None = None
    original_name: str
    category: str
    reason: str
    archive_name: str | None = None
    file_path: str | None = None
    created_at: str


class DeliveryBatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    batch_id: str
    display_name: str
    status: str
    output_directory: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None
    request_items: list[DeliveryRequestItemResponse] = Field(default_factory=list)
    selections: list[DeliverySelectionResponse] = Field(default_factory=list)
    not_delivered_items: list[DeliveryNotDeliveredResponse] = Field(default_factory=list)


class CreateDeliveryBatchRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)


class UpdateDeliveryBatchRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    output_directory: str | None = Field(default=None, max_length=1000)


class RegenerateDeliveryArtifactRequest(BaseModel):
    artifact: Literal["excel", "txt", "zip", "all"]


class AddDeliveryItem(BaseModel):
    original_name: str = Field(min_length=1, max_length=300)
    brand: str | None = Field(default=None, max_length=200)
    specification: str | None = Field(default=None, max_length=200)
    source_row_number: int | None = Field(default=None, ge=1)


class AddDeliveryItemsRequest(BaseModel):
    items: list[AddDeliveryItem] = Field(min_length=1, max_length=2000)


class DeliverySearchRequest(BaseModel):
    request_item_ids: list[str] = Field(min_length=1, max_length=2000)
    source_type: Literal["merged", "stamped"]
    stamp_name: str | None = Field(default=None, max_length=200)


class DeliverySelectionRequest(BaseModel):
    request_item_id: str
    catalog_document_id: int
    source_type: Literal["merged", "stamped"]
    file_path: str | None = Field(default=None, max_length=2000)
    file_name: str | None = Field(default=None, max_length=300)
    display_name: str | None = Field(default=None, max_length=300)
    batch_name: str | None = Field(default=None, max_length=300)
    stamp_name: str | None = Field(default=None, max_length=200)


class PrepareDirectDeliveryRequest(BaseModel):
    retry_failed_only: bool = False


class DirectDeliveryResponse(BaseModel):
    batch_id: str
    output_directory: str
    pdf_directory: str
    delivered_selection_count: int
    copied_file_count: int
    failed_selection_count: int


class RestampHandoffResponse(BaseModel):
    batch_id: str
    destination_directory: str
    file_count: int
    failed_selection_count: int


class GenerateDeliveryPackageRequest(BaseModel):
    confirm_partial: bool = False
    confirm_incomplete_fields: bool = False


class DeliveryFieldOverride(BaseModel):
    selection_id: str = Field(min_length=1, max_length=100)
    field_name: str = Field(min_length=1, max_length=100)
    value: str = Field(default="", max_length=500)


class SaveDeliveryFieldOverridesRequest(BaseModel):
    updates: list[DeliveryFieldOverride] = Field(min_length=1, max_length=2000)
    operator: str = Field(default="本机用户", max_length=100)


class SaveFormalDeliveryFieldCorrectionRequest(BaseModel):
    selection_id: str = Field(min_length=1, max_length=100)
    field_name: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=500)
    reviewer: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)


class DeliveryPackageResponse(BaseModel):
    batch_id: str
    output_directory: str
    pdf_directory: str
    excel_path: str
    txt_path: str
    zip_path: str
    pdf_count: int
    excel_row_count: int
    not_delivered_count: int
    snapshot_version: int
    status: str


def _paths() -> ProjectPaths:
    try:
        root = local_settings_store().load_project_root()
    except (OSError, ValueError):
        root = None
    if root is None:
        raise AppError(
            code="WORKSPACE_NOT_INITIALIZED",
            message="尚未完成项目初始化。",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ProjectPaths(root)


def _service() -> tuple[ProjectPaths, DeliveryBatchService]:
    paths = _paths()
    return paths, DeliveryBatchService(paths)


def _handle_error(exc: DeliveryBatchError) -> AppError:
    return AppError(
        code="DELIVERY_BATCH_ERROR",
        message=str(exc),
        status_code=status.HTTP_409_CONFLICT,
    )


def _batch_response(batch: DeliveryBatch) -> DeliveryBatchResponse:
    return DeliveryBatchResponse.model_validate(batch)


@router.post("/batches", response_model=DeliveryBatchResponse, status_code=201)
def create_delivery_batch(request: CreateDeliveryBatchRequest) -> DeliveryBatchResponse:
    paths, service = _service()
    batch = service.create_batch(request.display_name)
    operation_log_service.append(
        paths.root,
        action="创建交付批次",
        outcome="success",
        detail=f"batch_id={batch.batch_id}; name={batch.display_name}",
    )
    return _batch_response(batch)


@router.get("/batches", response_model=list[DeliveryBatchResponse])
def list_delivery_batches() -> list[DeliveryBatchResponse]:
    _, service = _service()
    return [_batch_response(batch) for batch in service.list_batches()]


@router.get("/batches/{batch_id}", response_model=DeliveryBatchResponse)
def get_delivery_batch(batch_id: str) -> DeliveryBatchResponse:
    _, service = _service()
    batch = service.get_batch(batch_id)
    if batch is None:
        raise AppError(
            code="DELIVERY_BATCH_NOT_FOUND",
            message="没有找到交付批次。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return _batch_response(batch)


@router.patch("/batches/{batch_id}", response_model=DeliveryBatchResponse)
def update_delivery_batch(
    batch_id: str, request: UpdateDeliveryBatchRequest
) -> DeliveryBatchResponse:
    paths, service = _service()
    try:
        batch = service.update_batch(
            batch_id,
            display_name=request.display_name,
            output_directory=(
                Path(request.output_directory) if request.output_directory else None
            ),
        )
    except DeliveryBatchError as exc:
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="修改交付批次",
        outcome="success",
        detail=(
            f"batch_id={batch_id}; name={batch.display_name}; "
            f"output={batch.output_directory or ''}"
        ),
    )
    return _batch_response(batch)


@router.post("/batches/{batch_id}/cancel", response_model=DeliveryBatchResponse)
def cancel_delivery_batch(batch_id: str) -> DeliveryBatchResponse:
    paths, service = _service()
    try:
        batch = service.cancel_batch(batch_id)
    except DeliveryBatchError as exc:
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="取消交付批次",
        outcome="success",
        detail=f"batch_id={batch_id}; files_preserved=true",
    )
    return _batch_response(batch)


@router.get("/batches/{batch_id}/snapshots")
def list_delivery_snapshots(batch_id: str) -> list[dict[str, object]]:
    _, service = _service()
    if service.get_batch(batch_id) is None:
        raise AppError(
            code="DELIVERY_BATCH_NOT_FOUND",
            message="没有找到交付批次。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    with service.ledger.connect() as connection:
        rows = connection.execute(
            "SELECT snapshot_id,snapshot_version,payload_json,created_at "
            "FROM delivery_snapshots WHERE batch_id=? "
            "ORDER BY snapshot_version DESC",
            (batch_id,),
        ).fetchall()
    return [
        {
            "snapshot_id": str(row["snapshot_id"]),
            "snapshot_version": int(row["snapshot_version"]),
            "created_at": str(row["created_at"]),
            "payload": json.loads(str(row["payload_json"])),
        }
        for row in rows
    ]


@router.post("/batches/{batch_id}/package/regenerate")
def regenerate_delivery_package_artifact(
    batch_id: str, request: RegenerateDeliveryArtifactRequest
) -> dict[str, str]:
    paths, _ = _service()
    try:
        result = regenerate_delivery_artifact(
            paths, batch_id=batch_id, artifact=request.artifact
        )
    except DeliveryPackageError as exc:
        raise AppError(
            code="DELIVERY_PACKAGE_ERROR",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="重新生成交付文件",
        outcome="success",
        detail=f"batch_id={batch_id}; artifact={request.artifact}; path={result}",
    )
    return {"artifact": request.artifact, "path": str(result)}


@router.post("/batches/{batch_id}/items", response_model=list[DeliveryRequestItemResponse])
def add_delivery_items(
    batch_id: str, request: AddDeliveryItemsRequest
) -> list[DeliveryRequestItemResponse]:
    paths, service = _service()
    try:
        items = service.add_request_items(
            batch_id, [item.model_dump() for item in request.items]
        )
    except DeliveryBatchError as exc:
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="添加交付商品",
        outcome="success",
        detail=f"batch_id={batch_id}; count={len(items)}",
    )
    return [DeliveryRequestItemResponse.model_validate(item) for item in items]


@router.post(
    "/batches/{batch_id}/items/import-excel",
    response_model=list[DeliveryRequestItemResponse],
)
async def import_delivery_items_from_excel(
    batch_id: str, request: Request
) -> list[DeliveryRequestItemResponse]:
    paths, service = _service()
    content = await request.body()
    if len(content) > 20 * 1024 * 1024:
        raise AppError(
            code="DELIVERY_EXCEL_TOO_LARGE",
            message="Excel 文件不能超过 20MB。",
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
    try:
        payloads = parse_delivery_excel(content)
        items = service.add_request_items(batch_id, payloads)
    except (DeliveryExcelImportError, DeliveryBatchError) as exc:
        raise _handle_error(DeliveryBatchError(str(exc))) from None
    operation_log_service.append(
        paths.root,
        action="导入交付商品Excel",
        outcome="success",
        detail=f"batch_id={batch_id}; count={len(items)}",
    )
    return [DeliveryRequestItemResponse.model_validate(item) for item in items]


@router.post("/batches/{batch_id}/search")
def search_delivery_items(batch_id: str, request: DeliverySearchRequest) -> dict[str, object]:
    paths, service = _service()
    try:
        results = service.search_request_items(
            batch_id,
            request_item_ids=request.request_item_ids,
            source_type=request.source_type,
            stamp_name=request.stamp_name,
        )
    except DeliveryBatchError as exc:
        operation_log_service.append(
            paths.root,
            action="搜索交付资质",
            outcome="failed",
            detail=f"batch_id={batch_id}; source={request.source_type}; reason={exc}",
        )
        raise _handle_error(exc) from None
    matched_count = sum(int(item["candidate_count"]) > 0 for item in results)
    operation_log_service.append(
        paths.root,
        action="搜索交付资质",
        outcome="success" if matched_count == len(results) else "warning",
        detail=(
            f"batch_id={batch_id}; source={request.source_type}; "
            f"requested={len(results)}; matched={matched_count}; "
            f"missing={len(results) - matched_count}"
        ),
    )
    return {"batch_id": batch_id, "source_type": request.source_type, "results": results}


@router.get("/batches/{batch_id}/package/preview")
def preview_delivery_package(batch_id: str) -> dict[str, object]:
    paths, _ = _service()
    try:
        return get_delivery_package_preview(paths, batch_id=batch_id)
    except DeliveryPackageError as exc:
        raise AppError(
            code="DELIVERY_PACKAGE_ERROR",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None


@router.put("/batches/{batch_id}/package/overrides")
def update_delivery_package_overrides(
    batch_id: str, request: SaveDeliveryFieldOverridesRequest
) -> dict[str, object]:
    paths, _ = _service()
    try:
        result = save_delivery_field_overrides(
            paths,
            batch_id=batch_id,
            updates=[item.model_dump() for item in request.updates],
            operator=request.operator,
        )
    except DeliveryPackageError as exc:
        operation_log_service.append(
            paths.root,
            action="保存交付清单临时修正",
            outcome="failed",
            detail=f"batch_id={batch_id}; reason={exc}",
        )
        raise AppError(
            code="DELIVERY_PACKAGE_ERROR",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="保存交付清单临时修正",
        outcome="success",
        detail=(
            f"batch_id={batch_id}; count={len(request.updates)}; "
            f"operator={request.operator}"
        ),
    )
    return result


@router.post("/batches/{batch_id}/package/formal-correction")
def correct_formal_delivery_field(
    batch_id: str, request: SaveFormalDeliveryFieldCorrectionRequest
) -> dict[str, object]:
    paths, _ = _service()
    try:
        result = save_formal_delivery_field_correction(
            paths,
            batch_id=batch_id,
            selection_id=request.selection_id,
            field_name=request.field_name,
            value=request.value,
            reviewer=request.reviewer,
            reason=request.reason,
        )
    except DeliveryPackageError as exc:
        operation_log_service.append(
            paths.root,
            action="正式修正交付字段",
            outcome="failed",
            detail=(
                f"batch_id={batch_id}; field={request.field_name}; reason={exc}"
            ),
        )
        raise AppError(
            code="DELIVERY_PACKAGE_ERROR",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="正式修正交付字段",
        outcome="success",
        detail=(
            f"batch_id={batch_id}; selection={request.selection_id}; "
            f"field={request.field_name}; reviewer={request.reviewer}; "
            f"reason={request.reason}"
        ),
    )
    return result


@router.post(
    "/batches/{batch_id}/selections", response_model=DeliverySelectionResponse
)
def select_delivery_document(
    batch_id: str, request: DeliverySelectionRequest
) -> DeliverySelectionResponse:
    paths, service = _service()
    try:
        selection = service.select_catalog_document(
            batch_id,
            request_item_id=request.request_item_id,
            catalog_document_id=request.catalog_document_id,
            source_type=request.source_type,
            file_path=request.file_path,
            file_name=request.file_name,
            display_name=request.display_name,
            batch_name=request.batch_name,
            stamp_name=request.stamp_name,
        )
    except DeliveryBatchError as exc:
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="确认交付资质对应关系",
        outcome="success",
        detail=(
            f"batch_id={batch_id}; request_item={request.request_item_id}; "
            f"archive={selection.archive_name}; route={selection.processing_route}"
        ),
    )
    return DeliverySelectionResponse.model_validate(selection)


@router.delete(
    "/batches/{batch_id}/selections/{selection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_delivery_selection(batch_id: str, selection_id: str) -> Response:
    paths, service = _service()
    try:
        service.delete_selection(batch_id, selection_id)
    except DeliveryBatchError as exc:
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="删除交付资质对应关系",
        outcome="success",
        detail=f"batch_id={batch_id}; selection_id={selection_id}",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/batches/{batch_id}/prepare-direct", response_model=DirectDeliveryResponse
)
def prepare_direct_delivery(
    batch_id: str, request: PrepareDirectDeliveryRequest
) -> DirectDeliveryResponse:
    paths, service = _service()
    operation_log_service.append(
        paths.root,
        action="提取已盖章交付文件",
        outcome="started",
        detail=(
            f"batch_id={batch_id}; retry_failed_only={request.retry_failed_only}"
        ),
    )
    try:
        result = service.prepare_direct_delivery(
            batch_id, retry_failed_only=request.retry_failed_only
        )
    except DeliveryBatchError as exc:
        operation_log_service.append(
            paths.root,
            action="提取已盖章交付文件",
            outcome="failed",
            detail=f"batch_id={batch_id}; reason={exc}",
        )
        raise _handle_error(exc) from None
    outcome = "success" if result.failed_selection_count == 0 else "warning"
    operation_log_service.append(
        paths.root,
        action="提取已盖章交付文件",
        outcome=outcome,
        detail=(
            f"batch_id={batch_id}; delivered={result.delivered_selection_count}; "
            f"copied={result.copied_file_count}; failed={result.failed_selection_count}"
        ),
    )
    return DirectDeliveryResponse(
        batch_id=result.batch_id,
        output_directory=str(result.output_directory),
        pdf_directory=str(result.pdf_directory),
        delivered_selection_count=result.delivered_selection_count,
        copied_file_count=result.copied_file_count,
        failed_selection_count=result.failed_selection_count,
    )


@router.post(
    "/batches/{batch_id}/prepare-restamp", response_model=RestampHandoffResponse
)
def prepare_restamp_handoff(batch_id: str) -> RestampHandoffResponse:
    paths, service = _service()
    try:
        result = service.prepare_restamp_handoff(batch_id)
    except DeliveryBatchError as exc:
        operation_log_service.append(
            paths.root,
            action="交付批次进入盖章流程",
            outcome="failed",
            detail=f"batch_id={batch_id}; reason={exc}",
        )
        raise _handle_error(exc) from None
    operation_log_service.append(
        paths.root,
        action="交付批次进入盖章流程",
        outcome="success" if result.failed_selection_count == 0 else "warning",
        detail=(
            f"batch_id={batch_id}; files={result.file_count}; "
            f"failed={result.failed_selection_count}"
        ),
    )
    return RestampHandoffResponse(
        batch_id=result.batch_id,
        destination_directory=str(result.destination_directory),
        file_count=result.file_count,
        failed_selection_count=result.failed_selection_count,
    )


@router.post(
    "/batches/{batch_id}/package", response_model=DeliveryPackageResponse
)
def create_delivery_package(
    batch_id: str, request: GenerateDeliveryPackageRequest
) -> DeliveryPackageResponse:
    paths, _ = _service()
    try:
        result = generate_delivery_package(
            paths,
            batch_id=batch_id,
            confirm_partial=request.confirm_partial,
            confirm_incomplete_fields=request.confirm_incomplete_fields,
        )
    except DeliveryPackageError as exc:
        operation_log_service.append(
            paths.root,
            action="生成客户交付包",
            outcome="failed",
            detail=f"batch_id={batch_id}; reason={exc}",
        )
        raise AppError(
            code="DELIVERY_PACKAGE_ERROR",
            message=str(exc),
            status_code=status.HTTP_409_CONFLICT,
        ) from None
    operation_log_service.append(
        paths.root,
        action="生成客户交付包",
        outcome="success" if result.status == "completed" else "warning",
        detail=(
            f"batch_id={batch_id}; pdf={result.pdf_count}; "
            f"excel_rows={result.excel_row_count}; missing={result.not_delivered_count}"
        ),
    )
    return DeliveryPackageResponse(
        batch_id=result.batch_id,
        output_directory=str(result.output_directory),
        pdf_directory=str(result.pdf_directory),
        excel_path=str(result.excel_path),
        txt_path=str(result.txt_path),
        zip_path=str(result.zip_path),
        pdf_count=result.pdf_count,
        excel_row_count=result.excel_row_count,
        not_delivered_count=result.not_delivered_count,
        snapshot_version=result.snapshot_version,
        status=result.status,
    )


@router.get("/batches/{batch_id}/package/download", response_class=FileResponse)
def download_delivery_package(batch_id: str) -> FileResponse:
    _, service = _service()
    batch = service.get_batch(batch_id)
    if batch is None:
        raise AppError(
            code="DELIVERY_BATCH_NOT_FOUND",
            message="没有找到交付批次。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not batch.output_directory:
        raise AppError(
            code="DELIVERY_PACKAGE_NOT_FOUND",
            message="该交付批次尚未生成 ZIP。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    candidates = sorted(
        Path(batch.output_directory).glob("交付包_*.zip"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    if not candidates:
        raise AppError(
            code="DELIVERY_PACKAGE_NOT_FOUND",
            message="该交付批次尚未生成 ZIP。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    archive = candidates[0]
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=archive.name,
    )


@router.get(
    "/batches/{batch_id}/package/artifacts/{artifact}/download",
    response_class=FileResponse,
)
def download_delivery_artifact(
    batch_id: str,
    artifact: Literal["excel", "txt", "zip"],
) -> FileResponse:
    _, service = _service()
    batch = service.get_batch(batch_id)
    if batch is None:
        raise AppError(
            code="DELIVERY_BATCH_NOT_FOUND",
            message="没有找到交付批次。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not batch.output_directory:
        raise AppError(
            code="DELIVERY_ARTIFACT_NOT_FOUND",
            message="该交付批次尚未生成交付文件。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    output_directory = Path(batch.output_directory)
    if artifact == "excel":
        target = output_directory / "资质清单.xlsx"
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif artifact == "txt":
        target = output_directory / "未交付清单.txt"
        media_type = "text/plain; charset=utf-8"
    else:
        candidates = sorted(
            output_directory.glob("交付包_*.zip"),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        target = candidates[0] if candidates else output_directory / "交付包.zip"
        media_type = "application/zip"
    if not target.is_file():
        raise AppError(
            code="DELIVERY_ARTIFACT_NOT_FOUND",
            message="该交付文件尚未生成，请先重新生成后再保存。",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return FileResponse(target, media_type=media_type, filename=target.name)
