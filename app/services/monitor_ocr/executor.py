from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MonitorOcrExecutionConfig:
    max_workers: int
    memory_budget_gb: float = 3.5

    @classmethod
    def from_resources(
        cls,
        *,
        cpu_count: int,
        available_memory_gb: float,
        memory_budget_gb: float = 3.5,
    ) -> MonitorOcrExecutionConfig:
        del cpu_count, available_memory_gb
        return cls(max_workers=1, memory_budget_gb=memory_budget_gb)


@dataclass(frozen=True)
class MonitorOcrPageTask:
    page_number: int


def run_monitor_ocr_page_tasks(
    *,
    tasks: tuple[MonitorOcrPageTask, ...],
    output_dir: str | Path,
    processor: Any,
    config: MonitorOcrExecutionConfig,
    should_cancel: Any | None = None,
    progress_callback: Any | None = None,
) -> tuple[dict[str, object], ...]:
    if config.max_workers != 1:
        raise ValueError("里程碑A监控OCR执行器当前只允许单模型单实例运行。")

    cancel_check = should_cancel or (lambda: False)
    resolved_output = Path(output_dir).expanduser().resolve()
    pages_dir = resolved_output / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, object]] = []
    total = len(tasks)
    for task in tasks:
        if cancel_check():
            break
        # 单页失败不崩溃批次：记录错误结果并继续
        try:
            result = dict(processor(task))
        except Exception as exc:  # noqa: BLE001 - 单页OCR失败不应中断整个批次
            result = {
                "page_number": int(task.get("page_number", 0)),
                "error": str(exc)[:300],
                "status": "failed",
            }
        results.append(result)
        _write_json_atomic(
            pages_dir / f"{len(results):06d}.json",
            result,
        )
        if progress_callback is not None:
            progress_callback(result, len(results), total)

    _write_json_atomic(
        resolved_output / "summary.json",
        {
            "total": total,
            "completed": len(results),
            "cancelled": len(results) < total,
            "max_workers": config.max_workers,
        },
    )
    return tuple(results)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
