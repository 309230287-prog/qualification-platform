from pathlib import Path

import httpx
import pytest

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_initialize_workspace_persists_the_current_project_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "machine-config" / "settings.json"
    project_root = tmp_path / "资质整理项目"
    monkeypatch.setenv("QUALIFICATION_MACHINE_CONFIG_PATH", str(config_path))

    from app.core.local_settings import LocalSettingsStore

    store = LocalSettingsStore(config_path)
    store.save_project_root(project_root)

    assert store.load_project_root() == project_root
    assert config_path.is_file()
    assert not list(config_path.parent.glob("*.tmp"))


@pytest.mark.anyio
async def test_workspace_current_returns_the_root_persisted_at_initialization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "machine-config" / "settings.json"
    project_root = tmp_path / "资质整理项目"
    monkeypatch.setenv("QUALIFICATION_MACHINE_CONFIG_PATH", str(config_path))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        initialized = await client.post(
            "/api/workspace/initialize", json={"root_path": str(project_root)}
        )
        current = await client.get("/api/workspace/current")

    assert initialized.status_code == 201
    assert current.status_code == 200
    assert current.json() == {"project_root": str(project_root)}


def test_legacy_machine_settings_load_as_standalone_without_losing_workspace(
    tmp_path: Path,
) -> None:
    from app.core.local_settings import CURRENT_SETTINGS_SCHEMA, LocalSettingsStore

    config_path = tmp_path / "machine-settings.json"
    project_root = tmp_path / "历史工作区"
    config_path.write_text(
        '{"last_project_root": "' + str(project_root).replace("\\", "\\\\") + '"}',
        encoding="utf-8",
    )

    settings = LocalSettingsStore(config_path).load()

    assert settings.schema_version == CURRENT_SETTINGS_SCHEMA
    assert settings.last_project_root == project_root
    assert settings.mode == "standalone"
    assert settings.active_repository == "local"
    assert settings.feature_flags["multi_repository_collaboration"] is False
    assert config_path.read_text(encoding="utf-8").startswith('{"last_project_root"')


def test_saving_project_root_preserves_phase_four_machine_settings(tmp_path: Path) -> None:
    from app.core.local_settings import LocalSettingsStore, MachineSettings

    config_path = tmp_path / "machine-settings.json"
    store = LocalSettingsStore(config_path)
    store.save(
        MachineSettings(
            last_project_root=tmp_path / "旧工作区",
            mode="connected",
            active_repository="lan",
            admin_config_source=r"\\server\qualification\系统配置",
            feature_flags={"multi_repository_collaboration": True},
        )
    )

    new_root = tmp_path / "新工作区"
    store.save_project_root(new_root)
    settings = store.load()

    assert settings.last_project_root == new_root
    assert settings.mode == "connected"
    assert settings.active_repository == "lan"
    assert settings.admin_config_source == r"\\server\qualification\系统配置"
    assert settings.feature_flags["multi_repository_collaboration"] is True


def test_missing_machine_settings_use_safe_phase_four_defaults(tmp_path: Path) -> None:
    from app.core.local_settings import CURRENT_SETTINGS_SCHEMA, LocalSettingsStore

    settings = LocalSettingsStore(tmp_path / "missing.json").load()

    assert settings.schema_version == CURRENT_SETTINGS_SCHEMA
    assert settings.last_project_root is None
    assert settings.mode == "standalone"
    assert settings.active_repository == "local"
    assert settings.local_cache_policy.auto_sync is True
    assert settings.local_cache_policy.keep_uploaded_days == 30


def test_saving_settings_creates_a_stable_terminal_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.core.local_settings import LocalSettingsStore, MachineSettings

    monkeypatch.setenv("COMPUTERNAME", "采购部电脑01")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")

    store.save(MachineSettings(last_project_root=tmp_path / "工作区一"))
    first = store.load()
    store.save_project_root(tmp_path / "工作区二")
    second = store.load()

    assert first.terminal_id.startswith("QP-")
    assert len(first.terminal_id) == 11
    assert first.terminal_name == "采购部电脑01"
    assert second.terminal_id == first.terminal_id
    assert second.terminal_name == first.terminal_name


def test_machine_settings_preserve_unknown_future_fields(tmp_path: Path) -> None:
    import json

    from app.core.local_settings import LocalSettingsStore

    config_path = tmp_path / "machine-settings.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "last_project_root": str(tmp_path / "工作区"),
                "future_setting": {"enabled": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = LocalSettingsStore(config_path)

    store.save_project_root(tmp_path / "新工作区")
    payload = json.loads(config_path.read_text(encoding="utf-8"))

    assert payload["future_setting"] == {"enabled": True}
