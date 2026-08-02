from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText
from app.services.monitor_incremental_processing_service import (
    _resync_certificate_type_confirmation_issues,
    activate_incremental_result,
    ensure_published_monitor_rule_version,
    prepare_incremental_document,
)
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.monitor_product_bag_ingestion_service import (
    ProductBagIngestionResult,
    ingest_completed_archives_as_product_bags,
)
from app.services.monitor_status_service import monitor_status_service
from app.services.official_ledger_query_service import save_formal_data_source_mode
from app.services.unified_ledger_service import UnifiedLedger


@dataclass(frozen=True)
class MonitorScanSnapshotResult:
    task_id: str
    total_items: int
    snapshot_count: int
    ingestion: ProductBagIngestionResult
    reused_existing_task: bool = False


@dataclass(frozen=True)
class MonitorScanTaskItem:
    task_item_id: str
    document_version_id: str | None
    attempt_count: int


@dataclass(frozen=True)
class MonitorScanTaskProgress:
    task_id: str
    task_status: str
    total_items: int
    completed_items: int
    failed_items: int
    skipped_items: int
    remaining_items: int
    percent: int
    stop_requested: bool
    current_item: str | None = None
    current_stage: str | None = None
    lease_owner: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None


def create_product_bag_scan_snapshot(
    paths: ProjectPaths,
    ledger: UnifiedLedger,
    *,
    repository_id: str = "local",
    mode: Literal["full", "incremental", "retry_failed"] = "full",
    product_ids: list[str] | None = None,
    terminal_id: str | None = None,
    operator_name: str | None = None,
    rule_version: str | None = None,
    ocr_version: str | None = None,
    app_version: str | None = None,
) -> MonitorScanSnapshotResult:
    ingestion = ingest_completed_archives_as_product_bags(
        paths, ledger, repository_id=repository_id
    )
    rows = ledger.fetch_current_product_archive_versions(repository_id=repository_id)
    if product_ids:
        selected = {str(product_id) for product_id in product_ids}
        rows = [row for row in rows if str(row["product_id"]) in selected]
    if mode == "retry_failed":
        rows = _filter_retry_failed_rows(ledger, rows)
    existing_task_id = _find_reusable_scan_task_id(
        ledger,
        repository_id=repository_id,
        mode=mode,
        rows=rows,
    )
    if existing_task_id is not None:
        return MonitorScanSnapshotResult(
            task_id=existing_task_id,
            total_items=len(rows),
            snapshot_count=len(rows),
            ingestion=ingestion,
            reused_existing_task=True,
        )
    task_id = ledger.create_monitor_task(
        task_type="full_rescan",
        scope_json=json.dumps(
            {
                "archive_kind": "merged",
                "repository_id": repository_id,
                "source": "completed_archives",
                "mode": mode,
            },
            ensure_ascii=False,
        ),
        repository_id=repository_id,
        terminal_id=terminal_id,
        operator_name=operator_name,
        total_items=len(rows),
        rule_version=rule_version,
        ocr_version=ocr_version,
        app_version=app_version,
    )
    for row in rows:
        ledger.add_monitor_task_snapshot(
            task_id,
            product_id=str(row["product_id"]),
            document_version_id=str(row["document_version_id"]),
            repository_id=str(row["repository_id"]),
            relative_path=str(row["relative_path"]),
            sha256=str(row["sha256"]),
            file_size=row["file_size"],
            page_count=row["page_count"],
        )
    return MonitorScanSnapshotResult(
        task_id=task_id,
        total_items=len(rows),
        snapshot_count=len(rows),
        ingestion=ingestion,
        reused_existing_task=False,
    )


def start_scan_task_item(
    ledger: UnifiedLedger,
    *,
    task_id: str,
    worker_id: str = "local-scan-worker",
) -> MonitorScanTaskItem | None:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        _mark_task_interrupted_if_lease_expired(connection, task_id)
        task = connection.execute(
            "SELECT task_status, stop_requested FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if task is None:
            raise ValueError(f"扫描任务不存在：{task_id}")
        if bool(task["stop_requested"]) or str(task["task_status"]) in {
            "stopped",
            "interrupted",
        }:
            return None
        item = connection.execute(
            """SELECT task_item_id, document_version_id, attempt_count
            FROM monitor_task_items
            WHERE task_id=? AND item_status='queued'
            ORDER BY created_at, task_item_id
            LIMIT 1""",
            (task_id,),
        ).fetchone()
        if item is None:
            _refresh_task_aggregates(connection, task_id)
            return None
        attempt_count = int(item["attempt_count"]) + 1
        now = _now_iso()
        lease_expires_at = _shift_seconds(now, 600)
        connection.execute(
            """UPDATE monitor_task_items
            SET item_status='processing', processing_stage='ocr',
                attempt_count=?, started_at=CURRENT_TIMESTAMP,
                completed_at=NULL, failure_code=NULL, failure_message=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_item_id=?""",
            (attempt_count, item["task_item_id"]),
        )
        connection.execute(
            """UPDATE monitor_task_snapshots
            SET snapshot_status='processing', failure_code=NULL,
                failure_message=NULL, updated_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND document_version_id=?""",
            (task_id, item["document_version_id"]),
        )
        connection.execute(
            """UPDATE monitor_tasks
            SET task_status='running', started_at=COALESCE(started_at, CURRENT_TIMESTAMP),
                current_item=?, current_stage='ocr',
                lease_owner=?, lease_expires_at=?, heartbeat_at=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_id=?""",
            (item["document_version_id"], worker_id, lease_expires_at, now, task_id),
        )
    return MonitorScanTaskItem(
        task_item_id=str(item["task_item_id"]),
        document_version_id=(
            None
            if item["document_version_id"] is None
            else str(item["document_version_id"])
        ),
        attempt_count=attempt_count,
    )


def complete_scan_task_item(
    ledger: UnifiedLedger,
    *,
    task_id: str,
    task_item_id: str,
    outcome: Literal["completed", "failed", "skipped"],
    failure_code: str | None = None,
    failure_message: str | None = None,
    duration_ms: int | None = None,
) -> MonitorScanTaskProgress:
    ledger.ensure_schema()
    if outcome not in {"completed", "failed", "skipped"}:
        raise ValueError(f"不支持的扫描结果：{outcome}")
    if outcome == "failed" and not failure_message:
        raise ValueError("扫描失败时必须记录具体失败原因。")
    with ledger.connect() as connection:
        item = connection.execute(
            """SELECT document_version_id, item_status
            FROM monitor_task_items
            WHERE task_id=? AND task_item_id=?""",
            (task_id, task_item_id),
        ).fetchone()
        if item is None:
            raise ValueError(f"扫描任务项不存在：{task_item_id}")
        if str(item["item_status"]) != "processing":
            raise ValueError("只有正在处理的任务项可以写入扫描结果。")
        connection.execute(
            """UPDATE monitor_task_items
            SET item_status=?, processing_stage=NULL, failure_code=?,
                failure_message=?, duration_ms=?, completed_at=CURRENT_TIMESTAMP,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_item_id=?""",
            (
                outcome,
                failure_code if outcome == "failed" else None,
                failure_message if outcome == "failed" else None,
                duration_ms,
                task_item_id,
            ),
        )
        connection.execute(
            """UPDATE monitor_task_snapshots
            SET snapshot_status=?, failure_code=?, failure_message=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND document_version_id=?""",
            (
                outcome,
                failure_code if outcome == "failed" else None,
                failure_message if outcome == "failed" else None,
                task_id,
                item["document_version_id"],
            ),
        )
        _refresh_task_aggregates(connection, task_id)
    return fetch_scan_task_progress(ledger, task_id=task_id)


def request_scan_task_stop(
    ledger: UnifiedLedger,
    *,
    task_id: str,
) -> MonitorScanTaskProgress:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        changed = connection.execute(
            """UPDATE monitor_tasks
            SET stop_requested=1, task_status='stopped', stopped_at=CURRENT_TIMESTAMP,
                current_stage='stopped', lease_owner=NULL, lease_expires_at=NULL,
                heartbeat_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND task_status NOT IN ('completed', 'completed_with_failures')""",
            (task_id,),
        ).rowcount
        if changed == 0 and connection.execute(
            "SELECT 1 FROM monitor_tasks WHERE task_id=?", (task_id,)
        ).fetchone() is None:
            raise ValueError(f"扫描任务不存在：{task_id}")
        _refresh_task_aggregates(connection, task_id, preserve_stopped=True)
    return fetch_scan_task_progress(ledger, task_id=task_id)


def resume_scan_task(
    ledger: UnifiedLedger,
    *,
    task_id: str,
) -> MonitorScanTaskProgress:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        _mark_task_interrupted_if_lease_expired(connection, task_id)
        task = connection.execute(
            "SELECT task_status FROM monitor_tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if task is None:
            raise ValueError(f"扫描任务不存在：{task_id}")
        if str(task["task_status"]) in {"completed", "completed_with_failures"}:
            raise ValueError("已完成的扫描任务不能恢复。")
        interrupted = connection.execute(
            """SELECT document_version_id FROM monitor_task_items
            WHERE task_id=? AND item_status='processing'""",
            (task_id,),
        ).fetchall()
        connection.execute(
            """UPDATE monitor_task_items
            SET item_status='queued', processing_stage=NULL, started_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND item_status='processing'""",
            (task_id,),
        )
        for row in interrupted:
            connection.execute(
                """UPDATE monitor_task_snapshots
                SET snapshot_status='queued', updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND document_version_id=?""",
                (task_id, row["document_version_id"]),
            )
        connection.execute(
            """UPDATE monitor_tasks
            SET stop_requested=0, task_status='running', stopped_at=NULL,
                current_item=NULL, current_stage='waiting', lease_owner=NULL,
                lease_expires_at=NULL, heartbeat_at=CURRENT_TIMESTAMP,
                updated_at=CURRENT_TIMESTAMP
            WHERE task_id=?""",
            (task_id,),
        )
        _refresh_task_aggregates(connection, task_id)
    return fetch_scan_task_progress(ledger, task_id=task_id)


def fetch_scan_task_progress(
    ledger: UnifiedLedger,
    *,
    task_id: str,
) -> MonitorScanTaskProgress:
    ledger.ensure_schema()
    with ledger.connect() as connection:
        _mark_task_interrupted_if_lease_expired(connection, task_id)
        task = connection.execute(
            """SELECT task_status, total_items, completed_items, failed_items,
                      skipped_items, stop_requested, current_item, current_stage,
                      lease_owner, lease_expires_at, heartbeat_at
            FROM monitor_tasks WHERE task_id=?""",
            (task_id,),
        ).fetchone()
        if task is None:
            raise ValueError(f"扫描任务不存在：{task_id}")
        remaining_items = int(
            connection.execute(
                """SELECT COUNT(*) FROM monitor_task_items
                WHERE task_id=? AND item_status IN ('queued', 'processing')""",
                (task_id,),
            ).fetchone()[0]
        )
    total = int(task["total_items"])
    finished = total - remaining_items
    percent = 100 if total == 0 else min(100, int(finished * 100 / total))
    return MonitorScanTaskProgress(
        task_id=task_id,
        task_status=str(task["task_status"]),
        total_items=total,
        completed_items=int(task["completed_items"]),
        failed_items=int(task["failed_items"]),
        skipped_items=int(task["skipped_items"]),
        remaining_items=remaining_items,
        percent=percent,
        stop_requested=bool(task["stop_requested"]),
        current_item=None if task["current_item"] is None else str(task["current_item"]),
        current_stage=None if task["current_stage"] is None else str(task["current_stage"]),
        lease_owner=None if task["lease_owner"] is None else str(task["lease_owner"]),
        lease_expires_at=(
            None if task["lease_expires_at"] is None else str(task["lease_expires_at"])
        ),
        heartbeat_at=None if task["heartbeat_at"] is None else str(task["heartbeat_at"]),
    )


def run_product_bag_scan_task(
    paths: ProjectPaths,
    ledger: UnifiedLedger,
    *,
    task_id: str,
    page_text_provider,
) -> MonitorScanTaskProgress:
    """Process the frozen task snapshot until complete or a stop is requested."""
    rule_version_id = ensure_published_monitor_rule_version(ledger)
    force_reprocess = _task_force_reprocess(ledger, task_id)
    initial_progress = fetch_scan_task_progress(ledger, task_id=task_id)
    monitor_status_service.report(
        task_id,
        stage="扫描产品档案袋",
        completed=0,
        total=initial_progress.total_items,
        message=f"扫描任务已就绪，共 {initial_progress.total_items} 份待处理。",
    )
    while True:
        item = start_scan_task_item(ledger, task_id=task_id)
        if item is None:
            progress = fetch_scan_task_progress(ledger, task_id=task_id)
            if progress.task_status == "completed":
                save_formal_data_source_mode(paths, "shadow_official")
            return progress
        try:
            snapshot = _task_snapshot_for_item(
                ledger,
                task_id=task_id,
                document_version_id=item.document_version_id,
            )
            source = _resolve_snapshot_source(paths, snapshot["relative_path"])
            if not source.is_file():
                raise _ScanItemFailure("SOURCE_MISSING", "扫描快照中的源文件已不存在。")
            if _sha256(source) != str(snapshot["sha256"]):
                raise _ScanItemFailure("SOURCE_CHANGED", "源文件在任务快照后发生变化。")
            document_id, file_size, page_count = _document_version_metadata(
                ledger,
                document_version_id=str(snapshot["document_version_id"]),
            )
            result = prepare_incremental_document(
                ledger,
                document_id=document_id,
                sha256=str(snapshot["sha256"]),
                file_size=file_size,
                page_count=page_count,
                rule_version_id=rule_version_id,
                page_text_provider=lambda: page_text_provider(source),
                operator="产品档案袋更新",
                reason="更新产品档案袋正式识别结果",
                force_reprocess=force_reprocess,
            )
            if result.reused:
                # 结果未变化不重新发布，但待确认事项须与当前分段一致：
                # 关闭已解决（如备案凭证页），保留仍待确认（如乱码页）
                _resync_certificate_type_confirmation_issues(
                    ledger,
                    product_id=result.product_id,
                    document_version_id=str(snapshot["document_version_id"]),
                    rule_version=rule_version_id,
                )
                complete_scan_task_item(
                    ledger,
                    task_id=task_id,
                    task_item_id=item.task_item_id,
                    outcome="skipped",
                )
                continue
            activate_incremental_result(
                ledger,
                processing_run_id=result.processing_run_id,
                operator="产品档案袋更新",
                reason="产品档案袋扫描结果已写入正式台账；缺失字段保留待确认状态",
            )
            complete_scan_task_item(
                ledger,
                task_id=task_id,
                task_item_id=item.task_item_id,
                outcome="completed",
            )
        except _ScanItemFailure as exc:
            complete_scan_task_item(
                ledger,
                task_id=task_id,
                task_item_id=item.task_item_id,
                outcome="failed",
                failure_code=exc.code,
                failure_message=str(exc),
            )
        except RuntimeError as exc:
            message = str(exc) or "扫描处理失败。"
            if message.startswith("OCR运行失败；"):
                complete_scan_task_item(
                    ledger,
                    task_id=task_id,
                    task_item_id=item.task_item_id,
                    outcome="failed",
                    failure_code="OCR_RUNTIME_FAILED",
                    failure_message=message,
                )
                continue
            if message.startswith("页面文字不完整；"):
                complete_scan_task_item(
                    ledger,
                    task_id=task_id,
                    task_item_id=item.task_item_id,
                    outcome="failed",
                    failure_code="PAGE_TEXT_INCOMPLETE",
                    failure_message=message,
                )
                continue
            complete_scan_task_item(
                ledger,
                task_id=task_id,
                task_item_id=item.task_item_id,
                outcome="failed",
                failure_code="SCAN_FAILED",
                failure_message=message,
            )
        except Exception as exc:
            complete_scan_task_item(
                ledger,
                task_id=task_id,
                task_item_id=item.task_item_id,
                outcome="failed",
                failure_code="SCAN_FAILED",
                failure_message=str(exc) or "扫描处理失败。",
            )
        finally:
            # 每处理完一份（成功/失败/跳过/异常）都更新界面进度
            progress = fetch_scan_task_progress(ledger, task_id=task_id)
            done = (
                progress.completed_items
                + progress.failed_items
                + progress.skipped_items
            )
            monitor_status_service.report(
                task_id,
                stage="扫描产品档案袋",
                completed=done,
                total=progress.total_items,
                message=(
                    f"已完成 {progress.completed_items} 份，"
                    f"失败 {progress.failed_items} 份，"
                    f"跳过 {progress.skipped_items} 份。"
                ),
            )


def _ocr_runtime_failure_message(page_texts: list[MonitorPageText]) -> str | None:
    failures: list[str] = []
    for page in page_texts:
        for evidence in page.evidences:
            if evidence.source_type not in {"ocr", "rapidocr"} or not evidence.error_message:
                continue
            failures.append(f"第{page.page_number}页：{evidence.error_message}")
    if not failures:
        return None
    return "OCR运行失败；" + "；".join(dict.fromkeys(failures))


class _ScanItemFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _document_version_metadata(
    ledger: UnifiedLedger,
    *,
    document_version_id: str,
) -> tuple[str, int | None, int | None]:
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT d.document_id, dv.file_size, dv.page_count
            FROM document_versions dv
            JOIN documents d ON d.document_id=dv.document_id
            WHERE dv.document_version_id=?""",
            (document_version_id,),
        ).fetchone()
    if row is None:
        raise _ScanItemFailure("DOCUMENT_VERSION_MISSING", "扫描文档版本不存在。")
    return (
        str(row["document_id"]),
        None if row["file_size"] is None else int(row["file_size"]),
        None if row["page_count"] is None else int(row["page_count"]),
    )


def _task_snapshot_for_item(
    ledger: UnifiedLedger,
    *,
    task_id: str,
    document_version_id: str | None,
):
    if document_version_id is None:
        raise _ScanItemFailure("SNAPSHOT_MISSING", "扫描任务项没有文件版本。")
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT document_version_id, relative_path, sha256
            FROM monitor_task_snapshots
            WHERE task_id=? AND document_version_id=?""",
            (task_id, document_version_id),
        ).fetchone()
    if row is None:
        raise _ScanItemFailure("SNAPSHOT_MISSING", "扫描任务项缺少不可变快照。")
    return row


def _task_rule_version(ledger: UnifiedLedger, task_id: str) -> str:
    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT rule_version FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"扫描任务不存在：{task_id}")
    return str(row["rule_version"] or "monitor-rules-current")


def _resolve_snapshot_source(paths: ProjectPaths, relative_path: str) -> Path:
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise _ScanItemFailure("SOURCE_PATH_INVALID", "扫描快照中的源文件路径无效。")
    source = (paths.completed_archives / relative).resolve()
    if not source.is_relative_to(paths.completed_archives.resolve()):
        raise _ScanItemFailure("SOURCE_PATH_INVALID", "扫描快照路径超出归档目录。")
    return source


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _refresh_task_aggregates(
    connection,
    task_id: str,
    *,
    preserve_stopped: bool = False,
) -> None:
    counts = {
        str(row["item_status"]): int(row["item_count"])
        for row in connection.execute(
            """SELECT item_status, COUNT(*) AS item_count
            FROM monitor_task_items WHERE task_id=? GROUP BY item_status""",
            (task_id,),
        ).fetchall()
    }
    remaining = counts.get("queued", 0) + counts.get("processing", 0)
    current = connection.execute(
        "SELECT task_status, stop_requested FROM monitor_tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    if current is None:
        raise ValueError(f"扫描任务不存在：{task_id}")
    processing_count = counts.get("processing", 0)
    clear_active_runtime = processing_count == 0
    if preserve_stopped or bool(current["stop_requested"]):
        task_status = "stopped"
        completed_at = None
        idle_stage = "stopped"
    elif remaining == 0:
        task_status = (
            "completed_with_failures" if counts.get("failed", 0) else "completed"
        )
        completed_at = "CURRENT_TIMESTAMP"
        idle_stage = "completed"
    else:
        task_status = "running"
        completed_at = None
        idle_stage = "waiting"
    connection.execute(
        f"""UPDATE monitor_tasks
        SET completed_items=?, failed_items=?, skipped_items=?, task_status=?,
            current_item=CASE WHEN ?=1 THEN NULL ELSE current_item END,
            current_stage=CASE WHEN ?=1 THEN ? ELSE current_stage END,
            lease_owner=CASE WHEN ?=1 THEN NULL ELSE lease_owner END,
            lease_expires_at=CASE WHEN ?=1 THEN NULL ELSE lease_expires_at END,
            heartbeat_at=CURRENT_TIMESTAMP,
            completed_at={completed_at or 'NULL'}, updated_at=CURRENT_TIMESTAMP
        WHERE task_id=?""",
        (
            counts.get("completed", 0),
            counts.get("failed", 0),
            counts.get("skipped", 0),
            task_status,
            1 if clear_active_runtime else 0,
            1 if clear_active_runtime else 0,
            idle_stage,
            1 if clear_active_runtime else 0,
            1 if clear_active_runtime else 0,
            task_id,
        ),
    )


def _mark_task_interrupted_if_lease_expired(connection, task_id: str) -> None:
    task = connection.execute(
        """SELECT task_status, lease_expires_at
        FROM monitor_tasks WHERE task_id=?""",
        (task_id,),
    ).fetchone()
    if task is None:
        return
    if str(task["task_status"]) != "running":
        return
    lease_expires_at = task["lease_expires_at"]
    if lease_expires_at is None:
        return
    try:
        expired = datetime.fromisoformat(str(lease_expires_at)) <= datetime.now()
    except ValueError:
        expired = False
    if not expired:
        return
    processing_count = int(
        connection.execute(
            """SELECT COUNT(*) FROM monitor_task_items
            WHERE task_id=? AND item_status='processing'""",
            (task_id,),
        ).fetchone()[0]
    )
    if processing_count <= 0:
        return
    # #6: 中断时把 processing 项重置为 queued，可被重新拾取（此前永久卡 processing）
    connection.execute(
        """UPDATE monitor_task_items
        SET item_status='queued', processing_stage=NULL, started_at=NULL
        WHERE task_id=? AND item_status='processing'""",
        (task_id,),
    )
    connection.execute(
        """UPDATE monitor_tasks
        SET task_status='interrupted',
            current_stage='interrupted',
            lease_owner=NULL,
            lease_expires_at=NULL,
            heartbeat_at=CURRENT_TIMESTAMP,
            updated_at=CURRENT_TIMESTAMP
        WHERE task_id=?""",
        (task_id,),
    )


def _find_reusable_scan_task_id(
    ledger: UnifiedLedger,
    *,
    repository_id: str,
    mode: str,
    rows: list[dict],
) -> str | None:
    current_snapshot = {
        (str(row["product_id"]), str(row["document_version_id"]), str(row["sha256"]))
        for row in rows
    }
    with ledger.connect() as connection:
        candidates = connection.execute(
            """SELECT task_id, scope_json, task_status, heartbeat_at, updated_at
            FROM monitor_tasks
            WHERE task_type='full_rescan'
              AND repository_id=?
              AND task_status IN ('queued', 'running')
            ORDER BY created_at DESC, task_id DESC""",
            (repository_id,),
        ).fetchall()
        overlapping_task_id: str | None = None
        for candidate in candidates:
            # 只复用心跳新鲜的任务：陈旧 running（如隔天的僵死任务）
            # 不再复用，避免"更新档案袋"复用一个永不推进的旧任务。
            if not _task_heartbeat_fresh(candidate):
                continue
            task_id = str(candidate["task_id"])
            scope = _parse_scope_json(candidate["scope_json"])
            candidate_mode = str(scope.get("mode") or "full")
            snapshots = connection.execute(
                """SELECT product_id, document_version_id, sha256
                FROM monitor_task_snapshots
                WHERE task_id=?""",
                (task_id,),
            ).fetchall()
            task_snapshot = {
                (
                    str(snapshot["product_id"]),
                    str(snapshot["document_version_id"]),
                    str(snapshot["sha256"]),
                )
                for snapshot in snapshots
            }
            if candidate_mode == mode and task_snapshot == current_snapshot:
                return task_id
            if overlapping_task_id is None and current_snapshot & task_snapshot:
                overlapping_task_id = task_id
        if overlapping_task_id is not None:
            return overlapping_task_id
    return None


def _task_heartbeat_fresh(row) -> bool:
    """任务心跳是否新鲜（10 分钟内）。陈旧 running 任务是僵死任务，不可复用。"""
    from datetime import datetime, timedelta

    heartbeat = row["heartbeat_at"] or row["updated_at"]
    if not heartbeat:
        return False
    try:
        parsed = datetime.fromisoformat(str(heartbeat).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        # 无时区按本地时间解析
        parsed = parsed.astimezone()
    now = datetime.now(parsed.tzinfo)
    return (now - parsed) <= timedelta(minutes=10)


def _filter_retry_failed_rows(ledger: UnifiedLedger, rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    document_version_ids = {str(row["document_version_id"]) for row in rows}
    placeholders = ", ".join("?" for _ in document_version_ids)
    with ledger.connect() as connection:
        failed = {
            str(row[0])
            for row in connection.execute(
                f"""SELECT DISTINCT document_version_id
                FROM monitor_task_items
                WHERE item_status='failed'
                  AND document_version_id IN ({placeholders})""",
                tuple(document_version_ids),
            ).fetchall()
        }
    return [row for row in rows if str(row["document_version_id"]) in failed]


def _task_force_reprocess(ledger: UnifiedLedger, task_id: str) -> bool:
    with ledger.connect() as connection:
        row = connection.execute(
            "SELECT scope_json FROM monitor_tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    if row is None:
        raise ValueError(f"扫描任务不存在：{task_id}")
    mode = str(_parse_scope_json(row["scope_json"]).get("mode") or "full")
    return mode != "incremental"


def _parse_scope_json(scope_json: object) -> dict:
    if scope_json is None:
        return {}
    try:
        parsed = json.loads(str(scope_json))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _shift_seconds(base: str, seconds: int) -> str:
    return (datetime.fromisoformat(base) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )
