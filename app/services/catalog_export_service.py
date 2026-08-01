from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from app.core.paths import ProjectPaths
from app.services.catalog_repository import CatalogDocumentRecord


@dataclass(frozen=True)
class CatalogExportArchive:
    path: Path
    download_name: str
    file_count: int


@dataclass(frozen=True)
class CatalogExportError(Exception):
    code: str
    message: str
    status_code: int


def _unique_archive_name(file_name: str, used_names: set[str]) -> str:
    candidate = Path(file_name).name
    if candidate not in used_names:
        used_names.add(candidate)
        return candidate

    path = Path(candidate)
    counter = 2
    while True:
        candidate = f"{path.stem} ({counter}){path.suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        counter += 1


def create_catalog_export(
    paths: ProjectPaths,
    documents: list[CatalogDocumentRecord],
    *,
    allowed_archive_roots: tuple[Path, ...] | None = None,
) -> CatalogExportArchive:
    archive_roots = tuple(
        root.resolve() for root in (allowed_archive_roots or (paths.completed_archives,))
    )
    source_files: list[tuple[Path, str]] = []
    for document in documents:
        source_path = Path(document.file_path).resolve()
        try:
            if not any(source_path.is_relative_to(root) for root in archive_roots):
                raise ValueError
        except ValueError as exc:
            raise CatalogExportError(
                code="CATALOG_FILE_OUTSIDE_ARCHIVE",
                message=f"资质文件不在当前归档目录内：{document.file_name}",
                status_code=409,
            ) from exc
        if source_path.suffix.lower() != ".pdf" or not source_path.is_file():
            raise CatalogExportError(
                code="CATALOG_FILE_MISSING",
                message=f"资质文件不存在或已被移动：{document.file_name}",
                status_code=409,
            )
        expected_sha = getattr(document, "sha256", None)
        if expected_sha:
            digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
            if digest != expected_sha:
                raise CatalogExportError(
                    code="CATALOG_FILE_HASH_MISMATCH",
                    message=f"资质文件完整性校验失败：{document.file_name}",
                    status_code=409,
                )
        source_files.append((source_path, document.file_name))

    export_dir = paths.system_data / "export-temp"
    export_dir.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix="selected-", suffix=".zip", dir=export_dir)
    os.close(descriptor)
    archive_path = Path(temporary_name)
    used_names: set[str] = set()
    try:
        with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as archive:
            for source_path, file_name in source_files:
                archive.write(source_path, arcname=_unique_archive_name(file_name, used_names))
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return CatalogExportArchive(
        path=archive_path,
        download_name=f"已选资质_{timestamp}.zip",
        file_count=len(source_files),
    )


def remove_catalog_export(path: Path) -> None:
    Path(path).unlink(missing_ok=True)
