import json
import os
import subprocess
from pathlib import Path

import pytest
from reportlab.pdfgen import canvas

import app.services.workspace_import_service as workspace_import_service
from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    DownloadResult,
    LanFileRepositoryAdapter,
    LocalRepositoryAdapter,
    RepositoryStatus,
)
from app.services.remote_merged_import_service import (
    import_lan_merged_archive_pdfs,
    import_remote_merged_archive_pdfs,
)
from app.services.workspace_import_service import WorkspaceImportError


def _write_pdf(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = canvas.Canvas(str(path), pagesize=(595.28, 841.89))
    document.setFont("Helvetica", 12)
    document.drawString(72, 720, "Remote merged PDF")
    document.showPage()
    document.save()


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


def test_import_remote_merged_archive_pdfs_downloads_selected_top_level_pdfs_into_workspace(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    _write_pdf(batch_dir / "产品B.pdf")
    (batch_dir / "说明.txt").write_text("ignore me", encoding="utf-8")
    nested_dir = batch_dir / "nested"
    nested_dir.mkdir()
    _write_pdf(nested_dir / "产品C.pdf")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_remote_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        [
            "合并完成/20260720_历史批次/产品A.pdf",
            "合并完成/20260720_历史批次/产品B.pdf",
        ],
    )

    assert result.destination_directory == paths.merged_documents
    assert result.file_count == 2
    assert result.source_type == "remote_archive_merged"
    assert sorted(path.name for path in paths.merged_documents.glob("*.pdf")) == [
        "产品A.pdf",
        "产品B.pdf",
    ]
    state = json.loads(
        (paths.system_data / "config" / "current-input-source.json").read_text(encoding="utf-8")
    )
    assert state["source_type"] == "remote_archive_merged"
    reference_dir = Path(state["source_reference"])
    assert reference_dir.is_dir()
    assert reference_dir.name == "20260720_历史批次"
    assert sorted(path.name for path in reference_dir.glob("*.pdf")) == ["产品A.pdf", "产品B.pdf"]
    assert not (reference_dir / "产品C.pdf").exists()
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))


def test_import_remote_merged_archive_pdfs_blocks_nonempty_workspace_before_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LocalRepositoryAdapter(remote_root)
    download_called = {"value": False}

    def fail_if_downloaded(*args, **kwargs):
        download_called["value"] = True
        raise AssertionError("工作区非空时不应开始下载")

    monkeypatch.setattr(adapter, "download", fail_if_downloaded)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.merged_documents / "existing.pdf")

    with pytest.raises(WorkspaceImportError, match="合并完成"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/产品A.pdf"],
        )

    assert download_called["value"] is False
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))


def test_import_remote_merged_archive_pdfs_aborts_entire_batch_when_any_download_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    _write_pdf(batch_dir / "产品B.pdf")
    adapter = LocalRepositoryAdapter(remote_root)
    original_download = adapter.download

    def flaky_download(remote_ref: str, local_target: Path):
        if remote_ref.endswith("产品B.pdf"):
            return DownloadResult(
                status=RepositoryStatus.IO_ERROR,
                remote_ref=remote_ref,
                local_path=local_target,
                message="sync failed",
            )
        return original_download(remote_ref, local_target)

    monkeypatch.setattr(adapter, "download", flaky_download)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="sync failed"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            [
                "合并完成/20260720_历史批次/产品A.pdf",
                "合并完成/20260720_历史批次/产品B.pdf",
            ],
        )

    assert not any(paths.merged_documents.iterdir())
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))
    cache_root = paths.system_data / "repository-cache" / "wecom" / "merged-rework"
    assert not cache_root.exists() or not any(cache_root.rglob("*.pdf"))
    assert not (paths.system_data / "config" / "current-input-source.json").exists()


def test_import_remote_merged_archive_pdfs_rolls_back_on_state_save_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    cache_root = paths.system_data / "repository-cache" / "wecom" / "merged-rework"
    preserved_session = cache_root / "preserve-session" / "合并完成" / "20260719_保留批次"
    preserved_session.mkdir(parents=True)
    _write_pdf(preserved_session / "保留.pdf")

    def fail_save_current_input_source(*args, **kwargs):
        raise RuntimeError("state save failed")

    monkeypatch.setattr(
        workspace_import_service,
        "save_current_input_source",
        fail_save_current_input_source,
    )

    with pytest.raises(RuntimeError, match="state save failed"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/产品A.pdf"],
        )

    assert not any(paths.merged_documents.glob("*.pdf"))
    assert not (paths.system_data / "config" / "current-input-source.json").exists()
    assert preserved_session.is_dir()
    assert (preserved_session / "保留.pdf").is_file()
    assert not list(cache_root.glob("*/合并完成/20260720_历史批次"))
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))


def test_import_remote_merged_archive_pdfs_rejects_empty_batch_without_top_level_pdf(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_空批次"
    (batch_dir / "nested").mkdir(parents=True)
    _write_pdf(batch_dir / "nested" / "产品A.pdf")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="未发现"):
        import_remote_merged_archive_pdfs(paths, adapter, "合并完成/20260720_空批次", [])

    assert not any(paths.merged_documents.iterdir())


def test_import_remote_merged_archive_pdfs_rejects_non_pdf_selection(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    (batch_dir / "说明.txt").write_text("not pdf", encoding="utf-8")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="PDF"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/说明.txt"],
        )


def test_import_remote_merged_archive_pdfs_rejects_nested_selected_pdf(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    (batch_dir / "nested").mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    _write_pdf(batch_dir / "nested" / "产品B.pdf")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="顶层"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/nested/产品B.pdf"],
        )


def test_import_remote_merged_archive_pdfs_rejects_selected_batch_directory_link_escape(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    external_root = tmp_path / "outside"
    batch_parent = remote_root / "合并完成"
    batch_parent.mkdir(parents=True)
    (external_root / "外部批次").mkdir(parents=True)
    _write_pdf(external_root / "外部批次" / "产品A.pdf")
    _create_directory_link_or_skip(batch_parent / "20260720_历史批次", external_root / "外部批次")
    adapter = LocalRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="非法"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/产品A.pdf"],
        )

    assert not any(paths.merged_documents.iterdir())


def test_persist_remote_reference_batch_keeps_pdf_files_with_uppercase_extension(
    tmp_path: Path,
) -> None:
    from app.services.remote_merged_import_service import _persist_remote_reference_batch

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    _write_pdf(staging_root / "产品A.PDF")
    _write_pdf(staging_root / "产品B.pdf")

    reference_dir = _persist_remote_reference_batch(
        paths,
        "合并完成/20260720_历史批次",
        staging_root,
    )

    assert sorted(path.name for path in reference_dir.iterdir()) == ["产品A.PDF", "产品B.pdf"]


def test_import_lan_merged_archive_pdfs_downloads_selected_top_level_pdfs_into_lan_cache(
    tmp_path: Path,
) -> None:
    remote_root = tmp_path / "局域网归档"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "广供白芷.pdf")
    _write_pdf(batch_dir / "842白芷.PDF")
    adapter = LanFileRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    result = import_lan_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        [
            "合并完成/20260720_历史批次/广供白芷.pdf",
            "合并完成/20260720_历史批次/842白芷.PDF",
        ],
    )

    assert result.destination_directory == paths.merged_documents
    assert result.source_type == "remote_archive_merged"
    assert sorted(path.name for path in paths.merged_documents.iterdir()) == [
        "842白芷.PDF",
        "广供白芷.pdf",
    ]
    state = json.loads(
        (paths.system_data / "config" / "current-input-source.json").read_text(encoding="utf-8")
    )
    reference_dir = Path(state["source_reference"])
    assert state["source_type"] == "remote_archive_merged"
    assert reference_dir == result.source_reference
    assert reference_dir.is_dir()
    assert reference_dir.name == "20260720_历史批次"
    assert reference_dir.parent.name == "合并完成"
    assert reference_dir.parent.parent.name != "wecom"
    assert reference_dir.parent.parent.parent.name == "merged-rework"
    assert reference_dir.parent.parent.parent.parent.name == "lan"
    assert sorted(path.name for path in reference_dir.iterdir()) == [
        "842白芷.PDF",
        "广供白芷.pdf",
    ]


def test_import_lan_merged_archive_pdfs_uses_generic_service_for_unc_style_adapter_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.remote_merged_import_service as remote_merged_import_service

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    adapter = LanFileRepositoryAdapter(Path(r"\\server\share\资质归档"))
    captured: dict[str, object] = {}

    def fake_import(
        current_paths: ProjectPaths,
        current_adapter,
        remote_batch_directory: str,
        selected_remote_pdfs: list[str],
        *,
        cache_scope: str,
    ):
        captured["paths"] = current_paths
        captured["adapter_root"] = current_adapter.root
        captured["batch"] = remote_batch_directory
        captured["selected"] = tuple(selected_remote_pdfs)
        captured["cache_scope"] = cache_scope
        return "ok"

    monkeypatch.setattr(
        remote_merged_import_service, "_import_repository_merged_archive_pdfs", fake_import
    )

    result = import_lan_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品A.pdf"],
    )

    assert result == "ok"
    assert captured == {
        "paths": paths,
        "adapter_root": Path(r"\\server\share\资质归档"),
        "batch": "合并完成/20260720_历史批次",
        "selected": ("合并完成/20260720_历史批次/产品A.pdf",),
        "cache_scope": "lan",
    }


def test_import_lan_merged_archive_pdfs_uses_generic_service_for_drive_letter_adapter_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.remote_merged_import_service as remote_merged_import_service

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    adapter = LanFileRepositoryAdapter(Path(r"Z:\资质归档"))
    captured: dict[str, object] = {}

    def fake_import(
        current_paths: ProjectPaths,
        current_adapter,
        remote_batch_directory: str,
        selected_remote_pdfs: list[str],
        *,
        cache_scope: str,
    ):
        captured["paths"] = current_paths
        captured["adapter_root"] = current_adapter.root
        captured["batch"] = remote_batch_directory
        captured["selected"] = tuple(selected_remote_pdfs)
        captured["cache_scope"] = cache_scope
        return "ok"

    monkeypatch.setattr(
        remote_merged_import_service, "_import_repository_merged_archive_pdfs", fake_import
    )

    result = import_lan_merged_archive_pdfs(
        paths,
        adapter,
        "合并完成/20260720_历史批次",
        ["合并完成/20260720_历史批次/产品A.pdf"],
    )

    assert result == "ok"
    assert captured == {
        "paths": paths,
        "adapter_root": Path(r"Z:\资质归档"),
        "batch": "合并完成/20260720_历史批次",
        "selected": ("合并完成/20260720_历史批次/产品A.pdf",),
        "cache_scope": "lan",
    }


def test_import_lan_merged_archive_pdfs_rolls_back_when_remote_directory_is_not_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "局域网归档"
    batch_dir = remote_root / "合并完成" / "20260720_只读批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LanFileRepositoryAdapter(remote_root)

    def deny_download(*args, **kwargs):
        return DownloadResult(
            status=RepositoryStatus.PERMISSION_DENIED,
            remote_ref="合并完成/20260720_只读批次/产品A.pdf",
            message="局域网共享目录为只读。",
        )

    monkeypatch.setattr(adapter, "download", deny_download)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="只读"):
        import_lan_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_只读批次",
            ["合并完成/20260720_只读批次/产品A.pdf"],
        )

    assert not any(paths.merged_documents.glob("*.pdf"))
    assert not (paths.system_data / "config" / "current-input-source.json").exists()
    assert not any((paths.system_data / "repository-cache" / "lan" / "merged-rework").glob("*"))
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))


def test_import_lan_merged_archive_pdfs_rolls_back_only_current_session_when_cache_copy_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.remote_merged_import_service as remote_merged_import_service

    remote_root = tmp_path / "局域网归档"
    batch_dir = remote_root / "合并完成" / "20260720_历史批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LanFileRepositoryAdapter(remote_root)

    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    cache_root = paths.system_data / "repository-cache" / "lan" / "merged-rework"
    preserved_session = cache_root / "preserved-session" / "合并完成" / "20260719_保留批次"
    preserved_session.mkdir(parents=True)
    _write_pdf(preserved_session / "保留.pdf")
    original_copy2 = remote_merged_import_service.shutil.copy2

    def fail_copy2(source: Path, target: Path, *args, **kwargs):
        if Path(target).name == "产品A.pdf":
            raise PermissionError("文件被占用")
        return original_copy2(source, target, *args, **kwargs)

    monkeypatch.setattr(remote_merged_import_service.shutil, "copy2", fail_copy2)

    with pytest.raises(PermissionError, match="占用"):
        import_lan_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_历史批次",
            ["合并完成/20260720_历史批次/产品A.pdf"],
        )

    assert not any(paths.merged_documents.glob("*.pdf"))
    assert not (paths.system_data / "config" / "current-input-source.json").exists()
    assert preserved_session.is_dir()
    assert (preserved_session / "保留.pdf").is_file()
    assert not list(cache_root.glob("*/合并完成/20260720_历史批次"))
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))


def test_import_remote_merged_archive_rejects_truncated_download_before_workspace_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_root = tmp_path / "wecom-archive"
    batch_dir = remote_root / "合并完成" / "20260720_校验批次"
    batch_dir.mkdir(parents=True)
    _write_pdf(batch_dir / "产品A.pdf")
    adapter = LocalRepositoryAdapter(remote_root)
    original_download = adapter.download

    def truncate_after_download(remote_ref: str, local_target: Path):
        result = original_download(remote_ref, local_target)
        local_target.write_bytes(local_target.read_bytes()[:32])
        return result

    monkeypatch.setattr(adapter, "download", truncate_after_download)
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()

    with pytest.raises(WorkspaceImportError, match="完整性校验失败"):
        import_remote_merged_archive_pdfs(
            paths,
            adapter,
            "合并完成/20260720_校验批次",
            ["合并完成/20260720_校验批次/产品A.pdf"],
        )

    assert not any(paths.merged_documents.iterdir())
    assert not (paths.system_data / "config" / "current-input-source.json").exists()
    assert not any((paths.system_data / "repository-cache" / "wecom" / "merged-rework").glob("*"))
    assert not any(paths.system_data.joinpath("temp").glob("remote-merged-*"))
