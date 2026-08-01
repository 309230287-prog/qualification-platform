from __future__ import annotations

from pathlib import Path

from app.services.monitor_ocr.executor import (
    MonitorOcrExecutionConfig,
    MonitorOcrPageTask,
    run_monitor_ocr_page_tasks,
)


def test_execution_config_defaults_to_single_worker() -> None:
    config = MonitorOcrExecutionConfig.from_resources(cpu_count=16, available_memory_gb=32.0)

    assert config.max_workers == 1
    assert config.memory_budget_gb == 3.5


def test_executor_stops_dispatching_new_pages_after_cancel(
    tmp_path: Path,
) -> None:
    started: list[int] = []
    progress: list[int] = []
    cancel_requested = {"value": False}

    def processor(task: MonitorOcrPageTask) -> dict[str, object]:
        started.append(task.page_number)
        return {"page_number": task.page_number, "status": "passed"}

    def should_cancel() -> bool:
        return cancel_requested["value"]

    def progress_callback(result: dict[str, object], completed: int, total: int) -> None:
        progress.append(completed)
        cancel_requested["value"] = True

    results = run_monitor_ocr_page_tasks(
        tasks=(
            MonitorOcrPageTask(page_number=1),
            MonitorOcrPageTask(page_number=2),
            MonitorOcrPageTask(page_number=3),
        ),
        output_dir=tmp_path,
        processor=processor,
        config=MonitorOcrExecutionConfig(max_workers=1, memory_budget_gb=3.5),
        should_cancel=should_cancel,
        progress_callback=progress_callback,
    )

    assert [result["page_number"] for result in results] == [1]
    assert started == [1]
    assert progress == [1]
