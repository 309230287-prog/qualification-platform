from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.services.product_name_normalizer import normalize_product_name

if TYPE_CHECKING:
    from app.services.sync_state_service import SyncTask

# The change-package protocol remains at v1. Database schema migrations evolve independently.
LEDGER_SCHEMA_VERSION = 1
DATABASE_SCHEMA_VERSION = 14
RESULT_SCHEMA_VERSION = 1
CERTIFICATES_SCHEMA_VERSION = 1
_LEDGER_BUSY_TIMEOUT_MS = 5000
_CORE_CERTIFICATE_SLOT_TYPES = (
    "business_license",
    "food_production_license",
    "food_operation_license",
    "food_related",
    "inspection_report",
    "other_materials",
)
_REQUIRED_CERTIFICATE_SLOT_LABELS = {
    "business_license": "营业执照",
    "food_production_license": "食品生产许可证",
    "inspection_report": "检测报告",
}
_COMPANY_MATCH_SLOT_LABELS = {
    "food_production_license": "食品生产许可证公司名称",
    "food_operation_license": "食品经营许可证公司名称",
    "inspection_report": "检测报告公司名称",
}
_REPORT_COMPANY_ROLE_PRIORITY = (
    "委托单位",
    "委托方",
    "委托人",
    "送检单位",
    "送样单位",
    "受检单位",
    "报检单位",
    "样品提供单位",
    "客户名称",
)


class LedgerConflictError(ValueError):
    pass


@dataclass(frozen=True)
class LedgerMigrationResult:
    database_path: Path
    document_count: int
    certificate_count: int
    backup_paths: tuple[Path, ...]
    migration_report_path: Path


@dataclass(frozen=True)
class LedgerMergeResult:
    applied_count: int
    duplicate_count: int
    stale_count: int
    conflict_count: int


@dataclass(frozen=True)
class SnapshotResult:
    version: str
    snapshot_path: Path
    sha256: str
    size: int
    record_count: int
    current_path: Path


@dataclass(frozen=True)
class MirrorRefreshResult:
    version: str
    mirror_path: Path
    synced_at: str
    offline: bool


@dataclass(frozen=True)
class RepositoryLedgerMergeResult:
    merge_result: LedgerMergeResult
    snapshot: SnapshotResult | None
    package_count: int
    working_ledger_path: Path


@dataclass(frozen=True)
class ProductBagRegistrationResult:
    product_id: str
    document_id: str
    document_version_id: str
    slot_types: tuple[str, ...]


@dataclass(frozen=True)
class ArchivedDocumentRegistrationResult:
    document_id: str
    document_version_id: str
    product_bag: ProductBagRegistrationResult


@dataclass(frozen=True)
class CertificateReuseDecision:
    decision: str
    certificate_entity_id: str
    certificate_entity_version_id: str
    reuse_candidate_id: str | None = None


@dataclass(frozen=True)
class ReplayCandidateImportResult:
    processing_run_id: str
    product_count: int
    page_count: int
    certificate_count: int
    field_count: int
    pending_page_count: int


class UnifiedLedger:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {_LEDGER_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ensure_schema(self, *, target_version: int = DATABASE_SCHEMA_VERSION) -> None:
        if target_version not in range(1, DATABASE_SCHEMA_VERSION + 1):
            raise ValueError(f"不支持的台账数据库版本：{target_version}")
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repositories (
                    repository_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    repository_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS archive_batches (
                    batch_id TEXT PRIMARY KEY,
                    repository_id TEXT NOT NULL,
                    batch_name TEXT NOT NULL,
                    archive_kind TEXT NOT NULL,
                    stamp_name TEXT,
                    archived_at TEXT,
                    entity_version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    UNIQUE(repository_id, archive_kind, stamp_name, batch_name)
                );
                CREATE TABLE IF NOT EXISTS documents (
                    document_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    stamp_name TEXT,
                    file_name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    normalized_name TEXT NOT NULL,
                    product_code TEXT,
                    file_path TEXT NOT NULL,
                    file_size INTEGER,
                    sha256 TEXT,
                    entity_version INTEGER NOT NULL DEFAULT 1,
                    occurred_at TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(batch_id, source_type, stamp_name, file_name)
                );
                CREATE INDEX IF NOT EXISTS idx_documents_normalized_name
                    ON documents(normalized_name);
                CREATE INDEX IF NOT EXISTS idx_documents_sha256
                    ON documents(sha256);
                CREATE TABLE IF NOT EXISTS document_relations (
                    relation_id TEXT PRIMARY KEY,
                    parent_document_id TEXT NOT NULL,
                    child_document_id TEXT NOT NULL,
                    relation_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(parent_document_id, child_document_id, relation_type)
                );
                CREATE TABLE IF NOT EXISTS certificate_dates (
                    certificate_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 0,
                    certificate_type TEXT NOT NULL,
                    key_date TEXT,
                    expiry_date TEXT,
                    status TEXT NOT NULL,
                    days_until_expiry INTEGER,
                    rule_code TEXT,
                    evidence_page INTEGER,
                    evidence_label TEXT,
                    evidence_text TEXT,
                    evidence_source TEXT,
                    entity_version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    UNIQUE(document_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS isolation_records (
                    isolation_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL UNIQUE,
                    isolation_state TEXT NOT NULL,
                    isolated_at TEXT,
                    clear_after TEXT,
                    cleared_at TEXT,
                    confirmed_at TEXT,
                    note TEXT,
                    entity_version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stamps (
                    stamp_id TEXT PRIMARY KEY,
                    stamp_name TEXT NOT NULL UNIQUE,
                    file_name TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    entity_version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_packages (
                    package_id TEXT PRIMARY KEY,
                    repository_id TEXT,
                    terminal_id TEXT,
                    package_sha256 TEXT NOT NULL,
                    event_count INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_events (
                    event_id TEXT PRIMARY KEY,
                    package_id TEXT,
                    repository_id TEXT NOT NULL,
                    terminal_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    entity_version INTEGER NOT NULL,
                    operation TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    result TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ledger_conflicts (
                    conflict_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    current_version INTEGER NOT NULL,
                    incoming_version INTEGER NOT NULL,
                    current_payload_json TEXT NOT NULL,
                    incoming_payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );
                """
            )
            connection.execute(
                """INSERT OR IGNORE INTO schema_migrations(
                    version, applied_at, source
                ) VALUES (?, ?, ?)""",
                (1, _now_iso(), "unified-ledger-v1"),
            )
            if target_version >= 2:
                _ensure_monitor_schema_v2(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (2, _now_iso(), "monitor-refactor-v2"),
                )
            if target_version >= 3:
                _ensure_monitor_schema_v3(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (3, _now_iso(), "monitor-manual-review-v3"),
                )
            if target_version >= 4:
                _ensure_monitor_schema_v4(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (4, _now_iso(), "monitor-ocr-runtime-errors-v4"),
                )
            if target_version >= 5:
                _ensure_monitor_schema_v5(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (5, _now_iso(), "monitor-field-company-role-v5"),
                )
            if target_version >= 6:
                _ensure_monitor_schema_v6(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (6, _now_iso(), "monitor-shadow-results-v6"),
                )
            if target_version >= 7:
                _ensure_monitor_schema_v7(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (7, _now_iso(), "monitor-certificate-reuse-v7"),
                )
            if target_version >= 8:
                _ensure_monitor_schema_v8(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (8, _now_iso(), "monitor-replay-candidates-v8"),
                )
            if target_version >= 9:
                _ensure_monitor_schema_v9(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (9, _now_iso(), "monitor-frozen-certificate-snapshot-v9"),
                )
            if target_version >= 10:
                _ensure_monitor_schema_v10(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (10, _now_iso(), "monitor-ingestion-events-v10"),
                )
            if target_version >= 11:
                _ensure_monitor_schema_v11(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (11, _now_iso(), "monitor-ingestion-identity-v11"),
                )
            if target_version >= 12:
                _ensure_monitor_schema_v12(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (12, _now_iso(), "monitor-task-lease-v12"),
                )
            if target_version >= 13:
                _ensure_monitor_schema_v13(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (13, _now_iso(), "monitor-result-binding-row-version-v13"),
                )
            if target_version >= 14:
                _ensure_monitor_schema_v14(connection)
                connection.execute(
                    """INSERT OR IGNORE INTO schema_migrations(
                        version, applied_at, source
                    ) VALUES (?, ?, ?)""",
                    (14, _now_iso(), "certificate-ruleset-version-v14"),
                )
            if target_version >= 6:
                _ensure_documented_monitor_contract_views(connection)
            _sync_ledger_meta(connection, target_version=target_version)

    def table_names(self) -> set[str]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        return {str(row[0]) for row in rows}

    def fetch_documents(self) -> list[dict[str, Any]]:
        return self._fetch_all("SELECT * FROM documents ORDER BY document_id")

    def fetch_certificate_dates(self) -> list[dict[str, Any]]:
        return self._fetch_all("SELECT * FROM certificate_dates ORDER BY certificate_id")

    def fetch_conflicts(self) -> list[dict[str, Any]]:
        return self._fetch_all("SELECT * FROM ledger_conflicts ORDER BY created_at")

    def fetch_current_product_archive_versions(
        self, *, repository_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        repository_filter = "AND ab.repository_id=?" if repository_id is not None else ""
        parameters: tuple[str, ...] = (repository_id,) if repository_id is not None else ()
        return self._fetch_all_with_parameters(
            f"""SELECT p.product_id, p.display_name, p.normalized_name,
                       dv.document_version_id, dv.sha256, dv.file_size, dv.page_count,
                       ab.repository_id,
                       COALESCE(
                           (
                               SELECT dl.relative_path
                               FROM document_locations dl
                               WHERE dl.document_version_id=dv.document_version_id
                                 AND dl.repository_id=ab.repository_id
                                 AND dl.is_available=1
                               ORDER BY dl.observed_at DESC
                               LIMIT 1
                           ),
                           d.file_path
                       ) AS relative_path
                FROM product_document_relations pdr
                JOIN products p ON p.product_id=pdr.product_id
                JOIN document_versions dv
                  ON dv.document_version_id=pdr.document_version_id
                JOIN documents d ON d.document_id=dv.document_id
                JOIN archive_batches ab ON ab.batch_id=pdr.batch_id
                WHERE pdr.is_active=1
                  AND pdr.relation_type='merged_archive'
                  AND dv.version_number=(
                      SELECT MAX(newer.version_number)
                      FROM document_versions newer
                      WHERE newer.document_id=dv.document_id
                  )
                  {repository_filter}
                ORDER BY p.display_name, dv.document_version_id""",
            parameters,
        )

    def register_archived_document(
        self,
        *,
        repository_id: str,
        batch_name: str,
        archive_kind: str,
        file_name: str,
        display_name: str,
        normalized_name: str,
        product_code: str | None,
        file_path: str,
        relative_path: str,
        sha256: str,
        file_size: int | None,
        page_count: int | None,
        stamp_name: str | None = None,
        document_role: str = "merged_archive",
    ) -> ArchivedDocumentRegistrationResult:
        self.ensure_schema()
        digest = _validate_sha256(sha256)
        now = _now_iso()
        batch_id = _stable_id(
            "BATCH",
            repository_id,
            archive_kind,
            str(stamp_name or ""),
            batch_name,
        )
        document_id = _stable_id("DOC", repository_id, archive_kind, relative_path)
        with self.connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO repositories (
                    repository_id, display_name, repository_type, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)""",
                (repository_id, repository_id, repository_id, now, now),
            )
            connection.execute(
                """INSERT OR IGNORE INTO archive_batches (
                    batch_id, repository_id, batch_name, archive_kind, stamp_name,
                    archived_at, entity_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
                (
                    batch_id,
                    repository_id,
                    batch_name,
                    archive_kind,
                    stamp_name,
                    now,
                    now,
                ),
            )
            connection.execute(
                "UPDATE archive_batches SET updated_at=? WHERE batch_id=?",
                (now, batch_id),
            )
            connection.execute(
                """INSERT INTO documents (
                    document_id, batch_id, source_type, stamp_name, file_name,
                    display_name, normalized_name, product_code, file_path,
                    file_size, sha256, entity_version, occurred_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    batch_id=excluded.batch_id,
                    file_name=excluded.file_name,
                    display_name=excluded.display_name,
                    normalized_name=excluded.normalized_name,
                    product_code=excluded.product_code,
                    file_path=excluded.file_path,
                    file_size=excluded.file_size,
                    sha256=excluded.sha256,
                    updated_at=excluded.updated_at""",
                (
                    document_id,
                    batch_id,
                    archive_kind,
                    stamp_name,
                    file_name,
                    display_name,
                    normalized_name,
                    product_code,
                    file_path,
                    file_size,
                    digest,
                    now,
                    now,
                ),
            )
        document_version_id = self.register_document_version(
            document_id,
            sha256=digest,
            file_size=file_size,
            page_count=page_count,
        )
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO document_locations (
                    location_id, document_version_id, repository_id, batch_id,
                    relative_path, document_role, observed_at, is_available
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(
                    document_version_id, repository_id, batch_id, relative_path,
                    document_role
                ) DO UPDATE SET observed_at=excluded.observed_at,
                    is_available=1""",
                (
                    _stable_id(
                        "LOC",
                        document_version_id,
                        repository_id,
                        relative_path,
                        document_role,
                    ),
                    document_version_id,
                    repository_id,
                    batch_id,
                    relative_path,
                    document_role,
                    now,
                ),
            )
        product_bag = self.register_product_bag_for_document_version(
            document_version_id,
            repository_id=repository_id,
            batch_id=batch_id,
        )
        return ArchivedDocumentRegistrationResult(
            document_id=document_id,
            document_version_id=document_version_id,
            product_bag=product_bag,
        )

    def register_document_version(
        self,
        document_id: str,
        *,
        sha256: str,
        file_size: int | None,
        page_count: int | None,
        mime_type: str = "application/pdf",
    ) -> str:
        self.ensure_schema()
        digest = _validate_sha256(sha256)
        with self.connect() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM documents WHERE document_id=?", (document_id,)
                ).fetchone()
                is None
            ):
                raise ValueError(f"文档不存在：{document_id}")
            existing = connection.execute(
                """SELECT document_version_id FROM document_versions
                WHERE document_id=? AND sha256=?""",
                (document_id, digest),
            ).fetchone()
            if existing is not None:
                return str(existing[0])
            version_number = int(
                connection.execute(
                    """SELECT COALESCE(MAX(version_number), 0) + 1
                    FROM document_versions WHERE document_id=?""",
                    (document_id,),
                ).fetchone()[0]
            )
            version_id = _stable_id("DOCVER", document_id, digest)
            now = _now_iso()
            connection.execute(
                """INSERT INTO document_versions (
                    document_version_id, document_id, version_number, sha256,
                    file_size, page_count, mime_type, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    version_id,
                    document_id,
                    version_number,
                    digest,
                    file_size,
                    page_count,
                    mime_type,
                    now,
                    now,
                ),
            )
        return version_id

    def register_product_bag_for_document_version(
        self,
        document_version_id: str,
        *,
        repository_id: str | None = None,
        batch_id: str | None = None,
    ) -> ProductBagRegistrationResult:
        self.ensure_schema()
        with self.connect() as connection:
            row = connection.execute(
                """SELECT d.document_id, d.batch_id, d.display_name,
                          d.normalized_name, d.product_code
                FROM document_versions dv
                JOIN documents d ON d.document_id = dv.document_id
                WHERE dv.document_version_id=?""",
                (document_version_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"文档版本不存在：{document_version_id}")
            resolved_batch_id = batch_id or str(row["batch_id"])
            batch_row = connection.execute(
                "SELECT repository_id FROM archive_batches WHERE batch_id=?",
                (resolved_batch_id,),
            ).fetchone()
            resolved_repository_id = repository_id or (
                str(batch_row["repository_id"]) if batch_row is not None else "local"
            )
            product_id = _stable_id(
                "PROD",
                resolved_repository_id,
                str(row["document_id"]),
            )
            now = _now_iso()
            connection.execute(
                """INSERT INTO products (
                    product_id, display_name, normalized_name, product_code,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    normalized_name=excluded.normalized_name,
                    product_code=excluded.product_code,
                    updated_at=excluded.updated_at""",
                (
                    product_id,
                    row["display_name"],
                    row["normalized_name"],
                    row["product_code"],
                    now,
                    now,
                ),
            )
            connection.execute(
                """INSERT INTO product_name_history (
                    history_id, product_id, display_name, normalized_name,
                    source_document_version_id, changed_at, change_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, display_name, normalized_name) DO NOTHING""",
                (
                    _stable_id(
                        "PRODNAME",
                        product_id,
                        str(row["display_name"]),
                        str(row["normalized_name"]),
                    ),
                    product_id,
                    row["display_name"],
                    row["normalized_name"],
                    document_version_id,
                    now,
                    "initial_archive_filename",
                ),
            )
            relation_id = _stable_id(
                "PRODREL",
                product_id,
                document_version_id,
                resolved_batch_id,
                "merged_archive",
            )
            connection.execute(
                """INSERT INTO product_document_relations (
                    relation_id, product_id, document_version_id, batch_id,
                    relation_type, is_active, created_at
                ) VALUES (?, ?, ?, ?, 'merged_archive', 1, ?)
                ON CONFLICT(product_id, document_version_id, batch_id, relation_type)
                DO UPDATE SET is_active=1""",
                (
                    relation_id,
                    product_id,
                    document_version_id,
                    resolved_batch_id,
                    now,
                ),
            )
            # 已有槽位保持原 order 不动，缺失的新槽位追加到末尾——
            # 避免与表上 UNIQUE(product_id, slot_order) 约束冲突
            # （老档案袋是 4 槽位，直接按 1-5 插入会撞 order）。
            existing_slot_types = {
                str(row["slot_type"])
                for row in connection.execute(
                    "SELECT slot_type FROM product_certificate_slots WHERE product_id=?",
                    (product_id,),
                ).fetchall()
            }
            next_order = int(
                connection.execute(
                    """SELECT COALESCE(MAX(slot_order), 0) + 1
                    FROM product_certificate_slots WHERE product_id=?""",
                    (product_id,),
                ).fetchone()[0]
            )
            for slot_type in _CORE_CERTIFICATE_SLOT_TYPES:
                slot_id = _stable_id("SLOT", product_id, slot_type)
                if slot_type in existing_slot_types:
                    connection.execute(
                        """INSERT INTO product_certificate_slots (
                            slot_id, product_id, slot_type, slot_order, slot_status,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'missing', ?, ?)
                        ON CONFLICT(slot_id) DO UPDATE SET
                            updated_at=excluded.updated_at""",
                        (slot_id, product_id, slot_type, next_order, now, now),
                    )
                    continue
                connection.execute(
                    """INSERT INTO product_certificate_slots (
                        slot_id, product_id, slot_type, slot_order, slot_status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'missing', ?, ?)
                    ON CONFLICT(slot_id) DO NOTHING""",
                    (slot_id, product_id, slot_type, next_order, now, now),
                )
                next_order += 1
        return ProductBagRegistrationResult(
            product_id=product_id,
            document_id=str(row["document_id"]),
            document_version_id=document_version_id,
            slot_types=_CORE_CERTIFICATE_SLOT_TYPES,
        )

    def add_product_certificate_slot(
        self,
        product_id: str,
        *,
        slot_type: str,
        logical_key: str,
        slot_order: int | None = None,
    ) -> str:
        self.ensure_schema()
        clean_type = slot_type.strip()
        clean_key = logical_key.strip()
        if not clean_type or not clean_key:
            raise ValueError("证件槽位类型和逻辑键不能为空。")
        slot_id = _stable_id("SLOT", product_id, clean_type, clean_key)
        now = _now_iso()
        with self.connect() as connection:
            product = connection.execute(
                "SELECT 1 FROM products WHERE product_id=?",
                (product_id,),
            ).fetchone()
            if product is None:
                raise ValueError(f"产品档案袋不存在：{product_id}")
            resolved_order = slot_order
            if resolved_order is None:
                resolved_order = int(
                    connection.execute(
                        """SELECT COALESCE(MAX(slot_order), 0) + 1
                        FROM product_certificate_slots WHERE product_id=?""",
                        (product_id,),
                    ).fetchone()[0]
                )
            connection.execute(
                """INSERT INTO product_certificate_slots (
                    slot_id, product_id, slot_type, slot_order, slot_status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'missing', ?, ?)
                ON CONFLICT(slot_id) DO NOTHING""",
                (slot_id, product_id, clean_type, resolved_order, now, now),
            )
        return slot_id

    def add_certificate_instance(
        self,
        document_version_id: str,
        *,
        certificate_type: str,
        processing_status: str = "queued",
        recognition_status: str = "partial",
        review_status: str = "pending_review",
        validity_status: str = "unknown",
        usage_status: str = "usable_with_warning",
        sync_status: str = "local_only",
        company_match_status: str = "not_applicable",
        rule_version: str | None = None,
    ) -> str:
        self.ensure_schema()
        certificate_id = f"CERT-{uuid4().hex}"
        now = _now_iso()
        with self.connect() as connection:
            sequence = int(
                connection.execute(
                    """SELECT COALESCE(MAX(sequence), -1) + 1
                    FROM certificate_instances WHERE document_version_id=?""",
                    (document_version_id,),
                ).fetchone()[0]
            )
            connection.execute(
                """INSERT INTO certificate_instances (
                    certificate_id, document_version_id, sequence, certificate_type,
                    processing_status, recognition_status, review_status,
                    validity_status, usage_status, sync_status, company_match_status,
                    rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    certificate_id,
                    document_version_id,
                    sequence,
                    certificate_type,
                    processing_status,
                    recognition_status,
                    review_status,
                    validity_status,
                    usage_status,
                    sync_status,
                    company_match_status,
                    rule_version,
                    now,
                    now,
                ),
            )
        return certificate_id

    def link_certificate_to_product_slot(
        self,
        product_id: str,
        *,
        slot_type: str | None = None,
        slot_id: str | None = None,
        certificate_id: str,
        is_current: bool,
        selection_reason: str | None = None,
        rule_version: str | None = None,
    ) -> str:
        self.ensure_schema()
        if slot_id is None and (slot_type is None or not slot_type.strip()):
            raise ValueError("必须指定证件槽位编号或槽位类型。")
        with self.connect() as connection:
            if slot_id is not None:
                slots = connection.execute(
                    """SELECT slot_id, slot_type FROM product_certificate_slots
                    WHERE product_id=? AND slot_id=?""",
                    (product_id, slot_id),
                ).fetchall()
            else:
                slots = connection.execute(
                    """SELECT slot_id, slot_type FROM product_certificate_slots
                    WHERE product_id=? AND slot_type=? ORDER BY slot_order""",
                    (product_id, slot_type),
                ).fetchall()
            if not slots:
                raise ValueError(f"产品档案袋缺少证件槽位：{slot_id or slot_type}")
            if len(slots) > 1:
                raise ValueError(f"同类型证件槽位不唯一，请指定 slot_id：{slot_type}")
            slot = slots[0]
            if slot_type is not None and str(slot["slot_type"]) != slot_type:
                raise ValueError("证件槽位编号与槽位类型不一致。")
            certificate = connection.execute(
                "SELECT certificate_type FROM certificate_instances WHERE certificate_id=?",
                (certificate_id,),
            ).fetchone()
            if certificate is None:
                raise ValueError(f"证件实例不存在：{certificate_id}")
            resolved_slot_id = str(slot["slot_id"])
            occurrence_id = _stable_id("OCCUR", resolved_slot_id, certificate_id)
            now = _now_iso()
            if is_current:
                connection.execute(
                    """UPDATE product_certificate_occurrences
                    SET is_current=0, updated_at=?
                    WHERE slot_id=? AND is_current=1""",
                    (now, resolved_slot_id),
                )
            connection.execute(
                """INSERT INTO product_certificate_occurrences (
                    occurrence_id, product_id, slot_id, certificate_id,
                    source_status, is_current, selection_status,
                    selection_reason, rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'recognized', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slot_id, certificate_id) DO UPDATE SET
                    is_current=excluded.is_current,
                    selection_status=excluded.selection_status,
                    selection_reason=excluded.selection_reason,
                    rule_version=excluded.rule_version,
                    updated_at=excluded.updated_at""",
                (
                    occurrence_id,
                    product_id,
                    resolved_slot_id,
                    certificate_id,
                    int(is_current),
                    "selected" if is_current else "history",
                    selection_reason,
                    rule_version,
                    now,
                    now,
                ),
            )
            if is_current:
                connection.execute(
                    """UPDATE product_certificate_slots
                    SET slot_status='present',
                        current_occurrence_id=?,
                        updated_at=?
                    WHERE slot_id=?""",
                    (occurrence_id, now, resolved_slot_id),
                )
            else:
                connection.execute(
                    """UPDATE product_certificate_slots
                    SET slot_status='present',
                        updated_at=?
                    WHERE slot_id=?""",
                    (now, resolved_slot_id),
                )
        return occurrence_id

    def add_page_region(
        self,
        processing_run_id: str,
        document_version_id: str,
        *,
        page_number: int,
        region_order: int,
        bounding_box_json: str | None = None,
        certificate_type: str | None = None,
        classification_status: str = "pending",
        confidence: float | None = None,
    ) -> str:
        self.ensure_schema()
        if page_number < 1 or region_order < 1:
            raise ValueError("页码和区域序号必须大于 0。")
        if bounding_box_json is not None:
            parsed_box = json.loads(bounding_box_json)
            if not isinstance(parsed_box, list):
                raise ValueError("页面区域坐标必须是 JSON 数组。")
        region_id = _stable_id(
            "PAGEREGION",
            processing_run_id,
            document_version_id,
            str(page_number),
            str(region_order),
        )
        with self.connect() as connection:
            _require_processing_run_writable(connection, processing_run_id)
            connection.execute(
                """INSERT INTO page_regions (
                    page_region_id, processing_run_id, document_version_id,
                    page_number, region_order, bounding_box_json,
                    certificate_type, classification_status, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(processing_run_id, document_version_id, page_number, region_order)
                DO UPDATE SET bounding_box_json=excluded.bounding_box_json,
                              certificate_type=excluded.certificate_type,
                              classification_status=excluded.classification_status,
                              confidence=excluded.confidence""",
                (
                    region_id,
                    processing_run_id,
                    document_version_id,
                    page_number,
                    region_order,
                    bounding_box_json,
                    certificate_type,
                    classification_status,
                    confidence,
                    _now_iso(),
                ),
            )
        return region_id

    def add_unclassified_page(
        self,
        processing_run_id: str,
        product_id: str,
        document_version_id: str,
        *,
        page_number: int,
        pending_reason: str,
        page_region_id: str | None = None,
    ) -> str:
        self.ensure_schema()
        if page_number < 1 or not pending_reason.strip():
            raise ValueError("待归类页必须包含有效页码和原因。")
        pending_id = _stable_id(
            "UNCLASSIFIED",
            processing_run_id,
            product_id,
            document_version_id,
            str(page_number),
            page_region_id or "whole-page",
        )
        with self.connect() as connection:
            _require_processing_run_writable(connection, processing_run_id)
            connection.execute(
                """INSERT INTO unclassified_pages (
                    unclassified_page_id, processing_run_id, product_id,
                    document_version_id, page_number, page_region_id,
                    pending_reason, review_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(unclassified_page_id) DO UPDATE SET
                    pending_reason=excluded.pending_reason""",
                (
                    pending_id,
                    processing_run_id,
                    product_id,
                    document_version_id,
                    page_number,
                    page_region_id,
                    pending_reason.strip(),
                    _now_iso(),
                ),
            )
        return pending_id

    def register_certificate_fingerprint(
        self,
        occurrence_id: str,
        *,
        certificate_number: str,
        company_name: str,
        content_sha256: str,
        perceptual_hash: str | None = None,
    ) -> CertificateReuseDecision:
        self.ensure_schema()
        clean_number = re.sub(r"\s+", "", certificate_number).upper()
        clean_company = re.sub(r"\s+", "", company_name)
        content_digest = _validate_sha256(content_sha256)
        now = _now_iso()
        with self.connect() as connection:
            occurrence = connection.execute(
                """SELECT o.occurrence_id, o.product_id, o.slot_id,
                          o.standard_certificate_id, c.certificate_id,
                          c.certificate_type, c.document_version_id
                FROM product_certificate_occurrences o
                JOIN certificate_instances c ON c.certificate_id=o.certificate_id
                WHERE o.occurrence_id=?""",
                (occurrence_id,),
            ).fetchone()
            if occurrence is None:
                raise ValueError(f"产品证件出现记录不存在：{occurrence_id}")

            certificate_type = str(occurrence["certificate_type"])
            previous = connection.execute(
                """SELECT o.standard_certificate_id
                FROM product_certificate_occurrences o
                JOIN certificate_entity_versions v
                  ON v.certificate_entity_id=o.standard_certificate_id
                JOIN certificate_fingerprints f
                  ON f.certificate_entity_version_id=v.certificate_entity_version_id
                WHERE o.slot_id=? AND o.occurrence_id<>?
                      AND f.certificate_type=? AND f.certificate_number=?
                      AND f.company_name=?
                ORDER BY o.is_current DESC, o.updated_at DESC, v.version_number DESC
                LIMIT 1""",
                (
                    occurrence["slot_id"],
                    occurrence_id,
                    certificate_type,
                    clean_number,
                    clean_company,
                ),
            ).fetchone()
            if previous is not None:
                entity_id = str(previous["standard_certificate_id"])
                version_id = _ensure_certificate_entity_version(
                    connection,
                    entity_id=entity_id,
                    document_version_id=str(occurrence["document_version_id"]),
                    certificate_type=str(occurrence["certificate_type"]),
                    certificate_number=clean_number,
                    company_name=clean_company,
                    content_sha256=content_digest,
                    perceptual_hash=perceptual_hash,
                    now=now,
                )
                connection.execute(
                    """UPDATE product_certificate_occurrences
                    SET standard_certificate_id=?, updated_at=?
                    WHERE occurrence_id=?""",
                    (entity_id, now, occurrence_id),
                )
                return CertificateReuseDecision(
                    decision="new_entity_version",
                    certificate_entity_id=entity_id,
                    certificate_entity_version_id=version_id,
                )

            exact = None
            if certificate_type != "inspection_report" and clean_number and clean_company:
                exact = connection.execute(
                    """SELECT v.certificate_entity_id,
                              v.certificate_entity_version_id
                    FROM certificate_fingerprints f
                    JOIN certificate_entity_versions v
                      ON v.certificate_entity_version_id=f.certificate_entity_version_id
                    WHERE f.certificate_type=? AND f.certificate_number=?
                          AND f.company_name=? AND f.content_sha256=?
                    ORDER BY f.created_at
                    LIMIT 1""",
                    (
                        certificate_type,
                        clean_number,
                        clean_company,
                        content_digest,
                    ),
                ).fetchone()
            if exact is not None:
                entity_id = str(exact["certificate_entity_id"])
                version_id = str(exact["certificate_entity_version_id"])
                relation_id = _stable_id("REUSE", occurrence_id, entity_id)
                connection.execute(
                    """INSERT INTO certificate_reuse_relations (
                        reuse_relation_id, occurrence_id, certificate_entity_id,
                        certificate_entity_version_id, confirmation_method,
                        confirmed_by, created_at
                    ) VALUES (?, ?, ?, ?, 'exact_fingerprint', 'system', ?)
                    ON CONFLICT(occurrence_id) DO NOTHING""",
                    (relation_id, occurrence_id, entity_id, version_id, now),
                )
                connection.execute(
                    """UPDATE product_certificate_occurrences
                    SET standard_certificate_id=?, updated_at=?
                    WHERE occurrence_id=?""",
                    (entity_id, now, occurrence_id),
                )
                return CertificateReuseDecision(
                    decision="reused_exact",
                    certificate_entity_id=entity_id,
                    certificate_entity_version_id=version_id,
                )

            partial = None
            if certificate_type != "inspection_report" and clean_number and clean_company:
                partial = connection.execute(
                    """SELECT v.certificate_entity_id,
                              v.certificate_entity_version_id,
                              f.content_sha256
                    FROM certificate_fingerprints f
                    JOIN certificate_entity_versions v
                      ON v.certificate_entity_version_id=f.certificate_entity_version_id
                    WHERE f.certificate_type=? AND f.certificate_number=?
                          AND f.company_name=? AND f.content_sha256<>?
                    ORDER BY f.created_at
                    LIMIT 1""",
                    (
                        certificate_type,
                        clean_number,
                        clean_company,
                        content_digest,
                    ),
                ).fetchone()

            entity_id = f"CERTENTITY-{uuid4().hex}"
            connection.execute(
                """INSERT INTO certificate_entities (
                    certificate_entity_id, certificate_type, identity_key,
                    entity_status, created_at, updated_at
                ) VALUES (?, ?, ?, 'active', ?, ?)""",
                (
                    entity_id,
                    certificate_type,
                    _stable_id("CERTIDENTITY", certificate_type, clean_number, clean_company),
                    now,
                    now,
                ),
            )
            version_id = _ensure_certificate_entity_version(
                connection,
                entity_id=entity_id,
                document_version_id=str(occurrence["document_version_id"]),
                certificate_type=certificate_type,
                certificate_number=clean_number,
                company_name=clean_company,
                content_sha256=content_digest,
                perceptual_hash=perceptual_hash,
                now=now,
            )
            connection.execute(
                """UPDATE product_certificate_occurrences
                SET standard_certificate_id=?, updated_at=?
                WHERE occurrence_id=?""",
                (entity_id, now, occurrence_id),
            )
            candidate_id = None
            decision = "created_entity"
            if partial is not None:
                candidate_id = _stable_id(
                    "REUSECANDIDATE",
                    str(partial["certificate_entity_id"]),
                    entity_id,
                )
                connection.execute(
                    """INSERT INTO certificate_reuse_candidates (
                        reuse_candidate_id, source_certificate_entity_id,
                        target_certificate_entity_id, candidate_status,
                        match_score, differences_json, created_at
                    ) VALUES (?, ?, ?, 'pending', 0.75, ?, ?)
                    ON CONFLICT(source_certificate_entity_id, target_certificate_entity_id)
                    DO NOTHING""",
                    (
                        candidate_id,
                        partial["certificate_entity_id"],
                        entity_id,
                        json.dumps(
                            {
                                "content_sha256": [
                                    partial["content_sha256"],
                                    content_digest,
                                ]
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
                decision = "reuse_candidate"
            return CertificateReuseDecision(
                decision=decision,
                certificate_entity_id=entity_id,
                certificate_entity_version_id=version_id,
                reuse_candidate_id=candidate_id,
            )

    def register_rule_version(
        self, *, rule_family: str, version: str, definition_sha256: str
    ) -> str:
        self.ensure_schema()
        rule_id = _stable_id("RULE", rule_family, version)
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO rule_versions (
                    rule_version_id, rule_family, version, definition_sha256,
                    enabled, created_at, lifecycle_status
                ) VALUES (?, ?, ?, ?, 1, ?, 'draft')
                ON CONFLICT(rule_family, version) DO NOTHING""",
                (rule_id, rule_family, version, _validate_sha256(definition_sha256), _now_iso()),
            )
        return rule_id

    def set_rule_version_status(self, rule_version_id: str, status: str) -> None:
        transitions = {
            "draft": {"validated"},
            "validated": {"published"},
            "published": {"retired"},
            "retired": set(),
        }
        with self.connect() as connection:
            row = connection.execute(
                "SELECT lifecycle_status FROM rule_versions WHERE rule_version_id=?",
                (rule_version_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"规则版本不存在：{rule_version_id}")
            current = str(row["lifecycle_status"])
            if status == current:
                return
            if status not in transitions.get(current, set()):
                raise ValueError(f"规则版本状态不能从 {current} 变为 {status}。")
            now = _now_iso()
            if status == "published":
                connection.execute(
                    """UPDATE rule_versions SET lifecycle_status='retired', retired_at=?
                    WHERE lifecycle_status='published' AND rule_version_id<>?""",
                    (now, rule_version_id),
                )
            connection.execute(
                """UPDATE rule_versions
                SET lifecycle_status=?,
                    published_at=CASE
                        WHEN ?='published' THEN ? ELSE published_at END,
                    retired_at=CASE WHEN ?='retired' THEN ? ELSE retired_at END
                WHERE rule_version_id=?""",
                (status, status, now, status, now, rule_version_id),
            )

    def create_processing_run(
        self,
        *,
        rule_version_id: str,
        run_type: str,
        input_snapshot_sha256: str,
        evidence_set_sha256: str,
    ) -> str:
        self.ensure_schema()
        run_id = f"RUN-{uuid4().hex}"
        now = _now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO processing_runs (
                    processing_run_id, rule_version_id, run_type, run_status,
                    input_snapshot_sha256, evidence_set_sha256, created_at, started_at
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)""",
                (
                    run_id,
                    rule_version_id,
                    run_type,
                    _validate_sha256(input_snapshot_sha256),
                    _validate_sha256(evidence_set_sha256),
                    now,
                    now,
                ),
            )
        return run_id

    def add_processing_run_product(
        self, processing_run_id: str, *, product_id: str, result_sha256: str
    ) -> str:
        self.ensure_schema()
        result_id = _stable_id("RUNPRODUCT", processing_run_id, product_id)
        with self.connect() as connection:
            run = connection.execute(
                "SELECT run_status FROM processing_runs WHERE processing_run_id=?",
                (processing_run_id,),
            ).fetchone()
            if run is None:
                raise ValueError(f"处理运行不存在：{processing_run_id}")
            if str(run["run_status"]) != "running":
                raise ValueError("处理运行结束后结果不可修改。")
            connection.execute(
                """INSERT INTO processing_run_products (
                    run_product_id, processing_run_id, product_id,
                    result_status, result_sha256, created_at
                ) VALUES (?, ?, ?, 'candidate', ?, ?)
                ON CONFLICT(processing_run_id, product_id) DO UPDATE SET
                    result_sha256=excluded.result_sha256""",
                (
                    result_id,
                    processing_run_id,
                    product_id,
                    _validate_sha256(result_sha256),
                    _now_iso(),
                ),
            )
        return result_id

    def set_processing_run_status(
        self, processing_run_id: str, status: str, *, error_message: str | None = None
    ) -> None:
        transitions = {"running": {"candidate", "failed"}, "candidate": {"verified", "failed"}}
        with self.connect() as connection:
            row = connection.execute(
                "SELECT run_status FROM processing_runs WHERE processing_run_id=?",
                (processing_run_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"处理运行不存在：{processing_run_id}")
            current = str(row["run_status"])
            if status not in transitions.get(current, set()):
                raise ValueError(f"处理运行状态不能从 {current} 变为 {status}。")
            connection.execute(
                """UPDATE processing_runs SET run_status=?, error_message=?, completed_at=?
                WHERE processing_run_id=?""",
                (
                    status,
                    error_message,
                    _now_iso() if status in {"verified", "failed"} else None,
                    processing_run_id,
                ),
            )
            if status == "verified":
                connection.execute(
                    """UPDATE processing_run_products SET result_status='verified'
                    WHERE processing_run_id=?""",
                    (processing_run_id,),
                )

    def bind_processing_run_products(
        self,
        processing_run_id: str,
        *,
        product_ids: list[str],
        operator_name: str,
        reason: str,
        expected_row_versions: Mapping[str, int] | None = None,
    ) -> list[str]:
        event_ids: list[str] = []
        with self.connect() as connection:
            run = connection.execute(
                """SELECT r.rule_version_id, r.run_status, rv.lifecycle_status
                FROM processing_runs r JOIN rule_versions rv
                  ON rv.rule_version_id=r.rule_version_id
                WHERE r.processing_run_id=?""",
                (processing_run_id,),
            ).fetchone()
            if (
                run is None
                or run["run_status"] != "verified"
                or run["lifecycle_status"] not in {"validated", "published"}
            ):
                raise ValueError("只有已验证运行及已验证或已发布规则才能启用。")
            ordered_product_ids = list(dict.fromkeys(product_ids))
            results = connection.execute(
                """SELECT product_id, run_product_id
                FROM processing_run_products
                WHERE processing_run_id=? AND result_status='verified'""",
                (processing_run_id,),
            ).fetchall()
            results_by_product = {
                str(result["product_id"]): str(result["run_product_id"]) for result in results
            }
            missing = [
                product_id
                for product_id in ordered_product_ids
                if product_id not in results_by_product
            ]
            if missing:
                raise ValueError(f"产品没有已验证结果：{', '.join(missing)}")
            now = _now_iso()
            if run["lifecycle_status"] == "validated":
                connection.execute(
                    """UPDATE rule_versions
                    SET lifecycle_status='retired', retired_at=?
                    WHERE lifecycle_status='published' AND rule_version_id<>?""",
                    (now, run["rule_version_id"]),
                )
                connection.execute(
                    """UPDATE rule_versions
                    SET lifecycle_status='published', published_at=?
                    WHERE rule_version_id=?""",
                    (now, run["rule_version_id"]),
                )
            for product_id in ordered_product_ids:
                previous = connection.execute(
                    """SELECT run_product_id, row_version
                    FROM product_current_result_bindings WHERE product_id=?""",
                    (product_id,),
                ).fetchone()
                result_id = results_by_product[product_id]
                expected_row_version = (
                    None if expected_row_versions is None else expected_row_versions.get(product_id)
                )
                if previous is None:
                    if expected_row_version not in (None, 0):
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                    connection.execute(
                        """INSERT INTO product_current_result_bindings (
                            product_id, processing_run_id, run_product_id, rule_version_id,
                            row_version, bound_at
                        ) VALUES (?, ?, ?, ?, 1, ?)""",
                        (product_id, processing_run_id, result_id, run["rule_version_id"], now),
                    )
                else:
                    current_row_version = int(previous["row_version"])
                    if (
                        expected_row_version is not None
                        and int(expected_row_version) != current_row_version
                    ):
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                    updated = connection.execute(
                        """UPDATE product_current_result_bindings
                        SET processing_run_id=?,
                            run_product_id=?,
                            rule_version_id=?,
                            row_version=row_version + 1,
                            bound_at=?
                        WHERE product_id=?
                          AND (? IS NULL OR row_version=?)""",
                        (
                            processing_run_id,
                            result_id,
                            run["rule_version_id"],
                            now,
                            product_id,
                            expected_row_version,
                            expected_row_version,
                        ),
                    ).rowcount
                    if updated == 0:
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                event_id = f"BIND-{uuid4().hex}"
                connection.execute(
                    """INSERT INTO product_result_binding_events (
                        binding_event_id, product_id, previous_run_product_id,
                        new_run_product_id, action, operator_name, reason, created_at
                    ) VALUES (?, ?, ?, ?, 'activate', ?, ?, ?)""",
                    (
                        event_id,
                        product_id,
                        None if previous is None else previous["run_product_id"],
                        result_id,
                        operator_name,
                        reason,
                        now,
                    ),
                )
                event_ids.append(event_id)
        return event_ids

    def verify_and_bind_processing_run_products(
        self,
        assignments: list[tuple[str, str]],
        *,
        operator_name: str,
        reason: str,
        expected_row_versions: Mapping[str, int] | None = None,
    ) -> list[str]:
        """Verify separate single-product runs and publish them in one transaction."""
        clean_operator = operator_name.strip()
        clean_reason = reason.strip()
        if not assignments:
            raise ValueError("批量启用至少需要一个产品结果。")
        if not clean_operator or not clean_reason:
            raise ValueError("批量启用必须填写操作人和原因。")
        ordered = list(dict.fromkeys(assignments))
        product_ids = [product_id for _run_id, product_id in ordered]
        if len(product_ids) != len(set(product_ids)):
            raise ValueError("同一产品不能在一个批次中绑定多个处理运行。")

        with self.connect() as connection:
            validated: list[tuple[str, str, str, str]] = []
            rule_ids: set[str] = set()
            for run_id, product_id in ordered:
                row = connection.execute(
                    """SELECT r.run_status, r.rule_version_id,
                              rv.lifecycle_status, rp.run_product_id,
                              rp.result_status
                    FROM processing_runs r
                    JOIN rule_versions rv
                      ON rv.rule_version_id=r.rule_version_id
                    JOIN processing_run_products rp
                      ON rp.processing_run_id=r.processing_run_id
                     AND rp.product_id=?
                    WHERE r.processing_run_id=?""",
                    (product_id, run_id),
                ).fetchone()
                if row is None:
                    raise ValueError(f"产品没有对应处理结果：{product_id}")
                if str(row["run_status"]) != "candidate":
                    raise ValueError("批量启用前所有处理运行都必须处于候选状态。")
                if str(row["result_status"]) != "candidate":
                    raise ValueError("批量启用前所有产品结果都必须处于候选状态。")
                if str(row["lifecycle_status"]) not in {"validated", "published"}:
                    raise ValueError("批量启用只能使用已验证或已发布规则。")
                rule_id = str(row["rule_version_id"])
                rule_ids.add(rule_id)
                validated.append((run_id, product_id, str(row["run_product_id"]), rule_id))
            if len(rule_ids) != 1:
                raise ValueError("同一批次只能启用同一个规则版本的结果。")

            now = _now_iso()
            rule_id = next(iter(rule_ids))
            lifecycle_status = connection.execute(
                "SELECT lifecycle_status FROM rule_versions WHERE rule_version_id=?",
                (rule_id,),
            ).fetchone()[0]
            if lifecycle_status == "validated":
                connection.execute(
                    """UPDATE rule_versions SET lifecycle_status='retired', retired_at=?
                    WHERE lifecycle_status='published' AND rule_version_id<>?""",
                    (now, rule_id),
                )
                connection.execute(
                    """UPDATE rule_versions SET lifecycle_status='published', published_at=?
                    WHERE rule_version_id=?""",
                    (now, rule_id),
                )

            event_ids: list[str] = []
            for run_id, product_id, run_product_id, assignment_rule_id in validated:
                previous = connection.execute(
                    """SELECT run_product_id, row_version FROM product_current_result_bindings
                    WHERE product_id=?""",
                    (product_id,),
                ).fetchone()
                expected_row_version = (
                    None if expected_row_versions is None else expected_row_versions.get(product_id)
                )
                connection.execute(
                    """UPDATE formal_fields SET field_status='formal'
                    WHERE processing_run_id=? AND run_product_id=?""",
                    (run_id, run_product_id),
                )
                connection.execute(
                    """UPDATE processing_runs
                    SET run_status='verified', error_message=NULL, completed_at=?
                    WHERE processing_run_id=?""",
                    (now, run_id),
                )
                connection.execute(
                    """UPDATE processing_run_products SET result_status='verified'
                    WHERE run_product_id=?""",
                    (run_product_id,),
                )
                if previous is None:
                    if expected_row_version not in (None, 0):
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                    connection.execute(
                        """INSERT INTO product_current_result_bindings (
                            product_id, processing_run_id, run_product_id,
                            rule_version_id, row_version, bound_at
                        ) VALUES (?, ?, ?, ?, 1, ?)""",
                        (
                            product_id,
                            run_id,
                            run_product_id,
                            assignment_rule_id,
                            now,
                        ),
                    )
                else:
                    current_row_version = int(previous["row_version"])
                    if (
                        expected_row_version is not None
                        and int(expected_row_version) != current_row_version
                    ):
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                    updated = connection.execute(
                        """UPDATE product_current_result_bindings
                        SET processing_run_id=?,
                            run_product_id=?,
                            rule_version_id=?,
                            row_version=row_version + 1,
                            bound_at=?
                        WHERE product_id=?
                          AND row_version=?""",
                        (
                            run_id,
                            run_product_id,
                            assignment_rule_id,
                            now,
                            product_id,
                            current_row_version,
                        ),
                    ).rowcount
                    if updated == 0:
                        raise ValueError("result_version_conflict: 当前结果版本已变化。")
                event_id = f"BIND-{uuid4().hex}"
                connection.execute(
                    """INSERT INTO product_result_binding_events (
                        binding_event_id, product_id, previous_run_product_id,
                        new_run_product_id, action, operator_name, reason, created_at
                    ) VALUES (?, ?, ?, ?, 'activate', ?, ?, ?)""",
                    (
                        event_id,
                        product_id,
                        None if previous is None else previous["run_product_id"],
                        run_product_id,
                        clean_operator,
                        clean_reason,
                        now,
                    ),
                )
                event_ids.append(event_id)
        return event_ids

    def rollback_result_binding(
        self,
        binding_event_id: str,
        *,
        operator_name: str,
        reason: str,
        expected_row_version: int | None = None,
    ) -> str:
        with self.connect() as connection:
            event = connection.execute(
                """SELECT product_id, previous_run_product_id, new_run_product_id
                FROM product_result_binding_events
                WHERE binding_event_id=? AND action='activate'""",
                (binding_event_id,),
            ).fetchone()
            if event is None or event["previous_run_product_id"] is None:
                raise ValueError("该启用记录没有可回滚的上一版本。")
            previous = connection.execute(
                """SELECT rp.processing_run_id, r.rule_version_id
                FROM processing_run_products rp JOIN processing_runs r
                  ON r.processing_run_id=rp.processing_run_id
                WHERE rp.run_product_id=? AND rp.result_status='verified'""",
                (event["previous_run_product_id"],),
            ).fetchone()
            if previous is None:
                raise ValueError("上一版本结果不存在或未验证。")
            current = connection.execute(
                """SELECT row_version
                FROM product_current_result_bindings
                WHERE product_id=? AND run_product_id=?""",
                (event["product_id"], event["new_run_product_id"]),
            ).fetchone()
            if current is None:
                raise ValueError("result_version_conflict: 当前结果版本已变化。")
            current_row_version = int(current["row_version"])
            if (
                expected_row_version is not None
                and int(expected_row_version) != current_row_version
            ):
                raise ValueError("result_version_conflict: 当前结果版本已变化。")
            now = _now_iso()
            updated = connection.execute(
                """UPDATE product_current_result_bindings
                SET processing_run_id=?,
                    run_product_id=?,
                    rule_version_id=?,
                    row_version=row_version + 1,
                    bound_at=?
                WHERE product_id=?
                  AND run_product_id=?
                  AND row_version=?""",
                (
                    previous["processing_run_id"],
                    event["previous_run_product_id"],
                    previous["rule_version_id"],
                    now,
                    event["product_id"],
                    event["new_run_product_id"],
                    current_row_version,
                ),
            ).rowcount
            if updated == 0:
                raise ValueError("result_version_conflict: 当前结果版本已变化。")
            rollback_id = f"BIND-{uuid4().hex}"
            connection.execute(
                """INSERT INTO product_result_binding_events (
                    binding_event_id, product_id, previous_run_product_id,
                    new_run_product_id, action, operator_name, reason, created_at
                ) VALUES (?, ?, ?, ?, 'rollback', ?, ?, ?)""",
                (
                    rollback_id,
                    event["product_id"],
                    event["new_run_product_id"],
                    event["previous_run_product_id"],
                    operator_name,
                    reason,
                    now,
                ),
            )
        return rollback_id

    def import_rule_replay_candidate(
        self,
        payload: Mapping[str, Any],
        *,
        rule_version_id: str,
        input_snapshot_sha256: str,
        evidence_set_sha256: str,
    ) -> ReplayCandidateImportResult:
        self.ensure_schema()
        external_run_id = str(payload.get("run_id") or "").strip()
        documents = payload.get("documents")
        if not external_run_id or not isinstance(documents, list):
            raise ValueError("回放候选缺少运行编号或文档列表。")
        payload_json = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        payload_sha256 = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        run_id = _stable_id("RUNREPLAY", external_run_id, payload_sha256)
        input_digest = _validate_sha256(input_snapshot_sha256)
        evidence_digest = _validate_sha256(evidence_set_sha256)
        now = _now_iso()
        with self.connect() as connection:
            existing = connection.execute(
                """SELECT rule_version_id, input_snapshot_sha256,
                          evidence_set_sha256
                FROM processing_runs WHERE processing_run_id=?""",
                (run_id,),
            ).fetchone()
            if existing is not None:
                if tuple(existing) != (
                    rule_version_id,
                    input_digest,
                    evidence_digest,
                ):
                    raise ValueError("相同回放运行编号对应的输入或规则不一致。")
                return _replay_import_result(connection, run_id)

            resolved_documents: list[tuple[Mapping[str, Any], str, str]] = []
            for document in documents:
                if not isinstance(document, Mapping):
                    raise ValueError("回放候选文档格式无效。")
                document_version_id = str(document.get("document_version_id") or "")
                matches = connection.execute(
                    """SELECT product_id FROM product_document_relations
                    WHERE document_version_id=? AND relation_type='merged_archive'
                          AND is_active=1""",
                    (document_version_id,),
                ).fetchall()
                if len(matches) != 1:
                    raise ValueError(f"回放文档版本没有唯一产品：{document_version_id}")
                resolved_documents.append(
                    (document, document_version_id, str(matches[0]["product_id"]))
                )

            connection.execute(
                """INSERT INTO processing_runs (
                    processing_run_id, rule_version_id, run_type, run_status,
                    input_snapshot_sha256, evidence_set_sha256,
                    created_at, started_at
                ) VALUES (?, ?, 'rule_replay', 'running', ?, ?, ?, ?)""",
                (run_id, rule_version_id, input_digest, evidence_digest, now, now),
            )
            for document, document_version_id, product_id in resolved_documents:
                document_json = json.dumps(
                    document,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                document_digest = hashlib.sha256(document_json.encode("utf-8")).hexdigest()
                run_product_id = _stable_id("RUNPRODUCT", run_id, product_id)
                connection.execute(
                    """INSERT INTO processing_run_products (
                        run_product_id, processing_run_id, product_id,
                        result_status, result_sha256, created_at
                    ) VALUES (?, ?, ?, 'candidate', ?, ?)""",
                    (run_product_id, run_id, product_id, document_digest, now),
                )
                source_types = sorted(
                    {
                        str(source_type)
                        for page in document.get("pages", [])
                        if isinstance(page, Mapping)
                        for source_type in page.get("source_types", [])
                    }
                )
                connection.execute(
                    """INSERT INTO processing_run_inputs (
                        run_input_id, processing_run_id, product_id,
                        document_version_id, input_sha256,
                        evidence_set_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        _stable_id("RUNINPUT", run_id, document_version_id),
                        run_id,
                        product_id,
                        document_version_id,
                        document_digest,
                        json.dumps(source_types, ensure_ascii=False),
                        now,
                    ),
                )
                for page in document.get("pages", []):
                    if not isinstance(page, Mapping):
                        continue
                    page_number = int(page["page_number"])
                    page_status = str(page.get("status") or "pending")
                    region_id = _stable_id(
                        "PAGEREGION",
                        run_id,
                        document_version_id,
                        str(page_number),
                        "1",
                    )
                    connection.execute(
                        """INSERT INTO page_regions (
                            page_region_id, processing_run_id,
                            document_version_id, page_number, region_order,
                            certificate_type, classification_status,
                            confidence, created_at
                        ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                        (
                            region_id,
                            run_id,
                            document_version_id,
                            page_number,
                            page.get("certificate_type"),
                            page_status,
                            _confidence_number(page.get("confidence")),
                            now,
                        ),
                    )
                    if page_status != "automatic":
                        connection.execute(
                            """INSERT INTO unclassified_pages (
                                unclassified_page_id, processing_run_id,
                                product_id, document_version_id, page_number,
                                page_region_id, pending_reason,
                                review_status, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                            (
                                _stable_id("UNCLASSIFIED", run_id, region_id),
                                run_id,
                                product_id,
                                document_version_id,
                                page_number,
                                region_id,
                                page_status,
                                now,
                            ),
                        )
                for certificate in document.get("certificates", []):
                    if not isinstance(certificate, Mapping):
                        continue
                    sequence = int(certificate["sequence"])
                    run_certificate_id = _stable_id(
                        "RUNCERT", run_id, document_version_id, str(sequence)
                    )
                    source_certificate = connection.execute(
                        """SELECT certificate_id, review_status, validity_status,
                                  usage_status
                        FROM certificate_instances
                        WHERE document_version_id=? AND sequence=?""",
                        (document_version_id, sequence),
                    ).fetchone()
                    connection.execute(
                        """INSERT INTO processing_run_certificates (
                            run_certificate_id, processing_run_id,
                            run_product_id, product_id, document_version_id,
                            sequence, source_certificate_id, certificate_type,
                            page_numbers_json, recognition_status, review_status,
                            validity_status, usage_status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            run_certificate_id,
                            run_id,
                            run_product_id,
                            product_id,
                            document_version_id,
                            sequence,
                            (
                                None
                                if source_certificate is None
                                else source_certificate["certificate_id"]
                            ),
                            certificate.get("certificate_type"),
                            json.dumps(certificate.get("page_numbers", [])),
                            certificate.get("recognition_status") or "pending",
                            (
                                "pending_review"
                                if source_certificate is None
                                else source_certificate["review_status"]
                            ),
                            (
                                "unknown"
                                if source_certificate is None
                                else source_certificate["validity_status"]
                            ),
                            (
                                "usable_with_warning"
                                if source_certificate is None
                                else source_certificate["usage_status"]
                            ),
                            now,
                        ),
                    )
                    for field_order, field in enumerate(certificate.get("fields", []), start=1):
                        if not isinstance(field, Mapping):
                            continue
                        connection.execute(
                            """INSERT INTO processing_run_fields (
                                run_field_id, processing_run_id,
                                run_certificate_id, field_order, field_type,
                                label, raw_value, normalized_value,
                                page_number, evidence_text, source_type,
                                decision_status, rejection_reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                _stable_id(
                                    "RUNFIELD",
                                    run_certificate_id,
                                    str(field_order),
                                ),
                                run_id,
                                run_certificate_id,
                                field_order,
                                field.get("field_type"),
                                field.get("label"),
                                field.get("raw_value"),
                                field.get("normalized_value"),
                                field.get("page_number"),
                                field.get("evidence_text"),
                                field.get("source_type"),
                                field.get("decision_status") or "pending",
                                field.get("rejection_reason"),
                                now,
                            ),
                        )
            result = _replay_import_result(connection, run_id)
            connection.execute(
                """UPDATE processing_runs
                SET run_status='candidate', result_counts_json=?
                WHERE processing_run_id=?""",
                (
                    json.dumps(
                        {
                            "products": result.product_count,
                            "pages": result.page_count,
                            "certificates": result.certificate_count,
                            "fields": result.field_count,
                            "pending_pages": result.pending_page_count,
                        },
                        sort_keys=True,
                    ),
                    run_id,
                ),
            )
            return result

    def find_product_id_by_document_version(self, document_version_id: str) -> str | None:
        self.ensure_schema()
        with self.connect() as connection:
            row = connection.execute(
                """SELECT product_id
                FROM product_document_relations
                WHERE document_version_id=? AND relation_type='merged_archive'
                      AND is_active=1
                ORDER BY created_at DESC
                LIMIT 1""",
                (document_version_id,),
            ).fetchone()
        return None if row is None else str(row["product_id"])

    def rebind_document_version_to_product(
        self,
        document_version_id: str,
        target_product_id: str,
        *,
        display_name: str | None = None,
        normalized_name: str | None = None,
        product_code: str | None = None,
        change_reason: str = "identity_resolution",
    ) -> ProductBagRegistrationResult:
        self.ensure_schema()
        with self.connect() as connection:
            row = connection.execute(
                """SELECT d.document_id, d.batch_id, d.display_name, d.normalized_name,
                          d.product_code
                FROM document_versions dv
                JOIN documents d ON d.document_id = dv.document_id
                WHERE dv.document_version_id=?""",
                (document_version_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"文档版本不存在：{document_version_id}")
            product = connection.execute(
                "SELECT 1 FROM products WHERE product_id=?",
                (target_product_id,),
            ).fetchone()
            if product is None:
                raise ValueError(f"产品档案袋不存在：{target_product_id}")
            now = _now_iso()
            # 未显式提供名字时保留产品已有名（数字前缀只是文件名的一部分，
            # 重新绑定不应把产品名改成新文档的文件名）。
            current_product = connection.execute(
                "SELECT display_name, normalized_name, product_code "
                "FROM products WHERE product_id=?",
                (target_product_id,),
            ).fetchone()
            resolved_display_name = (
                display_name
                if display_name is not None
                else (
                    str(current_product["display_name"])
                    if current_product is not None
                    else str(row["display_name"])
                )
            )
            resolved_normalized_name = (
                normalized_name
                if normalized_name is not None
                else (
                    str(current_product["normalized_name"])
                    if current_product is not None
                    else str(row["normalized_name"])
                )
            )
            resolved_product_code = (
                product_code
                if product_code is not None
                else (
                    current_product["product_code"]
                    if current_product is not None
                    else row["product_code"]
                )
            )
            connection.execute(
                """UPDATE product_document_relations
                SET is_active=0
                WHERE document_version_id=?
                  AND relation_type='merged_archive'
                  AND is_active=1""",
                (document_version_id,),
            )
            relation_id = _stable_id(
                "PRODREL",
                target_product_id,
                document_version_id,
                str(row["batch_id"]),
                "merged_archive",
            )
            connection.execute(
                """INSERT INTO product_document_relations (
                    relation_id, product_id, document_version_id, batch_id,
                    relation_type, is_active, created_at
                ) VALUES (?, ?, ?, ?, 'merged_archive', 1, ?)
                ON CONFLICT(product_id, document_version_id, batch_id, relation_type)
                DO UPDATE SET is_active=1""",
                (
                    relation_id,
                    target_product_id,
                    document_version_id,
                    row["batch_id"],
                    now,
                ),
            )
            connection.execute(
                """UPDATE products
                SET display_name=?,
                    normalized_name=?,
                    product_code=?,
                    updated_at=?
                WHERE product_id=?""",
                (
                    resolved_display_name,
                    resolved_normalized_name,
                    resolved_product_code,
                    now,
                    target_product_id,
                ),
            )
            connection.execute(
                """INSERT INTO product_name_history (
                    history_id, product_id, display_name, normalized_name,
                    source_document_version_id, changed_at, change_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, display_name, normalized_name) DO NOTHING""",
                (
                    _stable_id(
                        "PRODNAME",
                        target_product_id,
                        resolved_display_name,
                        resolved_normalized_name,
                    ),
                    target_product_id,
                    resolved_display_name,
                    resolved_normalized_name,
                    document_version_id,
                    now,
                    change_reason,
                ),
            )
        return ProductBagRegistrationResult(
            product_id=target_product_id,
            document_id=str(row["document_id"]),
            document_version_id=document_version_id,
            slot_types=_CORE_CERTIFICATE_SLOT_TYPES,
        )

    def create_new_product_for_document_version(
        self,
        document_version_id: str,
        *,
        product_id_seed: str,
        display_name: str | None = None,
        normalized_name: str | None = None,
        product_code: str | None = None,
        change_reason: str = "identity_resolution_new_product",
    ) -> ProductBagRegistrationResult:
        self.ensure_schema()
        with self.connect() as connection:
            row = connection.execute(
                """SELECT d.document_id, d.batch_id, d.display_name, d.normalized_name,
                          d.product_code,
                          ab.repository_id
                FROM document_versions dv
                JOIN documents d ON d.document_id = dv.document_id
                LEFT JOIN archive_batches ab ON ab.batch_id = d.batch_id
                WHERE dv.document_version_id=?""",
                (document_version_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"文档版本不存在：{document_version_id}")
            repository_id = str(row["repository_id"] or "local")
            product_id = _stable_id("PROD", repository_id, str(row["document_id"]), product_id_seed)
            now = _now_iso()
            resolved_display_name = display_name or str(row["display_name"])
            resolved_normalized_name = normalized_name or str(row["normalized_name"])
            resolved_product_code = (
                product_code if product_code is not None else row["product_code"]
            )
            connection.execute(
                """UPDATE product_document_relations
                SET is_active=0
                WHERE document_version_id=?
                  AND relation_type='merged_archive'
                  AND is_active=1""",
                (document_version_id,),
            )
            connection.execute(
                """INSERT INTO products (
                    product_id, display_name, normalized_name, product_code,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    product_id,
                    resolved_display_name,
                    resolved_normalized_name,
                    resolved_product_code,
                    now,
                    now,
                ),
            )
            connection.execute(
                """INSERT INTO product_name_history (
                    history_id, product_id, display_name, normalized_name,
                    source_document_version_id, changed_at, change_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    _stable_id(
                        "PRODNAME",
                        product_id,
                        resolved_display_name,
                        resolved_normalized_name,
                    ),
                    product_id,
                    resolved_display_name,
                    resolved_normalized_name,
                    document_version_id,
                    now,
                    change_reason,
                ),
            )
            relation_id = _stable_id(
                "PRODREL",
                product_id,
                document_version_id,
                str(row["batch_id"]),
                "merged_archive",
            )
            connection.execute(
                """INSERT INTO product_document_relations (
                    relation_id, product_id, document_version_id, batch_id,
                    relation_type, is_active, created_at
                ) VALUES (?, ?, ?, ?, 'merged_archive', 1, ?)""",
                (
                    relation_id,
                    product_id,
                    document_version_id,
                    row["batch_id"],
                    now,
                ),
            )
            for slot_order, slot_type in enumerate(_CORE_CERTIFICATE_SLOT_TYPES, start=1):
                slot_id = _stable_id("SLOT", product_id, slot_type)
                connection.execute(
                    """INSERT INTO product_certificate_slots (
                        slot_id, product_id, slot_type, slot_order, slot_status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'missing', ?, ?)""",
                    (slot_id, product_id, slot_type, slot_order, now, now),
                )
        return ProductBagRegistrationResult(
            product_id=product_id,
            document_id=str(row["document_id"]),
            document_version_id=document_version_id,
            slot_types=_CORE_CERTIFICATE_SLOT_TYPES,
        )

    def add_product_issue_record(
        self,
        product_id: str,
        *,
        issue_type: str,
        message: str,
        document_version_id: str | None = None,
        slot_id: str | None = None,
        occurrence_id: str | None = None,
        issue_status: str = "open",
        severity: str = "warning",
        evidence_json: str | None = None,
        rule_version: str | None = None,
    ) -> str:
        self.ensure_schema()
        issue_id = _stable_id(
            "ISSUE",
            product_id,
            issue_type,
            document_version_id or "",
            slot_id or "",
            occurrence_id or "",
            message,
        )
        now = _now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO product_issue_records (
                    issue_id, product_id, slot_id, occurrence_id, document_version_id,
                    issue_type, issue_status, severity, message, evidence_json,
                    rule_version, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(issue_id) DO UPDATE SET
                    issue_status=excluded.issue_status,
                    severity=excluded.severity,
                    message=excluded.message,
                    evidence_json=excluded.evidence_json,
                    rule_version=excluded.rule_version,
                    resolved_at=NULL""",
                (
                    issue_id,
                    product_id,
                    slot_id,
                    occurrence_id,
                    document_version_id,
                    issue_type,
                    issue_status,
                    severity,
                    message,
                    evidence_json,
                    rule_version,
                    now,
                ),
            )
        return issue_id

    def refresh_product_core_slot_issues(
        self,
        product_id: str,
        *,
        document_version_id: str | None = None,
        rule_version: str | None = None,
    ) -> tuple[str, ...]:
        """Open or resolve missing-certificate issues for the three required slots."""
        self.ensure_schema()
        touched_issue_ids: list[str] = []
        now = _now_iso()
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT slot_id, slot_type, slot_status, current_occurrence_id
                FROM product_certificate_slots
                WHERE product_id=?
                ORDER BY slot_order""",
                (product_id,),
            ).fetchall()
            slots_by_type = {str(row["slot_type"]): row for row in rows}
            for slot_type, label in _REQUIRED_CERTIFICATE_SLOT_LABELS.items():
                slot = slots_by_type.get(slot_type)
                if slot is None:
                    raise ValueError(f"产品档案袋缺少证件槽位：{slot_type}")
                slot_id = str(slot["slot_id"])
                is_missing = (
                    str(slot["slot_status"]) == "missing" or slot["current_occurrence_id"] is None
                )
                if is_missing:
                    message = f"产品档案袋缺少{label}。"
                    issue_id = _stable_id(
                        "ISSUE",
                        product_id,
                        "core_certificate_missing",
                        slot_id,
                        message,
                    )
                    connection.execute(
                        """INSERT INTO product_issue_records (
                            issue_id, product_id, slot_id, occurrence_id,
                            document_version_id, issue_type, issue_status,
                            severity, message, evidence_json, rule_version,
                            created_at, resolved_at
                        ) VALUES (?, ?, ?, NULL, ?, 'core_certificate_missing',
                                  'open', 'warning', ?, NULL, ?, ?, NULL)
                        ON CONFLICT(issue_id) DO UPDATE SET
                            document_version_id=excluded.document_version_id,
                            issue_status='open',
                            severity='warning',
                            message=excluded.message,
                            rule_version=excluded.rule_version,
                            resolved_at=NULL""",
                        (
                            issue_id,
                            product_id,
                            slot_id,
                            document_version_id,
                            message,
                            rule_version,
                            now,
                        ),
                    )
                    touched_issue_ids.append(issue_id)
                    continue

                resolved = connection.execute(
                    """SELECT issue_id FROM product_issue_records
                    WHERE product_id=? AND slot_id=?
                          AND issue_type='core_certificate_missing'
                          AND issue_status='open'""",
                    (product_id, slot_id),
                ).fetchall()
                connection.execute(
                    """UPDATE product_issue_records
                    SET issue_status='resolved', resolved_at=?
                    WHERE product_id=? AND slot_id=?
                          AND issue_type='core_certificate_missing'
                          AND issue_status='open'""",
                    (now, product_id, slot_id),
                )
                touched_issue_ids.extend(str(row["issue_id"]) for row in resolved)
        return tuple(touched_issue_ids)

    def refresh_product_company_match_results(
        self,
        product_id: str,
        *,
        rule_version: str | None = None,
    ) -> tuple[str, ...]:
        self.ensure_schema()
        now = _now_iso()
        with self.connect() as connection:
            certificate_by_slot = self._current_certificates_by_slot(connection, product_id)
            business_certificate_id = certificate_by_slot.get("business_license")
            business_company = (
                self._selected_field_value(connection, business_certificate_id, "company_name")
                if business_certificate_id
                else None
            )
            match_ids: list[str] = []
            for slot_type, label in _COMPANY_MATCH_SLOT_LABELS.items():
                target_certificate_id = certificate_by_slot.get(slot_type)
                target_role: str | None = None
                if slot_type == "inspection_report" and target_certificate_id:
                    target_company, target_role = self._selected_company_value_for_roles(
                        connection,
                        target_certificate_id,
                        _REPORT_COMPANY_ROLE_PRIORITY,
                    )
                else:
                    target_company = (
                        self._selected_field_value(
                            connection,
                            target_certificate_id,
                            "company_name",
                        )
                        if target_certificate_id
                        else None
                    )
                comparison_label = f"检测报告{target_role}" if target_role else label
                if not business_company or not target_company:
                    status = "pending"
                    reason = f"缺少营业执照公司名称或{comparison_label}，需人工确认。"
                elif _normalize_company_for_match(business_company) == _normalize_company_for_match(
                    target_company
                ):
                    status = "matched"
                    reason = f"营业执照公司名称与{comparison_label}一致。"
                else:
                    status = "mismatch"
                    reason = f"营业执照公司名称与{comparison_label}不一致。"
                match_id = _stable_id("MATCH", product_id, slot_type)
                connection.execute(
                    """INSERT INTO company_match_results (
                        match_id, product_id, business_license_certificate_id,
                        report_certificate_id, business_company_candidate_id,
                        report_company_candidate_id, report_company_label,
                        match_status, match_method, score, reason, rule_version,
                        created_at
                    ) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, 'exact_normalized',
                              NULL, ?, ?, ?)
                    ON CONFLICT(match_id) DO UPDATE SET
                        business_license_certificate_id=excluded.business_license_certificate_id,
                        report_certificate_id=excluded.report_certificate_id,
                        report_company_label=excluded.report_company_label,
                        match_status=excluded.match_status,
                        match_method=excluded.match_method,
                        reason=excluded.reason,
                        rule_version=excluded.rule_version,
                        created_at=excluded.created_at""",
                    (
                        match_id,
                        product_id,
                        business_certificate_id,
                        target_certificate_id,
                        label,
                        status,
                        reason,
                        rule_version,
                        now,
                    ),
                )
                match_ids.append(match_id)
        return tuple(match_ids)

    def _current_certificates_by_slot(
        self,
        connection: sqlite3.Connection,
        product_id: str,
    ) -> dict[str, str]:
        rows = connection.execute(
            """SELECT s.slot_type, o.certificate_id
            FROM product_certificate_slots s
            JOIN product_certificate_occurrences o
                ON o.occurrence_id=s.current_occurrence_id
            WHERE s.product_id=? AND o.is_current=1""",
            (product_id,),
        ).fetchall()
        return {str(row["slot_type"]): str(row["certificate_id"]) for row in rows}

    def _selected_field_value(
        self,
        connection: sqlite3.Connection,
        certificate_id: str | None,
        field_type: str,
    ) -> str | None:
        if certificate_id is None:
            return None
        row = connection.execute(
            """SELECT normalized_value
            FROM field_candidates
            WHERE certificate_id=? AND field_type=? AND decision_status='selected'
                  AND normalized_value IS NOT NULL
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1""",
            (certificate_id, field_type),
        ).fetchone()
        return None if row is None else str(row["normalized_value"])

    def _selected_company_value_for_roles(
        self,
        connection: sqlite3.Connection,
        certificate_id: str,
        roles: tuple[str, ...],
    ) -> tuple[str | None, str | None]:
        for role in roles:
            row = connection.execute(
                """SELECT normalized_value
                FROM field_candidates
                WHERE certificate_id=? AND field_type='company_name'
                      AND company_role=? AND decision_status='selected'
                      AND normalized_value IS NOT NULL
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 1""",
                (certificate_id, role),
            ).fetchone()
            if row is not None:
                return str(row["normalized_value"]), role

        legacy_row = connection.execute(
            """SELECT normalized_value
            FROM field_candidates
            WHERE certificate_id=? AND field_type='company_name'
                  AND company_role IS NULL AND decision_status='selected'
                  AND normalized_value IS NOT NULL
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1""",
            (certificate_id,),
        ).fetchone()
        if legacy_row is None:
            return None, None
        return str(legacy_row["normalized_value"]), None

    def add_certificate_page_segment(
        self,
        certificate_id: str,
        *,
        page_number: int,
        segment_order: int,
        region_json: str | None = None,
        assignment_status: str = "assigned",
        confidence: float | None = None,
    ) -> str:
        self.ensure_schema()
        segment_id = f"SEG-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO certificate_page_segments (
                    segment_id, certificate_id, page_number, segment_order,
                    region_json, assignment_status, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    segment_id,
                    certificate_id,
                    page_number,
                    segment_order,
                    region_json,
                    assignment_status,
                    confidence,
                    _now_iso(),
                ),
            )
        return segment_id

    def add_page_extraction(
        self,
        document_version_id: str,
        *,
        page_number: int,
        source_type: str,
        source_version: str,
        raw_text: str,
        page_image_hash: str | None = None,
        preprocessing_profile: str = "default",
        layout_json: str | None = None,
        confidence: float | None = None,
    ) -> str:
        self.ensure_schema()
        extraction_id = f"EXT-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO page_extractions (
                    extraction_id, document_version_id, page_number, source_type,
                    source_version, preprocessing_profile, page_image_hash,
                    raw_text, layout_json, confidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    extraction_id,
                    document_version_id,
                    page_number,
                    source_type,
                    source_version,
                    preprocessing_profile,
                    page_image_hash,
                    raw_text,
                    layout_json,
                    confidence,
                    _now_iso(),
                ),
            )
        return extraction_id

    def add_field_candidate(
        self,
        certificate_id: str,
        *,
        field_type: str,
        raw_value: str | None,
        normalized_value: str | None,
        decision_status: str = "pending",
        rule_version: str | None = None,
        rejection_reason: str | None = None,
        score: float | None = None,
    ) -> str:
        self.ensure_schema()
        candidate_id = f"FIELD-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO field_candidates (
                    candidate_id, certificate_id, field_type, raw_value,
                    normalized_value, decision_status, rejection_reason, score,
                    rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    candidate_id,
                    certificate_id,
                    field_type,
                    raw_value,
                    normalized_value,
                    decision_status,
                    rejection_reason,
                    score,
                    rule_version,
                    _now_iso(),
                    _now_iso(),
                ),
            )
        return candidate_id

    def add_field_evidence(
        self,
        candidate_id: str,
        *,
        extraction_id: str | None,
        page_number: int,
        evidence_text: str,
        source_type: str | None = None,
        bounding_box_json: str | None = None,
        confidence: float | None = None,
        label_distance: float | None = None,
        format_valid: bool | None = None,
    ) -> str:
        self.ensure_schema()
        evidence_id = f"EVID-{uuid4().hex}"
        with self.connect() as connection:
            resolved_source = source_type
            if resolved_source is None and extraction_id is not None:
                row = connection.execute(
                    "SELECT source_type FROM page_extractions WHERE extraction_id=?",
                    (extraction_id,),
                ).fetchone()
                resolved_source = str(row[0]) if row is not None else None
            connection.execute(
                """INSERT INTO field_evidences (
                    evidence_id, candidate_id, extraction_id, page_number,
                    source_type, evidence_text, bounding_box_json, confidence,
                    label_distance, format_valid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    evidence_id,
                    candidate_id,
                    extraction_id,
                    page_number,
                    resolved_source or "unknown",
                    evidence_text,
                    bounding_box_json,
                    confidence,
                    label_distance,
                    None if format_valid is None else int(format_valid),
                    _now_iso(),
                ),
            )
        return evidence_id

    def append_manual_review(
        self,
        document_version_id: str,
        *,
        certificate_id: str | None,
        field_type: str | None,
        before_value: str | None,
        after_value: str | None,
        action: str,
        reason: str,
        reviewer: str,
        rule_version: str | None,
        candidate_id: str | None = None,
    ) -> str:
        self.ensure_schema()
        review_id = f"REVIEW-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO manual_reviews (
                    review_id, document_version_id, certificate_id, candidate_id,
                    field_type, action, before_value, after_value, reason,
                    reviewer, rule_version, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    review_id,
                    document_version_id,
                    certificate_id,
                    candidate_id,
                    field_type,
                    action,
                    before_value,
                    after_value,
                    reason,
                    reviewer,
                    rule_version,
                    _now_iso(),
                ),
            )
        return review_id

    def create_monitor_task(
        self,
        *,
        task_type: str,
        scope_json: str,
        repository_id: str | None,
        terminal_id: str | None,
        operator_name: str | None,
        total_items: int,
        rule_version: str | None,
        ocr_version: str | None,
        app_version: str | None,
    ) -> str:
        self.ensure_schema()
        json.loads(scope_json)
        task_id = f"TASK-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO monitor_tasks (
                    task_id, task_type, task_status, scope_json, repository_id,
                    terminal_id, operator_name, total_items, completed_items,
                    failed_items, skipped_items, stop_requested, rule_version,
                    ocr_version, app_version, created_at, updated_at
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    task_type,
                    scope_json,
                    repository_id,
                    terminal_id,
                    operator_name,
                    total_items,
                    rule_version,
                    ocr_version,
                    app_version,
                    _now_iso(),
                    _now_iso(),
                ),
            )
        return task_id

    def add_monitor_task_item(
        self,
        task_id: str,
        *,
        document_version_id: str | None,
        page_number: int | None,
        item_status: str = "queued",
        failure_code: str | None = None,
        failure_message: str | None = None,
    ) -> str:
        self.ensure_schema()
        item_id = f"TASKITEM-{uuid4().hex}"
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO monitor_task_items (
                    task_item_id, task_id, document_version_id, page_number,
                    item_status, failure_code, failure_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item_id,
                    task_id,
                    document_version_id,
                    page_number,
                    item_status,
                    failure_code,
                    failure_message,
                    _now_iso(),
                    _now_iso(),
                ),
            )
        return item_id

    def add_monitor_task_snapshot(
        self,
        task_id: str,
        *,
        product_id: str,
        document_version_id: str,
        repository_id: str,
        relative_path: str,
        sha256: str,
        file_size: int | None,
        page_count: int | None,
    ) -> str:
        self.ensure_schema()
        digest = _validate_sha256(sha256)
        snapshot_id = _stable_id("TASKSNAP", task_id, product_id, document_version_id)
        now = _now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO monitor_task_snapshots (
                    snapshot_id, task_id, product_id, document_version_id,
                    repository_id, relative_path, sha256, file_size, page_count,
                    snapshot_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                ON CONFLICT(task_id, product_id, document_version_id) DO UPDATE SET
                    repository_id=excluded.repository_id,
                    relative_path=excluded.relative_path,
                    sha256=excluded.sha256,
                    file_size=excluded.file_size,
                    page_count=excluded.page_count,
                    updated_at=excluded.updated_at""",
                (
                    snapshot_id,
                    task_id,
                    product_id,
                    document_version_id,
                    repository_id,
                    relative_path,
                    digest,
                    file_size,
                    page_count,
                    now,
                    now,
                ),
            )
            connection.execute(
                """INSERT INTO monitor_task_items (
                    task_item_id, task_id, document_version_id, page_number,
                    item_status, created_at, updated_at
                ) VALUES (?, ?, ?, NULL, 'queued', ?, ?)
                ON CONFLICT(task_id, document_version_id, page_number) DO UPDATE SET
                    item_status=excluded.item_status,
                    updated_at=excluded.updated_at""",
                (
                    # 同一文档版本可能被多个产品共享（同码不同名如 9红酒/9港洋冻虾仁），
                    # 扫描项必须按产品区分，否则稳定 ID 冲突导致 500。
                    _stable_id(
                        "TASKITEM",
                        task_id,
                        document_version_id,
                        product_id,
                        "document",
                    ),
                    task_id,
                    document_version_id,
                    now,
                    now,
                ),
            )
        return snapshot_id

    def add_monitor_task_difference(
        self,
        task_id: str,
        *,
        difference_type: str,
        relative_path: str,
        sha256: str | None = None,
        message: str | None = None,
    ) -> str:
        self.ensure_schema()
        digest = _validate_sha256(sha256) if sha256 is not None else None
        difference_id = _stable_id(
            "TASKDIFF", task_id, difference_type, relative_path, str(digest or "")
        )
        now = _now_iso()
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO monitor_task_differences (
                    difference_id, task_id, difference_type, relative_path, sha256,
                    message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, difference_type, relative_path, sha256)
                DO UPDATE SET message=excluded.message""",
                (difference_id, task_id, difference_type, relative_path, digest, message, now),
            )
        return difference_id

    def count_business_records(self) -> int:
        self.ensure_schema()
        tables = (
            "repositories",
            "archive_batches",
            "documents",
            "document_relations",
            "certificate_dates",
            "isolation_records",
            "stamps",
            "sync_packages",
            "operation_events",
            "ledger_conflicts",
        )
        with self.connect() as connection:
            return sum(
                int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in tables
            )

    def _fetch_all(self, sql: str) -> list[dict[str, Any]]:
        if not self.database_path.is_file():
            return []
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(sql).fetchall()]

    def _fetch_all_with_parameters(
        self, sql: str, parameters: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        if not self.database_path.is_file():
            return []
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(sql, parameters).fetchall()]


def _ensure_monitor_schema_v2(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS document_versions (
            document_version_id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            file_size INTEGER,
            page_count INTEGER,
            mime_type TEXT NOT NULL DEFAULT 'application/pdf',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(document_id, sha256),
            UNIQUE(document_id, version_number),
            FOREIGN KEY(document_id) REFERENCES documents(document_id)
        );
        CREATE INDEX IF NOT EXISTS idx_document_versions_sha256
            ON document_versions(sha256);

        CREATE TABLE IF NOT EXISTS document_locations (
            location_id TEXT PRIMARY KEY,
            document_version_id TEXT NOT NULL,
            repository_id TEXT NOT NULL,
            batch_id TEXT,
            relative_path TEXT NOT NULL,
            document_role TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            is_available INTEGER NOT NULL DEFAULT 1,
            UNIQUE(document_version_id, repository_id, batch_id, relative_path, document_role),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id),
            FOREIGN KEY(repository_id) REFERENCES repositories(repository_id),
            FOREIGN KEY(batch_id) REFERENCES archive_batches(batch_id)
        );

        CREATE TABLE IF NOT EXISTS products (
            product_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            product_code TEXT,
            brand TEXT,
            specification TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_products_normalized_name
            ON products(normalized_name);

        CREATE TABLE IF NOT EXISTS product_name_history (
            history_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            display_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            source_document_version_id TEXT,
            changed_at TEXT NOT NULL,
            change_reason TEXT NOT NULL,
            UNIQUE(product_id, display_name, normalized_name),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(source_document_version_id)
                REFERENCES document_versions(document_version_id)
        );

        CREATE TABLE IF NOT EXISTS product_document_relations (
            relation_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            document_version_id TEXT NOT NULL,
            batch_id TEXT,
            relation_type TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(product_id, document_version_id, batch_id, relation_type),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id),
            FOREIGN KEY(batch_id) REFERENCES archive_batches(batch_id)
        );

        CREATE TABLE IF NOT EXISTS certificate_instances (
            certificate_id TEXT PRIMARY KEY,
            document_version_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            certificate_type TEXT NOT NULL,
            certificate_number TEXT,
            subject_name TEXT,
            processing_status TEXT NOT NULL DEFAULT 'queued',
            recognition_status TEXT NOT NULL DEFAULT 'partial',
            review_status TEXT NOT NULL DEFAULT 'pending_review',
            validity_status TEXT NOT NULL DEFAULT 'unknown',
            usage_status TEXT NOT NULL DEFAULT 'usable_with_warning',
            sync_status TEXT NOT NULL DEFAULT 'local_only',
            company_match_status TEXT NOT NULL DEFAULT 'not_applicable',
            is_current INTEGER NOT NULL DEFAULT 0,
            current_reason TEXT,
            rule_version TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(document_version_id, sequence),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_certificate_instances_document
            ON certificate_instances(document_version_id);
        CREATE INDEX IF NOT EXISTS idx_certificate_instances_statuses
            ON certificate_instances(review_status, validity_status, usage_status);

        CREATE TABLE IF NOT EXISTS product_certificate_slots (
            slot_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            slot_type TEXT NOT NULL,
            slot_order INTEGER NOT NULL,
            slot_status TEXT NOT NULL DEFAULT 'missing',
            current_occurrence_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(product_id, slot_type),
            FOREIGN KEY(product_id) REFERENCES products(product_id)
        );
        CREATE INDEX IF NOT EXISTS idx_product_certificate_slots_product
            ON product_certificate_slots(product_id, slot_order);

        CREATE TABLE IF NOT EXISTS product_certificate_occurrences (
            occurrence_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            slot_id TEXT NOT NULL,
            certificate_id TEXT NOT NULL,
            standard_certificate_id TEXT,
            source_status TEXT NOT NULL DEFAULT 'recognized',
            is_current INTEGER NOT NULL DEFAULT 0,
            selection_status TEXT NOT NULL DEFAULT 'pending',
            selection_reason TEXT,
            issue_status TEXT NOT NULL DEFAULT 'none',
            rule_version TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(slot_id, certificate_id),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(slot_id) REFERENCES product_certificate_slots(slot_id),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id)
        );
        CREATE INDEX IF NOT EXISTS idx_product_certificate_occurrences_slot
            ON product_certificate_occurrences(slot_id, is_current);
        CREATE UNIQUE INDEX IF NOT EXISTS ux_product_certificate_occurrences_current_slot
            ON product_certificate_occurrences(slot_id)
            WHERE is_current = 1;

        CREATE TABLE IF NOT EXISTS certificate_page_segments (
            segment_id TEXT PRIMARY KEY,
            certificate_id TEXT NOT NULL,
            page_number INTEGER NOT NULL,
            segment_order INTEGER NOT NULL,
            region_json TEXT,
            assignment_status TEXT NOT NULL DEFAULT 'assigned',
            confidence REAL,
            created_at TEXT NOT NULL,
            UNIQUE(certificate_id, page_number, segment_order),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id)
        );

        CREATE TABLE IF NOT EXISTS page_extractions (
            extraction_id TEXT PRIMARY KEY,
            document_version_id TEXT NOT NULL,
            page_number INTEGER NOT NULL,
            source_type TEXT NOT NULL,
            source_version TEXT NOT NULL,
            preprocessing_profile TEXT NOT NULL DEFAULT 'default',
            page_image_hash TEXT,
            raw_text TEXT NOT NULL,
            layout_json TEXT,
            confidence REAL,
            error_message TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_page_extractions_cache
            ON page_extractions(
                document_version_id, page_number, page_image_hash,
                source_version, preprocessing_profile
            );

        CREATE TABLE IF NOT EXISTS field_candidates (
            candidate_id TEXT PRIMARY KEY,
            certificate_id TEXT NOT NULL,
            field_type TEXT NOT NULL,
            raw_value TEXT,
            normalized_value TEXT,
            decision_status TEXT NOT NULL DEFAULT 'pending',
            rejection_reason TEXT,
            score REAL,
            rule_version TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id)
        );
        CREATE INDEX IF NOT EXISTS idx_field_candidates_certificate
            ON field_candidates(certificate_id, field_type);

        CREATE TABLE IF NOT EXISTS field_evidences (
            evidence_id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            extraction_id TEXT,
            page_number INTEGER NOT NULL,
            source_type TEXT NOT NULL,
            evidence_text TEXT NOT NULL,
            bounding_box_json TEXT,
            confidence REAL,
            label_distance REAL,
            format_valid INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY(candidate_id) REFERENCES field_candidates(candidate_id),
            FOREIGN KEY(extraction_id) REFERENCES page_extractions(extraction_id)
        );

        CREATE TABLE IF NOT EXISTS certificate_version_relations (
            version_relation_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            certificate_id TEXT NOT NULL,
            version_group_key TEXT NOT NULL,
            version_rank INTEGER,
            is_current INTEGER NOT NULL DEFAULT 0,
            selection_status TEXT NOT NULL DEFAULT 'pending',
            selection_reason TEXT,
            rule_version TEXT,
            decided_at TEXT NOT NULL,
            UNIQUE(product_id, certificate_id, version_group_key),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id)
        );

        CREATE TABLE IF NOT EXISTS company_match_results (
            match_id TEXT PRIMARY KEY,
            product_id TEXT,
            business_license_certificate_id TEXT,
            report_certificate_id TEXT,
            business_company_candidate_id TEXT,
            report_company_candidate_id TEXT,
            report_company_label TEXT,
            match_status TEXT NOT NULL,
            match_method TEXT,
            score REAL,
            reason TEXT,
            rule_version TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(business_license_certificate_id)
                REFERENCES certificate_instances(certificate_id),
            FOREIGN KEY(report_certificate_id)
                REFERENCES certificate_instances(certificate_id)
        );

        CREATE TABLE IF NOT EXISTS product_issue_records (
            issue_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            slot_id TEXT,
            occurrence_id TEXT,
            document_version_id TEXT,
            issue_type TEXT NOT NULL,
            issue_status TEXT NOT NULL DEFAULT 'open',
            severity TEXT NOT NULL DEFAULT 'warning',
            message TEXT NOT NULL,
            evidence_json TEXT,
            rule_version TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(slot_id) REFERENCES product_certificate_slots(slot_id),
            FOREIGN KEY(occurrence_id)
                REFERENCES product_certificate_occurrences(occurrence_id),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_product_issue_records_product
            ON product_issue_records(product_id, issue_status, severity);

        CREATE TABLE IF NOT EXISTS manual_reviews (
            review_id TEXT PRIMARY KEY,
            document_version_id TEXT NOT NULL,
            certificate_id TEXT,
            candidate_id TEXT,
            field_type TEXT,
            action TEXT NOT NULL,
            before_value TEXT,
            after_value TEXT,
            reason TEXT NOT NULL,
            reviewer TEXT NOT NULL,
            rule_version TEXT,
            reviewed_at TEXT NOT NULL,
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id),
            FOREIGN KEY(candidate_id) REFERENCES field_candidates(candidate_id)
        );

        CREATE TABLE IF NOT EXISTS monitor_tasks (
            task_id TEXT PRIMARY KEY,
            task_type TEXT NOT NULL,
            task_status TEXT NOT NULL,
            scope_json TEXT NOT NULL,
            repository_id TEXT,
            terminal_id TEXT,
            operator_name TEXT,
            total_items INTEGER NOT NULL DEFAULT 0,
            total_pages INTEGER NOT NULL DEFAULT 0,
            completed_items INTEGER NOT NULL DEFAULT 0,
            completed_pages INTEGER NOT NULL DEFAULT 0,
            failed_items INTEGER NOT NULL DEFAULT 0,
            skipped_items INTEGER NOT NULL DEFAULT 0,
            current_item TEXT,
            current_stage TEXT,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            rule_version TEXT,
            ocr_version TEXT,
            app_version TEXT,
            report_path TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            stopped_at TEXT,
            completed_at TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(repository_id) REFERENCES repositories(repository_id)
        );

        CREATE TABLE IF NOT EXISTS monitor_task_items (
            task_item_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            document_version_id TEXT,
            page_number INTEGER,
            item_status TEXT NOT NULL DEFAULT 'queued',
            processing_stage TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            failure_code TEXT,
            failure_message TEXT,
            duration_ms INTEGER,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES monitor_tasks(task_id),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_monitor_task_items_document
            ON monitor_task_items(task_id, document_version_id, page_number);
        CREATE INDEX IF NOT EXISTS idx_monitor_task_items_task_status
            ON monitor_task_items(task_id, item_status);

        CREATE TABLE IF NOT EXISTS monitor_task_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            product_id TEXT NOT NULL,
            document_version_id TEXT NOT NULL,
            repository_id TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            file_size INTEGER,
            page_count INTEGER,
            snapshot_status TEXT NOT NULL DEFAULT 'queued',
            failure_code TEXT,
            failure_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(task_id, product_id, document_version_id),
            FOREIGN KEY(task_id) REFERENCES monitor_tasks(task_id),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id),
            FOREIGN KEY(repository_id) REFERENCES repositories(repository_id)
        );
        CREATE INDEX IF NOT EXISTS idx_monitor_task_snapshots_task_status
            ON monitor_task_snapshots(task_id, snapshot_status);
        CREATE INDEX IF NOT EXISTS idx_monitor_task_snapshots_product
            ON monitor_task_snapshots(product_id, document_version_id);

        CREATE TABLE IF NOT EXISTS monitor_task_differences (
            difference_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            difference_type TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            sha256 TEXT,
            message TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(task_id, difference_type, relative_path, sha256),
            FOREIGN KEY(task_id) REFERENCES monitor_tasks(task_id)
        );
        CREATE INDEX IF NOT EXISTS idx_monitor_task_differences_task
            ON monitor_task_differences(task_id, difference_type);

        CREATE TABLE IF NOT EXISTS rule_versions (
            rule_version_id TEXT PRIMARY KEY,
            rule_family TEXT NOT NULL,
            version TEXT NOT NULL,
            definition_sha256 TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(rule_family, version)
        );
        """
    )


def _validate_sha256(value: str) -> str:
    clean = value.strip().lower()
    if len(clean) != 64 or any(character not in "0123456789abcdef" for character in clean):
        raise ValueError("sha256 必须是64位十六进制字符串。")
    return clean


def _ensure_monitor_schema_v3(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS manual_field_locks (
            lock_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            document_version_id TEXT NOT NULL,
            certificate_id TEXT NOT NULL,
            field_type TEXT NOT NULL,
            candidate_id TEXT NOT NULL,
            lock_status TEXT NOT NULL DEFAULT 'active',
            locked_by TEXT NOT NULL,
            lock_reason TEXT NOT NULL,
            locked_at TEXT NOT NULL,
            released_by TEXT,
            release_reason TEXT,
            released_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(certificate_id, field_type),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(document_version_id) REFERENCES document_versions(document_version_id),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id),
            FOREIGN KEY(candidate_id) REFERENCES field_candidates(candidate_id)
        );
        CREATE INDEX IF NOT EXISTS idx_manual_field_locks_product
            ON manual_field_locks(product_id, lock_status);
        CREATE INDEX IF NOT EXISTS idx_manual_field_locks_document
            ON manual_field_locks(document_version_id, certificate_id, lock_status);

        CREATE TABLE IF NOT EXISTS manual_certificate_version_locks (
            lock_id TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            slot_id TEXT NOT NULL,
            certificate_id TEXT NOT NULL,
            lock_status TEXT NOT NULL DEFAULT 'active',
            locked_by TEXT NOT NULL,
            lock_reason TEXT NOT NULL,
            locked_at TEXT NOT NULL,
            released_by TEXT,
            release_reason TEXT,
            released_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(slot_id),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(slot_id) REFERENCES product_certificate_slots(slot_id),
            FOREIGN KEY(certificate_id) REFERENCES certificate_instances(certificate_id)
        );
        CREATE INDEX IF NOT EXISTS idx_manual_certificate_version_locks_product
            ON manual_certificate_version_locks(product_id, lock_status);
        """
    )


def _ensure_monitor_schema_v4(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(page_extractions)")}
    if "error_message" not in columns:
        connection.execute("ALTER TABLE page_extractions ADD COLUMN error_message TEXT")


def _ensure_monitor_schema_v5(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(field_candidates)")}
    if "company_role" not in columns:
        connection.execute("ALTER TABLE field_candidates ADD COLUMN company_role TEXT")


def _ensure_monitor_schema_v6(connection: sqlite3.Connection) -> None:
    if connection.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone() is not None:
        return
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    try:
        connection.executescript(
            """
            BEGIN IMMEDIATE;

            CREATE TABLE product_certificate_slots_v6 (
                slot_id TEXT PRIMARY KEY,
                product_id TEXT NOT NULL,
                slot_type TEXT NOT NULL,
                slot_order INTEGER NOT NULL,
                slot_status TEXT NOT NULL DEFAULT 'missing',
                current_occurrence_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(product_id, slot_order),
                FOREIGN KEY(product_id) REFERENCES products(product_id)
            );
            INSERT INTO product_certificate_slots_v6 (
                slot_id, product_id, slot_type, slot_order, slot_status,
                current_occurrence_id, created_at, updated_at
            )
            SELECT slot_id, product_id, slot_type, slot_order, slot_status,
                   current_occurrence_id, created_at, updated_at
            FROM product_certificate_slots;
            DROP TABLE product_certificate_slots;
            ALTER TABLE product_certificate_slots_v6 RENAME TO product_certificate_slots;
            CREATE INDEX idx_product_certificate_slots_product
                ON product_certificate_slots(product_id, slot_order);

            ALTER TABLE rule_versions
                ADD COLUMN lifecycle_status TEXT NOT NULL DEFAULT 'draft';
            ALTER TABLE rule_versions ADD COLUMN published_at TEXT;
            ALTER TABLE rule_versions ADD COLUMN retired_at TEXT;
            CREATE UNIQUE INDEX ux_rule_versions_one_published
                ON rule_versions(lifecycle_status)
                WHERE lifecycle_status = 'published';

            CREATE TABLE certificate_entities (
                certificate_entity_id TEXT PRIMARY KEY,
                certificate_type TEXT NOT NULL,
                identity_key TEXT,
                entity_status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX idx_certificate_entities_type_identity
                ON certificate_entities(certificate_type, identity_key);

            CREATE TABLE certificate_entity_versions (
                certificate_entity_version_id TEXT PRIMARY KEY,
                certificate_entity_id TEXT NOT NULL,
                source_document_version_id TEXT NOT NULL,
                version_number INTEGER NOT NULL,
                content_sha256 TEXT NOT NULL,
                version_status TEXT NOT NULL DEFAULT 'candidate',
                created_at TEXT NOT NULL,
                UNIQUE(certificate_entity_id, version_number),
                UNIQUE(certificate_entity_id, content_sha256),
                FOREIGN KEY(certificate_entity_id)
                    REFERENCES certificate_entities(certificate_entity_id),
                FOREIGN KEY(source_document_version_id)
                    REFERENCES document_versions(document_version_id)
            );

            CREATE TABLE processing_runs (
                processing_run_id TEXT PRIMARY KEY,
                rule_version_id TEXT NOT NULL,
                run_type TEXT NOT NULL,
                run_status TEXT NOT NULL DEFAULT 'running',
                input_snapshot_sha256 TEXT NOT NULL,
                evidence_set_sha256 TEXT NOT NULL,
                result_counts_json TEXT,
                quality_metrics_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY(rule_version_id) REFERENCES rule_versions(rule_version_id)
            );
            CREATE INDEX idx_processing_runs_rule_status
                ON processing_runs(rule_version_id, run_status);

            CREATE TABLE processing_run_inputs (
                run_input_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                document_version_id TEXT NOT NULL,
                input_sha256 TEXT NOT NULL,
                evidence_set_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_run_id, product_id, document_version_id),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(document_version_id)
                    REFERENCES document_versions(document_version_id)
            );

            CREATE TABLE processing_run_products (
                run_product_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                result_status TEXT NOT NULL DEFAULT 'candidate',
                result_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_run_id, product_id),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(product_id) REFERENCES products(product_id)
            );

            CREATE TABLE page_regions (
                page_region_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                region_order INTEGER NOT NULL,
                bounding_box_json TEXT,
                certificate_type TEXT,
                classification_status TEXT NOT NULL DEFAULT 'pending',
                confidence REAL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_run_id, document_version_id, page_number, region_order),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(document_version_id)
                    REFERENCES document_versions(document_version_id)
            );

            CREATE TABLE unclassified_pages (
                unclassified_page_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                page_region_id TEXT,
                pending_reason TEXT NOT NULL,
                review_status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                UNIQUE(processing_run_id, document_version_id, page_number, page_region_id),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(document_version_id)
                    REFERENCES document_versions(document_version_id),
                FOREIGN KEY(page_region_id) REFERENCES page_regions(page_region_id)
            );

            CREATE TABLE evidence_versions (
                evidence_version_id TEXT PRIMARY KEY,
                extraction_id TEXT NOT NULL,
                processing_run_id TEXT,
                input_page_sha256 TEXT NOT NULL,
                source_type TEXT NOT NULL,
                source_version TEXT NOT NULL,
                preprocessing_profile TEXT NOT NULL,
                parameters_json TEXT NOT NULL,
                orientation_degrees INTEGER,
                evidence_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(extraction_id, evidence_sha256),
                FOREIGN KEY(extraction_id) REFERENCES page_extractions(extraction_id),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id)
            );

            CREATE TABLE formal_fields (
                formal_field_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                run_product_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                certificate_id TEXT NOT NULL,
                field_type TEXT NOT NULL,
                company_role TEXT,
                normalized_value TEXT,
                source_candidate_id TEXT NOT NULL,
                field_status TEXT NOT NULL DEFAULT 'candidate',
                rule_version_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_run_id, certificate_id, field_type, company_role),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(run_product_id)
                    REFERENCES processing_run_products(run_product_id),
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(certificate_id)
                    REFERENCES certificate_instances(certificate_id),
                FOREIGN KEY(source_candidate_id)
                    REFERENCES field_candidates(candidate_id),
                FOREIGN KEY(rule_version_id) REFERENCES rule_versions(rule_version_id)
            );

            CREATE TABLE product_current_result_bindings (
                product_id TEXT PRIMARY KEY,
                processing_run_id TEXT NOT NULL,
                run_product_id TEXT NOT NULL UNIQUE,
                rule_version_id TEXT NOT NULL,
                row_version INTEGER NOT NULL DEFAULT 1,
                bound_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(processing_run_id)
                    REFERENCES processing_runs(processing_run_id),
                FOREIGN KEY(run_product_id)
                    REFERENCES processing_run_products(run_product_id),
                FOREIGN KEY(rule_version_id) REFERENCES rule_versions(rule_version_id)
            );

            CREATE TABLE product_result_binding_events (
                binding_event_id TEXT PRIMARY KEY,
                product_id TEXT NOT NULL,
                previous_run_product_id TEXT,
                new_run_product_id TEXT NOT NULL,
                action TEXT NOT NULL,
                operator_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(previous_run_product_id)
                    REFERENCES processing_run_products(run_product_id),
                FOREIGN KEY(new_run_product_id)
                    REFERENCES processing_run_products(run_product_id)
            );

            CREATE TABLE product_certificate_overrides (
                override_id TEXT PRIMARY KEY,
                product_id TEXT NOT NULL,
                certificate_entity_id TEXT,
                field_type TEXT,
                override_value TEXT,
                override_status TEXT NOT NULL DEFAULT 'active',
                reviewer TEXT NOT NULL,
                reason TEXT NOT NULL,
                reviewed_at TEXT NOT NULL,
                released_at TEXT,
                FOREIGN KEY(product_id) REFERENCES products(product_id),
                FOREIGN KEY(certificate_entity_id)
                    REFERENCES certificate_entities(certificate_entity_id)
            );

            CREATE TABLE seal_identities (
                seal_id TEXT PRIMARY KEY,
                seal_name TEXT NOT NULL UNIQUE,
                seal_status TEXT NOT NULL DEFAULT 'active',
                current_version_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE seal_versions (
                seal_version_id TEXT PRIMARY KEY,
                seal_id TEXT NOT NULL,
                version_number INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                width_px INTEGER,
                height_px INTEGER,
                version_status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                retired_at TEXT,
                UNIQUE(seal_id, version_number),
                UNIQUE(seal_id, sha256),
                FOREIGN KEY(seal_id) REFERENCES seal_identities(seal_id)
            );

            CREATE VIEW IF NOT EXISTS official_formal_fields AS
            SELECT f.*
            FROM formal_fields f
            JOIN product_current_result_bindings b
              ON b.product_id = f.product_id
             AND b.processing_run_id = f.processing_run_id
             AND b.run_product_id = f.run_product_id
             AND b.rule_version_id = f.rule_version_id
            JOIN processing_runs r
              ON r.processing_run_id = f.processing_run_id
             AND r.rule_version_id = f.rule_version_id
            JOIN processing_run_products rp
              ON rp.run_product_id = f.run_product_id
             AND rp.processing_run_id = f.processing_run_id
             AND rp.product_id = f.product_id
            JOIN rule_versions rv
              ON rv.rule_version_id = f.rule_version_id
            WHERE r.run_status = 'verified'
              AND rp.result_status = 'verified'
              AND rv.lifecycle_status = 'published'
              AND f.field_status = 'formal';
            """
        )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(f"v6 外键检查失败：{violations!r}")
        connection.execute(
            """INSERT INTO schema_migrations(version, applied_at, source)
            VALUES (?, ?, ?)""",
            (6, _now_iso(), "monitor-shadow-results-v6"),
        )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys=ON")


def _ensure_monitor_schema_v7(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS certificate_fingerprints (
            fingerprint_id TEXT PRIMARY KEY,
            certificate_entity_version_id TEXT NOT NULL,
            certificate_type TEXT NOT NULL,
            certificate_number TEXT NOT NULL,
            company_name TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            perceptual_hash TEXT,
            fingerprint_version TEXT NOT NULL DEFAULT 'v1',
            created_at TEXT NOT NULL,
            UNIQUE(certificate_entity_version_id),
            FOREIGN KEY(certificate_entity_version_id)
                REFERENCES certificate_entity_versions(certificate_entity_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_certificate_fingerprints_exact
            ON certificate_fingerprints(
                certificate_type, certificate_number, company_name, content_sha256
            );

        CREATE TABLE IF NOT EXISTS certificate_reuse_candidates (
            reuse_candidate_id TEXT PRIMARY KEY,
            source_certificate_entity_id TEXT NOT NULL,
            target_certificate_entity_id TEXT NOT NULL,
            candidate_status TEXT NOT NULL DEFAULT 'pending',
            match_score REAL NOT NULL,
            differences_json TEXT NOT NULL,
            reviewed_by TEXT,
            reviewed_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(source_certificate_entity_id, target_certificate_entity_id),
            FOREIGN KEY(source_certificate_entity_id)
                REFERENCES certificate_entities(certificate_entity_id),
            FOREIGN KEY(target_certificate_entity_id)
                REFERENCES certificate_entities(certificate_entity_id)
        );

        CREATE TABLE IF NOT EXISTS certificate_reuse_relations (
            reuse_relation_id TEXT PRIMARY KEY,
            occurrence_id TEXT NOT NULL UNIQUE,
            certificate_entity_id TEXT NOT NULL,
            certificate_entity_version_id TEXT NOT NULL,
            confirmation_method TEXT NOT NULL,
            confirmed_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(occurrence_id)
                REFERENCES product_certificate_occurrences(occurrence_id),
            FOREIGN KEY(certificate_entity_id)
                REFERENCES certificate_entities(certificate_entity_id),
            FOREIGN KEY(certificate_entity_version_id)
                REFERENCES certificate_entity_versions(certificate_entity_version_id)
        );
        """
    )


def _ensure_monitor_schema_v8(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS processing_run_certificates (
            run_certificate_id TEXT PRIMARY KEY,
            processing_run_id TEXT NOT NULL,
            run_product_id TEXT NOT NULL,
            product_id TEXT NOT NULL,
            document_version_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            certificate_type TEXT NOT NULL,
            page_numbers_json TEXT NOT NULL,
            recognition_status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(processing_run_id, document_version_id, sequence),
            FOREIGN KEY(processing_run_id)
                REFERENCES processing_runs(processing_run_id),
            FOREIGN KEY(run_product_id)
                REFERENCES processing_run_products(run_product_id),
            FOREIGN KEY(product_id) REFERENCES products(product_id),
            FOREIGN KEY(document_version_id)
                REFERENCES document_versions(document_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_processing_run_certificates_product
            ON processing_run_certificates(processing_run_id, product_id);

        CREATE TABLE IF NOT EXISTS processing_run_fields (
            run_field_id TEXT PRIMARY KEY,
            processing_run_id TEXT NOT NULL,
            run_certificate_id TEXT NOT NULL,
            field_order INTEGER NOT NULL,
            field_type TEXT NOT NULL,
            label TEXT,
            raw_value TEXT,
            normalized_value TEXT,
            page_number INTEGER,
            evidence_text TEXT,
            source_type TEXT,
            decision_status TEXT NOT NULL,
            rejection_reason TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(run_certificate_id, field_order),
            FOREIGN KEY(processing_run_id)
                REFERENCES processing_runs(processing_run_id),
            FOREIGN KEY(run_certificate_id)
                REFERENCES processing_run_certificates(run_certificate_id)
        );
        CREATE INDEX IF NOT EXISTS idx_processing_run_fields_certificate
            ON processing_run_fields(run_certificate_id, field_type);
        """
    )


def _ensure_monitor_schema_v9(connection: sqlite3.Connection) -> None:
    if connection.execute("SELECT 1 FROM schema_migrations WHERE version=9").fetchone() is not None:
        return
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(processing_run_certificates)")
    }
    additions = {
        "source_certificate_id": "TEXT",
        "review_status": "TEXT NOT NULL DEFAULT 'pending_review'",
        "validity_status": "TEXT NOT NULL DEFAULT 'unknown'",
        "usage_status": "TEXT NOT NULL DEFAULT 'usable_with_warning'",
    }
    for column, declaration in additions.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE processing_run_certificates ADD COLUMN {column} {declaration}"
            )
    connection.execute(
        """UPDATE processing_run_certificates AS snapshot
        SET source_certificate_id = (
                SELECT certificate_id FROM certificate_instances AS certificate
                WHERE certificate.document_version_id=snapshot.document_version_id
                  AND certificate.sequence=snapshot.sequence
            ),
            review_status = COALESCE((
                SELECT review_status FROM certificate_instances AS certificate
                WHERE certificate.document_version_id=snapshot.document_version_id
                  AND certificate.sequence=snapshot.sequence
            ), review_status),
            validity_status = COALESCE((
                SELECT validity_status FROM certificate_instances AS certificate
                WHERE certificate.document_version_id=snapshot.document_version_id
                  AND certificate.sequence=snapshot.sequence
            ), validity_status),
            usage_status = COALESCE((
                SELECT usage_status FROM certificate_instances AS certificate
                WHERE certificate.document_version_id=snapshot.document_version_id
                  AND certificate.sequence=snapshot.sequence
            ), usage_status)"""
    )


def _ensure_monitor_schema_v10(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS monitor_ingestion_events (
            registration_event_id TEXT PRIMARY KEY,
            request_content_sha256 TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            repository_id TEXT NOT NULL,
            archive_kind TEXT NOT NULL,
            batch_name TEXT NOT NULL,
            stamp_name TEXT,
            source_archive_id TEXT NOT NULL,
            source_product_id TEXT NOT NULL,
            file_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            product_code TEXT,
            file_path TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            pdf_hash TEXT NOT NULL,
            page_count INTEGER NOT NULL,
            file_size INTEGER NOT NULL,
            status TEXT NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TEXT,
            lease_owner TEXT,
            lease_expires_at TEXT,
            heartbeat_at TEXT,
            last_error TEXT,
            last_error_at TEXT,
            product_id TEXT,
            document_version_id TEXT,
            existing_task_id TEXT,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            cancelled_at TEXT,
            UNIQUE(repository_id, source_archive_id, pdf_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_monitor_ingestion_events_status
            ON monitor_ingestion_events(status, next_retry_at, created_at);
        CREATE INDEX IF NOT EXISTS idx_monitor_ingestion_events_product
            ON monitor_ingestion_events(product_id, document_version_id);
        """
    )


def _ensure_monitor_schema_v11(connection: sqlite3.Connection) -> None:
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(monitor_ingestion_events)")
    }
    additions = {
        "identity_conflict_reason": "TEXT",
        "candidate_product_ids_json": "TEXT",
        "resolution_action": "TEXT",
        "resolution_payload_json": "TEXT",
    }
    for column, declaration in additions.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE monitor_ingestion_events ADD COLUMN {column} {declaration}"
            )


def _ensure_monitor_schema_v12(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(monitor_tasks)")}
    additions = {
        "lease_owner": "TEXT",
        "lease_expires_at": "TEXT",
        "heartbeat_at": "TEXT",
    }
    for column, declaration in additions.items():
        if column not in columns:
            connection.execute(f"ALTER TABLE monitor_tasks ADD COLUMN {column} {declaration}")


def _ensure_monitor_schema_v13(connection: sqlite3.Connection) -> None:
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(product_current_result_bindings)")
    }
    if "row_version" not in columns:
        connection.execute(
            "ALTER TABLE product_current_result_bindings ADD COLUMN row_version "
            "INTEGER NOT NULL DEFAULT 1"
        )


def _ensure_monitor_schema_v14(connection: sqlite3.Connection) -> None:
    """v14: document_versions 记录处理时的三分类规则版本，供规则变更后增量重扫。"""
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(document_versions)")}
    if "certificate_ruleset_version" not in columns:
        connection.execute(
            "ALTER TABLE document_versions ADD COLUMN certificate_ruleset_version TEXT"
        )


def _confidence_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return {"high": 0.95, "medium": 0.7, "low": 0.4}.get(str(value).casefold())


def _require_processing_run_writable(
    connection: sqlite3.Connection,
    processing_run_id: str,
) -> None:
    row = connection.execute(
        "SELECT run_status FROM processing_runs WHERE processing_run_id=?",
        (processing_run_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"处理运行不存在：{processing_run_id}")
    if str(row["run_status"]) != "running":
        raise ValueError("处理运行结束后结果不可修改。")


def _replay_import_result(
    connection: sqlite3.Connection,
    processing_run_id: str,
) -> ReplayCandidateImportResult:
    def count(table: str) -> int:
        return int(
            connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE processing_run_id=?",
                (processing_run_id,),
            ).fetchone()[0]
        )

    return ReplayCandidateImportResult(
        processing_run_id=processing_run_id,
        product_count=count("processing_run_products"),
        page_count=count("page_regions"),
        certificate_count=count("processing_run_certificates"),
        field_count=count("processing_run_fields"),
        pending_page_count=count("unclassified_pages"),
    )


def _ensure_certificate_entity_version(
    connection: sqlite3.Connection,
    *,
    entity_id: str,
    document_version_id: str,
    certificate_type: str,
    certificate_number: str,
    company_name: str,
    content_sha256: str,
    perceptual_hash: str | None,
    now: str,
) -> str:
    existing = connection.execute(
        """SELECT certificate_entity_version_id
        FROM certificate_entity_versions
        WHERE certificate_entity_id=? AND content_sha256=?""",
        (entity_id, content_sha256),
    ).fetchone()
    if existing is not None:
        return str(existing["certificate_entity_version_id"])
    version_number = int(
        connection.execute(
            """SELECT COALESCE(MAX(version_number), 0) + 1
            FROM certificate_entity_versions WHERE certificate_entity_id=?""",
            (entity_id,),
        ).fetchone()[0]
    )
    version_id = f"CERTENTITYVER-{uuid4().hex}"
    connection.execute(
        """INSERT INTO certificate_entity_versions (
            certificate_entity_version_id, certificate_entity_id,
            source_document_version_id, version_number, content_sha256,
            version_status, created_at
        ) VALUES (?, ?, ?, ?, ?, 'candidate', ?)""",
        (
            version_id,
            entity_id,
            document_version_id,
            version_number,
            content_sha256,
            now,
        ),
    )
    connection.execute(
        """INSERT INTO certificate_fingerprints (
            fingerprint_id, certificate_entity_version_id, certificate_type,
            certificate_number, company_name, content_sha256,
            perceptual_hash, fingerprint_version, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'v1', ?)""",
        (
            _stable_id("CERTFINGERPRINT", version_id),
            version_id,
            certificate_type,
            certificate_number,
            company_name,
            content_sha256,
            perceptual_hash,
            now,
        ),
    )
    return version_id


def _default_unified_ledger_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "ledger" / "qualification_ledger.sqlite3"


def unified_ledger_path(paths: ProjectPaths) -> Path:
    pointer_path = paths.system_data / "ledger" / "active-ledger.json"
    if not pointer_path.is_file():
        return _default_unified_ledger_path(paths)
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        if not isinstance(pointer, dict) or pointer.get("schema_version") != 1:
            raise ValueError("版本不受支持")
        database_path = pointer.get("database_path")
        if not isinstance(database_path, str) or not database_path.strip():
            raise ValueError("缺少 database_path")
        resolved = paths.resolve_relative(database_path)
        if resolved.suffix.casefold() != ".sqlite3":
            raise ValueError("数据库文件扩展名必须为 .sqlite3")
        return resolved
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"正式台账指针无效：{pointer_path}") from exc


def migrate_legacy_databases(paths: ProjectPaths) -> LedgerMigrationResult:
    catalog_path = paths.system_data / "catalog" / "qualification_catalog.sqlite3"
    monitor_path = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    destination = _default_unified_ledger_path(paths)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ensure_migration_disk_capacity(destination.parent, (catalog_path, monitor_path, destination))
    backups = tuple(
        _backup_legacy_database(path) for path in (catalog_path, monitor_path) if path.is_file()
    )
    source_facts = {
        "catalog": _collect_database_facts(
            catalog_path,
            expected_tables=("catalog_documents",),
        ),
        "monitor": _collect_database_facts(
            monitor_path,
            expected_tables=("monitor_merged_documents", "monitor_record_overrides"),
        ),
    }
    temporary = destination.parent / f".{destination.name}.{uuid4().hex}.tmp"
    report_path = destination.parent / "legacy-migration-report.json"
    try:
        ledger = UnifiedLedger(temporary)
        ledger.ensure_schema()
        with ledger.connect() as connection:
            _ensure_local_repository(connection)
            if catalog_path.is_file():
                _migrate_catalog(connection, catalog_path)
            if monitor_path.is_file():
                _migrate_monitor(connection, monitor_path)
        document_count = len(ledger.fetch_documents())
        certificate_count = len(ledger.fetch_certificate_dates())
        _atomic_replace(temporary, destination)
        report_payload = {
            "schema_version": 1,
            "migration_mode": "independent_v2_database",
            "status": "completed",
            "migrated_at": _now_iso(),
            "destination": {
                "path": str(destination),
                "sha256": _sha256(destination),
                "size_bytes": destination.stat().st_size,
                "database_schema_version": DATABASE_SCHEMA_VERSION,
                "document_count": document_count,
                "certificate_count": certificate_count,
            },
            "sources": source_facts,
            "backups": [str(path) for path in backups],
        }
        _atomic_write_bytes(
            report_path,
            (_json_text(report_payload) + "\n").encode("utf-8"),
        )
    finally:
        temporary.unlink(missing_ok=True)
    return LedgerMigrationResult(
        database_path=destination,
        document_count=document_count,
        certificate_count=certificate_count,
        backup_paths=backups,
        migration_report_path=report_path,
    )


def create_change_package(
    package_directory: Path,
    events: Iterable[Mapping[str, Any]],
    *,
    package_id: str | None = None,
) -> Path:
    package_directory = Path(package_directory)
    package_directory.mkdir(parents=True, exist_ok=True)
    clean_events = [_validate_event(dict(event)) for event in events]
    if not clean_events:
        raise ValueError("台账变更包至少需要一个事件。")
    selected_id = _clean_id(package_id or f"PKG-{uuid4().hex}", "package_id")
    event_bytes = _canonical_json(clean_events)
    payload = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "package_id": selected_id,
        "created_at": _now_iso(),
        "event_count": len(clean_events),
        "events_sha256": hashlib.sha256(event_bytes).hexdigest(),
        "events": clean_events,
    }
    target = package_directory / f"{selected_id}.json"
    encoded = _canonical_json(payload) + b"\n"
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if (
            existing.get("package_id") == selected_id
            and existing.get("events_sha256") == payload["events_sha256"]
            and existing.get("events") == clean_events
        ):
            return target
        raise FileExistsError(f"台账变更包已存在且内容不同：{selected_id}")
    _atomic_write_bytes(target, encoded)
    return target


def create_archive_change_package(
    paths: ProjectPaths,
    task: SyncTask,
    *,
    terminal_id: str,
) -> Path:
    terminal = _clean_id(terminal_id, "terminal_id")
    package_id = _stable_id("PKG", task.target.value, task.archive_id)
    occurred_at = task.created_at or _now_iso()
    batch_id = _stable_id(
        "BATCH",
        task.target.value,
        task.archive_kind.value,
        str(task.stamp_name or ""),
        task.batch_name,
    )
    monitor_path = paths.system_data / "monitor" / "qualification_monitor.sqlite3"
    events: list[dict[str, Any]] = []
    for file in task.files:
        normalized = normalize_product_name(file.relative_path)
        target_path = _archive_target_relative_path(task, file.relative_path)
        document_id = _stable_id("DOC", task.target.value, target_path, file.sha256)
        events.append(
            _ledger_event(
                package_id,
                task.target.value,
                terminal,
                "document",
                document_id,
                occurred_at,
                {
                    "batch_id": batch_id,
                    "archive_kind": task.archive_kind.value,
                    "batch_name": task.batch_name,
                    "stamp_name": task.stamp_name,
                    "file_name": Path(file.relative_path).name,
                    "display_name": normalized.display_name,
                    "normalized_name": normalized.normalized_name,
                    "product_code": normalized.product_code,
                    "file_path": target_path,
                    "file_size": file.size,
                    "sha256": file.sha256,
                },
                file.sha256,
            )
        )
        monitor = _monitor_records_for_archive_file(monitor_path, task, file.local_path)
        for certificate in monitor["certificates"]:
            sequence = int(certificate.get("sequence") or 0)
            certificate_id = _stable_id("CERT", document_id, str(sequence))
            events.append(
                _ledger_event(
                    package_id,
                    task.target.value,
                    terminal,
                    "certificate_date",
                    certificate_id,
                    occurred_at,
                    {"document_id": document_id, **certificate},
                    str(sequence),
                )
            )
        isolation = monitor["isolation"]
        if isolation is not None:
            isolation_id = _stable_id("ISOLATION", document_id)
            events.append(
                _ledger_event(
                    package_id,
                    task.target.value,
                    terminal,
                    "isolation_record",
                    isolation_id,
                    occurred_at,
                    {"document_id": document_id, **isolation},
                    "isolation",
                )
            )
    if task.stamp_name:
        stamp_id = _stable_id("STAMP", task.stamp_name)
        events.append(
            _ledger_event(
                package_id,
                task.target.value,
                terminal,
                "stamp",
                stamp_id,
                occurred_at,
                {"stamp_name": task.stamp_name, "file_name": None, "enabled": 1},
                task.stamp_name,
            )
        )
    package_dir = paths.system_data / "ledger" / "change-packages" / task.target.value
    return create_change_package(package_dir, events, package_id=package_id)


def merge_repository_change_packages(
    remote_database_root: Path,
    working_directory: Path,
    *,
    version: str | None = None,
) -> RepositoryLedgerMergeResult:
    remote_root = Path(remote_database_root)
    package_directory = remote_root / "台账变更包"
    package_paths = (
        tuple(sorted(package_directory.glob("*.json"))) if package_directory.is_dir() else ()
    )
    work_root = Path(working_directory)
    work_root.mkdir(parents=True, exist_ok=True)
    working_ledger = work_root / "qualification-ledger-working.sqlite3"

    if (remote_root / "current.json").is_file():
        refresh_local_mirror(remote_root, working_ledger, allow_offline=False)
    else:
        working_ledger.unlink(missing_ok=True)
        UnifiedLedger(working_ledger).ensure_schema()

    result = merge_change_packages(working_ledger, package_paths)
    changed = result.applied_count + result.stale_count + result.conflict_count
    snapshot = (
        publish_versioned_snapshot(working_ledger, remote_root, version=version)
        if changed
        else None
    )
    return RepositoryLedgerMergeResult(result, snapshot, len(package_paths), working_ledger)


def merge_change_packages(
    ledger_path: Path,
    package_paths: Iterable[Path],
) -> LedgerMergeResult:
    ledger = UnifiedLedger(ledger_path)
    ledger.ensure_schema()
    applied = duplicate = stale = conflict = 0
    with ledger.connect() as connection:
        for package_path in package_paths:
            package, package_sha = _read_change_package(Path(package_path))
            package_id = str(package["package_id"])
            for event in package["events"]:
                event_id = str(event["event_id"])
                if connection.execute(
                    "SELECT 1 FROM operation_events WHERE event_id=?", (event_id,)
                ).fetchone():
                    duplicate += 1
                    continue
                result = _merge_event(connection, package_id, event)
                if result == "applied":
                    applied += 1
                elif result == "stale":
                    stale += 1
                else:
                    conflict += 1
            connection.execute(
                """INSERT OR IGNORE INTO sync_packages (
                    package_id, repository_id, terminal_id, package_sha256,
                    event_count, status, applied_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    package_id,
                    package["events"][0]["repository_id"],
                    package["events"][0]["terminal_id"],
                    package_sha,
                    len(package["events"]),
                    "merged",
                    _now_iso(),
                ),
            )
    return LedgerMergeResult(applied, duplicate, stale, conflict)


def publish_versioned_snapshot(
    ledger_path: Path,
    remote_database_root: Path,
    *,
    version: str | None = None,
) -> SnapshotResult:
    source = Path(ledger_path)
    if not source.is_file():
        raise FileNotFoundError(f"统一台账不存在：{source}")
    root = Path(remote_database_root)
    snapshots = root / "台账快照"
    snapshots.mkdir(parents=True, exist_ok=True)
    selected_version = _clean_id(
        version or datetime.now().strftime("%Y%m%dT%H%M%S%f"), "snapshot version"
    )
    target = snapshots / f"qualification-ledger-{selected_version}.sqlite3"
    if target.exists():
        raise FileExistsError(f"台账快照版本已存在：{selected_version}")
    temporary = snapshots / f".{target.name}.{uuid4().hex}.tmp"
    try:
        _sqlite_backup(source, temporary)
        record_count = UnifiedLedger(temporary).count_business_records()
        snapshot_sha = _sha256(temporary)
        snapshot_size = temporary.stat().st_size
        _atomic_replace(temporary, target)
        pointer = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "version": selected_version,
            "snapshot": target.relative_to(root).as_posix(),
            "sha256": snapshot_sha,
            "size": snapshot_size,
            "record_count": record_count,
            "published_at": _now_iso(),
        }
        current_path = root / "current.json"
        _atomic_write_bytes(current_path, _canonical_json(pointer) + b"\n")
    finally:
        temporary.unlink(missing_ok=True)
    return SnapshotResult(
        selected_version,
        target,
        snapshot_sha,
        snapshot_size,
        record_count,
        root / "current.json",
    )


def refresh_local_mirror(
    remote_database_root: Path,
    mirror_path: Path,
    *,
    allow_offline: bool = True,
) -> MirrorRefreshResult:
    root = Path(remote_database_root)
    mirror = Path(mirror_path)
    metadata_path = mirror.with_suffix(mirror.suffix + ".current.json")
    try:
        pointer = json.loads((root / "current.json").read_text(encoding="utf-8"))
        snapshot = _validated_snapshot_path(root, pointer)
        if snapshot.stat().st_size != int(pointer["size"]):
            raise ValueError("远端台账快照大小校验失败。")
        if _sha256(snapshot) != str(pointer["sha256"]):
            raise ValueError("远端台账快照 SHA-256 校验失败。")
        if mirror.is_file() and metadata_path.is_file():
            cached = json.loads(metadata_path.read_text(encoding="utf-8"))
            same_snapshot = (
                str(cached.get("version")) == str(pointer["version"])
                and str(cached.get("sha256")) == str(pointer["sha256"])
                and mirror.stat().st_size == int(pointer["size"])
                and _sha256(mirror) == str(pointer["sha256"])
            )
            if same_snapshot:
                return MirrorRefreshResult(
                    version=str(pointer["version"]),
                    mirror_path=mirror,
                    synced_at=str(cached["synced_at"]),
                    offline=False,
                )
        mirror.parent.mkdir(parents=True, exist_ok=True)
        temporary = mirror.parent / f".{mirror.name}.{uuid4().hex}.tmp"
        try:
            shutil.copyfile(snapshot, temporary)
            if _sha256(temporary) != str(pointer["sha256"]):
                raise ValueError("本地台账镜像复制校验失败。")
            connection = sqlite3.connect(temporary)
            try:
                connection.execute("PRAGMA query_only = ON")
                connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
                ).fetchone()
            finally:
                connection.close()
            _atomic_replace(temporary, mirror)
            mirror_meta = {
                **pointer,
                "synced_at": _now_iso(),
                "offline": False,
            }
            _atomic_write_bytes(metadata_path, _canonical_json(mirror_meta) + b"\n")
        finally:
            temporary.unlink(missing_ok=True)
        return MirrorRefreshResult(
            version=str(pointer["version"]),
            mirror_path=mirror,
            synced_at=str(mirror_meta["synced_at"]),
            offline=False,
        )
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        if not allow_offline or not mirror.is_file() or not metadata_path.is_file():
            raise
        cached = json.loads(metadata_path.read_text(encoding="utf-8"))
        return MirrorRefreshResult(
            version=str(cached["version"]),
            mirror_path=mirror,
            synced_at=str(cached["synced_at"]),
            offline=True,
        )


def _migrate_catalog(connection: sqlite3.Connection, source_path: Path) -> None:
    with _legacy_connection(source_path) as source:
        if not _table_exists(source, "catalog_documents"):
            return
        for row in source.execute("SELECT * FROM catalog_documents"):
            payload = dict(row)
            _upsert_batch_and_document(connection, payload)


def _migrate_monitor(connection: sqlite3.Connection, source_path: Path) -> None:
    with _legacy_connection(source_path) as source:
        if _table_exists(source, "monitor_merged_documents"):
            for row in source.execute("SELECT * FROM monitor_merged_documents"):
                payload = dict(row)
                document_id = _upsert_batch_and_document(
                    connection,
                    {**payload, "source_type": "merged", "stamp_name": None},
                )
                certificate_id = _stable_id("CERT", document_id, "0")
                connection.execute(
                    """INSERT OR REPLACE INTO certificate_dates (
                        certificate_id, document_id, sequence, certificate_type,
                        key_date, expiry_date, status, days_until_expiry, rule_code,
                        evidence_page, evidence_label, evidence_text, evidence_source,
                        entity_version, updated_at
                    ) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                    (
                        certificate_id,
                        document_id,
                        payload.get("certificate_type") or "待确认",
                        payload.get("key_date"),
                        payload.get("expiry_date"),
                        payload.get("status") or "pending",
                        payload.get("days_until_expiry"),
                        payload.get("rule_code"),
                        payload.get("evidence_page"),
                        payload.get("evidence_label"),
                        payload.get("evidence_text"),
                        payload.get("evidence_source"),
                        payload.get("indexed_at") or _now_iso(),
                    ),
                )
        if _table_exists(source, "monitor_record_overrides"):
            for row in source.execute("SELECT * FROM monitor_record_overrides"):
                payload = dict(row)
                document = connection.execute(
                    "SELECT document_id FROM documents WHERE file_path=?",
                    (payload.get("file_path"),),
                ).fetchone()
                if document is None:
                    continue
                document_id = str(document[0])
                connection.execute(
                    """INSERT OR REPLACE INTO isolation_records (
                        isolation_id, document_id, isolation_state, isolated_at,
                        clear_after, cleared_at, confirmed_at, note,
                        entity_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                    (
                        _stable_id("ISO", document_id),
                        document_id,
                        payload.get("isolation_state") or "active",
                        payload.get("isolated_at"),
                        payload.get("clear_after"),
                        payload.get("cleared_at"),
                        payload.get("confirmed_at"),
                        payload.get("note"),
                        payload.get("updated_at") or _now_iso(),
                    ),
                )


def _upsert_batch_and_document(connection: sqlite3.Connection, payload: Mapping[str, Any]) -> str:
    source_type = str(payload.get("source_type") or "merged")
    stamp_name = payload.get("stamp_name")
    batch_name = str(payload.get("batch_name") or "legacy")
    batch_id = _stable_id("BATCH", "local", source_type, str(stamp_name or ""), batch_name)
    updated_at = str(payload.get("indexed_at") or _now_iso())
    connection.execute(
        """INSERT OR IGNORE INTO archive_batches (
            batch_id, repository_id, batch_name, archive_kind, stamp_name,
            archived_at, entity_version, updated_at
        ) VALUES (?, 'local', ?, ?, ?, ?, 1, ?)""",
        (batch_id, batch_name, source_type, stamp_name, updated_at, updated_at),
    )
    file_path = str(payload.get("file_path") or payload.get("file_name") or "")
    document_id = _stable_id("DOC", source_type, str(stamp_name or ""), batch_name, file_path)
    size, digest = _local_file_facts(file_path)
    connection.execute(
        """INSERT INTO documents (
            document_id, batch_id, source_type, stamp_name, file_name,
            display_name, normalized_name, product_code, file_path,
            file_size, sha256, entity_version, occurred_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT(document_id) DO UPDATE SET
            display_name=excluded.display_name,
            normalized_name=excluded.normalized_name,
            product_code=excluded.product_code,
            file_size=COALESCE(excluded.file_size, documents.file_size),
            sha256=COALESCE(excluded.sha256, documents.sha256),
            updated_at=excluded.updated_at""",
        (
            document_id,
            batch_id,
            source_type,
            stamp_name,
            str(payload.get("file_name") or Path(file_path).name),
            str(payload.get("display_name") or Path(file_path).stem),
            str(payload.get("normalized_name") or payload.get("display_name") or ""),
            payload.get("product_code"),
            file_path,
            size,
            digest,
            updated_at,
            updated_at,
        ),
    )
    if source_type == "stamped" and stamp_name:
        connection.execute(
            """INSERT OR IGNORE INTO stamps (
                stamp_id, stamp_name, entity_version, updated_at
            ) VALUES (?, ?, 1, ?)""",
            (_stable_id("STAMP", str(stamp_name)), str(stamp_name), updated_at),
        )
    return document_id


def _merge_event(
    connection: sqlite3.Connection,
    package_id: str,
    event: Mapping[str, Any],
) -> str:
    entity_type = str(event["entity_type"])
    entity_id = str(event["entity_id"])
    incoming_version = int(event["entity_version"])
    payload = dict(event["payload"])
    current = _current_entity(connection, entity_type, entity_id)
    result = "applied"
    if current is not None:
        current_version, current_payload = current
        if incoming_version < current_version:
            result = "stale"
        elif incoming_version == current_version and current_payload != payload:
            result = "conflict"
            connection.execute(
                """INSERT INTO ledger_conflicts (
                    conflict_id, event_id, entity_type, entity_id,
                    current_version, incoming_version, current_payload_json,
                    incoming_payload_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    f"CONFLICT-{uuid4().hex}",
                    event["event_id"],
                    entity_type,
                    entity_id,
                    current_version,
                    incoming_version,
                    _json_text(current_payload),
                    _json_text(payload),
                    _now_iso(),
                ),
            )
        elif incoming_version == current_version:
            result = "stale"
    if result == "applied":
        _apply_entity(connection, event)
    connection.execute(
        """INSERT INTO operation_events (
            event_id, package_id, repository_id, terminal_id, entity_type,
            entity_id, entity_version, operation, occurred_at, payload_json,
            result, applied_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            event["event_id"],
            package_id,
            event["repository_id"],
            event["terminal_id"],
            entity_type,
            entity_id,
            incoming_version,
            event["operation"],
            event["occurred_at"],
            _json_text(payload),
            result,
            _now_iso(),
        ),
    )
    return result


def _current_entity(
    connection: sqlite3.Connection, entity_type: str, entity_id: str
) -> tuple[int, dict[str, Any]] | None:
    table_specs = {
        "certificate_date": ("certificate_dates", "certificate_id"),
        "isolation_record": ("isolation_records", "isolation_id"),
        "stamp": ("stamps", "stamp_id"),
    }
    if entity_type == "document":
        row = connection.execute(
            "SELECT * FROM documents WHERE document_id=?", (entity_id,)
        ).fetchone()
        if row is None:
            return None
        batch = connection.execute(
            "SELECT batch_name FROM archive_batches WHERE batch_id=?",
            (row["batch_id"],),
        ).fetchone()
        return int(row["entity_version"]), {
            "batch_id": row["batch_id"],
            "archive_kind": row["source_type"],
            "batch_name": batch[0],
            "stamp_name": row["stamp_name"],
            "file_name": row["file_name"],
            "display_name": row["display_name"],
            "normalized_name": row["normalized_name"],
            "product_code": row["product_code"],
            "file_path": row["file_path"],
            "file_size": row["file_size"],
            "sha256": row["sha256"],
        }
    if entity_type in table_specs:
        table, key = table_specs[entity_type]
        row = connection.execute(f"SELECT * FROM {table} WHERE {key}=?", (entity_id,)).fetchone()
        if row is None:
            return None
        payload = dict(row)
        version = int(payload.pop("entity_version"))
        payload.pop(key, None)
        payload.pop("updated_at", None)
        if entity_type == "isolation_record":
            payload.pop("confirmed_at", None) if "confirmed_at" not in payload else None
        return version, payload
    raise ValueError(f"暂不支持的台账实体类型：{entity_type}")


def _apply_entity(connection: sqlite3.Connection, event: Mapping[str, Any]) -> None:
    if event["operation"] != "upsert":
        raise ValueError("当前统一台账只支持 upsert 事件。")
    entity_type = str(event["entity_type"])
    payload = dict(event["payload"])
    if entity_type == "document":
        batch_id = str(payload["batch_id"])
        connection.execute(
            """INSERT OR IGNORE INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, stamp_name,
                archived_at, entity_version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
            (
                batch_id,
                event["repository_id"],
                payload["batch_name"],
                payload["archive_kind"],
                payload.get("stamp_name"),
                event["occurred_at"],
                event["occurred_at"],
            ),
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, stamp_name, file_name,
                display_name, normalized_name, product_code, file_path,
                file_size, sha256, entity_version, occurred_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_id) DO UPDATE SET
                batch_id=excluded.batch_id, source_type=excluded.source_type,
                stamp_name=excluded.stamp_name, file_name=excluded.file_name,
                display_name=excluded.display_name, normalized_name=excluded.normalized_name,
                product_code=excluded.product_code, file_path=excluded.file_path,
                file_size=excluded.file_size, sha256=excluded.sha256,
                entity_version=excluded.entity_version, occurred_at=excluded.occurred_at,
                updated_at=excluded.updated_at""",
            (
                event["entity_id"],
                batch_id,
                payload["archive_kind"],
                payload.get("stamp_name"),
                payload["file_name"],
                payload["display_name"],
                payload["normalized_name"],
                payload.get("product_code"),
                payload["file_path"],
                payload.get("file_size"),
                payload.get("sha256"),
                event["entity_version"],
                event["occurred_at"],
                _now_iso(),
            ),
        )
        return
    if entity_type == "certificate_date":
        connection.execute(
            """INSERT INTO certificate_dates (
                certificate_id, document_id, sequence, certificate_type, key_date,
                expiry_date, status, days_until_expiry, rule_code, evidence_page,
                evidence_label, evidence_text, evidence_source, entity_version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(certificate_id) DO UPDATE SET
                document_id=excluded.document_id, sequence=excluded.sequence,
                certificate_type=excluded.certificate_type, key_date=excluded.key_date,
                expiry_date=excluded.expiry_date, status=excluded.status,
                days_until_expiry=excluded.days_until_expiry, rule_code=excluded.rule_code,
                evidence_page=excluded.evidence_page, evidence_label=excluded.evidence_label,
                evidence_text=excluded.evidence_text, evidence_source=excluded.evidence_source,
                entity_version=excluded.entity_version, updated_at=excluded.updated_at""",
            (
                event["entity_id"],
                payload["document_id"],
                payload["sequence"],
                payload["certificate_type"],
                payload.get("key_date"),
                payload.get("expiry_date"),
                payload["status"],
                payload.get("days_until_expiry"),
                payload.get("rule_code"),
                payload.get("evidence_page"),
                payload.get("evidence_label"),
                payload.get("evidence_text"),
                payload.get("evidence_source"),
                event["entity_version"],
                _now_iso(),
            ),
        )
        return
    if entity_type == "isolation_record":
        connection.execute(
            """INSERT INTO isolation_records (
                isolation_id, document_id, isolation_state, isolated_at, clear_after,
                cleared_at, confirmed_at, note, entity_version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(isolation_id) DO UPDATE SET
                document_id=excluded.document_id, isolation_state=excluded.isolation_state,
                isolated_at=excluded.isolated_at, clear_after=excluded.clear_after,
                cleared_at=excluded.cleared_at, confirmed_at=excluded.confirmed_at,
                note=excluded.note, entity_version=excluded.entity_version,
                updated_at=excluded.updated_at""",
            (
                event["entity_id"],
                payload["document_id"],
                payload["isolation_state"],
                payload.get("isolated_at"),
                payload.get("clear_after"),
                payload.get("cleared_at"),
                payload.get("confirmed_at"),
                payload.get("note"),
                event["entity_version"],
                _now_iso(),
            ),
        )
        return
    if entity_type == "stamp":
        connection.execute(
            """INSERT INTO stamps (
                stamp_id, stamp_name, file_name, enabled, entity_version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(stamp_id) DO UPDATE SET stamp_name=excluded.stamp_name,
                file_name=excluded.file_name, enabled=excluded.enabled,
                entity_version=excluded.entity_version, updated_at=excluded.updated_at""",
            (
                event["entity_id"],
                payload["stamp_name"],
                payload.get("file_name"),
                int(payload.get("enabled", 1)),
                event["entity_version"],
                _now_iso(),
            ),
        )
        return
    raise ValueError(f"暂不支持的台账实体类型：{entity_type}")


def _ledger_event(
    package_id: str,
    repository_id: str,
    terminal_id: str,
    entity_type: str,
    entity_id: str,
    occurred_at: str,
    payload: Mapping[str, Any],
    discriminator: str,
) -> dict[str, Any]:
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "event_id": _stable_id("EVT", package_id, entity_type, entity_id, discriminator),
        "repository_id": repository_id,
        "terminal_id": terminal_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_version": 1,
        "operation": "upsert",
        "occurred_at": occurred_at,
        "payload": dict(payload),
    }


def _monitor_records_for_archive_file(
    monitor_path: Path, task: SyncTask, local_path: Path
) -> dict[str, Any]:
    result: dict[str, Any] = {"certificates": [], "isolation": None}
    if not monitor_path.is_file():
        return result
    connection = sqlite3.connect(monitor_path)
    connection.row_factory = sqlite3.Row
    try:
        merged_path = str(local_path)
        if task.archive_kind.value == "stamped" and _table_exists(
            connection, "monitor_stamped_links"
        ):
            row = connection.execute(
                "SELECT merged_file_path FROM monitor_stamped_links WHERE file_path=? LIMIT 1",
                (str(local_path),),
            ).fetchone()
            if row is not None:
                merged_path = str(row[0])
        if _table_exists(connection, "monitor_certificate_details"):
            rows = connection.execute(
                """SELECT * FROM monitor_certificate_details
                WHERE merged_file_path=? ORDER BY sequence""",
                (merged_path,),
            ).fetchall()
            result["certificates"] = [
                {
                    "sequence": int(row["sequence"]),
                    "certificate_type": row["certificate_type"],
                    "key_date": row["key_date"],
                    "expiry_date": row["expiry_date"],
                    "status": row["status"],
                    "days_until_expiry": row["days_until_expiry"],
                    "rule_code": row["rule_code"],
                    "evidence_page": row["evidence_page"],
                    "evidence_label": row["evidence_label"],
                    "evidence_text": row["evidence_text"],
                    "evidence_source": row["evidence_source"],
                }
                for row in rows
            ]
        if _table_exists(connection, "monitor_record_overrides"):
            row = connection.execute(
                "SELECT * FROM monitor_record_overrides WHERE file_path=? LIMIT 1",
                (merged_path,),
            ).fetchone()
            if row is not None:
                columns = set(row.keys())
                result["isolation"] = {
                    key: (row[key] if key in columns else None)
                    for key in (
                        "isolation_state",
                        "isolated_at",
                        "clear_after",
                        "cleared_at",
                        "confirmed_at",
                        "note",
                    )
                }
        return result
    finally:
        connection.close()


def _archive_target_relative_path(task: SyncTask, relative_path: str) -> str:
    if task.archive_kind.value == "merged":
        return f"合并完成/{task.batch_name}/{relative_path}"
    if not task.stamp_name:
        raise ValueError("已盖章台账事件缺少印章名称。")
    return f"已盖章的/{task.stamp_name}/{task.batch_name}/{relative_path}"


def _read_change_package(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    package = json.loads(raw.decode("utf-8"))
    if package.get("schema_version") != LEDGER_SCHEMA_VERSION:
        raise ValueError("台账变更包 schema_version 不兼容。")
    events = package.get("events")
    if not isinstance(events, list) or not events:
        raise ValueError("台账变更包事件清单无效。")
    expected = hashlib.sha256(_canonical_json(events)).hexdigest()
    if expected != package.get("events_sha256"):
        raise ValueError("台账变更包完整性校验失败。")
    if int(package.get("event_count", -1)) != len(events):
        raise ValueError("台账变更包事件数量不一致。")
    package["events"] = [_validate_event(dict(event)) for event in events]
    return package, hashlib.sha256(raw).hexdigest()


def _validate_event(event: dict[str, Any]) -> dict[str, Any]:
    required = (
        "schema_version",
        "event_id",
        "repository_id",
        "terminal_id",
        "entity_type",
        "entity_id",
        "entity_version",
        "operation",
        "occurred_at",
        "payload",
    )
    missing = [key for key in required if key not in event]
    if missing:
        raise ValueError(f"台账事件缺少字段：{', '.join(missing)}")
    if int(event["schema_version"]) != LEDGER_SCHEMA_VERSION:
        raise ValueError("台账事件 schema_version 不兼容。")
    event["event_id"] = _clean_id(str(event["event_id"]), "event_id")
    event["repository_id"] = _clean_id(str(event["repository_id"]), "repository_id")
    event["terminal_id"] = _clean_id(str(event["terminal_id"]), "terminal_id")
    event["entity_id"] = _clean_id(str(event["entity_id"]), "entity_id")
    if int(event["entity_version"]) < 1:
        raise ValueError("entity_version 必须大于等于 1。")
    if not isinstance(event["payload"], Mapping):
        raise ValueError("台账事件 payload 必须是对象。")
    event["payload"] = dict(event["payload"])
    if event["entity_type"] == "document":
        event["payload"].setdefault("stamp_name", None)
        event["payload"].setdefault("product_code", None)
        event["payload"].setdefault("file_size", None)
        event["payload"].setdefault("sha256", None)
    return event


def _ensure_local_repository(connection: sqlite3.Connection) -> None:
    now = _now_iso()
    connection.execute(
        """INSERT OR IGNORE INTO repositories (
            repository_id, display_name, repository_type, created_at, updated_at
        ) VALUES ('local', '本地资料库', 'local', ?, ?)""",
        (now, now),
    )


def _backup_legacy_database(path: Path) -> Path:
    backup = path.with_suffix(path.suffix + ".p4-backup")
    shutil.copy2(path, backup)
    return backup


def _sync_ledger_meta(connection: sqlite3.Connection, *, target_version: int) -> None:
    updated_at = _now_iso()
    entries = (
        ("database_schema_version", str(target_version)),
        ("result_schema_version", str(RESULT_SCHEMA_VERSION)),
        ("certificates_schema_version", str(CERTIFICATES_SCHEMA_VERSION)),
    )
    connection.executemany(
        """INSERT INTO ledger_meta(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value=excluded.value,
            updated_at=excluded.updated_at""",
        [(key, value, updated_at) for key, value in entries],
    )


def _ensure_documented_monitor_contract_views(connection: sqlite3.Connection) -> None:
    # 用 IF NOT EXISTS 而非 DROP+CREATE：该方法每次 ensure_schema 都会执行，
    # 并发（HTTP 线程 + worker 线程）下 DROP 后 CREATE 存在竞态，
    # 可能触发 "view already exists"。
    connection.executescript(
        """
        CREATE VIEW IF NOT EXISTS monitor_product_archives AS
        SELECT b.product_id,
               p.display_name AS product_name,
               p.normalized_name,
               p.product_code,
               b.processing_run_id,
               b.run_product_id AS published_result_version_id,
               b.rule_version_id,
               b.bound_at AS published_at
        FROM product_current_result_bindings b
        JOIN products p ON p.product_id = b.product_id;

        CREATE VIEW IF NOT EXISTS monitor_result_versions AS
        SELECT rp.run_product_id AS result_version_id,
               rp.processing_run_id,
               rp.product_id,
               r.rule_version_id,
               r.run_type,
               r.run_status,
               rp.result_status,
               rp.result_sha256,
               rp.created_at AS result_created_at,
               r.created_at AS run_created_at,
               r.completed_at,
               CASE WHEN b.run_product_id IS NOT NULL THEN 1 ELSE 0 END AS is_published
        FROM processing_run_products rp
        JOIN processing_runs r ON r.processing_run_id = rp.processing_run_id
        LEFT JOIN product_current_result_bindings b ON b.run_product_id = rp.run_product_id;

        CREATE VIEW IF NOT EXISTS monitor_review_items AS
        SELECT issue_id AS review_item_id,
               product_id,
               slot_id,
               occurrence_id,
               document_version_id,
               issue_type AS target_type,
               issue_status,
               severity,
               message,
               evidence_json,
               rule_version,
               created_at,
               resolved_at
        FROM product_issue_records;

        CREATE VIEW IF NOT EXISTS monitor_review_actions AS
        SELECT review_id AS review_action_id,
               document_version_id,
               certificate_id,
               candidate_id,
               field_type,
               action,
               before_value,
               after_value,
               reason,
               reviewer,
               rule_version,
               reviewed_at
        FROM manual_reviews;
        """
    )


def _ensure_migration_disk_capacity(target_directory: Path, paths: Iterable[Path]) -> None:
    required_bytes = 0
    for path in paths:
        if path.is_file():
            required_bytes += path.stat().st_size
    if required_bytes <= 0:
        return
    usage = shutil.disk_usage(target_directory)
    if usage.free < required_bytes:
        raise OSError(f"磁盘空间不足：至少需要 {required_bytes} 字节，当前仅剩 {usage.free} 字节。")


def _collect_database_facts(
    path: Path,
    *,
    expected_tables: tuple[str, ...],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "size_bytes": path.stat().st_size if path.is_file() else None,
        "sha256": _sha256(path) if path.is_file() else None,
        "record_counts": {},
    }
    if not path.is_file():
        return payload
    with _legacy_connection(path) as connection:
        for table in expected_tables:
            if _table_exists(connection, table):
                payload["record_counts"][table] = int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            else:
                payload["record_counts"][table] = 0
    return payload


@contextmanager
def _legacy_connection(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        yield connection
    finally:
        connection.close()


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _local_file_facts(file_path: str) -> tuple[int | None, str | None]:
    path = Path(file_path)
    if not path.is_file():
        return None, None
    return path.stat().st_size, _sha256(path)


def _validated_snapshot_path(root: Path, pointer: Mapping[str, Any]) -> Path:
    if int(pointer.get("schema_version", -1)) != LEDGER_SCHEMA_VERSION:
        raise ValueError("远端台账指针 schema_version 不兼容。")
    _clean_id(str(pointer["version"]), "snapshot version")
    size = int(pointer["size"])
    if size < 0:
        raise ValueError("远端台账快照大小无效。")
    sha256 = str(pointer["sha256"])
    if len(sha256) != 64 or any(character not in "0123456789abcdef" for character in sha256):
        raise ValueError("远端台账快照 SHA-256 格式无效。")
    relative = Path(str(pointer["snapshot"]))
    if relative.is_absolute():
        raise ValueError("远端台账快照路径必须为相对路径。")
    resolved_root = root.resolve()
    snapshot_root = (resolved_root / "台账快照").resolve()
    snapshot = (resolved_root / relative).resolve()
    try:
        snapshot.relative_to(snapshot_root)
    except ValueError as exc:
        raise ValueError("远端台账快照路径超出允许目录。") from exc
    if snapshot.parent != snapshot_root or not snapshot.is_file():
        raise FileNotFoundError(f"远端台账快照不存在：{snapshot}")
    return snapshot


def _sqlite_backup(source: Path, target: Path) -> None:
    source_connection = sqlite3.connect(source)
    target_connection = sqlite3.connect(target)
    try:
        source_connection.backup(target_connection)
        target_connection.commit()
    finally:
        target_connection.close()
        source_connection.close()


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle_name = handle.name
        _atomic_replace(Path(handle_name), path)
        handle_name = None
    finally:
        if handle_name:
            Path(handle_name).unlink(missing_ok=True)


def _atomic_replace(source: Path, target: Path) -> None:
    os.replace(source, target)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:32]}"


def _normalize_company_for_match(value: str) -> str:
    normalized = value.casefold().replace("（", "(").replace("）", ")")
    return "".join(
        character for character in normalized if character not in " \t\r\n-—_·•,，.。()（）"
    )


def _clean_id(value: str, field_name: str) -> str:
    clean = value.strip()
    if not clean or len(clean) > 128 or any(character in clean for character in "\\/\r\n\t"):
        raise ValueError(f"{field_name} 格式无效。")
    return clean


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _json_text(value: Any) -> str:
    return _canonical_json(value).decode("utf-8")


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")
