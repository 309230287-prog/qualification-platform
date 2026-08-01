from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime


@dataclass(frozen=True)
class CatalogTaskStatus:
    task_id: str = ""
    running: bool = False
    state: str = "idle"
    stage: str = "等待开始"
    completed: int = 0
    total: int = 0
    percent: int = 0
    message: str = "当前没有运行中的索引任务。"
    started_at: str | None = None
    updated_at: str | None = None


class CatalogStatusService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, CatalogTaskStatus] = {}
        self._latest_task_id: str | None = None

    def start(self, task_id: str, total: int) -> CatalogTaskStatus:
        now = datetime.now().isoformat(timespec="seconds")
        status = CatalogTaskStatus(
            task_id=task_id,
            running=True,
            state="running",
            stage="扫描归档",
            total=max(total, 0),
            message="正在扫描归档目录。",
            started_at=now,
            updated_at=now,
        )
        with self._lock:
            self._tasks[task_id] = status
            self._latest_task_id = task_id
        return status

    def report(
        self,
        task_id: str,
        *,
        stage: str,
        completed: int,
        total: int,
        message: str,
    ) -> CatalogTaskStatus | None:
        with self._lock:
            current = self._tasks.get(task_id)
            if current is None:
                return None
            safe_total = max(total, 0)
            safe_completed = min(max(completed, 0), safe_total) if safe_total else 0
            percent = round((safe_completed / safe_total) * 100) if safe_total else 100
            updated = replace(
                current,
                stage=stage,
                completed=safe_completed,
                total=safe_total,
                percent=percent,
                message=message,
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._tasks[task_id] = updated
            return updated

    def finish(self, task_id: str, message: str) -> CatalogTaskStatus | None:
        with self._lock:
            current = self._tasks.get(task_id)
            if current is None:
                return None
            updated = replace(
                current,
                running=False,
                state="ready",
                stage="完成",
                completed=current.total,
                percent=100,
                message=message,
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._tasks[task_id] = updated
            return updated

    def fail(self, task_id: str, message: str) -> CatalogTaskStatus | None:
        with self._lock:
            current = self._tasks.get(task_id)
            if current is None:
                return None
            updated = replace(
                current,
                running=False,
                state="failed",
                stage="失败",
                message=message,
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._tasks[task_id] = updated
            return updated

    def get(self, task_id: str) -> CatalogTaskStatus | None:
        with self._lock:
            return self._tasks.get(task_id)

    def latest(self) -> CatalogTaskStatus | None:
        with self._lock:
            if self._latest_task_id is None:
                return None
            return self._tasks.get(self._latest_task_id)


catalog_status_service = CatalogStatusService()
