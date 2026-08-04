from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.services.catalog_index_service import catalog_database_path
from app.services.catalog_repository import CatalogDocumentRecord, CatalogRepository
from app.services.catalog_search_service import search_catalog_documents
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorRepository
from app.services.product_name_normalizer import normalize_product_name
from app.services.qualification_access_service import evaluate_qualification_paths
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path
from app.services.workspace_import_service import (
    WorkspaceImportError,
    import_delivery_premerged_pdfs,
)


class DeliveryBatchError(ValueError):
    pass


TERMINAL_DELIVERY_BATCH_STATUSES = {
    "completed",
    "partial_completed",
    "cancelled",
}


@dataclass(frozen=True)
class DeliveryRequestItem:
    request_item_id: str
    batch_id: str
    original_name: str
    normalized_search_text: str
    brand: str | None
    specification: str | None
    source_row_number: int | None
    request_order: int
    match_status: str
    created_at: str


@dataclass(frozen=True)
class DeliverySelection:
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
    stamp_name: str | None
    archive_file_path: str
    status: str
    failure_reason: str | None
    created_at: str


@dataclass(frozen=True)
class DeliveryNotDeliveredItem:
    not_delivered_id: str
    batch_id: str
    request_item_id: str | None
    original_name: str
    category: str
    reason: str
    archive_name: str | None
    file_path: str | None
    created_at: str


@dataclass(frozen=True)
class DeliveryBatch:
    batch_id: str
    display_name: str
    status: str
    output_directory: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    request_items: tuple[DeliveryRequestItem, ...] = ()
    selections: tuple[DeliverySelection, ...] = ()
    not_delivered_items: tuple[DeliveryNotDeliveredItem, ...] = ()


@dataclass(frozen=True)
class DirectDeliveryResult:
    batch_id: str
    output_directory: Path
    pdf_directory: Path
    delivered_selection_count: int
    copied_file_count: int
    failed_selection_count: int


@dataclass(frozen=True)
class RestampHandoffResult:
    batch_id: str
    destination_directory: Path
    file_count: int
    failed_selection_count: int


@dataclass(frozen=True)
class RestampDeliveryResult:
    batch_id: str
    output_directory: Path
    pdf_directory: Path
    delivered_selection_count: int
    copied_file_count: int
    failed_selection_count: int


class DeliveryBatchService:
    def __init__(self, paths: ProjectPaths) -> None:
        self.paths = paths
        self.ledger = UnifiedLedger(unified_ledger_path(paths))
        self.catalog = CatalogRepository(catalog_database_path(paths))
        self.database_path = unified_ledger_path(paths)
        self.ensure_schema()

    def ensure_schema(self) -> None:
        self.ledger.ensure_schema()
        with self.ledger.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS delivery_batches (
                    batch_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_directory TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS delivery_request_items (
                    request_item_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    normalized_search_text TEXT NOT NULL,
                    brand TEXT,
                    specification TEXT,
                    source_row_number INTEGER,
                    request_order INTEGER NOT NULL DEFAULT 0,
                    match_status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(batch_id) REFERENCES delivery_batches(batch_id)
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_request_batch
                    ON delivery_request_items(batch_id, created_at);
                CREATE TABLE IF NOT EXISTS delivery_selections (
                    selection_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    request_item_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    document_version_id TEXT NOT NULL,
                    merged_document_version_id TEXT NOT NULL,
                    archive_name TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    processing_route TEXT NOT NULL,
                    archive_batch_name TEXT NOT NULL,
                    stamp_name TEXT,
                    archive_file_path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'selected',
                    failure_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(request_item_id, document_version_id),
                    FOREIGN KEY(batch_id) REFERENCES delivery_batches(batch_id),
                    FOREIGN KEY(request_item_id) REFERENCES delivery_request_items(request_item_id),
                    FOREIGN KEY(product_id) REFERENCES products(product_id),
                    FOREIGN KEY(document_id) REFERENCES documents(document_id),
                    FOREIGN KEY(document_version_id)
                        REFERENCES document_versions(document_version_id),
                    FOREIGN KEY(merged_document_version_id)
                        REFERENCES document_versions(document_version_id)
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_selection_batch
                    ON delivery_selections(batch_id, created_at);
                CREATE TABLE IF NOT EXISTS delivery_not_delivered_items (
                    not_delivered_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    request_item_id TEXT,
                    original_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    archive_name TEXT,
                    file_path TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(batch_id) REFERENCES delivery_batches(batch_id),
                    FOREIGN KEY(request_item_id) REFERENCES delivery_request_items(request_item_id)
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_missing_batch
                    ON delivery_not_delivered_items(batch_id, category);
                CREATE TABLE IF NOT EXISTS delivery_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    snapshot_version INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(batch_id, snapshot_version),
                    FOREIGN KEY(batch_id) REFERENCES delivery_batches(batch_id)
                );
                CREATE TABLE IF NOT EXISTS delivery_field_overrides (
                    override_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    selection_id TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    previous_value TEXT,
                    override_value TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(batch_id, selection_id, field_name),
                    FOREIGN KEY(batch_id) REFERENCES delivery_batches(batch_id),
                    FOREIGN KEY(selection_id) REFERENCES delivery_selections(selection_id)
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_override_batch
                    ON delivery_field_overrides(batch_id, selection_id);
                """
            )

    def create_batch(self, display_name: str | None = None) -> DeliveryBatch:
        now = _now()
        batch_id = f"DELIVERY-{uuid4().hex}"
        name = (display_name or "").strip() or f"交付批次_{datetime.now():%Y%m%d_%H%M%S}"
        with self.ledger.connect() as connection:
            connection.execute(
                "INSERT INTO delivery_batches "
                "(batch_id,display_name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                (batch_id, name, "preparing", now, now),
            )
        result = self.get_batch(batch_id)
        assert result is not None
        return result

    def add_request_items(
        self, batch_id: str, items: list[dict[str, object]]
    ) -> list[DeliveryRequestItem]:
        self._require_editable_batch(batch_id)
        now = _now()
        created: list[str] = []
        with self.ledger.connect() as connection:
            start_order = int(
                connection.execute(
                    "SELECT COALESCE(MAX(request_order),0) FROM delivery_request_items "
                    "WHERE batch_id=?",
                    (batch_id,),
                ).fetchone()[0]
            )
            for offset, payload in enumerate(items, start=1):
                original_name = str(payload.get("original_name", ""))
                if not original_name.strip():
                    raise DeliveryBatchError("客户输入商品名称不能为空。")
                normalized = normalize_product_name(original_name).normalized_name
                if not normalized:
                    raise DeliveryBatchError(f"商品名称无法用于搜索：{original_name}")
                item_id = f"DREQ-{uuid4().hex}"
                created.append(item_id)
                connection.execute(
                    """INSERT INTO delivery_request_items (
                    request_item_id,batch_id,original_name,normalized_search_text,
                    brand,specification,source_row_number,request_order,match_status,
                    created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        item_id,
                        batch_id,
                        original_name,
                        normalized,
                        _optional_text(payload.get("brand")),
                        _optional_text(payload.get("specification")),
                        _optional_int(payload.get("source_row_number")),
                        start_order + offset,
                        "pending",
                        now,
                        now,
                    ),
                )
            connection.execute(
                "UPDATE delivery_batches SET status='matching',updated_at=? WHERE batch_id=?",
                (now, batch_id),
            )
        return [item for item in self._request_items(batch_id) if item.request_item_id in created]

    def select_catalog_document(
        self,
        batch_id: str,
        *,
        request_item_id: str,
        catalog_document_id: int,
        source_type: str,
        file_path: str | None = None,
        file_name: str | None = None,
        display_name: str | None = None,
        batch_name: str | None = None,
        stamp_name: str | None = None,
    ) -> DeliverySelection:
        self._require_editable_batch(batch_id)
        item = self._require_request_item(batch_id, request_item_id)
        document = self._resolve_catalog_document(
            catalog_document_id=catalog_document_id,
            source_type=source_type,
            file_path=file_path,
            file_name=file_name,
            display_name=display_name,
            batch_name=batch_name,
            stamp_name=stamp_name,
        )
        if document is None:
            raise DeliveryBatchError("所选资质已失效，请更新资质索引后重新选择。")
        decision = evaluate_qualification_paths(self.paths, [document.file_path])[0]
        if not decision.selectable:
            self.record_not_delivered(
                batch_id,
                request_item_id=request_item_id,
                original_name=item.original_name,
                category="expired_or_isolated",
                reason=decision.restriction_message or "该资质禁止使用。",
                archive_name=document.display_name,
                file_path=document.file_path,
            )
            raise DeliveryBatchError(decision.restriction_message or "该资质禁止使用。")

        if source_type == "merged":
            binding = self._resolve_merged_binding(Path(document.file_path))
            actual_document_id = binding[1]
            actual_version_id = binding[2]
            merged_version_id = actual_version_id
            route = "restamp"
        elif source_type == "stamped":
            binding, merged_version_id = self._resolve_stamped_binding(document)
            actual_document_id = binding[1]
            actual_version_id = binding[2]
            route = "direct"
        else:
            raise DeliveryBatchError("不支持的资质来源。")

        now = _now()
        selection_id = f"DSEL-{uuid4().hex}"
        with self.ledger.connect() as connection:
            connection.execute(
                """INSERT INTO delivery_selections (
                selection_id,batch_id,request_item_id,product_id,document_id,
                document_version_id,merged_document_version_id,archive_name,source_type,
                processing_route,archive_batch_name,stamp_name,archive_file_path,
                status,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(request_item_id,document_version_id) DO UPDATE SET
                    status='selected',failure_reason=NULL,updated_at=excluded.updated_at""",
                (
                    selection_id,
                    batch_id,
                    request_item_id,
                    binding[0],
                    actual_document_id,
                    actual_version_id,
                    merged_version_id,
                    document.display_name,
                    source_type,
                    route,
                    document.batch_name,
                    document.stamp_name,
                    str(Path(document.file_path).resolve()),
                    "selected",
                    now,
                    now,
                ),
            )
            connection.execute(
                "UPDATE delivery_request_items SET match_status='selected',updated_at=? "
                "WHERE request_item_id=?",
                (now, request_item_id),
            )
            row = connection.execute(
                "SELECT selection_id FROM delivery_selections "
                "WHERE request_item_id=? AND document_version_id=?",
                (request_item_id, actual_version_id),
            ).fetchone()
        assert row is not None
        self._clear_missing_result(item.request_item_id, "not_found")
        self._clear_missing_result(item.request_item_id, "unselected")
        self._clear_missing_result(item.request_item_id, "expired_or_isolated")
        return self._selection_by_id(str(row[0]))

    def _resolve_catalog_document(
        self,
        *,
        catalog_document_id: int,
        source_type: str,
        file_path: str | None,
        file_name: str | None,
        display_name: str | None,
        batch_name: str | None,
        stamp_name: str | None,
    ) -> CatalogDocumentRecord | None:
        documents = self.catalog.get_documents_by_ids([catalog_document_id])
        if len(documents) == 1 and documents[0].source_type == source_type:
            return documents[0]
        if not file_path:
            return None
        document = self.catalog.find_document_by_source_and_path(
            source_type=source_type,
            file_path=file_path,
        )
        if document is None:
            return None
        if not self._candidate_identity_matches(
            document,
            file_path=file_path,
            file_name=file_name,
            display_name=display_name,
            batch_name=batch_name,
            stamp_name=stamp_name,
        ):
            return None
        return document

    @staticmethod
    def _candidate_identity_matches(
        document: CatalogDocumentRecord,
        *,
        file_path: str,
        file_name: str | None,
        display_name: str | None,
        batch_name: str | None,
        stamp_name: str | None,
    ) -> bool:
        if str(Path(document.file_path).resolve(strict=False)) != str(
            Path(file_path).resolve(strict=False)
        ):
            return False
        if file_name and document.file_name != file_name:
            return False
        if display_name and document.display_name != display_name:
            return False
        if batch_name and document.batch_name != batch_name:
            return False
        if stamp_name is not None and document.stamp_name != stamp_name:
            return False
        return True

    def delete_selection(self, batch_id: str, selection_id: str) -> None:
        self._require_editable_batch(batch_id)
        selection = self._selection_by_id_or_none(selection_id)
        if selection is None:
            raise DeliveryBatchError("没有找到所选资质关系。")
        if selection.batch_id != batch_id:
            raise DeliveryBatchError("该已选资质不属于当前交付批次。")

        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                "DELETE FROM delivery_selections WHERE selection_id=?",
                (selection_id,),
            )
            remaining = int(
                connection.execute(
                    "SELECT COUNT(*) FROM delivery_selections WHERE request_item_id=?",
                    (selection.request_item_id,),
                ).fetchone()[0]
            )
            if remaining:
                item_status = "selected"
            else:
                missing = connection.execute(
                    "SELECT category FROM delivery_not_delivered_items "
                    "WHERE request_item_id=? ORDER BY created_at DESC LIMIT 1",
                    (selection.request_item_id,),
                ).fetchone()
                item_status = str(missing[0]) if missing else "pending"
            connection.execute(
                "UPDATE delivery_request_items SET match_status=?,updated_at=? "
                "WHERE request_item_id=?",
                (item_status, now, selection.request_item_id),
            )
            connection.execute(
                "UPDATE delivery_batches SET status='matching',completed_at=NULL,updated_at=? "
                "WHERE batch_id=?",
                (now, batch_id),
            )

    def search_request_items(
        self,
        batch_id: str,
        *,
        request_item_ids: list[str],
        source_type: str,
        stamp_name: str | None = None,
    ) -> list[dict[str, object]]:
        self._require_editable_batch(batch_id)
        wanted = set(request_item_ids)
        items = [item for item in self._request_items(batch_id) if item.request_item_id in wanted]
        if len(items) != len(wanted):
            raise DeliveryBatchError("部分客户商品不属于当前交付批次。")
        responses: list[dict[str, object]] = []
        for item in items:
            payload = search_catalog_documents(
                self.catalog,
                paths=self.paths,
                source_type=source_type,
                stamp_name=stamp_name,
                queries=[item.original_name],
            )
            result = payload["results"][0] if payload["results"] else None
            if result is None:
                self._replace_missing_result(
                    batch_id,
                    item,
                    category="not_found",
                    reason=f"在{_source_label(source_type)}中没有找到候选资质。",
                )
            else:
                self._clear_missing_result(item.request_item_id, "not_found")
                result["candidates"] = _rank_delivery_candidates(
                    list(result["candidates"]),
                    brand=item.brand,
                    specification=item.specification,
                )
            responses.append(
                {
                    "request_item_id": item.request_item_id,
                    "original_name": item.original_name,
                    "normalized_search_text": item.normalized_search_text,
                    "brand": item.brand,
                    "specification": item.specification,
                    "source_type": source_type,
                    "candidate_count": 0 if result is None else result["candidate_count"],
                    "candidates": [] if result is None else result["candidates"],
                }
            )
        return responses

    def record_not_delivered(
        self,
        batch_id: str,
        *,
        request_item_id: str | None,
        original_name: str,
        category: str,
        reason: str,
        archive_name: str | None = None,
        file_path: str | None = None,
    ) -> DeliveryNotDeliveredItem:
        self._require_editable_batch(batch_id)
        record_id = f"DNOT-{uuid4().hex}"
        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                """INSERT INTO delivery_not_delivered_items (
                not_delivered_id,batch_id,request_item_id,original_name,category,
                reason,archive_name,file_path,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    record_id,
                    batch_id,
                    request_item_id,
                    original_name,
                    category,
                    reason,
                    archive_name,
                    file_path,
                    now,
                ),
            )
            if request_item_id:
                connection.execute(
                    "UPDATE delivery_request_items SET match_status=?,updated_at=? "
                    "WHERE request_item_id=?",
                    (category, now, request_item_id),
                )
        return next(
            item
            for item in self.get_batch(batch_id).not_delivered_items
            if item.not_delivered_id == record_id
        )

    def prepare_direct_delivery(
        self,
        batch_id: str,
        *,
        retry_failed_only: bool = False,
    ) -> DirectDeliveryResult:
        batch = self._require_editable_batch(batch_id)
        candidates = [
            selection
            for selection in batch.selections
            if selection.processing_route == "direct"
            and selection.status == ("failed" if retry_failed_only else "selected")
        ]
        if not candidates:
            message = (
                "当前交付批次没有可重试的已盖章文件。"
                if retry_failed_only
                else "当前交付批次没有待提取的已盖章文件。"
            )
            raise DeliveryBatchError(message)

        output_directory = self._ensure_output_directory(batch)
        pdf_directory = output_directory / "资质PDF"
        pdf_directory.mkdir(parents=True, exist_ok=True)
        self._update_batch_status(batch_id, "processing", output_directory)

        delivered = 0
        copied = 0
        failed = 0
        for selection in candidates:
            source = Path(selection.archive_file_path)
            try:
                decision = evaluate_qualification_paths(self.paths, [source])[0]
                if not decision.selectable:
                    raise DeliveryBatchError(decision.restriction_message or "该资质当前禁止交付。")
                expected_hash = self._document_version_hash(selection.document_version_id)
                actual_hash = _sha256(source)
                if actual_hash != expected_hash:
                    raise DeliveryBatchError(
                        "归档文件内容已变化，与选择时的文件版本不一致，请重新搜索选择。"
                    )
                target = pdf_directory / source.name
                was_copied = _copy_verified_file(
                    source,
                    target,
                    expected_hash=expected_hash,
                )
                self._mark_selection_delivered(selection.selection_id)
                self._clear_direct_failures(selection.request_item_id)
                delivered += 1
                copied += int(was_copied)
            except (DeliveryBatchError, OSError) as exc:
                reason = str(exc) or "文件提取失败。"
                self._mark_selection_failed(selection.selection_id, reason)
                self._replace_direct_failure(selection, reason)
                failed += 1

        next_status = self._direct_delivery_next_status(batch_id, failed_count=failed)
        self._update_batch_status(batch_id, next_status, output_directory)
        return DirectDeliveryResult(
            batch_id=batch_id,
            output_directory=output_directory,
            pdf_directory=pdf_directory,
            delivered_selection_count=delivered,
            copied_file_count=copied,
            failed_selection_count=failed,
        )

    def prepare_restamp_handoff(self, batch_id: str) -> RestampHandoffResult:
        batch = self._require_editable_batch(batch_id)
        candidates = [
            selection
            for selection in batch.selections
            if selection.processing_route == "restamp" and selection.status == "selected"
        ]
        if not candidates:
            raise DeliveryBatchError("当前交付批次没有待盖章的合并完成文件。")

        valid: list[DeliverySelection] = []
        failed = 0
        names: dict[str, tuple[str, DeliverySelection]] = {}
        for selection in candidates:
            source = Path(selection.archive_file_path)
            try:
                decision = evaluate_qualification_paths(self.paths, [source])[0]
                if not decision.selectable:
                    raise DeliveryBatchError(
                        decision.restriction_message or "该资质当前禁止盖章交付。"
                    )
                expected_hash = self._document_version_hash(selection.merged_document_version_id)
                actual_hash = _sha256(source)
                if actual_hash != expected_hash:
                    raise DeliveryBatchError(
                        "归档文件内容已变化，与选择时的文件版本不一致，请重新搜索选择。"
                    )
                name_key = source.name.casefold()
                previous = names.get(name_key)
                if previous is not None and previous[0] != actual_hash:
                    raise DeliveryBatchError(
                        f"选中项存在同名但内容不同的文件：{source.name}，请先调整选择。"
                    )
                names[name_key] = (actual_hash, selection)
                valid.append(selection)
            except (DeliveryBatchError, OSError) as exc:
                reason = str(exc) or "文件送入盖章流程失败。"
                self._mark_selection_failed(selection.selection_id, reason)
                self._replace_direct_failure(selection, reason)
                failed += 1
                if "同名但内容不同" in reason:
                    raise DeliveryBatchError(reason) from None

        if not valid:
            raise DeliveryBatchError("所选合并完成文件均不可用于本次盖章交付。")
        try:
            imported = import_delivery_premerged_pdfs(
                self.paths,
                [Path(selection.archive_file_path) for selection in valid],
                delivery_batch_id=batch_id,
            )
        except WorkspaceImportError as exc:
            raise DeliveryBatchError(str(exc)) from None

        now = _now()
        with self.ledger.connect() as connection:
            connection.executemany(
                "UPDATE delivery_selections SET status='awaiting_stamp',"
                "failure_reason=NULL,updated_at=? WHERE selection_id=?",
                [(now, selection.selection_id) for selection in valid],
            )
            connection.execute(
                "UPDATE delivery_batches SET status='awaiting_stamp',updated_at=? WHERE batch_id=?",
                (now, batch_id),
            )
        return RestampHandoffResult(
            batch_id=batch_id,
            destination_directory=imported.destination_directory,
            file_count=imported.file_count,
            failed_selection_count=failed,
        )

    def complete_restamp_delivery(
        self,
        batch_id: str,
        *,
        stamped_archive_directory: Path,
        failed_files: dict[str, str] | None = None,
    ) -> RestampDeliveryResult:
        batch = self._require_editable_batch(batch_id)
        stamped_archive = Path(stamped_archive_directory).resolve()
        stamped_root = (self.paths.completed_archives / "已盖章的").resolve()
        try:
            stamped_archive.relative_to(stamped_root)
        except ValueError as exc:
            raise DeliveryBatchError("盖章结果不属于当前工作区的已盖章归档。") from exc
        if not stamped_archive.is_dir() or stamped_archive.parent == stamped_root:
            raise DeliveryBatchError("盖章归档目录不可用。")

        stamp_name = stamped_archive.parent.name
        archive_batch_name = stamped_archive.name
        failures = {
            str(name).casefold(): str(reason) for name, reason in (failed_files or {}).items()
        }
        candidates = [
            selection
            for selection in batch.selections
            if selection.processing_route == "restamp"
            and selection.status in {"awaiting_stamp", "failed"}
        ]
        if not candidates:
            raise DeliveryBatchError("当前交付批次没有等待回写的盖章文件。")

        output_directory = self._ensure_output_directory(batch)
        pdf_directory = output_directory / "资质PDF"
        pdf_directory.mkdir(parents=True, exist_ok=True)
        delivered = 0
        copied = 0
        failed = 0
        for selection in candidates:
            file_name = Path(selection.archive_file_path).name
            explicit_failure = failures.get(file_name.casefold())
            if explicit_failure:
                self._mark_selection_failed(selection.selection_id, explicit_failure)
                self._replace_direct_failure(selection, explicit_failure)
                failed += 1
                continue

            stamped_path = stamped_archive / file_name
            try:
                source_decision = evaluate_qualification_paths(
                    self.paths, [selection.archive_file_path]
                )[0]
                if not source_decision.selectable:
                    raise DeliveryBatchError(
                        source_decision.restriction_message or "来源合并资质当前禁止交付。"
                    )
                if not stamped_path.is_file():
                    raise DeliveryBatchError(f"盖章归档缺少文件：{file_name}")
                document_id, version_id = self._register_restamped_file(
                    selection,
                    stamped_path=stamped_path,
                    stamp_name=stamp_name,
                    archive_batch_name=archive_batch_name,
                )
                self._register_monitor_stamped_link(
                    merged_file_path=Path(selection.archive_file_path),
                    stamped_file_path=stamped_path,
                    stamp_name=stamp_name,
                    archive_batch_name=archive_batch_name,
                )
                digest = self._document_version_hash(version_id)
                was_copied = _copy_verified_file(
                    stamped_path,
                    pdf_directory / stamped_path.name,
                    expected_hash=digest,
                )
                self._mark_restamp_selection_delivered(
                    selection.selection_id,
                    document_id=document_id,
                    document_version_id=version_id,
                    stamp_name=stamp_name,
                    archive_batch_name=archive_batch_name,
                    archive_file_path=stamped_path,
                )
                self._clear_direct_failures(selection.request_item_id)
                delivered += 1
                copied += int(was_copied)
            except (DeliveryBatchError, OSError) as exc:
                reason = str(exc) or "盖章结果写入交付批次失败。"
                self._mark_selection_failed(selection.selection_id, reason)
                self._replace_direct_failure(selection, reason)
                failed += 1

        next_status = "processing" if failed else "awaiting_confirmation"
        self._update_batch_status(batch_id, next_status, output_directory)
        return RestampDeliveryResult(
            batch_id=batch_id,
            output_directory=output_directory,
            pdf_directory=pdf_directory,
            delivered_selection_count=delivered,
            copied_file_count=copied,
            failed_selection_count=failed,
        )

    def _replace_missing_result(
        self,
        batch_id: str,
        item: DeliveryRequestItem,
        *,
        category: str,
        reason: str,
    ) -> None:
        self._clear_missing_result(item.request_item_id, category)
        self.record_not_delivered(
            batch_id,
            request_item_id=item.request_item_id,
            original_name=item.original_name,
            category=category,
            reason=reason,
        )

    def _clear_missing_result(self, request_item_id: str, category: str) -> None:
        with self.ledger.connect() as connection:
            connection.execute(
                "DELETE FROM delivery_not_delivered_items WHERE request_item_id=? AND category=?",
                (request_item_id, category),
            )

    def _ensure_output_directory(self, batch: DeliveryBatch) -> Path:
        if batch.output_directory:
            return Path(batch.output_directory)
        base_name = _safe_file_name(batch.display_name)
        candidate = self.paths.delivery_files / base_name
        with self.ledger.connect() as connection:
            owner = connection.execute(
                "SELECT batch_id FROM delivery_batches WHERE output_directory=?",
                (str(candidate),),
            ).fetchone()
        if (owner is not None and str(owner[0]) != batch.batch_id) or (
            owner is None and candidate.exists()
        ):
            candidate = self.paths.delivery_files / f"{base_name}_{batch.batch_id[-8:]}"
        return candidate

    def _document_version_hash(self, document_version_id: str) -> str:
        with self.ledger.connect() as connection:
            row = connection.execute(
                "SELECT sha256 FROM document_versions WHERE document_version_id=?",
                (document_version_id,),
            ).fetchone()
        if row is None:
            raise DeliveryBatchError("选择时的文件版本记录不存在，请重新搜索选择。")
        return str(row[0])

    def _mark_selection_delivered(self, selection_id: str) -> None:
        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_selections SET status='delivered',failure_reason=NULL,"
                "updated_at=? WHERE selection_id=?",
                (now, selection_id),
            )
            connection.execute(
                "UPDATE delivery_request_items SET match_status='delivered',updated_at=? "
                "WHERE request_item_id=(SELECT request_item_id FROM delivery_selections "
                "WHERE selection_id=?)",
                (now, selection_id),
            )

    def _mark_selection_failed(self, selection_id: str, reason: str) -> None:
        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_selections SET status='failed',failure_reason=?,updated_at=? "
                "WHERE selection_id=?",
                (reason, now, selection_id),
            )

    def _replace_direct_failure(self, selection: DeliverySelection, reason: str) -> None:
        category = _direct_failure_category(reason)
        self._clear_direct_failures(selection.request_item_id)
        item = self._require_request_item(selection.batch_id, selection.request_item_id)
        self.record_not_delivered(
            selection.batch_id,
            request_item_id=selection.request_item_id,
            original_name=item.original_name,
            category=category,
            reason=reason,
            archive_name=selection.archive_name,
            file_path=selection.archive_file_path,
        )

    def _clear_direct_failures(self, request_item_id: str) -> None:
        with self.ledger.connect() as connection:
            connection.execute(
                "DELETE FROM delivery_not_delivered_items WHERE request_item_id=? "
                "AND category IN ('expired_or_isolated','file_missing','version_changed',"
                "'name_collision','delivery_copy_failed')",
                (request_item_id,),
            )

    def _update_batch_status(
        self, batch_id: str, status_value: str, output_directory: Path
    ) -> None:
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_batches SET status=?,output_directory=?,updated_at=? "
                "WHERE batch_id=?",
                (status_value, str(output_directory), _now(), batch_id),
            )

    def _direct_delivery_next_status(self, batch_id: str, *, failed_count: int) -> str:
        if failed_count:
            return "processing"
        with self.ledger.connect() as connection:
            restamp_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM delivery_selections WHERE batch_id=? "
                    "AND processing_route='restamp' AND status!='delivered'",
                    (batch_id,),
                ).fetchone()[0]
            )
        return "awaiting_stamp" if restamp_count else "awaiting_confirmation"

    def update_batch(
        self,
        batch_id: str,
        *,
        display_name: str | None = None,
        output_directory: Path | None = None,
    ) -> DeliveryBatch:
        batch = self._require_editable_batch(batch_id)
        name = batch.display_name
        if display_name is not None:
            name = display_name.strip()
            if not name:
                raise DeliveryBatchError("交付批次名称不能为空。")
        directory = batch.output_directory
        if output_directory is not None:
            candidate = output_directory.resolve()
            if not candidate.is_absolute():
                raise DeliveryBatchError("交付输出目录必须是绝对路径。")
            _validate_delivery_output_directory(self.paths, candidate)
            if (
                batch.status in {"completed", "partial_completed"}
                and batch.output_directory
                and candidate != Path(batch.output_directory).resolve()
            ):
                raise DeliveryBatchError("已完成批次不能再修改交付输出目录。")
            with self.ledger.connect() as connection:
                owner = connection.execute(
                    "SELECT batch_id FROM delivery_batches "
                    "WHERE output_directory=? AND batch_id!=?",
                    (str(candidate), batch_id),
                ).fetchone()
            if owner is not None:
                raise DeliveryBatchError("该交付输出目录已被其他批次使用。")
            directory = str(candidate)
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_batches SET display_name=?,output_directory=?,updated_at=? "
                "WHERE batch_id=?",
                (name, directory, _now(), batch_id),
            )
        updated = self.get_batch(batch_id)
        assert updated is not None
        return updated

    def cancel_batch(self, batch_id: str) -> DeliveryBatch:
        self._require_editable_batch(batch_id)
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_batches SET status='cancelled',completed_at=?,updated_at=? "
                "WHERE batch_id=?",
                (_now(), _now(), batch_id),
            )
        cancelled = self.get_batch(batch_id)
        assert cancelled is not None
        return cancelled

    def list_batches(self) -> list[DeliveryBatch]:
        with self.ledger.connect() as connection:
            rows = connection.execute(
                "SELECT batch_id FROM delivery_batches ORDER BY created_at DESC"
            ).fetchall()
        return [batch for row in rows if (batch := self.get_batch(str(row[0]))) is not None]

    def get_batch(self, batch_id: str) -> DeliveryBatch | None:
        with self.ledger.connect() as connection:
            row = connection.execute(
                "SELECT * FROM delivery_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        if row is None:
            return None
        return DeliveryBatch(
            batch_id=str(row["batch_id"]),
            display_name=str(row["display_name"]),
            status=str(row["status"]),
            output_directory=row["output_directory"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            completed_at=row["completed_at"],
            request_items=tuple(self._request_items(batch_id)),
            selections=tuple(self._selections(batch_id)),
            not_delivered_items=tuple(self._not_delivered_items(batch_id)),
        )

    def _resolve_merged_binding(self, file_path: Path) -> tuple[str, str, str]:
        resolved = str(file_path.resolve())
        with self.ledger.connect() as connection:
            rows = connection.execute(
                """SELECT p.product_id,d.document_id,dv.document_version_id
                FROM product_document_relations r
                JOIN products p ON p.product_id=r.product_id
                JOIN document_versions dv ON dv.document_version_id=r.document_version_id
                JOIN documents d ON d.document_id=dv.document_id
                WHERE r.relation_type='merged_archive' AND r.is_active=1
                      AND d.file_path=?
                ORDER BY dv.version_number DESC""",
                (resolved,),
            ).fetchall()
        unique = {(str(row[0]), str(row[1]), str(row[2])) for row in rows}
        if len(unique) != 1:
            raise DeliveryBatchError("所选合并资质未建立唯一档案袋和文件版本关系。")
        return next(iter(unique))

    def _resolve_stamped_binding(
        self, document: CatalogDocumentRecord
    ) -> tuple[tuple[str, str, str], str]:
        monitor_path = monitor_database_path(self.paths)
        merged_paths: set[str] = set()
        if monitor_path.is_file():
            with sqlite3.connect(monitor_path) as connection:
                rows = connection.execute(
                    "SELECT merged_file_path FROM monitor_stamped_links WHERE file_path=?",
                    (str(Path(document.file_path).resolve()),),
                ).fetchall()
            merged_paths = {str(Path(row[0]).resolve()) for row in rows}
        if len(merged_paths) != 1:
            raise DeliveryBatchError("已盖章资质无法唯一关联来源合并版本，不能正式交付。")
        merged_binding = self._resolve_merged_binding(Path(next(iter(merged_paths))))
        stamped_binding = self._register_related_stamped(document, merged_binding[0])
        return stamped_binding, merged_binding[2]

    def _register_related_stamped(
        self, document: CatalogDocumentRecord, product_id: str
    ) -> tuple[str, str, str]:
        path = Path(document.file_path).resolve()
        normalized = normalize_product_name(document.file_name)
        document_id, version_id = self._register_stamped_document(
            path=path,
            product_id=product_id,
            stamp_name=document.stamp_name or "未命名印章",
            archive_batch_name=document.batch_name,
            display_name=document.display_name,
            normalized_name=document.normalized_name or normalized.normalized_name,
            product_code=document.product_code or normalized.product_code,
        )
        return product_id, document_id, version_id

    def _register_restamped_file(
        self,
        selection: DeliverySelection,
        *,
        stamped_path: Path,
        stamp_name: str,
        archive_batch_name: str,
    ) -> tuple[str, str]:
        normalized = normalize_product_name(stamped_path.name)
        return self._register_stamped_document(
            path=stamped_path,
            product_id=selection.product_id,
            stamp_name=stamp_name,
            archive_batch_name=archive_batch_name,
            display_name=normalized.display_name,
            normalized_name=normalized.normalized_name,
            product_code=normalized.product_code,
        )

    def _register_stamped_document(
        self,
        *,
        path: Path,
        product_id: str,
        stamp_name: str,
        archive_batch_name: str,
        display_name: str,
        normalized_name: str,
        product_code: str | None,
    ) -> tuple[str, str]:
        path = path.resolve()
        digest = _sha256(path)
        relative = path.relative_to(self.paths.completed_archives.resolve()).as_posix()
        batch_id = _stable_id("BATCH", "local", "stamped", stamp_name, archive_batch_name)
        document_id = _stable_id("DOC", "local", "stamped", relative)
        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO repositories "
                "(repository_id,display_name,repository_type,created_at,updated_at) "
                "VALUES('local','本地资料库','local',?,?)",
                (now, now),
            )
            connection.execute(
                """INSERT OR IGNORE INTO archive_batches (
                batch_id,repository_id,batch_name,archive_kind,stamp_name,
                archived_at,entity_version,updated_at) VALUES(?,?,?,?,?,?,1,?)""",
                (batch_id, "local", archive_batch_name, "stamped", stamp_name, now, now),
            )
            connection.execute(
                """INSERT INTO documents (
                document_id,batch_id,source_type,stamp_name,file_name,display_name,
                normalized_name,product_code,file_path,file_size,sha256,
                entity_version,occurred_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?)
                ON CONFLICT(document_id) DO UPDATE SET file_path=excluded.file_path,
                file_size=excluded.file_size,sha256=excluded.sha256,updated_at=excluded.updated_at""",
                (
                    document_id,
                    batch_id,
                    "stamped",
                    stamp_name,
                    path.name,
                    display_name,
                    normalized_name,
                    product_code,
                    str(path),
                    path.stat().st_size,
                    digest,
                    now,
                    now,
                ),
            )
        version_id = self.ledger.register_document_version(
            document_id, sha256=digest, file_size=path.stat().st_size, page_count=None
        )
        with self.ledger.connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO document_locations (
                location_id,document_version_id,repository_id,batch_id,relative_path,
                document_role,observed_at,is_available) VALUES(?,?,?,?,?,'stamped_archive',?,1)""",
                (
                    _stable_id("LOC", version_id, "local", relative, "stamped_archive"),
                    version_id,
                    "local",
                    batch_id,
                    relative,
                    now,
                ),
            )
            connection.execute(
                """INSERT OR IGNORE INTO product_document_relations (
                relation_id,product_id,document_version_id,batch_id,relation_type,is_active,created_at
                ) VALUES(?,?,?,?, 'stamped_archive',1,?)""",
                (
                    _stable_id("PRODREL", product_id, version_id, batch_id, "stamped_archive"),
                    product_id,
                    version_id,
                    batch_id,
                    now,
                ),
            )
        return document_id, version_id

    def _register_monitor_stamped_link(
        self,
        *,
        merged_file_path: Path,
        stamped_file_path: Path,
        stamp_name: str,
        archive_batch_name: str,
    ) -> None:
        repository = MonitorRepository(monitor_database_path(self.paths))
        repository.ensure_schema()
        with sqlite3.connect(repository.database_path) as connection:
            connection.execute(
                "DELETE FROM monitor_stamped_links WHERE file_path=?",
                (str(stamped_file_path.resolve()),),
            )
            connection.execute(
                "INSERT INTO monitor_stamped_links "
                "(merged_file_path,stamp_name,batch_name,file_path,indexed_at) "
                "VALUES(?,?,?,?,?)",
                (
                    str(merged_file_path.resolve()),
                    stamp_name,
                    archive_batch_name,
                    str(stamped_file_path.resolve()),
                    _now(),
                ),
            )

    def _mark_restamp_selection_delivered(
        self,
        selection_id: str,
        *,
        document_id: str,
        document_version_id: str,
        stamp_name: str,
        archive_batch_name: str,
        archive_file_path: Path,
    ) -> None:
        now = _now()
        with self.ledger.connect() as connection:
            connection.execute(
                "UPDATE delivery_selections SET document_id=?,document_version_id=?,"
                "stamp_name=?,archive_batch_name=?,archive_file_path=?,status='delivered',"
                "failure_reason=NULL,updated_at=? WHERE selection_id=?",
                (
                    document_id,
                    document_version_id,
                    stamp_name,
                    archive_batch_name,
                    str(archive_file_path.resolve()),
                    now,
                    selection_id,
                ),
            )
            connection.execute(
                "UPDATE delivery_request_items SET match_status='delivered',updated_at=? "
                "WHERE request_item_id=(SELECT request_item_id FROM delivery_selections "
                "WHERE selection_id=?)",
                (now, selection_id),
            )

    def _require_batch(self, batch_id: str) -> DeliveryBatch:
        batch = self.get_batch(batch_id)
        if batch is None:
            raise DeliveryBatchError("没有找到交付批次。")
        return batch

    def _require_editable_batch(self, batch_id: str) -> DeliveryBatch:
        batch = self._require_batch(batch_id)
        if batch.status in TERMINAL_DELIVERY_BATCH_STATUSES:
            raise DeliveryBatchError("交付批次已经结束，只能查看或按历史快照重新生成。")
        return batch

    def _require_request_item(self, batch_id: str, request_item_id: str) -> DeliveryRequestItem:
        item = next(
            (
                item
                for item in self._request_items(batch_id)
                if item.request_item_id == request_item_id
            ),
            None,
        )
        if item is None:
            raise DeliveryBatchError("没有找到该交付批次的客户商品。")
        return item

    def _request_items(self, batch_id: str) -> list[DeliveryRequestItem]:
        with self.ledger.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM delivery_request_items WHERE batch_id=? "
                "ORDER BY request_order,created_at,request_item_id",
                (batch_id,),
            ).fetchall()
        allowed = DeliveryRequestItem.__dataclass_fields__
        return [DeliveryRequestItem(**{key: row[key] for key in allowed}) for row in rows]

    def _selections(self, batch_id: str) -> list[DeliverySelection]:
        with self.ledger.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM delivery_selections WHERE batch_id=? "
                "ORDER BY created_at,selection_id",
                (batch_id,),
            ).fetchall()
        allowed = DeliverySelection.__dataclass_fields__
        return [DeliverySelection(**{key: row[key] for key in allowed}) for row in rows]

    def _selection_by_id(self, selection_id: str) -> DeliverySelection:
        result = self._selection_by_id_or_none(selection_id)
        assert result is not None
        return result

    def _selection_by_id_or_none(self, selection_id: str) -> DeliverySelection | None:
        with self.ledger.connect() as connection:
            row = connection.execute(
                "SELECT * FROM delivery_selections WHERE selection_id=?", (selection_id,)
            ).fetchone()
        if row is None:
            return None
        allowed = DeliverySelection.__dataclass_fields__
        return DeliverySelection(**{key: row[key] for key in allowed})

    def _not_delivered_items(self, batch_id: str) -> list[DeliveryNotDeliveredItem]:
        with self.ledger.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM delivery_not_delivered_items WHERE batch_id=? ORDER BY created_at",
                (batch_id,),
            ).fetchall()
        return [DeliveryNotDeliveredItem(**dict(row)) for row in rows]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _rank_delivery_candidates(
    candidates: list[dict[str, object]],
    *,
    brand: str | None,
    specification: str | None,
) -> list[dict[str, object]]:
    brand_hint = _compact_match_hint(brand)
    specification_hint = _compact_match_hint(specification)

    def rank(candidate: dict[str, object]) -> int:
        searchable = _compact_match_hint(
            f"{candidate.get('display_name', '')} {candidate.get('file_name', '')}"
        )
        bonus = 0
        if brand_hint and brand_hint in searchable:
            bonus += 80
        if specification_hint and specification_hint in searchable:
            bonus += 40
        return int(candidate.get("score", 0)) + bonus

    return sorted(candidates, key=rank, reverse=True)


def _compact_match_hint(value: object) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", str(value or "")).lower()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stable_id(prefix: str, *parts: str) -> str:
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]}"


def _source_label(source_type: str) -> str:
    return "已盖章归档" if source_type == "stamped" else "合并完成归档"


def _safe_file_name(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", value).strip(" ._")
    return cleaned or "交付批次"


def _validate_delivery_output_directory(paths: ProjectPaths, candidate: Path) -> None:
    application_directory = _application_directory()
    if candidate == application_directory or candidate.is_relative_to(application_directory):
        raise DeliveryBatchError("交付输出目录不能设置在程序安装目录中。")
    protected_roots = (
        paths.original_documents,
        paths.merged_documents,
        paths.stamped_documents,
        paths.completed_archives,
        paths.expired_archives,
        paths.system_data,
    )
    for protected in protected_roots:
        if candidate == protected or candidate.is_relative_to(protected):
            raise DeliveryBatchError(
                "交付输出目录不能设置在正式归档、隔离区、系统数据或处理目录中。"
            )


def _application_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _copy_verified_file(source: Path, target: Path, *, expected_hash: str) -> bool:
    if target.exists():
        if not target.is_file() or _sha256(target) != expected_hash:
            raise DeliveryBatchError(
                f"交付目录存在同名但内容不同的文件：{target.name}，请先处理名称冲突。"
            )
        return False

    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        if _sha256(temporary) != expected_hash:
            raise OSError(f"复制后校验失败：{source.name}")
        if _sha256(source) != expected_hash:
            raise DeliveryBatchError(f"复制过程中归档文件内容发生变化：{source.name}，请重新选择。")
        if target.exists():
            if target.is_file() and _sha256(target) == expected_hash:
                return False
            raise DeliveryBatchError(
                f"交付目录存在同名但内容不同的文件：{target.name}，请先处理名称冲突。"
            )
        temporary.rename(target)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _direct_failure_category(reason: str) -> str:
    if "过期" in reason or "隔离" in reason or "禁止" in reason:
        return "expired_or_isolated"
    if "不存在" in reason:
        return "file_missing"
    if "内容已变化" in reason or "文件版本" in reason or "内容发生变化" in reason:
        return "version_changed"
    if "同名但内容不同" in reason:
        return "name_collision"
    return "delivery_copy_failed"
