from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4


class ProcessAlreadyRunningError(RuntimeError):
    """Raised when a second processing request starts while one is active."""


@dataclass(frozen=True)
class ProcessStatus:
    task_id: str = ""
    running: bool = False
    operation: str = "idle"
    mode: str = ""
    stage: str = "等待开始"
    completed: int = 0
    total: int = 0
    current_file: str = ""
    percent: int = 0
    message: str = "当前没有运行中的任务。"
    log_path: Path | None = None
    started_at: datetime | None = None
    updated_at: datetime | None = None


class ProcessStatusService:
    """Single-machine runtime progress and detailed log for one active workflow."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._status = ProcessStatus()

    def start(self, workspace_root: Path, *, operation: str, mode: str = "") -> ProcessStatus:
        with self._lock:
            if self._status.running:
                raise ProcessAlreadyRunningError("已有任务正在运行，请等待完成后再开始。")

            started_at = datetime.now()
            logs_dir = Path(workspace_root) / "系统数据" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / f"{started_at:%Y%m%d_%H%M%S_%f}_{operation}.log"
            self._status = ProcessStatus(
                task_id=uuid4().hex,
                running=True,
                operation=operation,
                mode=mode,
                stage="准备中",
                message="正在准备任务。",
                log_path=log_path,
                started_at=started_at,
                updated_at=started_at,
            )
            self._write_log(
                "START", f"operation={operation}; mode={mode or '-'}; workspace={workspace_root}"
            )
            return self._status

    def report(
        self,
        stage: str,
        *,
        completed: int,
        total: int,
        current_file: str,
        message: str,
        task_id: str | None = None,
    ) -> ProcessStatus:
        with self._lock:
            if not self._status.running or (
                task_id is not None and task_id != self._status.task_id
            ):
                return self._status
            lower, upper = self._stage_range(stage)
            safe_total = max(total, 0)
            safe_completed = min(max(completed, 0), safe_total) if safe_total else 0
            fraction = safe_completed / safe_total if safe_total else 0
            percent = lower + round((upper - lower) * fraction)
            self._status = replace(
                self._status,
                stage=stage,
                completed=safe_completed,
                total=safe_total,
                current_file=current_file,
                percent=percent,
                message=message,
                updated_at=datetime.now(),
            )
            log_message = (
                f"{message}; completed={safe_completed}; total={safe_total}; "
                f"current={current_file or '-'}"
            )
            self._write_log(stage.upper(), log_message)
            return self._status

    def finish(self, message: str, *, task_id: str | None = None) -> ProcessStatus:
        with self._lock:
            if not self._status.running or (
                task_id is not None and task_id != self._status.task_id
            ):
                return self._status
            self._status = replace(
                self._status,
                running=False,
                stage="完成",
                percent=100,
                message=message,
                updated_at=datetime.now(),
            )
            self._write_log("DONE", message)
            return self._status

    def fail(self, message: str, *, task_id: str | None = None) -> ProcessStatus:
        with self._lock:
            if not self._status.running or (
                task_id is not None and task_id != self._status.task_id
            ):
                return self._status
            self._status = replace(
                self._status,
                running=False,
                stage="失败",
                message=message,
                updated_at=datetime.now(),
            )
            self._write_log("FAILED", message)
            return self._status

    def snapshot(self) -> ProcessStatus:
        with self._lock:
            return self._status

    def _stage_range(self, stage: str) -> tuple[int, int]:
        if self._status.operation == "merge":
            return 0, 100
        if stage == "merge":
            return 0, 45
        if stage == "stamp":
            return (45, 90) if self._status.mode == "source" else (0, 90)
        if stage == "archive":
            return 90, 100
        return 0, 100

    def _write_log(self, level: str, message: str) -> None:
        log_path = self._status.log_path
        if log_path is None:
            return
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{timestamp}] [{level}] {message}\n")


process_status_service = ProcessStatusService()
