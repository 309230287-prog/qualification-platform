from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import (
    UnifiedLedger,
    _CORE_CERTIFICATE_SLOT_TYPES,
)


@dataclass(frozen=True)
class ProductBagIngestionResult:
    product_count: int
    document_version_count: int
    slot_count: int
    unresolved_count: int
    unresolved_reasons: tuple[str, ...]


def ingest_completed_archives_as_product_bags(
    paths: ProjectPaths,
    ledger: UnifiedLedger,
    *,
    repository_id: str = "local",
) -> ProductBagIngestionResult:
    completed_root = paths.completed_archives / "合并完成"
    if not completed_root.is_dir():
        ledger.ensure_schema()
        return ProductBagIngestionResult(0, 0, 0, 0, ())

    pdfs = sorted(
        path
        for path in completed_root.glob("*/*")
        if path.is_file() and path.suffix.casefold() == ".pdf"
    )
    seen_batch_names: set[tuple[str, str]] = set()
    unresolved_reasons: list[str] = []
    ingested_versions: set[str] = set()
    ingested_products: set[str] = set()

    for pdf_path in pdfs:
        batch_name = pdf_path.parent.name
        normalized = normalize_product_name(pdf_path.name)
        duplicate_key = (batch_name, normalized.normalized_name.casefold())
        if duplicate_key in seen_batch_names:
            unresolved_reasons.append("DUPLICATE_PRODUCT_NAME_IN_BATCH")
            continue
        seen_batch_names.add(duplicate_key)

        try:
            resolved_path = pdf_path.resolve()
            file_sha256 = _sha256(pdf_path)
            file_size = pdf_path.stat().st_size
        except OSError:
            unresolved_reasons.append("FILE_UNREADABLE")
            continue

        result = ledger.register_archived_document(
            repository_id=repository_id,
            batch_name=batch_name,
            archive_kind="merged",
            file_name=pdf_path.name,
            display_name=normalized.display_name,
            normalized_name=normalized.normalized_name,
            product_code=normalized.product_code,
            file_path=str(resolved_path),
            relative_path=pdf_path.relative_to(paths.completed_archives).as_posix(),
            sha256=file_sha256,
            file_size=file_size,
            page_count=None,
            document_role="merged_archive",
        )
        ingested_versions.add(result.document_version_id)
        ingested_products.add(result.product_bag.product_id)

    return ProductBagIngestionResult(
        product_count=len(ingested_products),
        document_version_count=len(ingested_versions),
        slot_count=len(ingested_products) * len(_CORE_CERTIFICATE_SLOT_TYPES),
        unresolved_count=len(unresolved_reasons),
        unresolved_reasons=tuple(sorted(set(unresolved_reasons))),
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
