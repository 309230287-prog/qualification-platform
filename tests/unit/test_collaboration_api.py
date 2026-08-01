from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

import app.api.collaboration as collaboration_api
from app.core.admin_security import SharedAdminConfigStore
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.repository_config_store import load_repository_config, save_repository_config


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _repository(root: Path) -> Path:
    for name in ("合并完成", "已盖章的", "数据库", "系统配置"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "数据库" / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "batch_no": "20260720_001",
                "display_name": "测试资料库",
                "created_at": "2026-07-20T09:00:00+08:00",
                "app_version": "0.1.11",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "系统配置" / "repository-config.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "config_version": 1,
                "mode": "standalone",
                "lan": {"enabled": False},
                "wecom": {"enabled": False},
                "default_upload_targets": [],
                "default_read_scope": "local",
                "sync_policy": {"mode": "auto", "retry_failed": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ProjectPaths, Path, Path]:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(collaboration_api, "local_settings_store", lambda: store)
    collaboration_api.reset_runtime_state_for_tests()
    return paths, _repository(tmp_path / "lan"), _repository(tmp_path / "wecom")


@pytest.mark.anyio
async def test_admin_can_bootstrap_unlock_save_and_publish_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    payload = {
        "lan": {
            "enabled": True,
            "display_name": "局域网资料库",
            "archive_root": str(lan),
            "source_root": None,
        },
        "wecom": {
            "enabled": True,
            "display_name": "企业微信微盘",
            "archive_root": str(wecom),
            "source_root": str(wecom / "源文件"),
        },
        "default_upload_targets": ["lan", "wecom"],
        "default_read_scope": "all_remote",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }
    (wecom / "源文件").mkdir()

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get("/api/collaboration/status")
        bootstrap = await client.post(
            "/api/collaboration/admin/bootstrap",
            json={"password": "Manager#2026", "confirm_first_terminal": True},
        )
        saved = await client.put("/api/collaboration/config", json=payload)
        published = await client.post("/api/collaboration/config/publish")

    assert before.status_code == 200
    assert before.json()["admin_initialized"] is False
    assert bootstrap.status_code == 200
    assert bootstrap.json()["recovery_key"]
    assert saved.status_code == 200
    assert saved.json()["mode"] == "connected"
    assert published.status_code == 200
    assert set(published.json()["published_targets"]) == {"lan", "wecom"}
    assert (lan / "系统配置" / "repository-config.json").is_file()
    assert (wecom / "系统配置" / "repository-config.json").is_file()
    assert (lan / "系统配置" / "shared-admin.json").is_file()
    assert (paths.system_data / "config" / "repository-config.json").is_file()


@pytest.mark.anyio
async def test_admin_bootstrap_requires_explicit_first_terminal_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/collaboration/admin/bootstrap", json={"password": "Manager#2026"}
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "ADMIN_BOOTSTRAP_CONFIRMATION_REQUIRED"
    assert not (paths.system_data / "config" / "shared-admin.json").exists()


@pytest.mark.anyio
async def test_configuration_requires_unlocked_administrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/api/collaboration/admin/bootstrap",
            json={"password": "Manager#2026", "confirm_first_terminal": True},
        )
        await client.post("/api/collaboration/admin/lock")
        denied = await client.put(
            "/api/collaboration/config",
            json={
                "lan": {"enabled": True, "archive_root": str(lan)},
                "wecom": {"enabled": False},
                "default_upload_targets": ["lan"],
                "default_read_scope": "lan",
            },
        )
        unlocked = await client.post(
            "/api/collaboration/admin/unlock", json={"password": "Manager#2026"}
        )

    assert denied.status_code == 403
    assert unlocked.status_code == 200
    assert unlocked.json()["unlocked"] is True


@pytest.mark.anyio
async def test_connection_test_and_terminal_heartbeat_are_exposed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        tested = await client.post(
            "/api/collaboration/repositories/test",
            json={"repository_id": "lan", "archive_root": str(lan)},
        )
        heartbeat = await client.post(
            "/api/collaboration/heartbeat",
            json={"repository_id": "lan", "archive_root": str(lan)},
        )
        terminals = await client.get(
            "/api/collaboration/terminals", params={"archive_root": str(lan)}
        )

    assert tested.status_code == 200
    assert tested.json()["status"] == "normal"
    assert heartbeat.status_code == 200
    assert heartbeat.json()["written"] is True
    assert terminals.status_code == 200
    assert len(terminals.json()["terminals"]) == 1
    assert terminals.json()["terminals"][0]["terminal_id"].startswith("QP-")
    assert terminals.json()["terminals"][0]["is_current"] is True
    assert terminals.json()["terminals"][0]["online"] is True


@pytest.mark.anyio
async def test_terminal_list_always_contains_current_machine_in_standalone_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, _lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/collaboration/terminals")

    assert response.status_code == 200
    terminals = response.json()["terminals"]
    assert len(terminals) == 1
    assert terminals[0]["repository_id"] == "local"
    assert terminals[0]["is_current"] is True
    assert terminals[0]["online"] is True


@pytest.mark.anyio
async def test_terminal_list_marks_fresh_remote_online_and_stale_remote_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    save_repository_config(paths, _connected_payload(lan))
    status_dir = lan / "系统配置" / "终端状态"
    status_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    common = {
        "active_repository": "lan",
        "project_root": "D:/共享工作区",
        "platform_version": "0.1.11",
    }
    (status_dir / "QP-FRESH.json").write_text(
        json.dumps(
            {
                **common,
                "terminal_id": "QP-FRESH",
                "terminal_name": "新鲜终端",
                "timestamp": (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (status_dir / "QP-STALE.json").write_text(
        json.dumps(
            {
                **common,
                "terminal_id": "QP-STALE",
                "terminal_name": "离线终端",
                "timestamp": (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/collaboration/terminals")

    assert response.status_code == 200
    terminals = {item["terminal_id"]: item for item in response.json()["terminals"]}
    assert terminals["QP-FRESH"]["online"] is True
    assert terminals["QP-FRESH"]["is_current"] is False
    assert terminals["QP-STALE"]["online"] is False
    assert terminals["QP-STALE"]["is_current"] is False



@pytest.mark.anyio
async def test_remote_source_import_copies_into_local_workbench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _lan, wecom = _setup(tmp_path, monkeypatch)
    product = wecom / "源文件" / "白菜"
    product.mkdir(parents=True)
    (product / "营业执照.jpg").write_bytes(b"image")

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        source = await client.post(
            "/api/collaboration/import/source",
            json={
                "repository_id": "wecom",
                "archive_root": str(wecom),
                "source_root": str(wecom / "源文件"),
                "remote_directories": ["白菜"],
            },
        )

    assert source.status_code == 200
    assert source.json()["product_count"] == 1
    assert (paths.original_documents / "白菜" / "营业执照.jpg").is_file()


def _connected_payload(lan: Path, wecom: Path | None = None, *, version: int = 2) -> dict:
    wecom_enabled = wecom is not None
    return {
        "schema_version": 1,
        "config_version": version,
        "mode": "connected",
        "lan": {
            "enabled": True,
            "display_name": "局域网资料库",
            "archive_root": str(lan),
            "source_root": None,
        },
        "wecom": {
            "enabled": wecom_enabled,
            "display_name": "企业微信微盘",
            "archive_root": str(wecom) if wecom else None,
            "source_root": str(wecom / "源文件") if wecom else None,
        },
        "default_upload_targets": ["lan", *( ["wecom"] if wecom_enabled else [])],
        "default_read_scope": "all_remote" if wecom_enabled else "lan",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }


@pytest.mark.anyio
async def test_active_repository_scope_obeys_current_repository_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    save_repository_config(paths, _connected_payload(lan))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        selected = await client.put(
            "/api/collaboration/scope", json={"repository_scope": "lan"}
        )
        disabled = await client.put(
            "/api/collaboration/scope", json={"repository_scope": "wecom"}
        )

    assert selected.status_code == 200
    assert selected.json()["active_repository"] == "lan"
    assert disabled.status_code == 409
    assert disabled.json()["error"]["code"] == "REPOSITORY_SCOPE_UNAVAILABLE"


@pytest.mark.anyio
async def test_standalone_mode_rejects_remote_repository_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, _lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.put(
            "/api/collaboration/scope", json={"repository_scope": "lan"}
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "REPOSITORY_SCOPE_UNAVAILABLE"


@pytest.mark.anyio
async def test_saving_repository_configuration_updates_local_active_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/api/collaboration/admin/bootstrap",
            json={"password": "Manager#2026", "confirm_first_terminal": True},
        )
        response = await client.put(
            "/api/collaboration/config", json=_connected_payload(lan)
        )
        status_response = await client.get("/api/collaboration/status")

    assert response.status_code == 200
    assert status_response.json()["mode"] == "connected"
    assert status_response.json()["active_repository"] == "lan"


@pytest.mark.anyio
async def test_terminal_pulls_newer_shared_configuration_and_admin_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    remote_config = _connected_payload(lan, version=7)
    (lan / "系统配置" / "repository-config.json").write_text(
        json.dumps(remote_config, ensure_ascii=False), encoding="utf-8"
    )
    remote_admin = lan / "系统配置" / "shared-admin.json"
    SharedAdminConfigStore(remote_admin).bootstrap("Manager#2026")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/collaboration/config/pull",
            json={"repository_id": "lan", "archive_root": str(lan)},
        )
        unlocked = await client.post(
            "/api/collaboration/admin/unlock", json={"password": "Manager#2026"}
        )
        duplicate_bootstrap = await client.post(
            "/api/collaboration/admin/bootstrap",
            json={"password": "Another#2026", "confirm_first_terminal": True},
        )

    assert response.status_code == 200
    assert response.json()["configuration_updated"] is True
    assert response.json()["administrator_imported"] is True
    assert response.json()["config_version"] == 7
    assert load_repository_config(paths).config_version == 7
    assert unlocked.status_code == 200
    assert duplicate_bootstrap.status_code == 409
    assert duplicate_bootstrap.json()["error"]["code"] == "ADMIN_ALREADY_INITIALIZED"
    settings = collaboration_api.local_settings_store().load()
    assert settings.active_repository == "lan"
    assert settings.admin_config_source == str(lan / "系统配置")


@pytest.mark.anyio
async def test_terminal_never_replaces_newer_local_configuration_with_older_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    save_repository_config(paths, _connected_payload(lan, version=9))
    older = _connected_payload(lan, version=4)
    (lan / "系统配置" / "repository-config.json").write_text(
        json.dumps(older, ensure_ascii=False), encoding="utf-8"
    )
    SharedAdminConfigStore(lan / "系统配置" / "shared-admin.json").bootstrap(
        "Manager#2026"
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/collaboration/config/pull",
            json={"repository_id": "lan", "archive_root": str(lan)},
        )

    assert response.status_code == 200
    assert response.json()["configuration_updated"] is False
    assert response.json()["config_version"] == 9
    assert load_repository_config(paths).config_version == 9


@pytest.mark.anyio
async def test_mounted_remote_merged_batch_uses_archive_import_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    batch = lan / "合并完成" / "20260720_测试批次"
    batch.mkdir(parents=True)
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with (batch / "白菜.pdf").open("wb") as handle:
        writer.write(handle)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/collaboration/import/merged-folder",
            json={
                "repository_id": "lan",
                "archive_root": str(lan),
                "selected_directory": str(batch),
            },
        )

    assert response.status_code == 200
    assert response.json()["source_type"] == "remote_archive_merged"
    assert response.json()["file_count"] == 1
    assert (paths.merged_documents / "白菜.pdf").is_file()


@pytest.mark.anyio
async def test_collaboration_mutations_write_traceable_redacted_operation_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, lan, _wecom = _setup(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        bootstrap = await client.post(
            "/api/collaboration/admin/bootstrap",
            json={"password": "Manager#2026", "confirm_first_terminal": True},
        )
        saved = await client.put(
            "/api/collaboration/config", json=_connected_payload(lan)
        )
        tested = await client.post(
            "/api/collaboration/repositories/test",
            json={"repository_id": "lan", "archive_root": str(lan)},
        )
        published = await client.post("/api/collaboration/config/publish")

    assert bootstrap.status_code == 200
    assert saved.status_code == 200
    assert tested.status_code == 200
    assert published.status_code == 200
    log_text = (paths.system_data / "logs" / "operation.log").read_text(
        encoding="utf-8"
    )
    assert "初始化协同管理员" in log_text
    assert "保存资料库配置" in log_text
    assert "测试资料库连接" in log_text
    assert "发布资料库配置" in log_text
    assert "repository=lan" in log_text
    assert "Manager#2026" not in log_text
    assert "QP-RECOVERY-" not in log_text
