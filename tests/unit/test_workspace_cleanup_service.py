import shutil
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.input_source_state_service import (
    InputSourceState,
    MergedSourceType,
    current_input_source_path,
    save_current_input_source,
)
from app.services.merge_result_state_service import (
    MergeResultState,
    current_merge_result_path,
    save_current_merge_result,
)
from app.services.stamp_retry_service import pending_stamp_retry_path
from app.services.workspace_cleanup_service import (
    WorkspaceCleanupError,
    clear_workspace,
    inspect_workspace_cleanup,
)


def _write_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_clear_workspace_accepts_stamp_specific_archive_without_coupling_cleanup(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.original_documents / "产品A" / "原始.pdf", b"source")
    _write_file(paths.merged_documents / "产品A.pdf", b"merged")
    _write_file(paths.stamped_documents / "产品A.pdf", b"stamped")
    report = paths.reports / "merge-report.csv"
    _write_file(report, b"report")
    batch_name = "20260712_测试批次"
    archive_dir = paths.completed_archives / "已盖章的" / "广供检测章" / batch_name
    archived_pdf = archive_dir / "产品A.pdf"
    _write_file(archived_pdf, b"stamped archive")
    merged_archive = paths.completed_archives / "合并完成" / batch_name / "产品A.pdf"
    _write_file(merged_archive, b"merged archive")

    preview = inspect_workspace_cleanup(paths)
    result = clear_workspace(paths, archive_dir=archive_dir)

    assert preview.total_files == 3
    assert result.removed_files == 3
    assert list(paths.original_documents.rglob("*")) == []
    assert list(paths.merged_documents.rglob("*")) == []
    assert list(paths.stamped_documents.rglob("*")) == []
    assert report.read_bytes() == b"report"
    assert archived_pdf.read_bytes() == b"stamped archive"
    assert merged_archive.read_bytes() == b"merged archive"


def test_clear_workspace_rejects_missing_completed_archive_and_preserves_working_files(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged = paths.merged_documents / "产品A.pdf"
    _write_file(merged, b"merged")

    with pytest.raises(WorkspaceCleanupError, match="尚未完成归档"):
        clear_workspace(
            paths, archive_dir=paths.completed_archives / "已盖章的" / "广供检测章" / "missing"
        )

    assert merged.read_bytes() == b"merged"


def test_clear_workspace_rejects_archive_root_or_old_layout(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged = paths.merged_documents / "产品A.pdf"
    _write_file(merged, b"merged")
    _write_file(paths.completed_archives / "20260712_测试批次" / "产品A.pdf", b"old archive")

    with pytest.raises(WorkspaceCleanupError, match="归档批次"):
        clear_workspace(paths, archive_dir=paths.completed_archives / "20260712_测试批次")

    assert merged.read_bytes() == b"merged"


def test_clear_workspace_allows_confirmed_cleanup_without_archive(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.original_documents / "产品A" / "原始.pdf", b"source")
    _write_file(paths.merged_documents / "产品A.pdf", b"merged")
    _write_file(paths.stamped_documents / "产品A.pdf", b"stamped")
    report = paths.reports / "运行日志.txt"
    _write_file(report, b"keep-report")

    result = clear_workspace(paths, archive_dir=None)

    assert result.removed_files == 3
    assert list(paths.original_documents.rglob("*")) == []
    assert list(paths.merged_documents.rglob("*")) == []
    assert list(paths.stamped_documents.rglob("*")) == []
    assert report.read_bytes() == b"keep-report"


def test_clear_workspace_rotates_working_roots_before_deleting_locked_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    locked_product = paths.original_documents / "产品A"
    _write_file(locked_product / "原始.pdf", b"source")
    _write_file(paths.merged_documents / "产品A.pdf", b"merged")

    real_rmtree = shutil.rmtree

    def fail_when_deleting_product_directly(path: Path, *args, **kwargs) -> None:
        if Path(path) == locked_product:
            raise PermissionError(5, "拒绝访问", str(path))
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_when_deleting_product_directly)

    result = clear_workspace(paths, archive_dir=None)

    assert result.removed_files == 2
    assert list(paths.original_documents.iterdir()) == []
    assert list(paths.merged_documents.iterdir()) == []
    assert list(paths.stamped_documents.iterdir()) == []


def test_cleanup_preview_tolerates_inaccessible_old_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.original_documents / "产品A" / "原始.pdf", b"source")

    real_rglob = Path.rglob

    def fail_for_old_original_documents(path: Path, pattern: str):
        if path == paths.original_documents:
            raise PermissionError(5, "拒绝访问", str(path))
        return real_rglob(path, pattern)

    monkeypatch.setattr(Path, "rglob", fail_for_old_original_documents)

    preview = inspect_workspace_cleanup(paths)

    original = next(item for item in preview.directories if item.name == "原始资质文档")
    assert original.file_count == 0
    assert original.byte_count == 0


def test_clear_workspace_continues_when_old_files_cannot_be_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.original_documents / "产品A" / "原始.pdf", b"source")

    real_rglob = Path.rglob

    def fail_for_old_original_documents(path: Path, pattern: str):
        if path == paths.original_documents and any(path.iterdir()):
            raise PermissionError(5, "拒绝访问", str(path))
        return real_rglob(path, pattern)

    monkeypatch.setattr(Path, "rglob", fail_for_old_original_documents)

    result = clear_workspace(paths, archive_dir=None)

    assert result.removed_files == 0
    assert list(paths.original_documents.iterdir()) == []
    assert list(paths.merged_documents.iterdir()) == []
    assert list(paths.stamped_documents.iterdir()) == []


def test_clear_workspace_keeps_new_roots_usable_when_retired_cleanup_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.original_documents / "产品A" / "原始.pdf", b"source")

    real_rmtree = shutil.rmtree

    def deny_retired_cleanup(path: Path, *args, **kwargs) -> None:
        if Path(path).name.startswith("workspace-cleanup-"):
            raise PermissionError(5, "拒绝访问", str(path))
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", deny_retired_cleanup)

    result = clear_workspace(paths, archive_dir=None)

    assert result.removed_files == 1
    assert list(paths.original_documents.iterdir()) == []
    assert list(paths.merged_documents.iterdir()) == []
    assert list(paths.stamped_documents.iterdir()) == []
    retired = list((paths.system_data / "temp").glob("workspace-cleanup-*"))
    assert len(retired) == 1
    assert (retired[0] / "原始资质文档" / "产品A" / "原始.pdf").read_bytes() == b"source"


def test_clear_workspace_rolls_back_all_roots_when_rotation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    source = paths.original_documents / "产品A" / "原始.pdf"
    merged = paths.merged_documents / "产品A.pdf"
    _write_file(source, b"source")
    _write_file(merged, b"merged")

    real_replace = Path.replace

    def fail_on_merged_root(path: Path, target: Path):
        if path == paths.merged_documents:
            raise PermissionError(5, "拒绝访问", str(path))
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_on_merged_root)

    with pytest.raises(WorkspaceCleanupError, match="原工作区已恢复"):
        clear_workspace(paths, archive_dir=None)

    assert source.read_bytes() == b"source"
    assert merged.read_bytes() == b"merged"
    assert paths.stamped_documents.is_dir()


def test_clear_workspace_does_not_require_matching_merged_archive(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged = paths.merged_documents / "产品A.pdf"
    _write_file(merged, b"merged")
    archive_dir = paths.completed_archives / "已盖章的" / "广供检测章" / "20260714_测试"
    _write_file(archive_dir / "产品A.pdf", b"stamped archive")

    result = clear_workspace(paths, archive_dir=archive_dir)

    assert result.removed_files == 1
    assert not merged.exists()
    assert (archive_dir / "产品A.pdf").read_bytes() == b"stamped archive"


def test_clear_workspace_removes_current_batch_state_but_keeps_pending_retry(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _write_file(paths.merged_documents / "产品A.pdf", b"merged")
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.ARCHIVE,
            source_reference=paths.completed_archives / "合并完成" / "old-batch",
            workspace_directory=paths.merged_documents,
        ),
    )
    save_current_merge_result(
        paths,
        MergeResultState(
            batch_name="old-batch",
            merged_count=1,
            failed_count=0,
            merged_directory=paths.merged_documents,
            report_path=None,
        ),
    )
    retry_state = pending_stamp_retry_path(paths)
    _write_file(retry_state, b"keep retry state")

    clear_workspace(paths)

    assert not current_input_source_path(paths).exists()
    assert not current_merge_result_path(paths).exists()
    assert retry_state.read_bytes() == b"keep retry state"
