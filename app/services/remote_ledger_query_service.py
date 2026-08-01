from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from app.services.data_scope_service import ResolvedDataScope, ResolvedRepositoryView
from app.services.qualification_access_service import QualificationAccessDecision


@dataclass(frozen=True)
class RemoteCatalogDocument:
    document_id: str
    ledger_document_id: str
    source_type: str
    stamp_name: str | None
    batch_name: str
    file_name: str
    display_name: str
    normalized_name: str
    product_code: str | None
    file_path: str
    indexed_at: str
    sha256: str | None
    file_size: int | None
    repository_ids: tuple[str, ...]
    repository_roots: tuple[str, ...]
    status: str
    isolation_state: str
    key_date: str | None
    expiry_date: str | None
    certificate_type: str | None
    days_until_expiry: int | None
    rule_code: str | None
    evidence_page: int | None
    evidence_label: str | None
    evidence_text: str | None
    evidence_source: str | None


def _public_id(document_id: str, sha256: str | None) -> str:
    digest = hashlib.sha256(f"{document_id}|{sha256 or ''}".encode()).hexdigest()[:24]
    return f"remote-{digest}"


def _row_documents(view: ResolvedRepositoryView) -> list[RemoteCatalogDocument]:
    if view.ledger_database is None or not view.ledger_database.is_file():
        return []
    sql = """
        SELECT d.*, b.batch_name, c.certificate_type, c.key_date, c.expiry_date,
               c.status AS certificate_status, c.days_until_expiry, c.rule_code,
               c.evidence_page, c.evidence_label, c.evidence_text, c.evidence_source,
               i.isolation_state
        FROM documents d
        JOIN archive_batches b ON b.batch_id=d.batch_id
        LEFT JOIN certificate_dates c ON c.certificate_id=(
            SELECT c2.certificate_id FROM certificate_dates c2
            WHERE c2.document_id=d.document_id
            ORDER BY CASE c2.status
                WHEN 'expired' THEN 0
                WHEN 'warning' THEN 1
                WHEN 'pending' THEN 2
                ELSE 3
            END,
                     c2.sequence LIMIT 1
        )
        LEFT JOIN isolation_records i ON i.document_id=d.document_id
        ORDER BY d.display_name, b.batch_name, d.file_name
    """
    with sqlite3.connect(view.ledger_database) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(sql).fetchall()
    records: list[RemoteCatalogDocument] = []
    for row in rows:
        relative = Path(str(row["file_path"]))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        absolute = (view.archive_root / relative).resolve()
        try:
            absolute.relative_to(view.archive_root.resolve())
        except ValueError:
            continue
        records.append(
            RemoteCatalogDocument(
                document_id=_public_id(str(row["document_id"]), row["sha256"]),
                ledger_document_id=str(row["document_id"]),
                source_type=str(row["source_type"]),
                stamp_name=row["stamp_name"],
                batch_name=str(row["batch_name"]),
                file_name=str(row["file_name"]),
                display_name=str(row["display_name"]),
                normalized_name=str(row["normalized_name"]),
                product_code=row["product_code"],
                file_path=str(absolute),
                indexed_at=str(row["updated_at"]),
                sha256=row["sha256"],
                file_size=row["file_size"],
                repository_ids=(view.repository_id,),
                repository_roots=(str(view.archive_root.resolve()),),
                status=str(row["certificate_status"] or "unmonitored"),
                isolation_state=str(row["isolation_state"] or "active"),
                key_date=row["key_date"],
                expiry_date=row["expiry_date"],
                certificate_type=row["certificate_type"],
                days_until_expiry=row["days_until_expiry"],
                rule_code=row["rule_code"],
                evidence_page=row["evidence_page"],
                evidence_label=row["evidence_label"],
                evidence_text=row["evidence_text"],
                evidence_source=row["evidence_source"],
            )
        )
    return records


class RemoteLedgerCatalogRepository:
    def __init__(self, scope: ResolvedDataScope) -> None:
        self.scope = scope

    def list_documents(
        self, source_type: str, stamp_name: str | None = None
    ) -> list[RemoteCatalogDocument]:
        combined: dict[tuple[str, str], RemoteCatalogDocument] = {}
        for view in self.scope.repositories:
            for document in _row_documents(view):
                if document.source_type != source_type:
                    continue
                if source_type == "stamped" and stamp_name and document.stamp_name != stamp_name:
                    continue
                key = (
                    document.ledger_document_id,
                    document.sha256 or f"path:{document.file_path.casefold()}",
                )
                existing = combined.get(key)
                if existing is None:
                    combined[key] = document
                else:
                    combined[key] = replace(
                        existing,
                        repository_ids=existing.repository_ids
                        + tuple(
                            item
                            for item in document.repository_ids
                            if item not in existing.repository_ids
                        ),
                        repository_roots=existing.repository_roots
                        + tuple(
                            item
                            for item in document.repository_roots
                            if item not in existing.repository_roots
                        ),
                    )
        return sorted(
            combined.values(),
            key=lambda item: (item.display_name, item.batch_name, item.file_name, item.document_id),
        )

    def get_documents_by_ids(self, document_ids: list[str]) -> list[RemoteCatalogDocument]:
        requested = list(dict.fromkeys(str(item) for item in document_ids))
        all_documents = self.list_documents("merged") + self.list_documents("stamped")
        mapping = {item.document_id: item for item in all_documents}
        return [mapping[item] for item in requested if item in mapping]

    def list_stamp_names(self) -> list[str]:
        return sorted(
            {item.stamp_name for item in self.list_documents("stamped") if item.stamp_name}
        )

    def access_decisions(
        self, documents: list[RemoteCatalogDocument]
    ) -> list[QualificationAccessDecision]:
        decisions: list[QualificationAccessDecision] = []
        for document in documents:
            blocked = document.status == "expired" or document.isolation_state in {
                "isolated",
                "cleared",
            }
            if document.isolation_state == "cleared":
                message = "该资质已从隔离区清除，不能继续使用。"
            elif blocked:
                message = "该资质已过期或进入隔离区，不能选择、导出或盖章。"
            elif not Path(document.file_path).is_file():
                blocked = True
                message = "资料库文件不存在，请刷新资料库后重试。"
            else:
                message = ""
            decisions.append(
                QualificationAccessDecision(
                    file_path=Path(document.file_path),
                    selectable=not blocked,
                    status=document.status,
                    isolation_state=document.isolation_state,
                    restriction_message=message,
                    expiry_date=document.expiry_date,
                    certificate_type=document.certificate_type,
                )
            )
        return decisions


@dataclass(frozen=True)
class RemoteMonitorSummary:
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
    last_indexed_at: str | None


class RemoteLedgerMonitorRepository:
    def __init__(self, scope: ResolvedDataScope) -> None:
        self.scope = scope
        self.catalog = RemoteLedgerCatalogRepository(scope)

    def list_merged_documents(self):
        from app.services.monitor_repository import MonitorRecord

        merged = self.catalog.list_documents("merged")
        stamped = self.catalog.list_documents("stamped")
        stamped_by_name: dict[str, list[RemoteCatalogDocument]] = {}
        for item in stamped:
            stamped_by_name.setdefault(item.normalized_name, []).append(item)
        records = []
        for item in merged:
            linked = stamped_by_name.get(item.normalized_name, [])
            record_id = int(hashlib.sha256(item.document_id.encode()).hexdigest()[:15], 16)
            records.append(
                MonitorRecord(
                    record_id=record_id,
                    batch_name=item.batch_name,
                    file_name=item.file_name,
                    display_name=item.display_name,
                    normalized_name=item.normalized_name,
                    product_code=item.product_code,
                    file_path=item.file_path,
                    certificate_type=item.certificate_type or "待确认",
                    key_date=None,
                    expiry_date=item.expiry_date,
                    status=item.status,
                    days_until_expiry=None,
                    rule_code="REMOTE_LEDGER",
                    evidence_page=None,
                    evidence_label=None,
                    evidence_text=None,
                    evidence_source="unified_ledger",
                    stamped_count=len(linked),
                    primary_stamp_name=linked[0].stamp_name if linked else None,
                    primary_stamped_file_path=linked[0].file_path if linked else None,
                    source_count=0,
                    primary_source_path=None,
                    isolation_state=item.isolation_state,
                    isolated_at=None,
                    clear_after=None,
                    cleared_at=None,
                    confirmed_at=None,
                    note=None,
                )
            )
        return records

    def get_record_detail(self, record_id: int):
        from app.services.monitor_repository import (
            MonitorCertificateRecord,
            MonitorRecordDetail,
        )

        record = next(
            (item for item in self.list_merged_documents() if item.record_id == record_id), None
        )
        if record is None:
            return None
        certificate = MonitorCertificateRecord(
            detail_id=record.record_id,
            sequence=0,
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
        return MonitorRecordDetail(
            record=record, certificates=[certificate], related_records=[], events=[]
        )

    def summary(self) -> RemoteMonitorSummary:
        records = self.list_merged_documents()
        counts = {
            name: sum(item.status == name for item in records)
            for name in ("normal", "warning", "expired", "pending")
        }
        return RemoteMonitorSummary(
            available=bool(records),
            state="ready" if records else "empty",
            merged_document_count=len(records),
            stamped_link_count=sum(item.stamped_count for item in records),
            source_link_count=0,
            pending_path_count=0,
            normal_count=counts["normal"],
            warning_count=counts["warning"],
            expired_count=counts["expired"],
            pending_count=counts["pending"],
            last_indexed_at=self.scope.synced_at,
        )


def assert_remote_documents_usable(scope: ResolvedDataScope, file_paths: list[str | Path]) -> None:
    requested = {str(Path(item).resolve()).casefold() for item in file_paths}
    repository = RemoteLedgerCatalogRepository(scope)
    documents = repository.list_documents("merged") + repository.list_documents("stamped")
    by_path = {str(Path(item.file_path).resolve()).casefold(): item for item in documents}
    missing = [
        Path(item).name
        for item in file_paths
        if str(Path(item).resolve()).casefold() not in by_path
    ]
    if missing:
        raise ValueError(f"这些文件未在当前正式资料库发布：{'、'.join(missing[:5])}")
    selected = [by_path[key] for key in requested]
    blocked = [
        decision for decision in repository.access_decisions(selected) if not decision.selectable
    ]
    if blocked:
        raise ValueError(f"{blocked[0].file_path.name}：{blocked[0].restriction_message}")
    for document in selected:
        path = Path(document.file_path)
        if document.sha256:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != document.sha256:
                raise ValueError(f"{path.name}：文件完整性校验失败，不能正式使用。")
