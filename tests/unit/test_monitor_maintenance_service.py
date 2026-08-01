import threading
from datetime import date
from pathlib import Path

import pytest

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.services import monitor_maintenance_service
from app.services.monitor_maintenance_service import (
    maintenance_loop,
    run_daily_maintenance,
    start_maintenance_thread,
)


def test_daily_maintenance_runs_once_per_day(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    calls: list[date] = []

    def cleanup(project_paths: ProjectPaths, *, today: date):
        assert project_paths == paths
        calls.append(today)
        return []

    first = run_daily_maintenance(
        paths,
        today=date(2026, 7, 18),
        cleanup_due=cleanup,
        process_running=lambda: False,
    )
    second = run_daily_maintenance(
        paths,
        today=date(2026, 7, 18),
        cleanup_due=cleanup,
        process_running=lambda: False,
    )

    assert first.state == "completed"
    assert second.state == "already_completed"
    assert calls == [date(2026, 7, 18)]


def test_daily_maintenance_skips_while_processing(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    calls: list[date] = []

    result = run_daily_maintenance(
        paths,
        today=date(2026, 7, 18),
        cleanup_due=lambda project_paths, *, today: calls.append(today),
        process_running=lambda: True,
    )

    assert result.state == "process_running"
    assert calls == []


def test_maintenance_loop_loads_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    config_path = tmp_path / "machine-settings.json"
    LocalSettingsStore(config_path).save_project_root(project_root)
    stop_event = threading.Event()
    calls: list[tuple[str, Path]] = []

    def recover_once(paths: ProjectPaths) -> None:
        calls.append(("recover", paths.root))

    def run_once(paths: ProjectPaths) -> None:
        calls.append(("maintenance", paths.root))
        stop_event.set()

    monkeypatch.setattr(
        monitor_maintenance_service,
        "recover_cancelled_ocr_rescans",
        recover_once,
        raising=False,
    )
    monkeypatch.setattr(monitor_maintenance_service, "run_daily_maintenance", run_once)

    maintenance_loop(config_path, stop_event=stop_event, interval_seconds=0)

    assert calls == [
        ("recover", project_root.resolve()),
        ("maintenance", project_root.resolve()),
    ]


def test_start_maintenance_thread_uses_daemon_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: dict[str, object] = {}

    class FakeThread:
        def __init__(self, **kwargs: object) -> None:
            created.update(kwargs)
            self.daemon = bool(kwargs.get("daemon"))

        def start(self) -> None:
            created["started"] = True

    monkeypatch.setattr(monitor_maintenance_service.threading, "Thread", FakeThread)

    thread = start_maintenance_thread(tmp_path / "machine-settings.json")

    assert thread.daemon is True
    assert created["name"] == "qualification-monitor-maintenance"
    assert created["started"] is True
