from pathlib import Path

import httpx
import pytest

import app.api.sync as sync_api
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.repository_config_store import save_repository_config
from app.services.sync_state_service import (
    ArchiveKind,
    SyncTarget,
    create_archive_sync_record,
    enqueue_sync_tasks,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(sync_api, "local_settings_store", lambda: store)
    archive = paths.completed_archives / "合并完成" / "20260720_批次"
    archive.mkdir(parents=True)
    (archive / "产品A.pdf").write_bytes(b"pdf")
    lan = tmp_path / "lan"
    lan.mkdir()
    save_repository_config(
        paths,
        {
            "schema_version": 1,
            "config_version": 1,
            "lan": {"enabled": True, "display_name": "局域网资料库", "archive_root": str(lan)},
            "wecom": {
                "enabled": False,
                "display_name": "企业微信微盘",
                "archive_root": None,
                "source_root": None,
            },
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )
    record = create_archive_sync_record(
        paths,
        archive_kind=ArchiveKind.MERGED,
        batch_name="20260720_批次",
        archive_directory=archive,
        selected_targets=(SyncTarget.LAN,),
    )
    task = enqueue_sync_tasks(paths, record)[0]
    return paths, lan, task


@pytest.mark.anyio
async def test_sync_api_lists_and_retries_pending_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, task = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get("/api/sync/tasks")
        retried = await client.post(f"/api/sync/tasks/{task.sync_id}/retry")
        after = await client.get("/api/sync/tasks")

    assert before.status_code == 200
    assert before.json()["tasks"][0]["status"] == "pending"
    assert retried.status_code == 200
    assert retried.json()["status"] == "uploaded"
    assert after.json()["tasks"][0]["bytes_completed"] == 3
    assert (lan / "合并完成" / "20260720_批次" / "产品A.pdf").is_file()


@pytest.mark.anyio
async def test_sync_api_retry_all_does_not_repeat_uploaded_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, _lan, task = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post("/api/sync/retry")
        second = await client.post("/api/sync/retry")

    assert first.status_code == 200
    assert first.json()["uploaded"] == 1
    assert second.status_code == 200
    assert second.json()["uploaded"] == 1
    assert second.json()["failed"] == 0


@pytest.mark.anyio
async def test_sync_retry_api_records_request_and_result_in_operation_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _lan, task = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(f"/api/sync/tasks/{task.sync_id}/retry")

    assert response.status_code == 200
    log_text = (paths.system_data / "logs" / "operation.log").read_text(
        encoding="utf-8"
    )
    assert "重试资料库同步" in log_text
    assert f"sync_id={task.sync_id}" in log_text
    assert "status=uploaded" in log_text
