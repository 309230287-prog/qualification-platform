from pathlib import Path

from fastapi import APIRouter, status
from pydantic import BaseModel, field_validator

from app.core.errors import AppError
from app.services.scan_service import ScanManifest, SourceDirectoryError, scan_source_directory

router = APIRouter()


class SourceScanRequest(BaseModel):
    source_path: Path

    @field_validator("source_path")
    @classmethod
    def source_path_must_be_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("待合并资料目录必须为绝对路径。")
        return value


class ProductScanResponse(BaseModel):
    name: str
    status: str
    supported_file_count: int
    unsupported_file_count: int
    total_supported_bytes: int


class ScanSummaryResponse(BaseModel):
    product_count: int
    pdf_count: int
    image_count: int
    unsupported_file_count: int
    failed_product_count: int
    total_supported_bytes: int


class SourceScanResponse(BaseModel):
    source_directory: str
    products: list[ProductScanResponse]
    summary: ScanSummaryResponse


def _to_response(manifest: ScanManifest) -> SourceScanResponse:
    return SourceScanResponse(
        source_directory=str(manifest.source_directory),
        products=[
            ProductScanResponse(
                name=product.name,
                status=product.status,
                supported_file_count=len(product.supported_files),
                unsupported_file_count=len(product.unsupported_files),
                total_supported_bytes=sum(file.size_bytes for file in product.supported_files),
            )
            for product in manifest.products
        ],
        summary=ScanSummaryResponse(
            product_count=manifest.summary.product_count,
            pdf_count=manifest.summary.pdf_count,
            image_count=manifest.summary.image_count,
            unsupported_file_count=manifest.summary.unsupported_file_count,
            failed_product_count=manifest.summary.failed_product_count,
            total_supported_bytes=manifest.summary.total_supported_bytes,
        ),
    )


@router.post("/source", response_model=SourceScanResponse)
def scan_source(request: SourceScanRequest) -> SourceScanResponse:
    try:
        manifest = scan_source_directory(request.source_path)
    except (OSError, SourceDirectoryError) as exc:
        raise AppError(
            code="SOURCE_DIRECTORY_ERROR",
            message="待合并资料目录不可用，请重新选择。",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc

    return _to_response(manifest)
