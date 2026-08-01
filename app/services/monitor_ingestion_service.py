from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.paths import ProjectPaths
from app.services.operation_log_service import operation_log_service
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import (
    UnifiedLedger,
    _canonical_json,
    _now_iso,
    _stable_id,
    unified_ledger_path,
)

_OUTBOX_BUSY_TIMEOUT_MS = 5000
_MAX_RETRY_COUNT = 3
_RETRY_WAIT_SECONDS = (30, 120, 300)


@dataclass(frozen=True)
class MonitorArchiveEnqueueResult:
    queued_count: int
    warning: str | None = None


@dataclass(frozen=True)
class MonitorArchiveConsumeResult:
    delivered_count: int
    registered_count: int
    failed_count: int


@dataclass(frozen=True)
class MonitorArchiveReconcileResult:
    scanned_pdf_count: int
    enqueued_count: int


@dataclass(frozen=True)
class MonitorIngestionEvent:
    registration_event_id: str
    idempotency_key: str
    status: str
    file_name: str
    display_name: str
    normalized_name: str
    file_path: str
    relative_path: str
    pdf_hash: str
    page_count: int
    retry_count: int
    last_error: str | None
    next_retry_at: str | None
    lease_owner: str | None
    lease_expires_at: str | None
    heartbeat_at: str | None
    identity_conflict_reason: str | None
    candidate_product_ids: tuple[str, ...]
    resolution_action: str | None
    product_id: str | None
    document_version_id: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    cancelled_at: str | None
    is_dead_letter: bool


@dataclass(frozen=True)
class MonitorSourceRegistrationResult:
    registration_event_id: str
    product_id: str | None
    document_version_id: str | None
    pdf_hash: str
    registration_status: str
    existing_task_id: str | None = None


@dataclass(frozen=True)
class MonitorIdentityResolutionResult:
    registration_event_id: str
    product_id: str | None
    document_version_id: str | None
    status: str


def monitor_archive_outbox_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "work" / "monitor-archive-outbox.sqlite3"


def enqueue_archive_batch_for_monitor(
    paths: ProjectPaths,
    *,
    merged_archive_dir: Path,
    repository_id: str = "local",
) -> MonitorArchiveEnqueueResult:
    pdf_paths = sorted(
        path
        for path in Path(merged_archive_dir).glob("*.pdf")
        if path.is_file() and path.suffix.casefold() == ".pdf"
    )
    if not pdf_paths:
        raise ValueError("合并完成归档中没有可登记的 PDF。")
    outbox = _MonitorArchiveOutbox(monitor_archive_outbox_path(paths))
    queued_count = 0
    try:
        outbox.ensure_schema()
        for pdf_path in pdf_paths:
            payload = _build_registration_payload(
                paths,
                pdf_path=pdf_path,
                repository_id=repository_id,
                archive_kind="merged",
            )
            outbox.enqueue(payload)
            queued_count += 1
    except (OSError, PdfReadError, sqlite3.Error, ValueError) as exc:
        warning = f"归档已完成，但监控登记待补偿：{exc}"
        operation_log_service.append(
            paths.root,
            action="写入监控登记队列",
            outcome="warning",
            detail=warning,
        )
        return MonitorArchiveEnqueueResult(queued_count=queued_count, warning=warning)

    operation_log_service.append(
        paths.root,
        action="写入监控登记队列",
        outcome="success",
        detail=f"batch={Path(merged_archive_dir).name}; queued={queued_count}",
    )
    return MonitorArchiveEnqueueResult(queued_count=queued_count)


def consume_monitor_archive_outbox(
    paths: ProjectPaths,
    *,
    worker_id: str,
    max_events: int = 100,
) -> MonitorArchiveConsumeResult:
    outbox = _MonitorArchiveOutbox(monitor_archive_outbox_path(paths))
    outbox.ensure_schema()
    delivered_count = 0
    failed_count = 0
    for row in outbox.list_pending(limit=max_events):
        try:
            register_monitor_source(
                paths,
                pdf_path=Path(str(row["file_path"])),
                idempotency_key=str(row["idempotency_key"]),
                repository_id=str(row["repository_id"]),
                archive_kind=str(row["archive_kind"]),
                caller_pdf_hash=str(row["pdf_hash"]),
                caller_page_count=int(row["page_count"]),
            )
            outbox.mark_delivered(str(row["idempotency_key"]))
            delivered_count += 1
        except Exception as exc:
            outbox.mark_failed(str(row["idempotency_key"]), str(exc))
            failed_count += 1
    registered_count = process_monitor_ingestion_events(
        paths,
        worker_id=worker_id,
        max_events=max_events,
    )
    return MonitorArchiveConsumeResult(
        delivered_count=delivered_count,
        registered_count=registered_count,
        failed_count=failed_count,
    )


def start_monitor_archive_outbox_worker(
    paths: ProjectPaths,
    *,
    worker_id: str,
    max_events: int = 100,
) -> threading.Thread:
    thread = threading.Thread(
        target=consume_monitor_archive_outbox,
        kwargs={
            "paths": paths,
            "worker_id": worker_id,
            "max_events": max_events,
        },
        name=f"monitor-outbox-{worker_id}",
        daemon=True,
    )
    thread.start()
    return thread


def reconcile_monitor_archive_registrations(
    paths: ProjectPaths,
    *,
    repository_id: str = "local",
) -> MonitorArchiveReconcileResult:
    archive_root = (paths.completed_archives / "合并完成").resolve()
    pdf_paths = sorted(
        path for path in archive_root.glob("*/*.pdf") if path.is_file()
    )
    outbox = _MonitorArchiveOutbox(monitor_archive_outbox_path(paths))
    outbox.ensure_schema()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    enqueued = 0
    for pdf_path in pdf_paths:
        payload = _build_registration_payload(
            paths,
            pdf_path=pdf_path,
            repository_id=repository_id,
            archive_kind="merged",
        )
        if _event_exists(ledger, payload["idempotency_key"]):
            continue
        if outbox.has_idempotency_key(payload["idempotency_key"]):
            continue
        outbox.enqueue(payload)
        enqueued += 1
    if enqueued:
        operation_log_service.append(
            paths.root,
            action="监控登记归档补偿扫描",
            outcome="success",
            detail=f"scanned={len(pdf_paths)}; enqueued={enqueued}",
        )
    return MonitorArchiveReconcileResult(
        scanned_pdf_count=len(pdf_paths),
        enqueued_count=enqueued,
    )


def register_monitor_source(
    paths: ProjectPaths,
    *,
    pdf_path: Path,
    idempotency_key: str,
    repository_id: str = "local",
    archive_kind: str = "merged",
    caller_pdf_hash: str | None = None,
    caller_page_count: int | None = None,
) -> MonitorSourceRegistrationResult:
    payload = _build_registration_payload(
        paths,
        pdf_path=pdf_path,
        repository_id=repository_id,
        archive_kind=archive_kind,
        caller_pdf_hash=caller_pdf_hash,
        caller_page_count=caller_page_count,
        idempotency_key=idempotency_key,
    )
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    now = _now_iso()
    with ledger.connect() as connection:
        existing = connection.execute(
            """SELECT registration_event_id, request_content_sha256, status, pdf_hash,
                      product_id, document_version_id, existing_task_id
               FROM monitor_ingestion_events
               WHERE idempotency_key=?""",
            (payload["idempotency_key"],),
        ).fetchone()
        if existing is not None:
            if str(existing["request_content_sha256"]) != payload["request_content_sha256"]:
                raise ValueError("幂等键已存在，但请求内容不同。")
            return MonitorSourceRegistrationResult(
                registration_event_id=str(existing["registration_event_id"]),
                product_id=None if existing["product_id"] is None else str(existing["product_id"]),
                document_version_id=(
                    None
                    if existing["document_version_id"] is None
                    else str(existing["document_version_id"])
                ),
                pdf_hash=str(existing["pdf_hash"]),
                registration_status=str(existing["status"]),
                existing_task_id=(
                    None
                    if existing["existing_task_id"] is None
                    else str(existing["existing_task_id"])
                ),
            )

        duplicate = connection.execute(
            """SELECT registration_event_id, status, product_id, document_version_id
               FROM monitor_ingestion_events
               WHERE repository_id=? AND source_archive_id=? AND pdf_hash=?""",
            (
                payload["repository_id"],
                payload["source_archive_id"],
                payload["pdf_hash"],
            ),
        ).fetchone()
        if duplicate is not None:
            return MonitorSourceRegistrationResult(
                registration_event_id=str(duplicate["registration_event_id"]),
                product_id=None if duplicate["product_id"] is None else str(duplicate["product_id"]),
                document_version_id=(
                    None
                    if duplicate["document_version_id"] is None
                    else str(duplicate["document_version_id"])
                ),
                pdf_hash=payload["pdf_hash"],
                registration_status=str(duplicate["status"]),
            )

        registration_event_id = _stable_id(
            "INGEVENT",
            payload["idempotency_key"],
            payload["pdf_hash"],
        )
        connection.execute(
            """INSERT INTO monitor_ingestion_events (
                registration_event_id, request_content_sha256, idempotency_key,
                repository_id, archive_kind, batch_name, stamp_name,
                source_archive_id, source_product_id, file_name, display_name,
                normalized_name, product_code, file_path, relative_path, pdf_hash,
                page_count, file_size, status, retry_count, next_retry_at,
                lease_owner, lease_expires_at, heartbeat_at, last_error,
                last_error_at, product_id, document_version_id, existing_task_id,
                payload_json, created_at, updated_at, completed_at, cancelled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending',
                      0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, ?, ?, ?, NULL, NULL)""",
            (
                registration_event_id,
                payload["request_content_sha256"],
                payload["idempotency_key"],
                payload["repository_id"],
                payload["archive_kind"],
                payload["batch_name"],
                payload["stamp_name"],
                payload["source_archive_id"],
                payload["source_product_id"],
                payload["file_name"],
                payload["display_name"],
                payload["normalized_name"],
                payload["product_code"],
                payload["file_path"],
                payload["relative_path"],
                payload["pdf_hash"],
                payload["page_count"],
                payload["file_size"],
                payload["payload_json"],
                now,
                now,
            ),
        )
    return MonitorSourceRegistrationResult(
        registration_event_id=registration_event_id,
        product_id=None,
        document_version_id=None,
        pdf_hash=payload["pdf_hash"],
        registration_status="pending",
    )


def list_monitor_ingestion_events(paths: ProjectPaths) -> list[MonitorIngestionEvent]:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT registration_event_id, idempotency_key, status, file_name,
                      display_name, normalized_name, file_path, relative_path,
                      pdf_hash, page_count, retry_count, last_error, next_retry_at,
                      lease_owner, lease_expires_at, heartbeat_at,
                      identity_conflict_reason, candidate_product_ids_json,
                      resolution_action, product_id, document_version_id,
                      created_at, updated_at, completed_at, cancelled_at
               FROM monitor_ingestion_events
               ORDER BY created_at, registration_event_id"""
        ).fetchall()
    return [
        MonitorIngestionEvent(
            registration_event_id=str(row["registration_event_id"]),
            idempotency_key=str(row["idempotency_key"]),
            status=str(row["status"]),
            file_name=str(row["file_name"]),
            display_name=str(row["display_name"]),
            normalized_name=str(row["normalized_name"]),
            file_path=str(row["file_path"]),
            relative_path=str(row["relative_path"]),
            pdf_hash=str(row["pdf_hash"]),
            page_count=int(row["page_count"]),
            retry_count=int(row["retry_count"]),
            last_error=None if row["last_error"] is None else str(row["last_error"]),
            next_retry_at=None if row["next_retry_at"] is None else str(row["next_retry_at"]),
            lease_owner=None if row["lease_owner"] is None else str(row["lease_owner"]),
            lease_expires_at=(
                None if row["lease_expires_at"] is None else str(row["lease_expires_at"])
            ),
            heartbeat_at=None if row["heartbeat_at"] is None else str(row["heartbeat_at"]),
            identity_conflict_reason=(
                None
                if row["identity_conflict_reason"] is None
                else str(row["identity_conflict_reason"])
            ),
            candidate_product_ids=tuple(
                str(item)
                for item in json.loads(row["candidate_product_ids_json"] or "[]")
                if str(item).strip()
            ),
            resolution_action=(
                None if row["resolution_action"] is None else str(row["resolution_action"])
            ),
            product_id=None if row["product_id"] is None else str(row["product_id"]),
            document_version_id=(
                None if row["document_version_id"] is None else str(row["document_version_id"])
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            completed_at=None if row["completed_at"] is None else str(row["completed_at"]),
            cancelled_at=None if row["cancelled_at"] is None else str(row["cancelled_at"]),
            is_dead_letter=(
                str(row["status"]) == "failed"
                and int(row["retry_count"]) >= _MAX_RETRY_COUNT
                and row["next_retry_at"] is None
            ),
        )
        for row in rows
    ]


def retry_monitor_ingestion_event(
    paths: ProjectPaths,
    *,
    event_id: str,
) -> MonitorIngestionEvent:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    now = _now_iso()
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT status FROM monitor_ingestion_events
               WHERE registration_event_id=?""",
            (event_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"监控登记事件不存在：{event_id}")
        if str(row["status"]) == "cancelled":
            raise ValueError("已取消事件不能直接重试。")
        connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='pending',
                   next_retry_at=NULL,
                   lease_owner=NULL,
                   lease_expires_at=NULL,
                   heartbeat_at=NULL,
                   resolution_action='retry',
                   resolution_payload_json=?,
                   updated_at=?
               WHERE registration_event_id=?""",
            (json.dumps({"reason": "manual_retry"}, ensure_ascii=False, sort_keys=True), now, event_id),
        )
    operation_log_service.append(
        paths.root,
        action="重试监控登记事件",
        outcome="success",
        detail=f"event_id={event_id}",
    )
    return _get_monitor_ingestion_event(paths, event_id=event_id)


def cancel_monitor_ingestion_event(
    paths: ProjectPaths,
    *,
    event_id: str,
) -> MonitorIngestionEvent:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    now = _now_iso()
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT status FROM monitor_ingestion_events
               WHERE registration_event_id=?""",
            (event_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"监控登记事件不存在：{event_id}")
        if str(row["status"]) == "completed":
            raise ValueError("已完成事件不能取消。")
        connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='cancelled',
                   cancelled_at=?,
                   next_retry_at=NULL,
                   lease_owner=NULL,
                   lease_expires_at=NULL,
                   heartbeat_at=NULL,
                   resolution_action='cancel',
                   resolution_payload_json=?,
                   updated_at=?
               WHERE registration_event_id=?""",
            (
                now,
                json.dumps({"reason": "manual_cancel"}, ensure_ascii=False, sort_keys=True),
                now,
                event_id,
            ),
        )
    operation_log_service.append(
        paths.root,
        action="取消监控登记事件",
        outcome="success",
        detail=f"event_id={event_id}",
    )
    return _get_monitor_ingestion_event(paths, event_id=event_id)


def resolve_monitor_ingestion_event_identity(
    paths: ProjectPaths,
    *,
    event_id: str,
    action: str,
    target_product_id: str | None = None,
) -> MonitorIdentityResolutionResult:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        event = connection.execute(
            "SELECT * FROM monitor_ingestion_events WHERE registration_event_id=?",
            (event_id,),
        ).fetchone()
        if event is None:
            raise ValueError(f"监控登记事件不存在：{event_id}")
        status = str(event["status"])
        if status not in {"identity_conflict", "completed"}:
            raise ValueError("当前事件不处于可处理身份状态。")

    if action == "bind_existing_product":
        if not target_product_id:
            raise ValueError("绑定已有产品时必须提供 target_product_id。")
        result = _resolve_identity_to_existing_product(
            ledger,
            event_id=event_id,
            target_product_id=target_product_id,
        )
    elif action == "create_new_product":
        result = _resolve_identity_create_new_product(ledger, event_id=event_id)
    elif action == "cancel_wrong_merge":
        result = _resolve_identity_cancel_wrong_merge(ledger, event_id=event_id)
    else:
        raise ValueError("不支持的身份处理动作。")
    operation_log_service.append(
        paths.root,
        action="处理监控登记事件身份冲突",
        outcome="success",
        detail=f"event_id={event_id}; action={action}; product_id={result.product_id or ''}",
    )
    return result


def process_monitor_ingestion_events(
    paths: ProjectPaths,
    *,
    worker_id: str,
    max_events: int = 100,
) -> int:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    processed = 0
    while processed < max_events:
        claimed = _claim_next_event(ledger, worker_id=worker_id)
        if claimed is None:
            break
        try:
            resolution = _resolve_automatic_identity(ledger, claimed)
        except Exception as exc:
            _mark_event_retry(ledger, event_id=str(claimed["registration_event_id"]), error=str(exc))
            continue
        if resolution["status"] == "identity_conflict":
            _mark_event_identity_conflict(
                ledger,
                event_id=str(claimed["registration_event_id"]),
                reason=str(resolution["reason"]),
                candidate_product_ids=tuple(str(item) for item in resolution["candidate_product_ids"]),
            )
            continue
        _mark_event_completed(
            ledger,
            event_id=str(claimed["registration_event_id"]),
            product_id=str(resolution["product_id"]),
            document_version_id=str(resolution["document_version_id"]),
        )
        processed += 1
    return processed


class _MonitorArchiveOutbox:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)

    def ensure_schema(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS archive_monitor_outbox (
                    idempotency_key TEXT PRIMARY KEY,
                    request_content_sha256 TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    archive_kind TEXT NOT NULL,
                    batch_name TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    pdf_hash TEXT NOT NULL,
                    page_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    delivery_status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_archive_monitor_outbox_delivery
                    ON archive_monitor_outbox(delivery_status, created_at);
                """
            )

    def enqueue(self, payload: dict[str, object]) -> None:
        now = _now_iso()
        with self._connect() as connection:
            existing = connection.execute(
                """SELECT request_content_sha256
                   FROM archive_monitor_outbox
                   WHERE idempotency_key=?""",
                (payload["idempotency_key"],),
            ).fetchone()
            if existing is not None:
                if str(existing["request_content_sha256"]) != payload["request_content_sha256"]:
                    raise ValueError("归档登记幂等键冲突。")
                return
            connection.execute(
                """INSERT INTO archive_monitor_outbox (
                    idempotency_key, request_content_sha256, repository_id, archive_kind,
                    batch_name, file_name, file_path, pdf_hash, page_count, payload_json,
                    delivery_status, retry_count, last_error, created_at, updated_at, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, NULL, ?, ?, NULL)""",
                (
                    payload["idempotency_key"],
                    payload["request_content_sha256"],
                    payload["repository_id"],
                    payload["archive_kind"],
                    payload["batch_name"],
                    payload["file_name"],
                    payload["file_path"],
                    payload["pdf_hash"],
                    payload["page_count"],
                    payload["payload_json"],
                    now,
                    now,
                ),
            )

    def list_pending(self, *, limit: int) -> list[sqlite3.Row]:
        with self._connect() as connection:
            return connection.execute(
                """SELECT idempotency_key, request_content_sha256, repository_id,
                          archive_kind, batch_name, file_name, file_path, pdf_hash,
                          page_count
                   FROM archive_monitor_outbox
                   WHERE delivery_status IN ('pending', 'failed')
                   ORDER BY created_at
                   LIMIT ?""",
                (limit,),
            ).fetchall()

    def has_idempotency_key(self, idempotency_key: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM archive_monitor_outbox WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return row is not None

    def mark_delivered(self, idempotency_key: str) -> None:
        now = _now_iso()
        with self._connect() as connection:
            connection.execute(
                """UPDATE archive_monitor_outbox
                   SET delivery_status='delivered', delivered_at=?, updated_at=?, last_error=NULL
                   WHERE idempotency_key=?""",
                (now, now, idempotency_key),
            )

    def mark_failed(self, idempotency_key: str, error: str) -> None:
        now = _now_iso()
        with self._connect() as connection:
            connection.execute(
                """UPDATE archive_monitor_outbox
                   SET delivery_status='failed',
                       retry_count=retry_count+1,
                       last_error=?,
                       updated_at=?
                   WHERE idempotency_key=?""",
                (error.strip() or "unknown outbox error", now, idempotency_key),
            )

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {_OUTBOX_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()


def _event_exists(ledger: UnifiedLedger, idempotency_key: str) -> bool:
    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM monitor_ingestion_events WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
    return row is not None


def _get_monitor_ingestion_event(
    paths: ProjectPaths,
    *,
    event_id: str,
) -> MonitorIngestionEvent:
    events = {
        event.registration_event_id: event
        for event in list_monitor_ingestion_events(paths)
    }
    event = events.get(event_id)
    if event is None:
        raise ValueError(f"监控登记事件不存在：{event_id}")
    return event


def _claim_next_event(ledger: UnifiedLedger, *, worker_id: str) -> sqlite3.Row | None:
    now = _now_iso()
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT registration_event_id
               FROM monitor_ingestion_events
               WHERE status='pending'
                  OR (status='failed' AND next_retry_at IS NOT NULL AND next_retry_at<=?)
                  OR (status='processing' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?)
               ORDER BY created_at
               LIMIT 1""",
            (now, now),
        ).fetchone()
        if row is None:
            return None
        event_id = str(row["registration_event_id"])
        lease_expires_at = _shift_seconds(now, 60)
        updated = connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='processing',
                   lease_owner=?,
                   lease_expires_at=?,
                   heartbeat_at=?,
                   updated_at=?,
                   last_error=CASE WHEN status='pending' THEN NULL ELSE last_error END
               WHERE registration_event_id=?
                 AND (
                    status='pending'
                    OR (status='failed' AND next_retry_at IS NOT NULL AND next_retry_at<=?)
                    OR (status='processing' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?)
                 )""",
            (worker_id, lease_expires_at, now, now, event_id, now, now),
        )
        if updated.rowcount != 1:
            return None
        return connection.execute(
            "SELECT * FROM monitor_ingestion_events WHERE registration_event_id=?",
            (event_id,),
        ).fetchone()


def _mark_event_completed(
    ledger: UnifiedLedger,
    *,
    event_id: str,
    product_id: str,
    document_version_id: str,
    resolution_action: str | None = None,
    resolution_payload_json: str | None = None,
) -> None:
    now = _now_iso()
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='completed',
                   product_id=?,
                   document_version_id=?,
                   completed_at=?,
                   updated_at=?,
                   lease_owner=NULL,
                   lease_expires_at=NULL,
                   heartbeat_at=?,
                   last_error=NULL,
                   last_error_at=NULL,
                   next_retry_at=NULL,
                   identity_conflict_reason=NULL,
                   candidate_product_ids_json='[]',
                   resolution_action=COALESCE(?, resolution_action),
                   resolution_payload_json=COALESCE(?, resolution_payload_json)
               WHERE registration_event_id=?""",
            (
                product_id,
                document_version_id,
                now,
                now,
                now,
                resolution_action,
                resolution_payload_json,
                event_id,
            ),
        )


def _mark_event_identity_conflict(
    ledger: UnifiedLedger,
    *,
    event_id: str,
    reason: str,
    candidate_product_ids: tuple[str, ...],
) -> None:
    now = _now_iso()
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='identity_conflict',
                   identity_conflict_reason=?,
                   candidate_product_ids_json=?,
                   updated_at=?,
                   lease_owner=NULL,
                   lease_expires_at=NULL,
                   heartbeat_at=?,
                   last_error=NULL,
                   last_error_at=NULL,
                   next_retry_at=NULL
               WHERE registration_event_id=?""",
            (
                reason.strip() or "identity_conflict",
                json.dumps(list(candidate_product_ids), ensure_ascii=False, sort_keys=True),
                now,
                now,
                event_id,
            ),
        )


def _mark_event_retry(ledger: UnifiedLedger, *, event_id: str, error: str) -> None:
    now = _now_iso()
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT retry_count
               FROM monitor_ingestion_events
               WHERE registration_event_id=?""",
            (event_id,),
        ).fetchone()
        if row is None:
            return
        retry_count = int(row["retry_count"]) + 1
        wait_seconds = _RETRY_WAIT_SECONDS[min(retry_count - 1, len(_RETRY_WAIT_SECONDS) - 1)]
        next_retry = None if retry_count >= _MAX_RETRY_COUNT else _shift_seconds(now, wait_seconds)
        connection.execute(
            """UPDATE monitor_ingestion_events
               SET status='failed',
                   retry_count=?,
                   next_retry_at=?,
                   last_error=?,
                   last_error_at=?,
                   updated_at=?,
                   lease_owner=NULL,
                   lease_expires_at=NULL,
                   heartbeat_at=?,
                   identity_conflict_reason=NULL,
                   candidate_product_ids_json='[]'
               WHERE registration_event_id=?""",
            (
                retry_count,
                next_retry,
                error.strip() or "unknown ingestion error",
                now,
                now,
                now,
                event_id,
            ),
        )


def _build_registration_payload(
    paths: ProjectPaths,
    *,
    pdf_path: Path,
    repository_id: str,
    archive_kind: str,
    caller_pdf_hash: str | None = None,
    caller_page_count: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, object]:
    archive_root = (paths.completed_archives / "合并完成").resolve()
    source = Path(pdf_path).resolve()
    if archive_kind != "merged":
        raise ValueError("当前仅支持合并完成归档登记。")
    if not source.is_file() or source.suffix.casefold() != ".pdf":
        raise ValueError("归档登记目标不是有效 PDF。")
    try:
        source.relative_to(archive_root)
    except ValueError as exc:
        raise ValueError("归档登记 PDF 必须位于已完成归档/合并完成目录内。") from exc

    file_size = source.stat().st_size
    pdf_hash = _sha256_path(source)
    page_count = _read_pdf_page_count(source)
    if caller_pdf_hash is not None and caller_pdf_hash.lower() != pdf_hash:
        raise ValueError("调用方 PDF 哈希与后端复核不一致。")
    if caller_page_count is not None and int(caller_page_count) != page_count:
        raise ValueError("调用方 PDF 页数与后端复核不一致。")

    normalized = normalize_product_name(source.name)
    relative_path = source.relative_to(paths.completed_archives.resolve()).as_posix()
    batch_name = source.parent.name
    source_archive_id = _stable_id("SRCARCH", repository_id, archive_kind, relative_path.casefold())
    source_product_id = _stable_id(
        "SRCPROD",
        repository_id,
        archive_kind,
        normalized.normalized_name.casefold(),
    )
    resolved_key = idempotency_key or _stable_id(
        "IDEMP",
        repository_id,
        archive_kind,
        relative_path.casefold(),
        pdf_hash,
    )
    payload_body = {
        "repository_id": repository_id,
        "archive_kind": archive_kind,
        "batch_name": batch_name,
        "stamp_name": None,
        "source_archive_id": source_archive_id,
        "source_product_id": source_product_id,
        "file_name": source.name,
        "display_name": normalized.display_name,
        "normalized_name": normalized.normalized_name,
        "product_code": normalized.product_code,
        "file_path": str(source),
        "relative_path": relative_path,
        "pdf_hash": pdf_hash,
        "page_count": page_count,
        "file_size": file_size,
    }
    payload_json = _canonical_json(payload_body).decode("utf-8")
    request_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    return {
        **payload_body,
        "payload_json": payload_json,
        "request_content_sha256": request_hash,
        "idempotency_key": resolved_key,
    }


def _resolve_automatic_identity(
    ledger: UnifiedLedger,
    event_row: sqlite3.Row,
) -> dict[str, object]:
    product_code = None if event_row["product_code"] is None else str(event_row["product_code"])
    display_name = str(event_row["display_name"])
    normalized_name = str(event_row["normalized_name"])
    base_name = _business_name_without_code(display_name, product_code=product_code)

    with ledger.connect() as connection:
        candidates = connection.execute(
            """SELECT p.product_id, p.display_name, p.normalized_name, p.product_code
            FROM products p
            ORDER BY p.updated_at, p.product_id"""
        ).fetchall()

    matched_by_code = [
        row for row in candidates if product_code and str(row["product_code"] or "") == product_code
    ]
    if len(matched_by_code) == 1:
        target = matched_by_code[0]
        result = _register_document_to_product(
            ledger,
            event_row=event_row,
            target_product_id=str(target["product_id"]),
            display_name=_display_name_without_code(display_name, product_code=product_code),
            normalized_name=_normalized_name_without_code(
                normalized_name,
                product_code=product_code,
            ),
            product_code=product_code,
            change_reason="rename_by_product_code",
        )
        return {
            "status": "completed",
            "product_id": result.product_id,
            "document_version_id": result.document_version_id,
        }
    if len(matched_by_code) > 1:
        return {
            "status": "identity_conflict",
            "reason": "同一产品编号对应多个现有产品，无法自动判断。",
            "candidate_product_ids": tuple(str(row["product_id"]) for row in matched_by_code),
        }
    if product_code:
        result = _register_document_to_product(ledger, event_row=event_row)
        return {
            "status": "completed",
            "product_id": result.product_id,
            "document_version_id": result.document_version_id,
        }

    matched_by_name = [
        row
        for row in candidates
        if _business_name_without_code(
            str(row["display_name"]),
            product_code=None if row["product_code"] is None else str(row["product_code"]),
        )
        == base_name
    ]
    if len(matched_by_name) == 1:
        target = matched_by_name[0]
        result = _register_document_to_product(
            ledger,
            event_row=event_row,
            target_product_id=str(target["product_id"]),
            display_name=display_name,
            normalized_name=normalized_name,
            product_code=product_code,
            change_reason="matched_by_normalized_name",
        )
        return {
            "status": "completed",
            "product_id": result.product_id,
            "document_version_id": result.document_version_id,
        }
    if len(matched_by_name) > 1:
        return {
            "status": "identity_conflict",
            "reason": "同名产品存在多个候选，需人工处理。",
            "candidate_product_ids": tuple(str(row["product_id"]) for row in matched_by_name),
        }

    result = _register_document_to_product(ledger, event_row=event_row)
    return {
        "status": "completed",
        "product_id": result.product_id,
        "document_version_id": result.document_version_id,
    }


def _register_document_to_product(
    ledger: UnifiedLedger,
    *,
    event_row: sqlite3.Row,
    target_product_id: str | None = None,
    display_name: str | None = None,
    normalized_name: str | None = None,
    product_code: str | None = None,
    change_reason: str = "identity_resolution",
):
    resolved_product_code = (
        product_code
        if product_code is not None
        else None if event_row["product_code"] is None else str(event_row["product_code"])
    )
    resolved_display_name = (
        display_name
        if display_name is not None
        else _display_name_without_code(
            str(event_row["display_name"]),
            product_code=resolved_product_code,
        )
    )
    resolved_normalized_name = (
        normalized_name
        if normalized_name is not None
        else _normalized_name_without_code(
            str(event_row["normalized_name"]),
            product_code=resolved_product_code,
        )
    )
    registration = ledger.register_archived_document(
        repository_id=str(event_row["repository_id"]),
        batch_name=str(event_row["batch_name"]),
        archive_kind=str(event_row["archive_kind"]),
        file_name=str(event_row["file_name"]),
        display_name=resolved_display_name,
        normalized_name=resolved_normalized_name,
        product_code=resolved_product_code,
        file_path=str(event_row["file_path"]),
        relative_path=str(event_row["relative_path"]),
        sha256=str(event_row["pdf_hash"]),
        file_size=int(event_row["file_size"]),
        page_count=int(event_row["page_count"]),
        stamp_name=None if event_row["stamp_name"] is None else str(event_row["stamp_name"]),
        document_role="monitor_source",
    )
    if target_product_id is None:
        return registration.product_bag
    current_product_id = ledger.find_product_id_by_document_version(registration.document_version_id)
    if current_product_id == target_product_id:
        return ledger.rebind_document_version_to_product(
            registration.document_version_id,
            target_product_id,
            display_name=resolved_display_name,
            normalized_name=resolved_normalized_name,
            product_code=resolved_product_code,
            change_reason=change_reason,
        )
    return ledger.rebind_document_version_to_product(
        registration.document_version_id,
        target_product_id,
        display_name=resolved_display_name,
        normalized_name=resolved_normalized_name,
        product_code=resolved_product_code,
        change_reason=change_reason,
    )


def _resolve_identity_to_existing_product(
    ledger: UnifiedLedger,
    *,
    event_id: str,
    target_product_id: str,
) -> MonitorIdentityResolutionResult:
    with ledger.connect() as connection:
        event_row = connection.execute(
            "SELECT * FROM monitor_ingestion_events WHERE registration_event_id=?",
            (event_id,),
        ).fetchone()
    assert event_row is not None
    product = _register_document_to_product(
        ledger,
        event_row=event_row,
        target_product_id=target_product_id,
        display_name=str(event_row["display_name"]),
        normalized_name=str(event_row["normalized_name"]),
        product_code=None if event_row["product_code"] is None else str(event_row["product_code"]),
        change_reason="bind_existing_product",
    )
    _mark_event_completed(
        ledger,
        event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        resolution_action="bind_existing_product",
        resolution_payload_json=json.dumps(
            {"target_product_id": target_product_id},
            ensure_ascii=False,
            sort_keys=True,
        ),
    )
    return MonitorIdentityResolutionResult(
        registration_event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        status="completed",
    )


def _resolve_identity_create_new_product(
    ledger: UnifiedLedger,
    *,
    event_id: str,
) -> MonitorIdentityResolutionResult:
    with ledger.connect() as connection:
        event_row = connection.execute(
            "SELECT * FROM monitor_ingestion_events WHERE registration_event_id=?",
            (event_id,),
        ).fetchone()
    assert event_row is not None
    product = _register_document_to_product(ledger, event_row=event_row)
    _mark_event_completed(
        ledger,
        event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        resolution_action="create_new_product",
        resolution_payload_json=json.dumps(
            {"created_product_id": product.product_id},
            ensure_ascii=False,
            sort_keys=True,
        ),
    )
    return MonitorIdentityResolutionResult(
        registration_event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        status="completed",
    )


def _resolve_identity_cancel_wrong_merge(
    ledger: UnifiedLedger,
    *,
    event_id: str,
) -> MonitorIdentityResolutionResult:
    with ledger.connect() as connection:
        event_row = connection.execute(
            "SELECT * FROM monitor_ingestion_events WHERE registration_event_id=?",
            (event_id,),
        ).fetchone()
        if event_row is None:
            raise ValueError(f"监控登记事件不存在：{event_id}")
        document_version_id = None if event_row["document_version_id"] is None else str(event_row["document_version_id"])
        if not document_version_id:
            raise ValueError("当前事件还没有可拆分的文档版本。")
    product = ledger.register_product_bag_for_document_version(document_version_id)
    product = ledger.rebind_document_version_to_product(
        document_version_id,
        product.product_id,
        display_name=_display_name_without_code(
            str(event_row["display_name"]),
            product_code=None if event_row["product_code"] is None else str(event_row["product_code"]),
        ),
        normalized_name=_normalized_name_without_code(
            str(event_row["normalized_name"]),
            product_code=None if event_row["product_code"] is None else str(event_row["product_code"]),
        ),
        product_code=None if event_row["product_code"] is None else str(event_row["product_code"]),
        change_reason="cancel_wrong_merge",
    )
    _mark_event_completed(
        ledger,
        event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        resolution_action="cancel_wrong_merge",
        resolution_payload_json=json.dumps(
            {"restored_product_id": product.product_id},
            ensure_ascii=False,
            sort_keys=True,
        ),
    )
    return MonitorIdentityResolutionResult(
        registration_event_id=event_id,
        product_id=product.product_id,
        document_version_id=product.document_version_id,
        status="completed",
    )


def _business_name_without_code(name: str, *, product_code: str | None) -> str:
    cleaned = " ".join(name.split())
    if product_code and cleaned.startswith(product_code):
        return cleaned[len(product_code):].strip()
    return cleaned


def _display_name_without_code(name: str, *, product_code: str | None) -> str:
    business = _business_name_without_code(name, product_code=product_code)
    return business or name


def _normalized_name_without_code(name: str, *, product_code: str | None) -> str:
    business = _business_name_without_code(name, product_code=product_code)
    return business or name


def _read_pdf_page_count(path: Path) -> int:
    try:
        reader = PdfReader(path)
    except PdfReadError as exc:
        raise ValueError(f"无法读取 PDF：{path.name}") from exc
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError(f"PDF 需要密码，不能登记：{path.name}")
    page_count = len(reader.pages)
    if page_count <= 0:
        raise ValueError(f"PDF 没有可登记页面：{path.name}")
    return page_count


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _shift_seconds(base: str, seconds: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.fromisoformat(base) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
