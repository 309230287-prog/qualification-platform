from pathlib import Path

from app.services.process_status_service import ProcessStatusService


def test_process_status_service_tracks_real_counts_and_writes_detailed_log(tmp_path: Path) -> None:
    service = ProcessStatusService()

    started = service.start(tmp_path, operation="run", mode="merged")
    service.report("stamp", completed=0, total=2, current_file="产品A.pdf", message="正在盖章")
    running = service.snapshot()
    service.report("stamp", completed=1, total=2, current_file="产品A.pdf", message="已盖章")
    service.report("archive", completed=1, total=1, current_file="", message="归档完成")
    finished = service.finish("处理完成")

    assert started.running is True
    assert running.running is True
    assert running.completed == 0
    assert running.total == 2
    assert running.current_file == "产品A.pdf"
    assert running.percent == 0
    assert finished.running is False
    assert finished.percent == 100
    assert finished.log_path is not None
    assert finished.log_path.parent == tmp_path / "系统数据" / "logs"
    log_text = finished.log_path.read_text(encoding="utf-8")
    assert "正在盖章" in log_text
    assert "归档完成" in log_text
    assert "处理完成" in log_text


def test_process_status_service_ignores_stale_task_updates(tmp_path: Path) -> None:
    service = ProcessStatusService()

    first = service.start(tmp_path, operation="archive_merged", mode="merged")
    service.finish("第一项完成", task_id=first.task_id)
    second = service.start(tmp_path, operation="run", mode="merged")

    stale_finish = service.finish("旧任务迟到完成", task_id=first.task_id)
    stale_fail = service.fail("旧任务迟到失败", task_id=first.task_id)

    assert stale_finish.running is True
    assert stale_fail.running is True
    assert service.snapshot().task_id == second.task_id
    assert service.snapshot().operation == "run"
