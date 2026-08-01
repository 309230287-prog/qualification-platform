from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import httpx
import pytest

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.repository_config_store import save_repository_config
from app.services.unified_ledger_service import UnifiedLedger, publish_versioned_snapshot


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _setup_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, status: str = "normal"):
    from app.api import catalog as catalog_api
    from app.api import monitor as monitor_api
    from app.api import workspace as workspace_api

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan = tmp_path / "lan"
    relative = Path("合并完成") / "批次A" / "白菜.pdf"
    pdf = lan / relative
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"remote-pdf")
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    source = tmp_path / "ledger.sqlite3"
    UnifiedLedger(source).ensure_schema()
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO repositories VALUES ('lan', '局域网资料库', 'lan', ?, ?)",
            ("2026-07-20", "2026-07-20"),
        )
        connection.execute(
            """INSERT INTO archive_batches VALUES (
                'batch-1', 'lan', '批次A', 'merged', NULL, ?, 1, ?
            )""",
            ("2026-07-20", "2026-07-20"),
        )
        connection.execute(
            """INSERT INTO documents VALUES (
                'DOC-1', 'batch-1', 'merged', NULL, '白菜.pdf', '白菜', '白菜', NULL,
                ?, ?, ?, 1, ?, ?
            )""",
            (relative.as_posix(), pdf.stat().st_size, digest, "2026-07-20", "2026-07-20"),
        )
        connection.execute(
            """INSERT INTO certificate_dates VALUES (
                'CERT-1', 'DOC-1', 0, '检测报告', '2026-07-01', '2027-07-01', ?,
                346, 'REPORT_ONE_YEAR', 1, '检测日期', '2026-07-01', 'ocr', 1, ?
            )""",
            (status, "2026-07-20"),
        )
    publish_versioned_snapshot(source, lan / "数据库", version="v1")
    save_repository_config(
        paths,
        {
            "lan": {"enabled": True, "display_name": "局域网资料库", "archive_root": str(lan)},
            "wecom": {"enabled": False, "display_name": "企业微信微盘"},
            "default_upload_targets": ["lan"],
            "default_read_scope": "lan",
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    return paths, pdf


@pytest.mark.anyio
async def test_connected_catalog_and_monitor_read_remote_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, _pdf = _setup_remote(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        search = await client.post(
            "/api/catalog/search", json={"source_type": "merged", "queries": ["白菜"]}
        )
        monitor = await client.get("/api/monitor/records")
    assert search.status_code == 200
    assert search.json()["repository_scope"] == "lan"
    assert search.json()["repository_names"] == ["局域网资料库"]
    assert search.json()["offline"] is False
    candidate = search.json()["results"][0]["candidates"][0]
    assert candidate["repository_ids"] == ["lan"]
    assert candidate["selectable"] is True
    assert monitor.status_code == 200
    assert monitor.json()["repository_scope"] == "lan"
    assert monitor.json()["items"][0]["display_name"] == "白菜"


@pytest.mark.anyio
async def test_connected_mode_blocks_local_pending_upload_and_expired_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _pdf = _setup_remote(tmp_path, monkeypatch, status="expired")
    local_pending = paths.completed_archives / "合并完成" / "本地批次" / "本地文件.pdf"
    local_pending.parent.mkdir(parents=True)
    local_pending.write_bytes(b"pending")
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        search = await client.post(
            "/api/catalog/search", json={"source_type": "merged", "queries": ["白菜"]}
        )
        blocked = await client.post(
            "/api/workspace/import/merged-files", json={"file_paths": [str(local_pending)]}
        )
    candidate = search.json()["results"][0]["candidates"][0]
    assert candidate["selectable"] is False
    assert candidate["status"] == "expired"
    assert blocked.status_code == 409
    assert "未在当前正式资料库发布" in blocked.json()["error"]["message"]
