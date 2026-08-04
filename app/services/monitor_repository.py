from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from app.services.monitor_date_rule_service import (
    MonitorPageText,
    analyze_document_certificates,
    analyze_document_parties,
    analyze_party_values,
)

if TYPE_CHECKING:
    from app.services.monitor_index_service import MonitorMergedDocument, MonitorSnapshot


@dataclass(frozen=True)
class MonitorSummary:
    available: bool
    state: str
    merged_document_count: int
    stamped_link_count: int
    source_link_count: int
    pending_path_count: int
    normal_count: int
    warning_count: int
    expired_count: int
    pending_count: int
    isolated_count: int
    last_indexed_at: str | None


@dataclass(frozen=True)
class MonitorRecord:
    record_id: int
    batch_name: str
    file_name: str
    display_name: str
    normalized_name: str
    product_code: str | None
    file_path: str
    certificate_type: str
    key_date: str | None
    expiry_date: str | None
    status: str
    days_until_expiry: int | None
    rule_code: str
    evidence_page: int | None
    evidence_label: str | None
    evidence_text: str | None
    evidence_source: str | None
    stamped_count: int
    primary_stamp_name: str | None
    primary_stamped_file_path: str | None
    source_count: int
    primary_source_path: str | None
    isolation_state: str
    isolated_at: str | None
    clear_after: str | None
    cleared_at: str | None
    confirmed_at: str | None
    note: str | None
    business_company_name: str | None = None
    report_party_names: tuple[str, ...] = ()
    report_party_fields: tuple[str, ...] = ()
    company_match_status: str = "pending"
    company_match_detail: str = ""
    business_license_status: str = "pending"
    food_license_expiry_date: str | None = None
    food_license_status: str = "pending"
    production_category: str | None = None
    licensed_scope: str | None = None
    report_company_name: str | None = None
    report_date: str | None = None
    report_status: str = "pending"
    missing_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class MonitorRecordEvent:
    event_id: int
    file_path: str | None
    action: str
    outcome: str
    detail: str | None
    created_at: str


@dataclass(frozen=True)
class MonitorCertificateRecord:
    detail_id: int
    sequence: int
    certificate_type: str
    key_date: str | None
    expiry_date: str | None
    status: str
    days_until_expiry: int | None
    rule_code: str
    evidence_page: int | None
    evidence_label: str | None
    evidence_text: str | None
    evidence_source: str | None


@dataclass(frozen=True)
class MonitorRecordDetail:
    record: MonitorRecord
    certificates: list[MonitorCertificateRecord]
    related_records: list[MonitorRecord]
    events: list[MonitorRecordEvent]


class MonitorRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)

    def _connect(self) -> sqlite3.Connection:
        """打开连接并启用 WAL 与 busy_timeout，避免并发访问抛 database is locked。"""
        connection = sqlite3.connect(self.database_path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def ensure_schema(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS monitor_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_merged_documents (id INTEGER PRIMARY KEY AUTOINCREMENT,batch_name TEXT NOT NULL,file_name TEXT NOT NULL,display_name TEXT NOT NULL,normalized_name TEXT NOT NULL,product_code TEXT,file_path TEXT NOT NULL,certificate_type TEXT NOT NULL,key_date TEXT,expiry_date TEXT,status TEXT NOT NULL,days_until_expiry INTEGER,rule_code TEXT NOT NULL,evidence_page INTEGER,evidence_label TEXT,evidence_text TEXT,evidence_source TEXT,business_company_name TEXT,report_party_names TEXT,report_party_fields TEXT,company_match_status TEXT NOT NULL DEFAULT 'pending',company_match_detail TEXT,indexed_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_certificate_details (id INTEGER PRIMARY KEY AUTOINCREMENT,merged_file_path TEXT NOT NULL,sequence INTEGER NOT NULL,certificate_type TEXT NOT NULL,key_date TEXT,expiry_date TEXT,status TEXT NOT NULL,days_until_expiry INTEGER,rule_code TEXT NOT NULL,evidence_page INTEGER,evidence_label TEXT,evidence_text TEXT,evidence_source TEXT,indexed_at TEXT NOT NULL,UNIQUE(merged_file_path, sequence))"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_stamped_links (id INTEGER PRIMARY KEY AUTOINCREMENT,merged_file_path TEXT NOT NULL,stamp_name TEXT NOT NULL,batch_name TEXT NOT NULL,file_path TEXT NOT NULL,indexed_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_source_links (id INTEGER PRIMARY KEY AUTOINCREMENT,merged_file_path TEXT NOT NULL,batch_name TEXT NOT NULL,file_path TEXT NOT NULL,indexed_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_unresolved_paths (id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT NOT NULL,reason TEXT NOT NULL,indexed_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_record_overrides (file_path TEXT PRIMARY KEY,certificate_type TEXT,key_date TEXT,expiry_date TEXT,status TEXT,days_until_expiry INTEGER,rule_code TEXT,evidence_page INTEGER,evidence_label TEXT,evidence_text TEXT,evidence_source TEXT,business_company_name TEXT,report_party_names TEXT,report_party_fields TEXT,company_match_status TEXT,company_match_detail TEXT,isolation_state TEXT NOT NULL DEFAULT 'active',isolated_at TEXT,clear_after TEXT,cleared_at TEXT,confirmed_at TEXT,note TEXT,updated_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_record_events (id INTEGER PRIMARY KEY AUTOINCREMENT,file_path TEXT,action TEXT NOT NULL,outcome TEXT NOT NULL,detail TEXT,created_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS monitor_page_text_cache (file_path TEXT PRIMARY KEY,file_size INTEGER NOT NULL,modified_ns INTEGER NOT NULL,sha256 TEXT NOT NULL,extractor_version TEXT NOT NULL,page_text_json TEXT NOT NULL,updated_at TEXT NOT NULL)"""
            )
            self._ensure_merged_document_columns(connection)
            self._ensure_override_columns(connection)
            self._ensure_event_columns(connection)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_merged_name ON monitor_merged_documents(normalized_name)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_merged_status ON monitor_merged_documents(status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_certificate_file_path ON monitor_certificate_details(merged_file_path)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_certificate_status ON monitor_certificate_details(status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_stamped_merged_path ON monitor_stamped_links(merged_file_path)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_override_state ON monitor_record_overrides(isolation_state)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_event_file_path ON monitor_record_events(file_path)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_monitor_page_cache_sha ON monitor_page_text_cache(sha256, extractor_version)"
            )

    def replace_snapshot(self, snapshot: MonitorSnapshot) -> str:
        indexed_at = self._now_iso()
        self.ensure_schema()
        connection = self._connect()
        try:
            # 显式事务：先获取写锁再清空重写，任一步失败整体回滚，
            # 避免崩溃后出现半清空状态导致监控记录丢失。
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM monitor_merged_documents")
            connection.execute("DELETE FROM monitor_certificate_details")
            connection.execute("DELETE FROM monitor_stamped_links")
            connection.execute("DELETE FROM monitor_source_links")
            connection.execute("DELETE FROM monitor_unresolved_paths")
            connection.execute(
                "INSERT INTO monitor_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("last_indexed_at", indexed_at),
            )
            connection.executemany(
                """INSERT INTO monitor_merged_documents (batch_name,file_name,display_name,normalized_name,product_code,file_path,certificate_type,key_date,expiry_date,status,days_until_expiry,rule_code,evidence_page,evidence_label,evidence_text,evidence_source,business_company_name,report_party_names,report_party_fields,company_match_status,company_match_detail,indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        record.batch_name,
                        record.file_name,
                        record.display_name,
                        record.normalized_name,
                        record.product_code,
                        record.file_path,
                        record.certificate_type,
                        record.key_date,
                        record.expiry_date,
                        record.status,
                        record.days_until_expiry,
                        record.rule_code,
                        record.evidence_page,
                        record.evidence_label,
                        record.evidence_text,
                        record.evidence_source,
                        record.business_company_name,
                        json.dumps(record.report_party_names, ensure_ascii=False),
                        json.dumps(record.report_party_fields, ensure_ascii=False),
                        record.company_match_status,
                        record.company_match_detail,
                        indexed_at,
                    )
                    for record in snapshot.merged_documents
                ],
            )
            for record in snapshot.merged_documents:
                self._replace_certificate_details(
                    connection,
                    record.file_path,
                    record.certificate_details,
                    indexed_at=indexed_at,
                )
            connection.executemany(
                """INSERT INTO monitor_stamped_links (merged_file_path,stamp_name,batch_name,file_path,indexed_at) VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        record.merged_file_path,
                        record.stamp_name,
                        record.batch_name,
                        record.file_path,
                        indexed_at,
                    )
                    for record in snapshot.stamped_links
                ],
            )
            connection.executemany(
                """INSERT INTO monitor_source_links (merged_file_path,batch_name,file_path,indexed_at) VALUES (?, ?, ?, ?)""",
                [
                    (record.merged_file_path, record.batch_name, record.file_path, indexed_at)
                    for record in snapshot.source_links
                ],
            )
            connection.executemany(
                """INSERT INTO monitor_unresolved_paths (path,reason,indexed_at) VALUES (?, ?, ?)""",
                [(record.path, record.reason, indexed_at) for record in snapshot.unresolved_paths],
            )
            self._sync_auto_isolation(connection, indexed_at=indexed_at)
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return indexed_at

    def apply_archive_update(self, snapshot: MonitorSnapshot) -> str:
        """Apply newly published archive records without rebuilding historical OCR data."""
        indexed_at = self._now_iso()
        self.ensure_schema()
        connection = self._connect()
        try:
            # 显式事务：先获取写锁再清空重写，任一步失败整体回滚，
            # 避免崩溃后监控快照与 ledger 台账各成功一半。
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM monitor_stamped_links")
            connection.execute("DELETE FROM monitor_source_links")
            connection.execute("DELETE FROM monitor_unresolved_paths")
            for record in snapshot.merged_documents:
                connection.execute(
                    "DELETE FROM monitor_merged_documents WHERE file_path = ?",
                    (record.file_path,),
                )
                connection.execute(
                    """INSERT INTO monitor_merged_documents (batch_name,file_name,display_name,normalized_name,product_code,file_path,certificate_type,key_date,expiry_date,status,days_until_expiry,rule_code,evidence_page,evidence_label,evidence_text,evidence_source,business_company_name,report_party_names,report_party_fields,company_match_status,company_match_detail,indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record.batch_name,
                        record.file_name,
                        record.display_name,
                        record.normalized_name,
                        record.product_code,
                        record.file_path,
                        record.certificate_type,
                        record.key_date,
                        record.expiry_date,
                        record.status,
                        record.days_until_expiry,
                        record.rule_code,
                        record.evidence_page,
                        record.evidence_label,
                        record.evidence_text,
                        record.evidence_source,
                        record.business_company_name,
                        json.dumps(record.report_party_names, ensure_ascii=False),
                        json.dumps(record.report_party_fields, ensure_ascii=False),
                        record.company_match_status,
                        record.company_match_detail,
                        indexed_at,
                    ),
                )
                self._replace_certificate_details(
                    connection,
                    record.file_path,
                    record.certificate_details,
                    indexed_at=indexed_at,
                )
            for record in snapshot.stamped_links:
                connection.execute(
                    """INSERT INTO monitor_stamped_links (merged_file_path,stamp_name,batch_name,file_path,indexed_at) VALUES (?, ?, ?, ?, ?)""",
                    (
                        record.merged_file_path,
                        record.stamp_name,
                        record.batch_name,
                        record.file_path,
                        indexed_at,
                    ),
                )
            connection.executemany(
                """INSERT INTO monitor_source_links
                (merged_file_path,batch_name,file_path,indexed_at)
                VALUES (?, ?, ?, ?)""",
                [
                    (
                        record.merged_file_path,
                        record.batch_name,
                        record.file_path,
                        indexed_at,
                    )
                    for record in snapshot.source_links
                ],
            )
            connection.executemany(
                """INSERT INTO monitor_unresolved_paths
                (path,reason,indexed_at) VALUES (?, ?, ?)""",
                [(record.path, record.reason, indexed_at) for record in snapshot.unresolved_paths],
            )
            connection.execute(
                "INSERT INTO monitor_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("last_indexed_at", indexed_at),
            )
            self._sync_auto_isolation(connection, indexed_at=indexed_at)
            connection.execute("COMMIT")
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return indexed_at

    def remove_missing_completed_archive_records(
        self,
        *,
        current_file_paths: set[str],
        completed_archive_root: Path,
    ) -> int:
        """Remove active records whose merged PDF no longer exists in normal archives.

        Isolated records live outside completed_archive_root and must be preserved.
        """
        self.ensure_schema()
        root = Path(completed_archive_root).resolve()
        current_keys = {str(Path(path).resolve()).casefold() for path in current_file_paths}
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT file_path FROM monitor_merged_documents ORDER BY id"
            ).fetchall()
            stale_paths: list[str] = []
            for row in rows:
                raw_path = str(row["file_path"])
                resolved = Path(raw_path).resolve()
                try:
                    resolved.relative_to(root)
                except ValueError:
                    continue
                if str(resolved).casefold() not in current_keys:
                    stale_paths.append(raw_path)
            for file_path in stale_paths:
                connection.execute(
                    "DELETE FROM monitor_merged_documents WHERE file_path = ?",
                    (file_path,),
                )
                connection.execute(
                    "DELETE FROM monitor_certificate_details WHERE merged_file_path = ?",
                    (file_path,),
                )
                connection.execute(
                    "DELETE FROM monitor_stamped_links WHERE merged_file_path = ?",
                    (file_path,),
                )
                connection.execute(
                    "DELETE FROM monitor_source_links WHERE merged_file_path = ?",
                    (file_path,),
                )
                self._append_event(
                    connection,
                    file_path=file_path,
                    action="增量刷新移除失联归档",
                    outcome="success",
                    detail="正常归档中已不存在该合并完成 PDF。",
                )
            if stale_paths:
                connection.execute(
                    "INSERT INTO monitor_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    ("last_indexed_at", self._now_iso()),
                )
            return len(stale_paths)

    def apply_rescan_result(
        self,
        record_id: int,
        document: MonitorMergedDocument,
    ) -> MonitorRecord | None:
        """Replace one automatic result without overwriting manual confirmation."""
        indexed_at = self._now_iso()
        self.ensure_schema()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            current = self._load_effective_record_by_id(connection, record_id)
            if current is None or current.confirmed_at is not None:
                return None
            connection.execute(
                """
                UPDATE monitor_merged_documents
                SET batch_name = ?, file_name = ?, display_name = ?, normalized_name = ?,
                    product_code = ?, file_path = ?, certificate_type = ?, key_date = ?,
                    expiry_date = ?, status = ?, days_until_expiry = ?, rule_code = ?,
                    evidence_page = ?, evidence_label = ?, evidence_text = ?,
                    evidence_source = ?, business_company_name = ?, report_party_names = ?,
                    report_party_fields = ?, company_match_status = ?, company_match_detail = ?,
                    indexed_at = ?
                WHERE id = ?
                """,
                (
                    document.batch_name,
                    document.file_name,
                    document.display_name,
                    document.normalized_name,
                    document.product_code,
                    document.file_path,
                    document.certificate_type,
                    document.key_date,
                    document.expiry_date,
                    document.status,
                    document.days_until_expiry,
                    document.rule_code,
                    document.evidence_page,
                    document.evidence_label,
                    document.evidence_text,
                    document.evidence_source,
                    document.business_company_name,
                    json.dumps(document.report_party_names, ensure_ascii=False),
                    json.dumps(document.report_party_fields, ensure_ascii=False),
                    document.company_match_status,
                    document.company_match_detail,
                    indexed_at,
                    record_id,
                ),
            )
            connection.execute(
                "DELETE FROM monitor_record_overrides WHERE file_path = ? AND confirmed_at IS NULL",
                (current.file_path,),
            )
            self._replace_certificate_details(
                connection,
                document.file_path,
                document.certificate_details,
                indexed_at=indexed_at,
            )
            connection.execute(
                "INSERT INTO monitor_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("last_indexed_at", indexed_at),
            )
            self._sync_auto_isolation(connection, indexed_at=indexed_at)
            updated = self._load_effective_record_by_id(connection, record_id)
            if updated is not None:
                self._append_event(
                    connection,
                    file_path=updated.file_path,
                    action="按最新规则重新扫描",
                    outcome="success",
                    detail=self._event_detail(updated, f"重新识别完成，状态={updated.status}"),
                )
            return updated

    def summary(self) -> MonitorSummary:
        self.ensure_schema()
        self.refresh_expiry_statuses()
        with self._connect() as connection:
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            records = self._fetch_effective_records(connection)
            row = connection.execute(
                "SELECT value FROM monitor_meta WHERE key = 'last_indexed_at'"
            ).fetchone()
            last_indexed_at = str(row[0]) if row else None
            merged_document_count = self._count(connection, "monitor_merged_documents")
            return MonitorSummary(
                available=last_indexed_at is not None,
                state=(
                    "not_initialized"
                    if last_indexed_at is None
                    else "empty"
                    if merged_document_count == 0
                    else "ready"
                ),
                merged_document_count=merged_document_count,
                stamped_link_count=self._count(connection, "monitor_stamped_links"),
                source_link_count=self._count(connection, "monitor_source_links"),
                pending_path_count=self._count(connection, "monitor_unresolved_paths"),
                normal_count=sum(1 for item in records if item.status == "normal"),
                warning_count=sum(1 for item in records if item.status == "warning"),
                expired_count=sum(1 for item in records if item.status == "expired"),
                pending_count=sum(1 for item in records if item.status == "pending"),
                isolated_count=sum(1 for item in records if item.isolation_state == "isolated"),
                last_indexed_at=last_indexed_at,
            )

    def get_meta(self, key: str) -> str | None:
        """读取 monitor_meta 单值；不存在返回 None。"""
        self.ensure_schema()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM monitor_meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row[0]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        """写入 monitor_meta 单值，已存在则覆盖。"""
        self.ensure_schema()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO monitor_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def insert_merged_document(self, record: MonitorMergedDocument) -> int:
        """插入单条监控快照记录（用于官方记录无法映射到旧快照时补齐）。

        返回新记录的 record_id，使旧重扫链路与新台账链路都能定位该记录。
        """
        self.ensure_schema()
        indexed_at = self._now_iso()
        with self._connect() as connection:
            cursor = connection.execute(
                """INSERT INTO monitor_merged_documents (
                    batch_name,file_name,display_name,normalized_name,product_code,
                    file_path,certificate_type,key_date,expiry_date,status,
                    days_until_expiry,rule_code,evidence_page,evidence_label,
                    evidence_text,evidence_source,business_company_name,
                    report_party_names,report_party_fields,company_match_status,
                    company_match_detail,indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.batch_name,
                    record.file_name,
                    record.display_name,
                    record.normalized_name,
                    record.product_code,
                    record.file_path,
                    record.certificate_type,
                    record.key_date,
                    record.expiry_date,
                    record.status,
                    record.days_until_expiry,
                    record.rule_code,
                    record.evidence_page,
                    record.evidence_label,
                    record.evidence_text,
                    record.evidence_source,
                    record.business_company_name,
                    json.dumps(record.report_party_names, ensure_ascii=False),
                    json.dumps(record.report_party_fields, ensure_ascii=False),
                    record.company_match_status,
                    record.company_match_detail,
                    indexed_at,
                ),
            )
            record_id = int(cursor.lastrowid)
        return record_id

    def list_merged_documents(self) -> list[MonitorRecord]:
        if not self.database_path.is_file():
            return []
        self.ensure_schema()
        self.refresh_expiry_statuses()
        with self._connect() as connection:
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            return self._fetch_effective_records(connection)

    def list_pending_records(self, record_ids: list[int] | None = None) -> list[MonitorRecord]:
        if not self.database_path.is_file():
            return []
        self.ensure_schema()
        self.refresh_expiry_statuses()
        wanted = set(record_ids or [])
        with self._connect() as connection:
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            return [
                record
                for record in self._fetch_effective_records(connection)
                if (record.status == "pending" or record.company_match_status == "pending")
                and record.confirmed_at is None
                and (not wanted or record.record_id in wanted)
            ]

    def list_records(self, record_ids: list[int]) -> list[MonitorRecord]:
        if not self.database_path.is_file() or not record_ids:
            return []
        self.ensure_schema()
        self.refresh_expiry_statuses()
        wanted = set(record_ids)
        with self._connect() as connection:
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            return [
                record
                for record in self._fetch_effective_records(connection)
                if record.record_id in wanted
            ]

    def get_record_detail(self, record_id: int) -> MonitorRecordDetail | None:
        if not self.database_path.is_file():
            return None
        self.ensure_schema()
        self.refresh_expiry_statuses()
        with self._connect() as connection:
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            records = self._fetch_effective_records(connection)
            record = next((item for item in records if item.record_id == record_id), None)
            if record is None:
                return None
            return MonitorRecordDetail(
                record=record,
                certificates=self._load_certificate_details(connection, record),
                related_records=[
                    item for item in records if item.normalized_name == record.normalized_name
                ],
                events=self._load_events(connection, record.file_path),
            )

    def confirm_record(
        self,
        record_id: int,
        *,
        certificate_type: str | None = None,
        key_date: str | None = None,
        expiry_date: str | None = None,
        business_company_name: str | None = None,
        report_party_names: list[str] | None = None,
        note: str | None = None,
    ) -> MonitorRecord | None:
        if not self.database_path.is_file():
            return None
        self.ensure_schema()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            current = self._load_effective_record_by_id(connection, record_id)
            if current is None:
                return None
            now_iso = self._now_iso()
            cert = certificate_type or current.certificate_type
            key = key_date if key_date is not None else current.key_date
            expiry = expiry_date if expiry_date is not None else current.expiry_date
            business_name = (
                business_company_name.strip() or None
                if business_company_name is not None
                else current.business_company_name
            )
            party_names = (
                report_party_names
                if report_party_names is not None
                else list(current.report_party_names)
            )
            party_analysis = analyze_party_values(
                business_name,
                party_names,
                report_party_fields=(
                    () if report_party_names is not None else current.report_party_fields
                ),
            )
            preserved_rule = (
                "BUSINESS_LICENSE_LONG_TERM"
                if cert == "营业执照"
                and expiry is None
                and current.rule_code == "BUSINESS_LICENSE_LONG_TERM"
                else None
            )
            status, days = self._status_from_record(expiry, preserved_rule)
            result_rule_code = preserved_rule or self._rule_code_for_status(status, expiry)
            isolation_state = current.isolation_state
            isolated_at = current.isolated_at
            clear_after = current.clear_after
            cleared_at = current.cleared_at
            if status == "expired":
                isolation_state = "isolated"
                isolated_at = isolated_at or now_iso
                clear_after = self._clear_after_date()
                cleared_at = None
            self._upsert_override(
                connection,
                file_path=current.file_path,
                certificate_type=cert,
                key_date=key,
                expiry_date=expiry,
                status=status,
                days_until_expiry=days,
                rule_code=result_rule_code,
                evidence_page=current.evidence_page,
                evidence_label=current.evidence_label,
                evidence_text=current.evidence_text,
                evidence_source=current.evidence_source,
                business_company_name=party_analysis.business_company_name,
                report_party_names=party_analysis.report_party_names,
                report_party_fields=party_analysis.report_party_fields,
                company_match_status=party_analysis.company_match_status,
                company_match_detail=party_analysis.company_match_detail,
                isolation_state=isolation_state,
                isolated_at=isolated_at,
                clear_after=clear_after,
                cleared_at=cleared_at,
                confirmed_at=now_iso,
                note=note or current.note,
                updated_at=now_iso,
            )
            self._append_event(
                connection,
                file_path=current.file_path,
                action="人工确认监控信息",
                outcome="success",
                detail=self._event_detail(
                    current,
                    (
                        f"证件类型={cert}; 检测日期={key or '未填写'}; "
                        f"到期日={expiry or '未填写'}; "
                        f"营业执照公司={party_analysis.business_company_name or '未填写'}; "
                        f"检测报告单位={'；'.join(party_analysis.report_party_names) or '未填写'}; "
                        f"名称匹配={party_analysis.company_match_status}"
                    ),
                ),
            )
            return self._load_effective_record_by_file_path(connection, current.file_path)

    def activate_record(self, record_id: int, *, note: str | None = None) -> MonitorRecord | None:
        if not self.database_path.is_file():
            return None
        self.ensure_schema()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            current = self._load_effective_record_by_id(connection, record_id)
            if current is None or current.status == "expired":
                return current
            now_iso = self._now_iso()
            self._upsert_override(
                connection,
                file_path=current.file_path,
                certificate_type=current.certificate_type,
                key_date=current.key_date,
                expiry_date=current.expiry_date,
                status=current.status,
                days_until_expiry=current.days_until_expiry,
                rule_code=current.rule_code,
                evidence_page=current.evidence_page,
                evidence_label=current.evidence_label,
                evidence_text=current.evidence_text,
                evidence_source=current.evidence_source,
                business_company_name=current.business_company_name,
                report_party_names=current.report_party_names,
                report_party_fields=current.report_party_fields,
                company_match_status=current.company_match_status,
                company_match_detail=current.company_match_detail,
                isolation_state="active",
                isolated_at=None,
                clear_after=None,
                cleared_at=None,
                confirmed_at=current.confirmed_at,
                note=current.note,
                updated_at=now_iso,
            )
            updated = self._load_effective_record_by_file_path(connection, current.file_path)
            if updated is not None:
                self._append_event(
                    connection,
                    file_path=updated.file_path,
                    action="恢复资质可用状态",
                    outcome="success",
                    detail=self._event_detail(updated, note or "非过期资质已恢复为可用"),
                )
            return updated

    def mark_isolated(
        self,
        record_id: int,
        *,
        isolated_at: str,
        clear_after: str,
    ) -> MonitorRecord | None:
        """手动隔离：把过期记录标记为 isolated（配合实体文件移动）。"""
        if not self.database_path.is_file():
            return None
        self.ensure_schema()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            current = self._load_effective_record_by_id(connection, record_id)
            if current is None:
                return None
            if current.isolation_state == "cleared":
                return current
            now_iso = self._now_iso()
            self._upsert_override(
                connection,
                file_path=current.file_path,
                certificate_type=current.certificate_type,
                key_date=current.key_date,
                expiry_date=current.expiry_date,
                status=current.status,
                days_until_expiry=current.days_until_expiry,
                rule_code=current.rule_code,
                evidence_page=current.evidence_page,
                evidence_label=current.evidence_label,
                evidence_text=current.evidence_text,
                evidence_source=current.evidence_source,
                business_company_name=current.business_company_name,
                report_party_names=current.report_party_names,
                report_party_fields=current.report_party_fields,
                company_match_status=current.company_match_status,
                company_match_detail=current.company_match_detail,
                isolation_state="isolated",
                isolated_at=isolated_at,
                clear_after=clear_after,
                cleared_at=None,
                confirmed_at=current.confirmed_at,
                note=current.note,
                updated_at=now_iso,
            )
            self._append_event(
                connection,
                file_path=current.file_path,
                action="手动隔离过期资质",
                outcome="success",
                detail=self._event_detail(
                    current, f"移入隔离区；到期日={current.expiry_date or '未填写'}"
                ),
            )
            return self._load_effective_record_by_file_path(connection, current.file_path)

    def clear_isolation(self, record_id: int, *, note: str | None = None) -> MonitorRecord | None:
        if not self.database_path.is_file():
            return None
        self.ensure_schema()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            current = self._load_effective_record_by_id(connection, record_id)
            if current is None:
                return None
            if current.isolation_state != "isolated":
                return current
            now_iso = self._now_iso()
            self._upsert_override(
                connection,
                file_path=current.file_path,
                certificate_type=current.certificate_type,
                key_date=current.key_date,
                expiry_date=current.expiry_date,
                status=current.status,
                days_until_expiry=current.days_until_expiry,
                rule_code=current.rule_code,
                evidence_page=current.evidence_page,
                evidence_label=current.evidence_label,
                evidence_text=current.evidence_text,
                evidence_source=current.evidence_source,
                isolation_state="cleared",
                isolated_at=current.isolated_at,
                clear_after=None,
                cleared_at=now_iso,
                confirmed_at=current.confirmed_at,
                note=note or current.note,
                updated_at=now_iso,
            )
            self._append_event(
                connection,
                file_path=current.file_path,
                action="手动清除隔离",
                outcome="success",
                detail=self._event_detail(current, note or "清除隔离完成"),
            )
            return self._load_effective_record_by_file_path(connection, current.file_path)

    def retry_records(
        self, record_ids: list[int]
    ) -> tuple[list[MonitorRecord], list[tuple[int, str]]]:
        if not self.database_path.is_file():
            return [], []
        from app.services.monitor_date_rule_service import (
            analyze_document_certificates,
            analyze_document_dates,
            extract_pdf_page_texts,
        )

        self.ensure_schema()
        successes: list[MonitorRecord] = []
        failures: list[tuple[int, str]] = []
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            self._sync_auto_isolation(connection, indexed_at=self._now_iso())
            for record_id in record_ids:
                current = self._load_effective_record_by_id(connection, record_id)
                if current is None:
                    failures.append((record_id, "未找到对应记录。"))
                    continue
                try:
                    page_texts = extract_pdf_page_texts(Path(current.file_path))
                    certificate_analyses = analyze_document_certificates(page_texts)
                    analysis = analyze_document_dates(page_texts)
                except Exception as exc:
                    message = str(exc) or "重试失败。"
                    failures.append((record_id, message))
                    self._append_event(
                        connection,
                        file_path=current.file_path,
                        action="重试失败文件",
                        outcome="failed",
                        detail=self._event_detail(current, message),
                    )
                    continue
                now_iso = self._now_iso()
                isolation_state = current.isolation_state
                isolated_at = current.isolated_at
                clear_after = current.clear_after
                cleared_at = current.cleared_at
                if analysis.status == "expired":
                    isolation_state = "isolated"
                    isolated_at = isolated_at or now_iso
                    clear_after = self._clear_after_date()
                    cleared_at = None
                self._upsert_override(
                    connection,
                    file_path=current.file_path,
                    certificate_type=analysis.certificate_type,
                    key_date=analysis.key_date,
                    expiry_date=analysis.expiry_date,
                    status=analysis.status,
                    days_until_expiry=analysis.days_until_expiry,
                    rule_code=analysis.rule_code,
                    evidence_page=analysis.evidence_page,
                    evidence_label=analysis.evidence_label,
                    evidence_text=analysis.evidence_text,
                    evidence_source=analysis.evidence_source,
                    isolation_state=isolation_state,
                    isolated_at=isolated_at,
                    clear_after=clear_after,
                    cleared_at=cleared_at,
                    confirmed_at=current.confirmed_at,
                    note=current.note,
                    updated_at=now_iso,
                )
                self._replace_certificate_details(
                    connection,
                    current.file_path,
                    certificate_analyses,
                    indexed_at=now_iso,
                )
                updated = self._load_effective_record_by_file_path(connection, current.file_path)
                if updated is None:
                    failures.append((record_id, "重试后未能读取更新结果。"))
                    continue
                successes.append(updated)
                self._append_event(
                    connection,
                    file_path=current.file_path,
                    action="重试失败文件",
                    outcome="success",
                    detail=self._event_detail(updated, f"重新识别完成，状态={updated.status}"),
                )
        return successes, failures

    def record_event(
        self, *, file_path: str | None, action: str, outcome: str, detail: str | None = None
    ) -> None:
        self.ensure_schema()
        with self._connect() as connection:
            self._append_event(
                connection, file_path=file_path, action=action, outcome=outcome, detail=detail
            )

    def load_page_text_cache(
        self,
        *,
        file_path: str,
        file_size: int,
        modified_ns: int,
        extractor_version: str,
        sha256: str | None = None,
    ) -> str | None:
        self.ensure_schema()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT page_text_json
                FROM monitor_page_text_cache
                WHERE file_path = ? AND file_size = ? AND modified_ns = ?
                  AND extractor_version = ?
                """,
                (file_path, file_size, modified_ns, extractor_version),
            ).fetchone()
            if row is not None:
                return str(row[0])
            if not sha256:
                return None
            row = connection.execute(
                """
                SELECT page_text_json
                FROM monitor_page_text_cache
                WHERE sha256 = ? AND extractor_version = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (sha256, extractor_version),
            ).fetchone()
            return str(row[0]) if row is not None else None

    def save_page_text_cache(
        self,
        *,
        file_path: str,
        file_size: int,
        modified_ns: int,
        sha256: str,
        extractor_version: str,
        page_text_json: str,
    ) -> None:
        self.ensure_schema()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO monitor_page_text_cache (
                    file_path, file_size, modified_ns, sha256, extractor_version,
                    page_text_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    file_size=excluded.file_size,
                    modified_ns=excluded.modified_ns,
                    sha256=excluded.sha256,
                    extractor_version=excluded.extractor_version,
                    page_text_json=excluded.page_text_json,
                    updated_at=excluded.updated_at
                """,
                (
                    file_path,
                    file_size,
                    modified_ns,
                    sha256,
                    extractor_version,
                    page_text_json,
                    self._now_iso(),
                ),
            )

    def load_latest_page_text_cache(
        self,
        *,
        file_path: str,
        sha256: str,
    ) -> str | None:
        """Load the latest evidence regardless of OCR environment version."""
        self.ensure_schema()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT page_text_json
                FROM monitor_page_text_cache
                WHERE file_path = ? AND sha256 = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (file_path, sha256),
            ).fetchone()
            return str(row[0]) if row is not None else None

    def create_online_backup(self, label: str) -> Path:
        """Create a consistent SQLite backup while the live database remains available."""
        self.ensure_schema()
        safe_label = (
            "".join(
                character if character.isalnum() or character in {"-", "_"} else "_"
                for character in label
            ).strip("_")
            or "backup"
        )
        backup_directory = self.database_path.parent / "备份"
        backup_directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = backup_directory / f"qualification_monitor_{safe_label}_{timestamp}.sqlite3"
        with self._connect() as source, sqlite3.connect(backup_path) as target:
            source.backup(target)
        return backup_path

    def refresh_company_metadata_from_cache(self) -> int:
        """Rebuild company fields from cached page text without running OCR again."""
        self.ensure_schema()
        updated_count = 0
        now_iso = self._now_iso()
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT document.id, cache.page_text_json
                FROM monitor_merged_documents AS document
                INNER JOIN monitor_page_text_cache AS cache
                  ON cache.file_path = document.file_path
                ORDER BY document.id
                """
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(str(row["page_text_json"]))
                    if not isinstance(payload, list):
                        continue
                    page_texts = [
                        MonitorPageText(
                            page_number=int(item["page_number"]),
                            text=str(item["text"]),
                            source=str(item.get("source", "text")),
                        )
                        for item in payload
                        if isinstance(item, dict)
                    ]
                    analysis = analyze_document_parties(page_texts)
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    continue
                connection.execute(
                    """
                    UPDATE monitor_merged_documents
                    SET business_company_name = ?, report_party_names = ?,
                        report_party_fields = ?, company_match_status = ?,
                        company_match_detail = ?
                    WHERE id = ?
                    """,
                    (
                        analysis.business_company_name,
                        json.dumps(analysis.report_party_names, ensure_ascii=False),
                        json.dumps(analysis.report_party_fields, ensure_ascii=False),
                        analysis.company_match_status,
                        analysis.company_match_detail,
                        int(row["id"]),
                    ),
                )
                updated_count += 1
            connection.execute(
                """
                INSERT INTO monitor_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("last_company_metadata_refresh_at", now_iso),
            )
        return updated_count

    def refresh_expiry_statuses(self, *, today: date | None = None) -> None:
        self.ensure_schema()
        effective_today = today or date.today()
        refresh_key = effective_today.isoformat()
        now_iso = self._now_iso()
        severity = {"normal": 0, "pending": 1, "warning": 2, "expired": 3}

        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rule_fix_applied = self._apply_rule_fix_0_1_14(
                connection,
                effective_today=effective_today,
                now_iso=now_iso,
            )
            last_refresh = connection.execute(
                "SELECT value FROM monitor_meta WHERE key = 'last_expiry_refresh_date'"
            ).fetchone()
            if (
                today is None
                and last_refresh
                and str(last_refresh[0]) >= refresh_key
                and not rule_fix_applied
            ):
                self._sync_auto_isolation(
                    connection,
                    indexed_at=now_iso,
                    effective_today=effective_today,
                )
                return

            detail_rows = connection.execute(
                "SELECT * FROM monitor_certificate_details ORDER BY merged_file_path, sequence, id"
            ).fetchall()
            details_by_path: dict[str, list[sqlite3.Row]] = {}
            for row in detail_rows:
                status, days = self._status_from_record(
                    row["expiry_date"],
                    row["rule_code"],
                    today=effective_today,
                )
                connection.execute(
                    "UPDATE monitor_certificate_details SET status = ?, days_until_expiry = ? WHERE id = ?",
                    (status, days, row["id"]),
                )
                details_by_path.setdefault(str(row["merged_file_path"]), []).append(row)

            merged_rows = connection.execute("SELECT * FROM monitor_merged_documents").fetchall()
            for row in merged_rows:
                candidates = details_by_path.get(str(row["file_path"]), [])
                if candidates:
                    refreshed_candidates = []
                    for candidate in candidates:
                        status, days = self._status_from_record(
                            candidate["expiry_date"],
                            candidate["rule_code"],
                            today=effective_today,
                        )
                        refreshed_candidates.append(
                            (severity.get(status, 1), candidate, status, days)
                        )
                    _, selected, status, days = max(
                        refreshed_candidates,
                        key=lambda item: (item[0], item[1]["sequence"]),
                    )
                    connection.execute(
                        """
                        UPDATE monitor_merged_documents
                        SET certificate_type = ?, key_date = ?, expiry_date = ?, status = ?,
                            days_until_expiry = ?, rule_code = ?, evidence_page = ?,
                            evidence_label = ?, evidence_text = ?, evidence_source = ?
                        WHERE id = ?
                        """,
                        (
                            selected["certificate_type"],
                            selected["key_date"],
                            selected["expiry_date"],
                            status,
                            days,
                            selected["rule_code"],
                            selected["evidence_page"],
                            selected["evidence_label"],
                            selected["evidence_text"],
                            selected["evidence_source"],
                            row["id"],
                        ),
                    )
                else:
                    status, days = self._status_from_record(
                        row["expiry_date"],
                        row["rule_code"],
                        today=effective_today,
                    )
                    connection.execute(
                        "UPDATE monitor_merged_documents SET status = ?, days_until_expiry = ? WHERE id = ?",
                        (status, days, row["id"]),
                    )

            override_rows = connection.execute(
                "SELECT file_path, expiry_date, rule_code FROM monitor_record_overrides"
            ).fetchall()
            for row in override_rows:
                status, days = self._status_from_record(
                    row["expiry_date"],
                    row["rule_code"],
                    today=effective_today,
                )
                connection.execute(
                    """
                    UPDATE monitor_record_overrides
                    SET status = ?, days_until_expiry = ?, updated_at = ?
                    WHERE file_path = ?
                    """,
                    (status, days, now_iso, row["file_path"]),
                )

            connection.execute(
                """
                INSERT INTO monitor_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("last_expiry_refresh_date", refresh_key),
            )
            self._sync_auto_isolation(
                connection,
                indexed_at=now_iso,
                effective_today=effective_today,
            )

    def _apply_rule_fix_0_1_14(
        self,
        connection: sqlite3.Connection,
        *,
        effective_today: date,
        now_iso: str,
    ) -> bool:
        marker_key = "monitor_rule_fix_0_1_14"
        marker = connection.execute(
            "SELECT value FROM monitor_meta WHERE key = ?",
            (marker_key,),
        ).fetchone()
        if marker is not None:
            return False

        long_term_cursor = connection.execute(
            """
            UPDATE monitor_certificate_details
            SET status = 'normal', days_until_expiry = NULL
            WHERE rule_code = 'BUSINESS_LICENSE_LONG_TERM'
              AND (status <> 'normal' OR days_until_expiry IS NOT NULL)
              AND merged_file_path NOT IN (
                  SELECT file_path
                  FROM monitor_record_overrides
                  WHERE confirmed_at IS NOT NULL
              )
            """
        )
        long_term_count = max(long_term_cursor.rowcount, 0)
        food_count = 0
        skipped_cache_count = 0
        cache_rows = connection.execute(
            """
            SELECT detail.id AS detail_id, detail.merged_file_path, cache.page_text_json
            FROM monitor_certificate_details AS detail
            LEFT JOIN monitor_page_text_cache AS cache
              ON cache.file_path = detail.merged_file_path
            LEFT JOIN monitor_record_overrides AS override
              ON override.file_path = detail.merged_file_path
            WHERE detail.rule_code = 'FOOD_LICENSE_DATE_INCOMPLETE'
              AND override.confirmed_at IS NULL
            ORDER BY detail.id
            """
        ).fetchall()
        for row in cache_rows:
            payload = row["page_text_json"]
            if not payload:
                skipped_cache_count += 1
                continue
            try:
                raw_pages = json.loads(str(payload))
                if not isinstance(raw_pages, list):
                    raise ValueError("page text cache is not a list")
                page_texts = [
                    MonitorPageText(
                        page_number=int(item["page_number"]),
                        text=str(item["text"]),
                        source=str(item.get("source", "text")),
                    )
                    for item in raw_pages
                    if isinstance(item, dict)
                ]
                analyses = analyze_document_certificates(
                    page_texts,
                    today=effective_today,
                )
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                skipped_cache_count += 1
                continue
            food_analysis = next(
                (
                    item
                    for item in analyses
                    if item.certificate_type == "食品生产许可证"
                    and item.rule_code == "FOOD_LICENSE_EXPLICIT_EXPIRY"
                ),
                None,
            )
            if food_analysis is None:
                continue
            cursor = connection.execute(
                """
                UPDATE monitor_certificate_details
                SET certificate_type = ?, key_date = ?, expiry_date = ?, status = ?,
                    days_until_expiry = ?, rule_code = ?, evidence_page = ?,
                    evidence_label = ?, evidence_text = ?, evidence_source = ?, indexed_at = ?
                WHERE id = ? AND rule_code = 'FOOD_LICENSE_DATE_INCOMPLETE'
                """,
                (
                    food_analysis.certificate_type,
                    food_analysis.key_date,
                    food_analysis.expiry_date,
                    food_analysis.status,
                    food_analysis.days_until_expiry,
                    food_analysis.rule_code,
                    food_analysis.evidence_page,
                    food_analysis.evidence_label,
                    food_analysis.evidence_text,
                    food_analysis.evidence_source,
                    now_iso,
                    row["detail_id"],
                ),
            )
            if cursor.rowcount > 0:
                food_count += 1

        marker_value = json.dumps(
            {
                "applied_at": now_iso,
                "long_term_corrected": long_term_count,
                "food_license_corrected": food_count,
                "cache_rows_skipped": skipped_cache_count,
            },
            ensure_ascii=False,
        )
        connection.execute(
            "INSERT INTO monitor_meta (key, value) VALUES (?, ?)",
            (marker_key, marker_value),
        )
        self._append_event(
            connection,
            file_path=None,
            action="应用0.1.14监控规则修复",
            outcome="success",
            detail=(
                f"长期营业执照修正={long_term_count}; "
                f"食品生产许可证缓存修正={food_count}; "
                f"无可用缓存={skipped_cache_count}; 未重新执行OCR"
            ),
        )
        return True

    def _replace_certificate_details(
        self,
        connection: sqlite3.Connection,
        merged_file_path: str,
        details: object,
        *,
        indexed_at: str,
    ) -> None:
        connection.execute(
            "DELETE FROM monitor_certificate_details WHERE merged_file_path = ?",
            (merged_file_path,),
        )
        rows = [
            (
                merged_file_path,
                int(getattr(item, "sequence", index)),
                item.certificate_type,
                item.key_date,
                item.expiry_date,
                item.status,
                item.days_until_expiry,
                item.rule_code,
                item.evidence_page,
                item.evidence_label,
                item.evidence_text,
                item.evidence_source,
                indexed_at,
            )
            for index, item in enumerate(details, start=1)
        ]
        if rows:
            connection.executemany(
                """
                INSERT INTO monitor_certificate_details (
                    merged_file_path, sequence, certificate_type, key_date, expiry_date,
                    status, days_until_expiry, rule_code, evidence_page, evidence_label,
                    evidence_text, evidence_source, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def _load_certificate_details(
        self,
        connection: sqlite3.Connection,
        record: MonitorRecord,
    ) -> list[MonitorCertificateRecord]:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, sequence, certificate_type, key_date, expiry_date, status,
                   days_until_expiry, rule_code, evidence_page, evidence_label,
                   evidence_text, evidence_source
            FROM monitor_certificate_details
            WHERE merged_file_path = ?
            ORDER BY sequence, id
            """,
            (record.file_path,),
        ).fetchall()
        if not rows:
            return [
                MonitorCertificateRecord(
                    detail_id=0,
                    sequence=1,
                    certificate_type=record.certificate_type,
                    key_date=record.key_date,
                    expiry_date=record.expiry_date,
                    status=record.status,
                    days_until_expiry=record.days_until_expiry,
                    rule_code=record.rule_code,
                    evidence_page=record.evidence_page,
                    evidence_label=record.evidence_label,
                    evidence_text=record.evidence_text,
                    evidence_source=record.evidence_source,
                )
            ]
        return [
            MonitorCertificateRecord(
                detail_id=int(row["id"]),
                sequence=int(row["sequence"]),
                certificate_type=str(row["certificate_type"]),
                key_date=str(row["key_date"]) if row["key_date"] is not None else None,
                expiry_date=str(row["expiry_date"]) if row["expiry_date"] is not None else None,
                status=str(row["status"]),
                days_until_expiry=(
                    int(row["days_until_expiry"]) if row["days_until_expiry"] is not None else None
                ),
                rule_code=str(row["rule_code"]),
                evidence_page=(
                    int(row["evidence_page"]) if row["evidence_page"] is not None else None
                ),
                evidence_label=(
                    str(row["evidence_label"]) if row["evidence_label"] is not None else None
                ),
                evidence_text=(
                    str(row["evidence_text"]) if row["evidence_text"] is not None else None
                ),
                evidence_source=(
                    str(row["evidence_source"]) if row["evidence_source"] is not None else None
                ),
            )
            for row in rows
        ]

    def _fetch_effective_records(self, connection: sqlite3.Connection) -> list[MonitorRecord]:
        connection.row_factory = sqlite3.Row
        merged_rows = connection.execute(
            "SELECT * FROM monitor_merged_documents ORDER BY display_name, batch_name, file_name, id"
        ).fetchall()
        if not merged_rows:
            return []

        override_rows = {
            row["file_path"]: row
            for row in connection.execute("SELECT * FROM monitor_record_overrides")
        }
        stamped_rows = connection.execute(
            "SELECT merged_file_path, stamp_name, batch_name, file_path FROM monitor_stamped_links ORDER BY id"
        ).fetchall()
        stamped_map: dict[str, list[sqlite3.Row]] = {}
        for row in stamped_rows:
            stamped_map.setdefault(str(row["merged_file_path"]), []).append(row)
        source_rows = connection.execute(
            "SELECT merged_file_path, batch_name, file_path FROM monitor_source_links ORDER BY id"
        ).fetchall()
        source_map: dict[str, list[sqlite3.Row]] = {}
        for row in source_rows:
            source_map.setdefault(str(row["merged_file_path"]), []).append(row)
        certificate_rows = connection.execute(
            "SELECT merged_file_path, certificate_type, key_date, expiry_date, status, rule_code"
            " FROM monitor_certificate_details"
        ).fetchall()
        certificate_map: dict[str, list[sqlite3.Row]] = {}
        for row in certificate_rows:
            certificate_map.setdefault(str(row["merged_file_path"]), []).append(row)

        records: list[MonitorRecord] = []
        for row in merged_rows:
            record = self._record_from_row(
                row,
                override_rows.get(row["file_path"]),
                stamped_map.get(row["file_path"], []),
                source_map.get(row["file_path"], []),
            )
            # 从证件明细聚合列表字段（食品证到期日/检测报告日期/状态），
            # 此前这些字段从未填充，导致页面显示"-"/待确认。
            details = certificate_map.get(row["file_path"], [])
            if details:
                record = replace(record, **self._aggregate_certificate_summary(details))
            records.append(record)
        records.sort(
            key=lambda item: (item.display_name, item.batch_name, item.file_name, item.record_id)
        )
        return records

    def _aggregate_certificate_summary(self, details: list[sqlite3.Row]) -> dict[str, object]:
        """把证件明细聚合成列表记录的食品证/报告字段。"""
        food_licenses = [row for row in details if row["certificate_type"] == "食品生产许可证"]
        reports = [row for row in details if row["certificate_type"] == "检测报告"]
        dated_reports = [row for row in reports if row["key_date"] or row["expiry_date"]]
        status_rank = {"normal": 0, "warning": 1, "pending": 2, "expired": 3}
        worst_report_status = (
            max((str(row["status"]) for row in reports), key=lambda s: status_rank.get(s, 0))
            if reports
            else "pending"
        )
        return {
            "food_license_expiry_date": (
                str(food_licenses[0]["expiry_date"])
                if food_licenses and food_licenses[0]["expiry_date"]
                else None
            ),
            "food_license_status": (
                str(food_licenses[0]["status"]) if food_licenses else "pending"
            ),
            "report_date": (
                str(dated_reports[0]["key_date"] or dated_reports[0]["expiry_date"])
                if dated_reports
                else None
            ),
            "report_status": worst_report_status,
        }

    def _load_effective_record_by_id(
        self, connection: sqlite3.Connection, record_id: int
    ) -> MonitorRecord | None:
        return next(
            (
                item
                for item in self._fetch_effective_records(connection)
                if item.record_id == record_id
            ),
            None,
        )

    def _load_effective_record_by_file_path(
        self, connection: sqlite3.Connection, file_path: str
    ) -> MonitorRecord | None:
        return next(
            (
                item
                for item in self._fetch_effective_records(connection)
                if item.file_path == file_path
            ),
            None,
        )

    def _load_events(
        self, connection: sqlite3.Connection, file_path: str
    ) -> list[MonitorRecordEvent]:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id, file_path, action, outcome, detail, created_at FROM monitor_record_events WHERE file_path = ? ORDER BY id",
            (file_path,),
        ).fetchall()
        return [
            MonitorRecordEvent(
                event_id=int(row["id"]),
                file_path=row["file_path"],
                action=str(row["action"]),
                outcome=str(row["outcome"]),
                detail=row["detail"],
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def _sync_auto_isolation(
        self,
        connection: sqlite3.Connection,
        *,
        indexed_at: str,
        effective_today: date | None = None,
    ) -> None:
        # 过期文件不自动隔离（用户要求）：台账只显示"过期"状态，
        # 只有手动"执行过期隔离"才移动文件并标记隔离。
        return

    def _ensure_merged_document_columns(self, connection: sqlite3.Connection) -> None:
        existing = self._table_columns(connection, "monitor_merged_documents")
        required = {
            "batch_name": "TEXT NOT NULL DEFAULT ''",
            "file_name": "TEXT NOT NULL DEFAULT ''",
            "display_name": "TEXT NOT NULL DEFAULT ''",
            "normalized_name": "TEXT NOT NULL DEFAULT ''",
            "product_code": "TEXT",
            "file_path": "TEXT NOT NULL DEFAULT ''",
            "certificate_type": "TEXT NOT NULL DEFAULT '待确认'",
            "key_date": "TEXT",
            "expiry_date": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "days_until_expiry": "INTEGER",
            "rule_code": "TEXT NOT NULL DEFAULT 'DATE_CONFIRMATION_REQUIRED'",
            "evidence_page": "INTEGER",
            "evidence_label": "TEXT",
            "evidence_text": "TEXT",
            "evidence_source": "TEXT",
            "business_company_name": "TEXT",
            "report_party_names": "TEXT",
            "report_party_fields": "TEXT",
            "company_match_status": "TEXT NOT NULL DEFAULT 'pending'",
            "company_match_detail": "TEXT",
            "indexed_at": "TEXT NOT NULL DEFAULT ''",
        }
        for column, ddl in required.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE monitor_merged_documents ADD COLUMN {column} {ddl}"
                )

    def _ensure_override_columns(self, connection: sqlite3.Connection) -> None:
        existing = self._table_columns(connection, "monitor_record_overrides")
        required = {
            "certificate_type": "TEXT",
            "key_date": "TEXT",
            "expiry_date": "TEXT",
            "status": "TEXT",
            "days_until_expiry": "INTEGER",
            "rule_code": "TEXT",
            "evidence_page": "INTEGER",
            "evidence_label": "TEXT",
            "evidence_text": "TEXT",
            "evidence_source": "TEXT",
            "business_company_name": "TEXT",
            "report_party_names": "TEXT",
            "report_party_fields": "TEXT",
            "company_match_status": "TEXT",
            "company_match_detail": "TEXT",
            "isolation_state": "TEXT NOT NULL DEFAULT 'active'",
            "isolated_at": "TEXT",
            "clear_after": "TEXT",
            "cleared_at": "TEXT",
            "confirmed_at": "TEXT",
            "note": "TEXT",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
        }
        for column, ddl in required.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE monitor_record_overrides ADD COLUMN {column} {ddl}"
                )

    def _ensure_event_columns(self, connection: sqlite3.Connection) -> None:
        existing = self._table_columns(connection, "monitor_record_events")
        required = {
            "file_path": "TEXT",
            "action": "TEXT NOT NULL DEFAULT ''",
            "outcome": "TEXT NOT NULL DEFAULT ''",
            "detail": "TEXT",
            "created_at": "TEXT NOT NULL DEFAULT ''",
        }
        for column, ddl in required.items():
            if column not in existing:
                connection.execute(f"ALTER TABLE monitor_record_events ADD COLUMN {column} {ddl}")

    def _table_columns(self, connection: sqlite3.Connection, table_name: str) -> set[str]:
        rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(row[1]) for row in rows}

    def _record_from_row(
        self,
        row: sqlite3.Row,
        override: sqlite3.Row | None,
        stamped_rows: list[sqlite3.Row],
        source_rows: list[sqlite3.Row],
    ) -> MonitorRecord:
        def _value(name: str, default: object | None = None) -> object | None:
            if override is not None and name in override.keys() and override[name] is not None:
                return override[name]
            if name not in row.keys():
                return default
            value = row[name]
            if value is not None:
                return value
            return default

        def _tuple_value(name: str) -> tuple[str, ...]:
            raw = _value(name)
            if raw is None or raw == "":
                return ()
            try:
                values = json.loads(str(raw))
            except (json.JSONDecodeError, TypeError):
                return (str(raw),)
            if not isinstance(values, list):
                return (str(raw),)
            return tuple(str(item) for item in values if str(item).strip())

        stamped_count = len(stamped_rows)
        primary_stamp_name = str(stamped_rows[0]["stamp_name"]) if stamped_rows else None
        primary_stamped_file_path = str(stamped_rows[0]["file_path"]) if stamped_rows else None
        return MonitorRecord(
            record_id=int(row["id"]),
            batch_name=str(row["batch_name"]),
            file_name=str(row["file_name"]),
            display_name=str(row["display_name"]),
            normalized_name=str(row["normalized_name"]),
            product_code=str(_value("product_code"))
            if _value("product_code") is not None
            else None,
            file_path=str(row["file_path"]),
            certificate_type=str(_value("certificate_type", "待确认")),
            key_date=str(_value("key_date")) if _value("key_date") is not None else None,
            expiry_date=str(_value("expiry_date")) if _value("expiry_date") is not None else None,
            status=str(_value("status", "pending")),
            days_until_expiry=int(_value("days_until_expiry"))
            if _value("days_until_expiry") is not None
            else None,
            rule_code=str(_value("rule_code", "DATE_CONFIRMATION_REQUIRED")),
            evidence_page=int(_value("evidence_page"))
            if _value("evidence_page") is not None
            else None,
            evidence_label=str(_value("evidence_label"))
            if _value("evidence_label") is not None
            else None,
            evidence_text=str(_value("evidence_text"))
            if _value("evidence_text") is not None
            else None,
            evidence_source=str(_value("evidence_source"))
            if _value("evidence_source") is not None
            else None,
            stamped_count=stamped_count,
            primary_stamp_name=primary_stamp_name,
            primary_stamped_file_path=primary_stamped_file_path,
            source_count=len(source_rows),
            primary_source_path=str(source_rows[0]["file_path"]) if source_rows else None,
            isolation_state=str(_value("isolation_state", "active")),
            isolated_at=str(_value("isolated_at")) if _value("isolated_at") is not None else None,
            clear_after=str(_value("clear_after")) if _value("clear_after") is not None else None,
            cleared_at=str(_value("cleared_at")) if _value("cleared_at") is not None else None,
            confirmed_at=str(_value("confirmed_at"))
            if _value("confirmed_at") is not None
            else None,
            note=str(_value("note")) if _value("note") is not None else None,
            business_company_name=(
                str(_value("business_company_name"))
                if _value("business_company_name") is not None
                else None
            ),
            report_party_names=_tuple_value("report_party_names"),
            report_party_fields=_tuple_value("report_party_fields"),
            company_match_status=str(_value("company_match_status", "pending")),
            company_match_detail=str(_value("company_match_detail", "")),
        )

    def _upsert_override(
        self,
        connection: sqlite3.Connection,
        *,
        file_path: str,
        certificate_type: str | None,
        key_date: str | None,
        expiry_date: str | None,
        status: str | None,
        days_until_expiry: int | None,
        rule_code: str | None,
        evidence_page: int | None,
        evidence_label: str | None,
        evidence_text: str | None,
        evidence_source: str | None,
        isolation_state: str,
        isolated_at: str | None,
        clear_after: str | None,
        cleared_at: str | None,
        confirmed_at: str | None,
        note: str | None,
        updated_at: str,
        business_company_name: str | None = None,
        report_party_names: tuple[str, ...] | None = None,
        report_party_fields: tuple[str, ...] | None = None,
        company_match_status: str | None = None,
        company_match_detail: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO monitor_record_overrides (
                file_path, certificate_type, key_date, expiry_date, status, days_until_expiry,
                rule_code, evidence_page, evidence_label, evidence_text, evidence_source,
                business_company_name, report_party_names, report_party_fields,
                company_match_status, company_match_detail,
                isolation_state, isolated_at, clear_after, cleared_at, confirmed_at, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                certificate_type=excluded.certificate_type,
                key_date=excluded.key_date,
                expiry_date=excluded.expiry_date,
                status=excluded.status,
                days_until_expiry=excluded.days_until_expiry,
                rule_code=excluded.rule_code,
                evidence_page=excluded.evidence_page,
                evidence_label=excluded.evidence_label,
                evidence_text=excluded.evidence_text,
                evidence_source=excluded.evidence_source,
                business_company_name=COALESCE(excluded.business_company_name, monitor_record_overrides.business_company_name),
                report_party_names=COALESCE(excluded.report_party_names, monitor_record_overrides.report_party_names),
                report_party_fields=COALESCE(excluded.report_party_fields, monitor_record_overrides.report_party_fields),
                company_match_status=COALESCE(excluded.company_match_status, monitor_record_overrides.company_match_status),
                company_match_detail=COALESCE(excluded.company_match_detail, monitor_record_overrides.company_match_detail),
                isolation_state=excluded.isolation_state,
                isolated_at=excluded.isolated_at,
                clear_after=excluded.clear_after,
                cleared_at=excluded.cleared_at,
                confirmed_at=excluded.confirmed_at,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (
                file_path,
                certificate_type,
                key_date,
                expiry_date,
                status,
                days_until_expiry,
                rule_code,
                evidence_page,
                evidence_label,
                evidence_text,
                evidence_source,
                business_company_name,
                json.dumps(report_party_names, ensure_ascii=False)
                if report_party_names is not None
                else None,
                json.dumps(report_party_fields, ensure_ascii=False)
                if report_party_fields is not None
                else None,
                company_match_status,
                company_match_detail,
                isolation_state,
                isolated_at,
                clear_after,
                cleared_at,
                confirmed_at,
                note,
                updated_at,
            ),
        )

    def _append_event(
        self,
        connection: sqlite3.Connection,
        *,
        file_path: str | None,
        action: str,
        outcome: str,
        detail: str | None,
    ) -> None:
        connection.execute(
            "INSERT INTO monitor_record_events (file_path, action, outcome, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (file_path, action, outcome, detail, self._now_iso()),
        )

    def _event_detail(self, record: MonitorRecord, extra: str | None = None) -> str:
        pieces = [
            f"产品={record.display_name}",
            f"批次={record.batch_name}",
            f"证件={record.certificate_type}",
            f"状态={record.status}",
        ]
        if record.expiry_date:
            pieces.append(f"到期日={record.expiry_date}")
        if extra:
            pieces.append(str(extra))
        return "; ".join(pieces)

    @staticmethod
    def _now_iso() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _clear_after_date(base_date: date | None = None) -> str:
        return ((base_date or date.today()) + timedelta(days=30)).isoformat()

    @staticmethod
    def _rule_code_for_status(status: str, expiry_date: str | None) -> str:
        if status == "normal":
            return "EXPIRY_NORMAL"
        if status == "warning":
            return "EXPIRY_WARNING"
        if status == "expired":
            return "EXPIRY_EXPIRED"
        if expiry_date:
            return "DATE_CONFIRMED"
        return "DATE_CONFIRMATION_REQUIRED"

    @classmethod
    def _status_from_record(
        cls,
        expiry_date: str | None,
        rule_code: str | None,
        *,
        today: date | None = None,
    ) -> tuple[str, int | None]:
        if rule_code == "BUSINESS_LICENSE_LONG_TERM":
            return "normal", None
        return cls._status_from_expiry(expiry_date, today=today)

    @staticmethod
    def _status_from_expiry(
        expiry_date: str | None,
        *,
        today: date | None = None,
    ) -> tuple[str, int | None]:
        if not expiry_date:
            return "pending", None
        try:
            expiry = date.fromisoformat(expiry_date)
        except ValueError:
            return "pending", None
        days = (expiry - (today or date.today())).days
        if days <= 0:
            return "expired", days
        if days <= 15:
            return "warning", days
        return "normal", days

    @staticmethod
    def _count(connection: sqlite3.Connection, table_name: str) -> int:
        row = connection.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()
        return int(row[0]) if row else 0
