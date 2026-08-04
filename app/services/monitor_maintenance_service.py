from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.services.isolation_cleanup_service import (
    IsolationCleanupResult,
    clear_isolations_due,
)
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_ingestion_service import (
    consume_monitor_archive_outbox,
    reconcile_monitor_archive_registrations,
)
from app.services.monitor_repository import MonitorRepository
from app.services.ocr_rescan_recovery_service import recover_cancelled_ocr_rescans
from app.services.operation_log_service import operation_log_service
from app.services.process_status_service import process_status_service

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MaintenanceResult:
    state: str
    maintenance_date: str
    cleared_count: int = 0


CleanupDue = Callable[..., list[IsolationCleanupResult]]


def run_daily_maintenance(
    paths: ProjectPaths,
    *,
    today: date | None = None,
    cleanup_due: CleanupDue = clear_isolations_due,
    process_running: Callable[[], bool] = lambda: process_status_service.snapshot().running,
) -> MaintenanceResult:
    effective_today = today or date.today()
    maintenance_date = effective_today.isoformat()
    if process_running():
        return MaintenanceResult("process_running", maintenance_date)

    database_path = monitor_database_path(paths)
    repository = MonitorRepository(database_path)
    repository.ensure_schema()
    with sqlite3.connect(database_path) as connection:
        row = connection.execute(
            "SELECT value FROM monitor_meta WHERE key = 'last_maintenance_date'"
        ).fetchone()
    if row and str(row[0]) >= maintenance_date:
        return MaintenanceResult("already_completed", maintenance_date)

    operation_log_service.append(
        paths.root,
        action="每日有效期维护",
        outcome="started",
        detail=f"date={maintenance_date}",
    )
    try:
        repository.refresh_expiry_statuses(today=effective_today)
        cleared = cleanup_due(paths, today=effective_today)
    except Exception as exc:
        operation_log_service.append(
            paths.root,
            action="每日有效期维护",
            outcome="failed",
            detail=str(exc),
        )
        raise

    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            INSERT INTO monitor_meta (key, value) VALUES ('last_maintenance_date', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (maintenance_date,),
        )
    operation_log_service.append(
        paths.root,
        action="每日有效期维护",
        outcome="success",
        detail=f"date={maintenance_date}; cleared={len(cleared)}",
    )
    return MaintenanceResult("completed", maintenance_date, len(cleared))


def maintenance_loop(
    machine_config_path: Path,
    *,
    stop_event: threading.Event | None = None,
    interval_seconds: float = 300,
) -> None:
    event = stop_event or threading.Event()
    store = LocalSettingsStore(machine_config_path)
    while not event.is_set():
        try:
            project_root = store.load_project_root()
            if project_root is not None and project_root.is_dir():
                paths = ProjectPaths(project_root)
                recover_cancelled_ocr_rescans(paths)
                reconcile_monitor_archive_registrations(paths)
                consume_monitor_archive_outbox(
                    paths,
                    worker_id="maintenance-loop",
                    max_events=20,
                )
                run_daily_maintenance(paths)
        except Exception as exc:
            # 维护循环失败不能静默：记录异常，循环继续，避免运维无从得知
            logger.error("监控维护循环异常: %s", exc, exc_info=True)
        event.wait(interval_seconds)


def start_maintenance_thread(machine_config_path: Path) -> threading.Thread:
    thread = threading.Thread(
        target=maintenance_loop,
        kwargs={"machine_config_path": machine_config_path},
        name="qualification-monitor-maintenance",
        daemon=True,
    )
    thread.start()
    return thread
