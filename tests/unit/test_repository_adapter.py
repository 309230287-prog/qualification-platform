import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

import app.core.repository_adapter as repository_adapter_module
from app.core.repository_adapter import (
    LanFileRepositoryAdapter,
    LocalRepositoryAdapter,
    RemoteEntry,
    RepositoryAdapter,
    RepositoryManifest,
    RepositoryStatus,
    StagedSyncFile,
    StagedUpload,
    SyncFileItem,
    SyncPackage,
    TerminalHeartbeat,
    WeComDriveRepositoryAdapter,
)


def _write_file(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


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


def test_local_and_lan_adapters_expose_same_protocol_and_health(tmp_path: Path) -> None:
    local_root = tmp_path / "本地资料库"
    lan_root = tmp_path / "局域网资料库"
    local_root.mkdir()
    lan_root.mkdir()

    local = LocalRepositoryAdapter(local_root)
    lan = LanFileRepositoryAdapter(lan_root)

    assert isinstance(local, RepositoryAdapter)
    assert isinstance(lan, RepositoryAdapter)
    assert local.health().status is RepositoryStatus.AVAILABLE
    assert lan.health().status is RepositoryStatus.AVAILABLE


def test_health_maps_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "本地资料库"
    root.mkdir()
    adapter = LocalRepositoryAdapter(root)
    original_exists = Path.exists

    def blocked_exists(self: Path) -> bool:
        if self == root:
            raise PermissionError("denied")
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", blocked_exists)

    result = adapter.health()

    assert result.status is RepositoryStatus.PERMISSION_DENIED


def test_wecom_supported_sync_directory_works_like_filesystem(tmp_path: Path) -> None:
    root = tmp_path / "企业微信微盘资料库"
    sha256 = _write_file(root / "原始资质文档" / "产品A.pdf", b"pdf-a")
    adapter = WeComDriveRepositoryAdapter(root)

    listing = adapter.list_sources("原始资质文档")

    assert adapter.health().status is RepositoryStatus.AVAILABLE
    assert listing.status is RepositoryStatus.OK
    assert listing.entries == (
        RemoteEntry(
            name="产品A.pdf",
            relative_path="原始资质文档/产品A.pdf",
            is_directory=False,
            size=5,
            sha256=sha256,
        ),
    )


def test_wecom_without_supported_sync_directory_is_explicitly_unavailable(tmp_path: Path) -> None:
    adapter = WeComDriveRepositoryAdapter(None)
    download_target = tmp_path / "downloads" / "x.pdf"

    health = adapter.health()
    listing = adapter.list_sources("")
    download = adapter.download("原始资质文档/x.pdf", download_target)
    manifest = adapter.read_manifest()

    assert health.status is RepositoryStatus.UNAVAILABLE
    assert listing.status is RepositoryStatus.UNAVAILABLE
    assert download.status is RepositoryStatus.UNAVAILABLE
    assert manifest.status is RepositoryStatus.UNAVAILABLE
    assert not download_target.exists()


@pytest.mark.parametrize(
    "relative_path",
    [r"..\逃逸", "../escape", r"D:\绝对路径", r"\\server\share", " 原始资质文档", "原始资质文档 "],
)
def test_list_sources_rejects_invalid_relative_paths(tmp_path: Path, relative_path: str) -> None:
    adapter = LocalRepositoryAdapter(tmp_path / "本地资料库")
    adapter.root.mkdir(parents=True)

    result = adapter.list_sources(relative_path)

    assert result.status is RepositoryStatus.INVALID_PATH
    assert result.entries == ()


def test_list_sources_rejects_directory_link_escaping_repository_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    external_root = tmp_path / "外部目录"
    _write_file(external_root / "外部产品.pdf", b"outside")
    _create_directory_link_or_skip(repository_root / "逃逸目录", external_root)
    adapter = LocalRepositoryAdapter(repository_root)

    result = adapter.list_sources("逃逸目录")

    assert result.status is RepositoryStatus.INVALID_PATH
    assert result.entries == ()


def test_list_sources_maps_os_error_from_directory_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository_root = tmp_path / "资料库"
    source_dir = repository_root / "原始资质文档"
    source_dir.mkdir(parents=True)
    adapter = LocalRepositoryAdapter(repository_root)
    original_iterdir = Path.iterdir

    def broken_iterdir(self: Path):
        if self == source_dir:
            raise OSError("broken")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", broken_iterdir)

    result = adapter.list_sources("原始资质文档")

    assert result.status is RepositoryStatus.IO_ERROR


def test_download_copies_file_without_modifying_source(tmp_path: Path) -> None:
    root = tmp_path / "局域网资料库"
    source_path = root / "原始资质文档" / "产品A.pdf"
    original_sha = _write_file(source_path, b"pdf-source")
    original_mtime = source_path.stat().st_mtime_ns
    adapter = LanFileRepositoryAdapter(root)
    target_path = tmp_path / "downloads" / "产品A.pdf"

    result = adapter.download("原始资质文档/产品A.pdf", target_path)

    assert result.status is RepositoryStatus.OK
    assert target_path.read_bytes() == b"pdf-source"
    assert result.sha256 == original_sha
    assert source_path.stat().st_mtime_ns == original_mtime


def test_download_returns_conflict_when_target_exists_with_different_content(
    tmp_path: Path,
) -> None:
    root = tmp_path / "局域网资料库"
    _write_file(root / "原始资质文档" / "产品A.pdf", b"pdf-source")
    adapter = LanFileRepositoryAdapter(root)
    target_path = tmp_path / "downloads" / "产品A.pdf"
    _write_file(target_path, b"existing-target")

    result = adapter.download("原始资质文档/产品A.pdf", target_path)

    assert result.status is RepositoryStatus.CONFLICT
    assert target_path.read_bytes() == b"existing-target"


def test_download_rejects_directory_link_escaping_repository_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    external_root = tmp_path / "外部目录"
    _write_file(external_root / "产品A.pdf", b"outside")
    _create_directory_link_or_skip(repository_root / "逃逸目录", external_root)
    adapter = LocalRepositoryAdapter(repository_root)
    target_path = tmp_path / "downloads" / "产品A.pdf"

    result = adapter.download("逃逸目录/产品A.pdf", target_path)

    assert result.status is RepositoryStatus.INVALID_PATH
    assert not target_path.exists()


def test_stage_upload_uses_incoming_directory_and_verify_success(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-001",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153000/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    staged = adapter.stage_upload(package)
    verified = adapter.verify_upload(staged)

    assert staged.status is RepositoryStatus.OK
    assert staged.staging_root == repository_root / ".incoming" / "SYNC-20260720-001"
    assert staged.files[0].staged_path.is_file()
    assert not (repository_root / "合并完成" / "20260720_153000" / "产品A.pdf").exists()
    assert verified.status is RepositoryStatus.OK


def test_stage_upload_rejects_dirty_existing_sync_directory(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    dirty_path = repository_root / ".incoming" / "SYNC-20260720-001"
    _write_file(dirty_path / "stale.txt", b"stale")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-001",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153000/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    staged = adapter.stage_upload(package)

    assert staged.status is RepositoryStatus.CONFLICT
    assert (dirty_path / "stale.txt").read_bytes() == b"stale"


def test_stage_upload_cleans_current_staging_and_fails_when_declared_hash_mismatch(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-009",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153900/产品A.pdf",
                size=10,
                sha256="a" * 64,
            ),
        ),
    )

    staged = adapter.stage_upload(package)

    assert staged.status is RepositoryStatus.VERIFICATION_FAILED
    assert not (repository_root / ".incoming" / "SYNC-20260720-009").exists()


def test_stage_upload_cleans_current_staging_when_later_source_file_is_missing(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    missing_file = tmp_path / "工作区" / "产品B.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-009B",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153901/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
            SyncFileItem(
                local_path=missing_file,
                target_relative_path="合并完成/20260720_153901/产品B.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    staged = adapter.stage_upload(package)

    assert staged.status is RepositoryStatus.NOT_FOUND
    assert not (repository_root / ".incoming" / "SYNC-20260720-009B").exists()


def test_stage_upload_rejects_incoming_directory_link_escaping_repository_root(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "资料库"
    external_root = tmp_path / "外部暂存"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    _create_directory_link_or_skip(repository_root / ".incoming", external_root)
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-010",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_154000/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    staged = adapter.stage_upload(package)

    assert staged.status is RepositoryStatus.INVALID_PATH
    assert not external_root.joinpath("SYNC-20260720-010").exists()


def test_verify_upload_detects_sha_or_size_mismatch(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-002",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153100/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    staged.files[0].staged_path.write_bytes(b"tampered")

    verified = adapter.verify_upload(staged)

    assert verified.status is RepositoryStatus.VERIFICATION_FAILED


def test_verify_upload_rejects_staging_root_outside_repository_incoming(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    staging_root = tmp_path / "其他目录" / "SYNC-20260720-011"
    sha256 = _write_file(staging_root / "产品A.pdf", b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    staged = StagedUpload(
        status=RepositoryStatus.OK,
        sync_id="SYNC-20260720-011",
        staging_root=staging_root,
        files=(
            StagedSyncFile(
                target_relative_path="合并完成/20260720_154100/产品A.pdf",
                staged_path=staging_root / "产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    verified = adapter.verify_upload(staged)

    assert verified.status is RepositoryStatus.INVALID_PATH


def test_verify_upload_rejects_staged_file_outside_staging_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    staging_root = repository_root / ".incoming" / "SYNC-20260720-012"
    external_path = tmp_path / "外部目录" / "产品A.pdf"
    sha256 = _write_file(external_path, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    staged = StagedUpload(
        status=RepositoryStatus.OK,
        sync_id="SYNC-20260720-012",
        staging_root=staging_root,
        files=(
            StagedSyncFile(
                target_relative_path="合并完成/20260720_154200/产品A.pdf",
                staged_path=external_path,
                size=10,
                sha256=sha256,
            ),
        ),
    )

    verified = adapter.verify_upload(staged)

    assert verified.status is RepositoryStatus.INVALID_PATH


def test_publish_creates_formal_files_and_is_idempotent_for_same_sha(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-003",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153200/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )

    first_publish = adapter.publish(adapter.stage_upload(package))
    second_publish = adapter.publish(adapter.stage_upload(package))
    final_path = repository_root / "合并完成" / "20260720_153200" / "产品A.pdf"

    assert first_publish.status is RepositoryStatus.OK
    assert second_publish.status is RepositoryStatus.OK
    assert final_path.read_bytes() == b"merged-pdf"


def test_publish_revalidates_staging_without_needing_explicit_verify_call(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-013",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_154300/产品A.pdf",
                size=10,
                sha256=sha256,
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    staged.files[0].staged_path.write_bytes(b"tampered")

    result = adapter.publish(staged)

    assert result.status is RepositoryStatus.VERIFICATION_FAILED
    assert not (repository_root / "合并完成" / "20260720_154300" / "产品A.pdf").exists()


def test_publish_rejects_staged_file_outside_staging_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    staging_root = repository_root / ".incoming" / "SYNC-20260720-014"
    external_path = tmp_path / "外部目录" / "产品A.pdf"
    sha256 = _write_file(external_path, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    staged = StagedUpload(
        status=RepositoryStatus.OK,
        sync_id="SYNC-20260720-014",
        staging_root=staging_root,
        files=(
            StagedSyncFile(
                target_relative_path="合并完成/20260720_154400/产品A.pdf",
                staged_path=external_path,
                size=10,
                sha256=sha256,
            ),
        ),
    )

    result = adapter.publish(staged)

    assert result.status is RepositoryStatus.INVALID_PATH


def test_publish_avoids_partial_formal_files_and_cleans_temp_files_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository_root = tmp_path / "资料库"
    local_a = tmp_path / "工作区" / "产品A.pdf"
    local_b = tmp_path / "工作区" / "产品B.pdf"
    sha_a = _write_file(local_a, b"pdf-a")
    sha_b = _write_file(local_b, b"pdf-b")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-015",
        files=(
            SyncFileItem(
                local_path=local_a,
                target_relative_path="合并完成/20260720_154500/产品A.pdf",
                size=5,
                sha256=sha_a,
            ),
            SyncFileItem(
                local_path=local_b,
                target_relative_path="合并完成/20260720_154500/产品B.pdf",
                size=5,
                sha256=sha_b,
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    original_copyfile = repository_adapter_module.shutil.copyfile
    call_count = {"value": 0}

    def broken_copyfile(src: str | Path, dst: str | Path, *args, **kwargs):
        call_count["value"] += 1
        if call_count["value"] == 2:
            raise OSError("disk full")
        return original_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(repository_adapter_module.shutil, "copyfile", broken_copyfile)

    result = adapter.publish(staged)

    assert result.status is RepositoryStatus.IO_ERROR
    assert not (repository_root / "合并完成" / "20260720_154500" / "产品A.pdf").exists()
    assert not (repository_root / "合并完成" / "20260720_154500" / "产品B.pdf").exists()
    assert not any(
        path.name.endswith(".tmp") for path in repository_root.rglob("*") if path.is_file()
    )


def test_publish_conflict_does_not_overwrite_existing_file(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    final_path = repository_root / "合并完成" / "20260720_153300" / "产品A.pdf"
    _write_file(final_path, b"existing")

    local_file = tmp_path / "工作区" / "产品A.pdf"
    sha256 = _write_file(local_file, b"different")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-004",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_153300/产品A.pdf",
                size=9,
                sha256=sha256,
            ),
        ),
    )

    result = adapter.publish(adapter.stage_upload(package))

    assert result.status is RepositoryStatus.CONFLICT
    assert final_path.read_bytes() == b"existing"


def test_publish_uses_exclusive_copy_fallback_when_os_link_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    expected_sha = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-015B",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_154550/产品A.pdf",
                size=10,
                sha256=expected_sha,
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    final_path = repository_root / "合并完成" / "20260720_154550" / "产品A.pdf"

    def unsupported_link(src: str | Path, dst: str | Path, *args, **kwargs) -> None:
        raise OSError("link not supported")

    monkeypatch.setattr(repository_adapter_module.os, "link", unsupported_link)

    result = adapter.publish(staged)

    assert result.status is RepositoryStatus.OK
    assert final_path.read_bytes() == b"merged-pdf"
    assert not any(
        path.name.endswith(".tmp") for path in repository_root.rglob("*") if path.is_file()
    )


def test_publish_returns_conflict_when_another_terminal_wins_before_final_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository_root = tmp_path / "资料库"
    local_file = tmp_path / "工作区" / "产品A.pdf"
    expected_sha = _write_file(local_file, b"merged-pdf")
    adapter = LocalRepositoryAdapter(repository_root)
    package = SyncPackage(
        sync_id="SYNC-20260720-016",
        files=(
            SyncFileItem(
                local_path=local_file,
                target_relative_path="合并完成/20260720_154600/产品A.pdf",
                size=10,
                sha256=expected_sha,
            ),
        ),
    )
    staged = adapter.stage_upload(package)
    final_path = repository_root / "合并完成" / "20260720_154600" / "产品A.pdf"

    def raced_link(src: str | Path, dst: str | Path, *args, **kwargs) -> None:
        _write_file(Path(dst), b"raced-content")
        raise FileExistsError("already exists")

    monkeypatch.setattr(repository_adapter_module.os, "link", raced_link)

    result = adapter.publish(staged)

    assert result.status is RepositoryStatus.CONFLICT
    assert result.conflicts == ("合并完成/20260720_154600/产品A.pdf",)
    assert final_path.read_bytes() == b"raced-content"


def test_read_manifest_reads_database_manifest_json(tmp_path: Path) -> None:
    root = tmp_path / "资料库"
    manifest_path = root / "数据库" / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps({"version": 3, "items": 8}, ensure_ascii=False), encoding="utf-8"
    )
    adapter = LocalRepositoryAdapter(root)

    result = adapter.read_manifest()

    assert result == RepositoryManifest(
        status=RepositoryStatus.OK,
        manifest_path=manifest_path,
        payload={"version": 3, "items": 8},
    )


def test_read_manifest_rejects_directory_link_escaping_repository_root(tmp_path: Path) -> None:
    repository_root = tmp_path / "资料库"
    external_root = tmp_path / "外部数据库"
    _write_file(external_root / "manifest.json", b"{}")
    _create_directory_link_or_skip(repository_root / "数据库", external_root)
    adapter = LocalRepositoryAdapter(repository_root)

    result = adapter.read_manifest()

    assert result.status is RepositoryStatus.INVALID_PATH


def test_write_terminal_heartbeat_persists_json(tmp_path: Path) -> None:
    root = tmp_path / "资料库"
    adapter = LocalRepositoryAdapter(root)
    heartbeat = TerminalHeartbeat(
        terminal_id="QP-TEST-01",
        terminal_name="采购部-01",
        active_repository="lan",
        timestamp="2026-07-20T12:30:00+08:00",
        project_root=str(tmp_path / "工作区"),
        platform_version="0.1.11",
    )

    result = adapter.write_terminal_heartbeat(heartbeat)
    heartbeat_path = root / "系统配置" / "终端状态" / "QP-TEST-01.json"
    payload = json.loads(heartbeat_path.read_text(encoding="utf-8"))

    assert result.status is RepositoryStatus.OK
    assert payload["terminal_name"] == "采购部-01"
    assert payload["active_repository"] == "lan"


def test_write_terminal_heartbeat_rejects_directory_link_escaping_repository_root(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "资料库"
    external_root = tmp_path / "外部终端状态"
    _create_directory_link_or_skip(repository_root / "系统配置" / "终端状态", external_root)
    adapter = LocalRepositoryAdapter(repository_root)
    heartbeat = TerminalHeartbeat(
        terminal_id="QP-TEST-02",
        terminal_name="采购部-02",
        active_repository="lan",
        timestamp="2026-07-20T12:30:00+08:00",
        project_root=str(tmp_path / "工作区"),
        platform_version="0.1.11",
    )

    result = adapter.write_terminal_heartbeat(heartbeat)

    assert result.status is RepositoryStatus.INVALID_PATH
    assert not (external_root / "QP-TEST-02.json").exists()


def test_models_validate_sync_package_file_rules_and_terminal_id(tmp_path: Path) -> None:
    file_path = tmp_path / "产品A.pdf"
    _write_file(file_path, b"x")

    with pytest.raises(ValueError, match="sync_id"):
        SyncPackage(sync_id="../bad", files=())
    with pytest.raises(ValueError, match="至少"):
        SyncPackage(sync_id="SYNC-OK", files=())
    with pytest.raises(ValueError, match="重复"):
        SyncPackage(
            sync_id="SYNC-DUP",
            files=(
                SyncFileItem(
                    local_path=file_path,
                    target_relative_path="合并完成/a.pdf",
                    size=1,
                    sha256="a" * 64,
                ),
                SyncFileItem(
                    local_path=file_path,
                    target_relative_path="合并完成/a.pdf",
                    size=1,
                    sha256="a" * 64,
                ),
            ),
        )
    with pytest.raises(ValueError, match="相对路径"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="../bad.pdf",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="相对路径"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path=" 合并完成/a-space-prefix.pdf",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="相对路径"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/a-space-suffix.pdf ",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="Windows"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/CON.txt",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="Windows"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/报告 .pdf",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="Windows"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/报<告>.pdf",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="Windows"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/报告:版本.pdf",
            size=1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="size"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/a.pdf",
            size=-1,
            sha256="a" * 64,
        )
    with pytest.raises(ValueError, match="sha256"):
        SyncFileItem(
            local_path=file_path,
            target_relative_path="合并完成/a.pdf",
            size=1,
            sha256="xyz",
        )
    with pytest.raises(ValueError, match="terminal_id"):
        TerminalHeartbeat(
            terminal_id="..",
            terminal_name="采购部-01",
            active_repository="lan",
            timestamp="2026-07-20T12:30:00+08:00",
            project_root=str(tmp_path / "工作区"),
            platform_version="0.1.11",
        )
    with pytest.raises(ValueError, match="sync_id"):
        SyncPackage(
            sync_id="CON",
            files=(
                SyncFileItem(
                    local_path=file_path,
                    target_relative_path="合并完成/a-1.pdf",
                    size=1,
                    sha256="a" * 64,
                ),
            ),
        )
    with pytest.raises(ValueError, match="sync_id"):
        SyncPackage(
            sync_id="SYNC-TRAILING.",
            files=(
                SyncFileItem(
                    local_path=file_path,
                    target_relative_path="合并完成/a-2.pdf",
                    size=1,
                    sha256="a" * 64,
                ),
            ),
        )
    with pytest.raises(ValueError, match="terminal_id"):
        TerminalHeartbeat(
            terminal_id="NUL",
            terminal_name="采购部-01",
            active_repository="lan",
            timestamp="2026-07-20T12:30:00+08:00",
            project_root=str(tmp_path / "工作区"),
            platform_version="0.1.11",
        )
    with pytest.raises(ValueError, match="terminal_id"):
        TerminalHeartbeat(
            terminal_id="QP-TEST-01.",
            terminal_name="采购部-01",
            active_repository="lan",
            timestamp="2026-07-20T12:30:00+08:00",
            project_root=str(tmp_path / "工作区"),
            platform_version="0.1.11",
        )


def test_lan_adapter_preserves_unc_path_model_without_real_network() -> None:
    root = Path(r"\\server\share\资质归档")
    adapter = LanFileRepositoryAdapter(root)

    assert adapter.root == root
    assert adapter.health().status in {RepositoryStatus.AVAILABLE, RepositoryStatus.UNAVAILABLE}
