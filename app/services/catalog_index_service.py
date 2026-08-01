from __future__ import annotations

from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.catalog_repository import CatalogRepository
from app.services.catalog_status_service import catalog_status_service
from app.services.product_name_normalizer import normalize_product_name


def catalog_database_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "catalog" / "qualification_catalog.sqlite3"


def build_catalog_documents(paths: ProjectPaths) -> list[dict[str, str | None]]:
    documents: list[dict[str, str | None]] = []

    merged_root = paths.completed_archives / "合并完成"
    if merged_root.is_dir():
        for pdf_path in sorted(merged_root.glob("*/*.pdf")):
            normalized = normalize_product_name(pdf_path.name)
            documents.append(
                {
                    "source_type": "merged",
                    "stamp_name": None,
                    "batch_name": pdf_path.parent.name,
                    "file_name": pdf_path.name,
                    "display_name": normalized.display_name,
                    "normalized_name": normalized.normalized_name,
                    "product_code": normalized.product_code,
                    "file_path": str(pdf_path),
                }
            )

    stamped_root = paths.completed_archives / "已盖章的"
    if stamped_root.is_dir():
        for pdf_path in sorted(stamped_root.glob("*/*/*.pdf")):
            normalized = normalize_product_name(pdf_path.name)
            documents.append(
                {
                    "source_type": "stamped",
                    "stamp_name": pdf_path.parent.parent.name,
                    "batch_name": pdf_path.parent.name,
                    "file_name": pdf_path.name,
                    "display_name": normalized.display_name,
                    "normalized_name": normalized.normalized_name,
                    "product_code": normalized.product_code,
                    "file_path": str(pdf_path),
                }
            )

    return documents


def rebuild_catalog(paths: ProjectPaths, task_id: str) -> None:
    documents = build_catalog_documents(paths)
    total = len(documents)
    catalog_status_service.start(task_id, total)
    repository = CatalogRepository(catalog_database_path(paths))

    for index, document in enumerate(documents, start=1):
        catalog_status_service.report(
            task_id,
            stage="建立索引",
            completed=index,
            total=total,
            message=f"正在整理 {document['file_name']}",
        )

    repository.replace_documents(documents)
    catalog_status_service.finish(task_id, f"资质库索引已更新，共 {total} 份文件。")
