from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import app.core.repository_connection as repository_connection_module
from app.core.repository_adapter import LocalRepositoryAdapter, WeComDriveRepositoryAdapter
from app.core.repository_config import CURRENT_REPOSITORY_CONFIG_SCHEMA
from app.core.repository_connection import (
    RepositoryConnectionStatus,
    test_repository_connection,
)


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_valid_repository(root: Path) -> None:
    for relative_dir in ("合并完成", "已盖章的", "数据库", "系统配置"):
        (root / relative_dir).mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "数据库" / "manifest.json",
        {
            "schema_version": 1,
            "batch_no": "20260720_001",
            "display_name": "测试批次",
            "created_at": "2026-07-20T09:00:00+08:00",
            "app_version": "0.1.11",
        },
    )
    _write_json(
        root / "系统配置" / "repository-config.json",
        {
            "schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA,
            "config_version": 1,
            "mode": "standalone",
            "lan": {"enabled": False},
            "wecom": {"enabled": False},
            "default_upload_targets": [],
            "default_read_scope": "local",
            "sync_policy": {"mode": "auto", "retry_failed": True},
        },
    )


def _create_directory_link_or_skip(link_path: Path, target_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            return
    try:
        link_path.symlink_to(target_path, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前环境无法创建目录链接: {exc}")


def test_connection_reports_normal_and_cleans_probe_files(tmp_path: Path) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.NORMAL
    assert result.free_bytes is not None and result.free_bytes >= 0
    assert all(detail.passed for detail in result.details)
    assert "正常" in result.message
    assert root.exists() and root.is_dir()
    probe_root = root / ".connection-probes"
    assert not probe_root.exists() or not any(probe_root.rglob("*"))


def test_connection_does_not_modify_manifest_or_repository_config(tmp_path: Path) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    manifest_path = root / "数据库" / "manifest.json"
    config_path = root / "系统配置" / "repository-config.json"
    before_manifest = manifest_path.read_bytes()
    before_config = config_path.read_bytes()

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.NORMAL
    assert manifest_path.read_bytes() == before_manifest
    assert config_path.read_bytes() == before_config


def test_cleanup_probe_preserves_other_probe_files(tmp_path: Path) -> None:
    probe_dir = tmp_path / ".connection-probes"
    probe_dir.mkdir(parents=True, exist_ok=True)
    current_probe = probe_dir / "current.probe"
    current_probe.write_bytes(b"current")
    other_probe = probe_dir / "other-terminal.probe"
    other_probe.write_bytes(b"other")

    cleanup_error = repository_connection_module._cleanup_probe(current_probe, probe_dir)

    assert cleanup_error is None
    assert not current_probe.exists()
    assert other_probe.exists()
    assert probe_dir.exists()


def test_connection_ignores_directory_not_empty_race_when_other_probe_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    probe_dir = root / ".connection-probes"
    original_rmdir = Path.rmdir
    race_triggered = {"done": False}

    def racing_rmdir(self: Path) -> None:
        if self == probe_dir and not race_triggered["done"]:
            race_triggered["done"] = True
            (probe_dir / "other-terminal.probe").write_bytes(b"other")
            error = OSError("Directory not empty")
            error.errno = 39
            raise error
        return original_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", racing_rmdir)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.NORMAL
    assert race_triggered["done"] is True
    assert (probe_dir / "other-terminal.probe").exists()


def test_connection_reports_read_only_and_keeps_readability_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_open = Path.open

    def blocked_probe_open(self: Path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if self.suffix == ".probe" and "x" in mode:
            raise PermissionError("read only")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked_probe_open)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.READ_ONLY
    assert result.free_bytes is not None and result.free_bytes >= 0
    assert {detail.key for detail in result.details if detail.passed} >= {
        "root_access",
        "read_access",
        "free_space",
        "directory_structure",
        "manifest",
        "repository_config",
    }
    write_detail = next(detail for detail in result.details if detail.key == "write_access")
    assert write_detail.passed is False
    assert "只读" in result.message
    probe_root = root / ".connection-probes"
    assert not probe_root.exists() or not any(probe_root.rglob("*"))


def test_connection_reports_offline_for_wecom_without_sync_root() -> None:
    adapter = WeComDriveRepositoryAdapter(None)

    result = test_repository_connection("wecom", adapter)

    assert result.status is RepositoryConnectionStatus.OFFLINE
    assert result.free_bytes is None
    assert "不可用" in result.message


def test_connection_reports_path_not_found_for_missing_root(tmp_path: Path) -> None:
    adapter = LocalRepositoryAdapter(tmp_path / "不存在的资料库")

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.PATH_NOT_FOUND
    assert "不存在" in result.message


def test_connection_maps_path_exists_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_exists = Path.exists

    def blocked_exists(self: Path) -> bool:
        if self == root:
            raise PermissionError("denied")
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", blocked_exists)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.PERMISSION_DENIED


def test_connection_maps_root_iterdir_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_iterdir = Path.iterdir

    def blocked_iterdir(self: Path):
        if self == root:
            raise PermissionError("denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", blocked_iterdir)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.PERMISSION_DENIED


def test_connection_maps_root_iterdir_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_iterdir = Path.iterdir

    def broken_iterdir(self: Path):
        if self == root:
            raise OSError("broken")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", broken_iterdir)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.IO_ERROR


def test_connection_maps_disk_usage_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_disk_usage = shutil.disk_usage

    def broken_disk_usage(path: str | Path):
        if Path(path) == root:
            raise OSError("disk broken")
        return original_disk_usage(path)

    monkeypatch.setattr(repository_connection_module.shutil, "disk_usage", broken_disk_usage)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.IO_ERROR


def test_connection_cleans_probe_after_probe_write_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_open = Path.open

    def broken_probe_open(self: Path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if self.suffix == ".probe" and "x" in mode:
            raise OSError("probe broken")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", broken_probe_open)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.IO_ERROR
    probe_root = root / ".connection-probes"
    assert not probe_root.exists() or not any(probe_root.rglob("*"))


def test_connection_rejects_database_directory_link_escaping_repository_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "资料库"
    external_db = tmp_path / "外部数据库"
    _build_valid_repository(root)
    shutil.rmtree(root / "数据库")
    _write_json(
        external_db / "manifest.json",
        {
            "schema_version": 1,
            "batch_no": "20260720_001",
            "display_name": "外部批次",
            "created_at": "2026-07-20T09:00:00+08:00",
            "app_version": "0.1.11",
        },
    )
    _create_directory_link_or_skip(root / "数据库", external_db)
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INVALID_STRUCTURE
    assert "数据库" in result.message


def test_connection_rejects_system_config_link_escaping_repository_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    external_config_dir = tmp_path / "外部系统配置"
    _build_valid_repository(root)
    shutil.rmtree(root / "系统配置")
    _write_json(
        external_config_dir / "repository-config.json",
        {
            "schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA,
            "config_version": 1,
            "mode": "standalone",
            "lan": {"enabled": False},
            "wecom": {"enabled": False},
            "default_upload_targets": [],
            "default_read_scope": "local",
            "sync_policy": {"mode": "auto", "retry_failed": True},
        },
    )
    _create_directory_link_or_skip(root / "系统配置", external_config_dir)
    adapter = LocalRepositoryAdapter(root)
    original_read_text = Path.read_text
    external_config_path = (external_config_dir / "repository-config.json").resolve(strict=False)

    def guarded_read_text(self: Path, *args, **kwargs) -> str:
        if self.resolve(strict=False) == external_config_path:
            raise AssertionError("不应读取资料库根目录之外的 repository-config.json")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INVALID_STRUCTURE
    assert "系统配置" in result.message


def test_connection_rejects_probe_directory_link_escaping_repository_root(tmp_path: Path) -> None:
    root = tmp_path / "资料库"
    external_probe_dir = tmp_path / "外部探针目录"
    _build_valid_repository(root)
    _create_directory_link_or_skip(root / ".connection-probes", external_probe_dir)
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INVALID_STRUCTURE
    assert "connection-probes" in result.message
    assert not any(external_probe_dir.rglob("*.probe"))


def test_connection_reports_io_error_when_probe_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    adapter = LocalRepositoryAdapter(root)
    original_unlink = Path.unlink

    def broken_unlink(self: Path, *args, **kwargs) -> None:
        if self.suffix == ".probe":
            raise OSError("cleanup failed")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", broken_unlink)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.IO_ERROR
    assert "探针清理失败" in result.message


def test_connection_reports_invalid_structure_when_standard_directories_are_missing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "资料库"
    root.mkdir(parents=True, exist_ok=True)
    (root / "合并完成").mkdir()
    (root / "数据库").mkdir()
    _write_json(
        root / "数据库" / "manifest.json",
        {
            "schema_version": 1,
            "batch_no": "20260720_001",
            "display_name": "测试批次",
            "created_at": "2026-07-20T09:00:00+08:00",
            "app_version": "0.1.11",
        },
    )
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INVALID_STRUCTURE
    structure_detail = next(
        detail for detail in result.details if detail.key == "directory_structure"
    )
    assert structure_detail.passed is False


def test_connection_reports_incompatible_config_when_manifest_schema_is_missing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    _write_json(root / "数据库" / "manifest.json", {"batch_no": "20260720_001"})
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INCOMPATIBLE_CONFIG
    manifest_detail = next(detail for detail in result.details if detail.key == "manifest")
    assert manifest_detail.passed is False


def test_connection_reports_incompatible_config_when_repository_config_schema_is_higher(
    tmp_path: Path,
) -> None:
    root = tmp_path / "资料库"
    _build_valid_repository(root)
    _write_json(
        root / "系统配置" / "repository-config.json",
        {
            "schema_version": CURRENT_REPOSITORY_CONFIG_SCHEMA + 1,
            "config_version": 1,
        },
    )
    adapter = LocalRepositoryAdapter(root)

    result = test_repository_connection("lan", adapter)

    assert result.status is RepositoryConnectionStatus.INCOMPATIBLE_CONFIG
    config_detail = next(detail for detail in result.details if detail.key == "repository_config")
    assert config_detail.passed is False
