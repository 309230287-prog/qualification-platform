import json
from pathlib import Path

from app.core.paths import ProjectPaths
from app.core.repository_config import MODE_CONNECTED, MODE_STANDALONE
from app.services.repository_config_store import load_repository_config, save_repository_config


def test_missing_repository_config_is_pure_standalone(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    config = load_repository_config(paths)
    assert config.mode == MODE_STANDALONE
    assert config.default_upload_targets == ()


def test_repository_config_round_trips_atomically(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    payload = {
        "schema_version": 1,
        "config_version": 3,
        "lan": {
            "enabled": True,
            "display_name": "局域网资料库",
            "archive_root": str(tmp_path / "lan"),
        },
        "wecom": {
            "enabled": False,
            "display_name": "企业微信微盘",
            "archive_root": None,
            "source_root": None,
        },
        "default_upload_targets": ["lan"],
        "default_read_scope": "lan",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }
    config = save_repository_config(paths, payload)
    assert config.mode == MODE_CONNECTED
    assert load_repository_config(paths) == config
    stored = json.loads(
        (paths.system_data / "config" / "repository-config.json").read_text(encoding="utf-8")
    )
    assert stored["config_version"] == 3
