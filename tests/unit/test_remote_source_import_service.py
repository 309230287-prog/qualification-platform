import os
import subprocess
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    DownloadResult,
    LocalRepositoryAdapter,
    RepositoryStatus,
)
from app.services.remote_source_import_service import import_remote_source_directories
from app.services.workspace_import_service import WorkspaceImportError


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


def test_import_remote_source_directories_downloads_selected_products_then_imports(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-source"
    (remote_root / "产品A" / "nested").mkdir(parents=True)
    (remote_root / "产品B").mkdir(parents=True)
    (remote_root / "产品A" / "nested" / "检测报告.pdf").write_bytes(b"pdf-a")
    (remote_root / "产品A" / "说明.txt").write_text("keep txt", encoding="utf-8")
    (remote_root / "产品B" / "营业执照.png").write_bytes(b"image-b")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_remote_source_directories(paths, adapter, ["产品A", "产品B"])

    assert result.destination_directory == paths.original_documents
    assert result.product_count == 2
    assert result.file_count == 3
    assert (paths.original_documents / "产品A" / "nested" / "检测报告.pdf").read_bytes() == b"pdf-a"
    imported_txt = (paths.original_documents / "产品A" / "说明.txt").read_text(encoding="utf-8")
    assert imported_txt == "keep txt"
    assert (paths.original_documents / "产品B" / "营业执照.png").read_bytes() == b"image-b"
    assert (remote_root / "产品A" / "nested" / "检测报告.pdf").read_bytes() == b"pdf-a"
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))


def test_import_remote_source_directories_fails_before_download_when_workspace_is_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_root = tmp_path / "wecom-source"
    (remote_root / "产品A").mkdir(parents=True)
    (remote_root / "产品A" / "检测报告.pdf").write_bytes(b"pdf-a")
    adapter = LocalRepositoryAdapter(remote_root)
    download_called = {"value": False}

    def fail_if_downloaded(*args, **kwargs):
        download_called["value"] = True
        raise AssertionError("workspace non-empty 时不应开始下载")

    monkeypatch.setattr(adapter, "download", fail_if_downloaded)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    (paths.original_documents / "existing.txt").write_text("busy", encoding="utf-8")

    with pytest.raises(WorkspaceImportError, match="原始资质文档"):
        import_remote_source_directories(paths, adapter, ["产品A"])

    assert download_called["value"] is False
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))


def test_import_remote_source_directories_aborts_entire_batch_when_any_download_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_root = tmp_path / "wecom-source"
    (remote_root / "产品A").mkdir(parents=True)
    (remote_root / "产品B").mkdir(parents=True)
    good_file = remote_root / "产品A" / "检测报告.pdf"
    bad_file = remote_root / "产品B" / "营业执照.png"
    good_file.write_bytes(b"pdf-a")
    bad_file.write_bytes(b"image-b")
    adapter = LocalRepositoryAdapter(remote_root)
    original_download = adapter.download

    def flaky_download(remote_ref: str, local_target: Path):
        if remote_ref == "产品B/营业执照.png":
            return DownloadResult(
                status=RepositoryStatus.IO_ERROR,
                remote_ref=remote_ref,
                local_path=local_target,
                message="network down",
            )
        return original_download(remote_ref, local_target)

    monkeypatch.setattr(adapter, "download", flaky_download)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="network down"):
        import_remote_source_directories(paths, adapter, ["产品A", "产品B"])

    assert not any(paths.original_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))
    assert good_file.read_bytes() == b"pdf-a"
    assert bad_file.read_bytes() == b"image-b"


def test_import_remote_source_directories_rejects_duplicate_remote_entries(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-source"
    (remote_root / "产品A").mkdir(parents=True)
    (remote_root / "产品A" / "检测报告.pdf").write_bytes(b"pdf-a")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="重复"):
        import_remote_source_directories(paths, adapter, ["产品A", "产品A"])

    assert not any(paths.original_documents.iterdir())


def test_import_remote_source_directories_rejects_invalid_remote_path(tmp_path: Path) -> None:
    adapter = LocalRepositoryAdapter(tmp_path / "wecom-source")

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="非法"):
        import_remote_source_directories(paths, adapter, ["../逃逸"])

    assert not any(paths.original_documents.iterdir())


def test_import_remote_source_directories_requires_product_directories(tmp_path: Path) -> None:
    remote_root = tmp_path / "wecom-source"
    remote_root.mkdir(parents=True)
    (remote_root / "散装文件.pdf").write_bytes(b"pdf-a")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="产品文件夹"):
        import_remote_source_directories(paths, adapter, ["散装文件.pdf"])

    assert not any(paths.original_documents.iterdir())


def test_import_remote_source_directories_rejects_link_escape_from_selected_directory(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-source"
    external_root = tmp_path / "outside"
    (remote_root / "产品A").mkdir(parents=True)
    (remote_root / "产品A" / "检测报告.pdf").write_bytes(b"pdf-a")
    (external_root / "外部资料").mkdir(parents=True)
    (external_root / "外部资料" / "泄露文件.pdf").write_bytes(b"outside")
    _create_directory_link_or_skip(remote_root / "产品A" / "逃逸目录", external_root / "外部资料")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="非法"):
        import_remote_source_directories(paths, adapter, ["产品A"])

    assert not any(paths.original_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))


def test_import_remote_source_directories_rejects_internal_directory_cycle(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-source"
    product_root = remote_root / "产品A"
    product_root.mkdir(parents=True)
    (product_root / "检测报告.pdf").write_bytes(b"pdf-a")
    _create_directory_link_or_skip(product_root / "循环目录", product_root)
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="目录循环"):
        import_remote_source_directories(paths, adapter, ["产品A"])

    assert not any(paths.original_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))


def test_import_remote_source_directories_can_retry_after_failed_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_root = tmp_path / "wecom-source"
    (remote_root / "产品A").mkdir(parents=True)
    (remote_root / "产品A" / "检测报告.pdf").write_bytes(b"pdf-a")
    (remote_root / "产品A" / "营业执照.png").write_bytes(b"image-a")
    adapter = LocalRepositoryAdapter(remote_root)
    original_download = adapter.download
    failure_state = {"failed": False}

    def flaky_once(remote_ref: str, local_target: Path):
        if remote_ref == "产品A/营业执照.png" and not failure_state["failed"]:
            failure_state["failed"] = True
            return DownloadResult(
                status=RepositoryStatus.IO_ERROR,
                remote_ref=remote_ref,
                local_path=local_target,
                message="temporary network down",
            )
        return original_download(remote_ref, local_target)

    monkeypatch.setattr(adapter, "download", flaky_once)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="temporary network down"):
        import_remote_source_directories(paths, adapter, ["产品A"])

    assert not any(paths.original_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))

    result = import_remote_source_directories(paths, adapter, ["产品A"])

    assert result.product_count == 1
    assert result.file_count == 2
    assert (paths.original_documents / "产品A" / "检测报告.pdf").read_bytes() == b"pdf-a"
    assert (paths.original_documents / "产品A" / "营业执照.png").read_bytes() == b"image-a"
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))


def test_import_remote_source_rejects_hash_mismatch_before_workspace_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "wecom-source"
    product_dir = remote_root / "产品A"
    product_dir.mkdir(parents=True)
    (product_dir / "检测报告.pdf").write_bytes(b"expected-pdf")
    adapter = LocalRepositoryAdapter(remote_root)
    original_download = adapter.download

    def lie_about_hash(remote_ref: str, local_target: Path):
        result = original_download(remote_ref, local_target)
        return DownloadResult(
            status=result.status,
            remote_ref=result.remote_ref,
            local_path=result.local_path,
            size=result.size,
            sha256="0" * 64,
            message=result.message,
        )

    monkeypatch.setattr(adapter, "download", lie_about_hash)
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="完整性校验失败"):
        import_remote_source_directories(paths, adapter, ["产品A"])

    assert not any(paths.original_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-source-*"))
