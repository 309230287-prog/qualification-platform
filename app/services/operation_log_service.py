from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path


class OperationLogService:
    """Append-only human-readable audit log for platform actions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def append(
        self,
        workspace_root: Path,
        *,
        action: str,
        outcome: str = "clicked",
        detail: str = "",
    ) -> Path:
        clean_action = self._clean(action)
        clean_outcome = self._clean(outcome)
        clean_detail = self._clean(detail)
        if not clean_action:
            raise ValueError("操作名称不能为空。")

        log_path = self.path_for(workspace_root)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        fields = [f"[{timestamp}]", f"[{clean_outcome or 'clicked'}]", clean_action]
        if clean_detail:
            fields.append(clean_detail)
        line = " ".join(fields)
        with self._lock, log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return log_path

    def read(self, workspace_root: Path) -> tuple[Path, str]:
        log_path = self.path_for(workspace_root)
        with self._lock:
            content = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
        return log_path, content

    @staticmethod
    def path_for(workspace_root: Path) -> Path:
        return Path(workspace_root) / "系统数据" / "logs" / "operation.log"

    @staticmethod
    def _clean(value: str) -> str:
        normalized = " ".join(
            str(value).replace("\r", "  ").replace("\n", "  ").split()
        )
        return _SENSITIVE_LOG_VALUE.sub(
            lambda match: f"{match.group(1)}=[敏感字段]",
            normalized,
        )


_SENSITIVE_LOG_VALUE = re.compile(
    r"(?i)(password|token|secret|recovery(?:[_ -]?key)?|密码|密钥|恢复码)"
    r"(\s*[=:：]\s*|\s+)([^;；,，\s]+)"
)


operation_log_service = OperationLogService()
