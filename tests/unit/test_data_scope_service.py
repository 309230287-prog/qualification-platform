from __future__ import annotations

from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.data_scope_service import DataScopeError, resolve_data_scope
from app.services.repository_config_store import save_repository_config
from app.services.unified_ledger_service import UnifiedLedger, publish_versioned_snapshot


def _remote_config(paths: ProjectPaths, lan: Path | None, wecom: Path | None, scope: str) -> None:
    save_repository_config(
        paths,
        {
            "schema_version": 1,
            "config_version": 1,
            "lan": {
                "enabled": lan is not None,
                "display_name": "局域网资料库",
                "archive_root": str(lan) if lan else None,
            },
            "wecom": {
                "enabled": wecom is not None,
                "display_name": "企业微信微盘",
                "archive_root": str(wecom) if wecom else None,
                "source_root": str(wecom / "源文件") if wecom else None,
            },
            "default_upload_targets": [
                item for item, value in (("lan", lan), ("wecom", wecom)) if value
            ],
            "default_read_scope": scope,
            "sync_policy": {"mode": "manual", "retry_failed": True},
        },
    )


def _publish_empty_ledger(repository_root: Path, version: str) -> None:
    database = repository_root / "source.sqlite3"
    ledger = UnifiedLedger(database)
    ledger.ensure_schema()
    publish_versioned_snapshot(database, repository_root / "数据库", version=version)


def test_scope_resolver_keeps_standalone_on_local_databases(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    resolved = resolve_data_scope(paths)
    assert resolved.requested_scope == "local"
    assert resolved.effective_scope == "local"
    assert resolved.offline is False
    assert resolved.repositories[0].repository_id == "local"
    assert resolved.repositories[0].catalog_database.name == "qualification_catalog.sqlite3"


def test_scope_resolver_refreshes_lan_mirror(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan = tmp_path / "lan"
    _publish_empty_ledger(lan, "v1")
    _remote_config(paths, lan, None, "lan")
    resolved = resolve_data_scope(paths)
    assert resolved.effective_scope == "lan"
    assert resolved.offline is False
    assert resolved.synced_at
    assert resolved.repositories[0].ledger_database.is_file()


def test_scope_resolver_falls_back_to_offline_snapshot(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan = tmp_path / "lan"
    _publish_empty_ledger(lan, "v1")
    _remote_config(paths, lan, None, "lan")
    online = resolve_data_scope(paths)
    (lan / "数据库" / "current.json").unlink()
    offline = resolve_data_scope(paths)
    assert online.offline is False
    assert offline.effective_scope == "offline_snapshot"
    assert offline.offline is True
    assert offline.repositories[0].ledger_database == online.repositories[0].ledger_database


def test_scope_resolver_fails_when_remote_and_mirror_are_missing(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan = tmp_path / "missing-lan"
    _remote_config(paths, lan, None, "lan")
    with pytest.raises(DataScopeError, match="不可用"):
        resolve_data_scope(paths)


def test_all_remote_resolves_both_enabled_repositories(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    lan = tmp_path / "lan"
    wecom = tmp_path / "wecom"
    _publish_empty_ledger(lan, "lan-v1")
    _publish_empty_ledger(wecom, "wecom-v1")
    _remote_config(paths, lan, wecom, "all_remote")
    resolved = resolve_data_scope(paths)
    assert resolved.effective_scope == "all_remote"
    assert [item.repository_id for item in resolved.repositories] == ["lan", "wecom"]
