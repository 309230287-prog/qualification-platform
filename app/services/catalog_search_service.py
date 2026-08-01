from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal

from app.core.paths import ProjectPaths
from app.services.catalog_repository import CatalogDocumentRecord, CatalogRepository
from app.services.product_name_normalizer import normalize_product_name
from app.services.qualification_access_service import evaluate_qualification_paths

_SOURCE_TYPE = Literal["merged", "stamped"]
_COMPACT_PATTERN = re.compile(r"[\s\-_.:,，、;；:：()（）【】[]{}<>《》]+")
_TOKEN_PATTERN = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")


def _compact_text(value: str) -> str:
    return _COMPACT_PATTERN.sub("", value).lower()


def _tokenize(value: str) -> list[str]:
    return [token for token in _TOKEN_PATTERN.sub(" ", value).lower().split() if token]


def _score_candidate(query_text: str, document: CatalogDocumentRecord) -> int:
    normalized_name = document.normalized_name
    compact_query = _compact_text(query_text)
    compact_name = _compact_text(normalized_name)
    if not compact_query or not compact_name:
        return 0

    if normalized_name == query_text:
        return 1000
    if compact_name == compact_query:
        return 980
    if compact_name.startswith(compact_query):
        return 950
    if compact_query in compact_name:
        return 930

    query_tokens = _tokenize(query_text)
    if query_tokens and all(token in compact_name for token in query_tokens):
        return 880

    overlap_tokens = query_tokens or (
        [compact_query[:2]] if len(compact_query) >= 2 else [compact_query]
    )
    ratio = SequenceMatcher(None, compact_query, compact_name).ratio()
    if ratio >= 0.58 and any(token and token in compact_name for token in overlap_tokens):
        return max(600, int(ratio * 1000))
    return 0


def search_catalog_documents(
    repository: CatalogRepository,
    *,
    paths: ProjectPaths,
    source_type: _SOURCE_TYPE,
    stamp_name: str | None,
    queries: list[str],
) -> dict[str, object]:
    effective_stamp_name = stamp_name if source_type == "stamped" else None
    documents = repository.list_documents(source_type=source_type, stamp_name=effective_stamp_name)
    if hasattr(repository, "access_decisions"):
        access_decisions = repository.access_decisions(documents)
    else:
        access_decisions = evaluate_qualification_paths(
            paths,
            [document.file_path for document in documents],
        )
    access_by_document_id = {
        document.document_id: decision
        for document, decision in zip(documents, access_decisions, strict=True)
    }

    normalized_queries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_query in queries:
        display_query = str(raw_query).strip()
        if not display_query:
            continue
        normalized_query = normalize_product_name(display_query).normalized_name
        if not normalized_query:
            continue
        dedupe_key = f"{source_type}:{effective_stamp_name or ''}:{normalized_query.lower()}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized_queries.append((display_query, normalized_query))

    results: list[dict[str, object]] = []
    missing_queries: list[str] = []
    for display_query, normalized_query in normalized_queries:
        candidates: list[dict[str, object]] = []
        for document in documents:
            score = _score_candidate(normalized_query, document)
            if score <= 0:
                continue
            access = access_by_document_id[document.document_id]
            candidates.append(
                {
                    "document_id": document.document_id,
                    "display_name": document.display_name,
                    "file_name": document.file_name,
                    "source_type": document.source_type,
                    "stamp_name": document.stamp_name,
                    "batch_name": document.batch_name,
                    "file_path": document.file_path,
                    "score": score,
                    "status": access.status,
                    "isolation_state": access.isolation_state,
                    "selectable": access.selectable,
                    "restriction_message": access.restriction_message,
                    "expiry_date": access.expiry_date,
                    "certificate_type": access.certificate_type,
                    "repository_ids": list(getattr(document, "repository_ids", ("local",))),
                }
            )

        candidates.sort(
            key=lambda item: (
                -int(item["score"]),
                str(item["display_name"]),
                str(item["file_name"]),
            )
        )
        if candidates:
            results.append(
                {
                    "query": display_query,
                    "normalized_query": normalized_query,
                    "candidate_count": len(candidates),
                    "candidates": candidates,
                }
            )
        else:
            missing_queries.append(display_query)

    return {
        "source_type": source_type,
        "stamp_name": effective_stamp_name,
        "query_count": len(normalized_queries),
        "matched_query_count": len(results),
        "missing_queries": missing_queries,
        "results": results,
    }
