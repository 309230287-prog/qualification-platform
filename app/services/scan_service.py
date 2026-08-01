from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


class SourceDirectoryError(ValueError):
    """Raised when a selected source directory cannot be scanned."""


FileKind = Literal["pdf", "image"]
ProductStatus = Literal["ready", "failed"]

_SUPPORTED_EXTENSIONS: dict[str, FileKind] = {
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".bmp": "image",
    ".tif": "image",
    ".tiff": "image",
    ".webp": "image",
}
_IGNORED_FILE_NAMES = {"thumbs.db", "desktop.ini"}
_NATURAL_PARTS = re.compile(r"(\d+)")


@dataclass(frozen=True)
class ScannedFile:
    source_path: Path
    relative_path: Path
    kind: FileKind
    size_bytes: int


@dataclass(frozen=True)
class ProductScan:
    name: str
    source_directory: Path
    supported_files: tuple[ScannedFile, ...]
    unsupported_files: tuple[Path, ...]
    status: ProductStatus


@dataclass(frozen=True)
class ScanSummary:
    product_count: int
    pdf_count: int
    image_count: int
    unsupported_file_count: int
    failed_product_count: int
    total_supported_bytes: int


@dataclass(frozen=True)
class ScanManifest:
    source_directory: Path
    products: tuple[ProductScan, ...]
    summary: ScanSummary


def _natural_key(value: str) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in _NATURAL_PARTS.split(value)
        if part
    )


def _relative_path_key(path: Path) -> tuple[tuple[tuple[int, int | str], ...], ...]:
    return tuple(_natural_key(part) for part in path.parts)


def _should_ignore(path: Path) -> bool:
    name = path.name.casefold()
    return path.name.startswith(".") or path.name.startswith("~$") or name in _IGNORED_FILE_NAMES


def _scan_product(product_directory: Path) -> ProductScan:
    supported_files: list[ScannedFile] = []
    unsupported_files: list[Path] = []

    for source_path in product_directory.rglob("*"):
        if not source_path.is_file() or source_path.is_symlink() or _should_ignore(source_path):
            continue

        relative_path = source_path.relative_to(product_directory)
        kind = _SUPPORTED_EXTENSIONS.get(source_path.suffix.casefold())
        if kind is None:
            unsupported_files.append(relative_path)
            continue

        supported_files.append(
            ScannedFile(
                source_path=source_path,
                relative_path=relative_path,
                kind=kind,
                size_bytes=source_path.stat().st_size,
            )
        )

    supported_files.sort(key=lambda item: _relative_path_key(item.relative_path))
    unsupported_files.sort(key=_relative_path_key)
    status: ProductStatus = "ready" if supported_files else "failed"
    return ProductScan(
        name=product_directory.name,
        source_directory=product_directory,
        supported_files=tuple(supported_files),
        unsupported_files=tuple(unsupported_files),
        status=status,
    )


def scan_source_directory(source_directory: Path) -> ScanManifest:
    source_directory = Path(source_directory)
    if not source_directory.is_dir():
        raise SourceDirectoryError("待合并资料目录不存在或不是文件夹。")

    product_directories = sorted(
        (
            path
            for path in source_directory.iterdir()
            if path.is_dir() and not path.is_symlink() and not _should_ignore(path)
        ),
        key=lambda path: _natural_key(path.name),
    )
    products = tuple(_scan_product(product_directory) for product_directory in product_directories)
    supported_files = [file for product in products for file in product.supported_files]
    return ScanManifest(
        source_directory=source_directory,
        products=products,
        summary=ScanSummary(
            product_count=len(products),
            pdf_count=sum(file.kind == "pdf" for file in supported_files),
            image_count=sum(file.kind == "image" for file in supported_files),
            unsupported_file_count=sum(len(product.unsupported_files) for product in products),
            failed_product_count=sum(product.status == "failed" for product in products),
            total_supported_bytes=sum(file.size_bytes for file in supported_files),
        ),
    )
