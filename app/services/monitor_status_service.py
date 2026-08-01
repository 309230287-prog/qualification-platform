from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime


@dataclass(frozen=True)
class MonitorTaskStatus:
    task_id: str = ""
    running: bool = False
    state: str = "idle"
    stage: str = "等待开始"
    completed: int = 0
    total: int = 0
    percent: int = 0
    message: str = "当前没有运行中的监控扫描任务。"
    started_at: str | None = None
    updated_at: str | None = None
    cancellable: bool = False


class MonitorStatusService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, MonitorTaskStatus] = {}
        self._latest_task_id: str | None = None
        self._task_workspaces: dict[str, str] = {}
        self._latest_by_workspace: dict[str, str] = {}
        self._cancel_requested: set[str] = set()

    def start(
        self,
        task_id: str,
        total: int,
        *,
        workspace_root: str | None = None,
        cancellable: bool = False,
    ) -> MonitorTaskStatus:
        now = datetime.now().isoformat(timespec="seconds")
        status = MonitorTaskStatus(
            task_id=task_id,
            running=True,
            state="running",
            stage="扫描归档",
            total=max(total, 0),
            message="正在扫描归档中的合并完成文件。",
            started_at=now,
            updated_at=now,
            cancellable=cancellable,
        )
        with self._lock:
            self._cancel_requested.discard(task_id)
            self._tasks[task_id] = status
            self._latest_task_id = task_id
            if workspace_root is not None:
                workspace_key = str(workspace_root)
                self._task_workspaces[task_id] = workspace_key
                self._latest_by_workspace[workspace_key] = task_id
        return status

    def try_start(
        self,
        task_id: str,
        total: int,
        *,
        workspace_root: str,
        cancellable: bool = False,
    ) -> MonitorTaskStatus | None:
        workspace_key = str(workspace_root)
        with self._lock:
            current_id = self._latest_by_workspace.get(workspace_key)
            current = self._tasks.get(current_id) if current_id is not None else None
            if current is not None and current.running:
                return None
            return self.start(
                task_id,
                total,
                workspace_root=workspace_key,
                cancellable=cancellable,
            )

    def report(
        self,
        task_id: str,
        *,
        stage: str,
        completed: int,
        total: int,
        message: str,
    ) -> MonitorTaskStatus | None:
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

    def finish(self, task_id: str, message: str) -> MonitorTaskStatus | None:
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
            self._cancel_requested.discard(task_id)
            return updated

    def fail(self, task_id: str, message: str) -> MonitorTaskStatus | None:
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
            self._cancel_requested.discard(task_id)
            return updated

    def request_cancel(self, task_id: str) -> MonitorTaskStatus | None:
        with self._lock:
            current = self._tasks.get(task_id)
            if current is None or not current.running or not current.cancellable:
                return None
            self._cancel_requested.add(task_id)
            updated = replace(
                current,
                stage="正在停止",
                message="已收到停止请求，当前文件处理完成后停止。",
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._tasks[task_id] = updated
            return updated

    def is_cancel_requested(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._cancel_requested

    def cancel(self, task_id: str, message: str) -> MonitorTaskStatus | None:
        with self._lock:
            current = self._tasks.get(task_id)
            if current is None:
                return None
            updated = replace(
                current,
                running=False,
                state="cancelled",
                stage="已停止",
                message=message,
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._tasks[task_id] = updated
            self._cancel_requested.discard(task_id)
            return updated

    def get(self, task_id: str) -> MonitorTaskStatus | None:
        with self._lock:
            return self._tasks.get(task_id)

    def latest(self, workspace_root: str | None = None) -> MonitorTaskStatus | None:
        with self._lock:
            task_id = (
                self._latest_by_workspace.get(str(workspace_root))
                if workspace_root is not None
                else self._latest_task_id
            )
            if task_id is None:
                return None
            return self._tasks.get(task_id)


monitor_status_service = MonitorStatusService()
