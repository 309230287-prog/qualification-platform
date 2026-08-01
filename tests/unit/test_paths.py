from pathlib import Path

import pytest

from app.core.paths import ProjectPaths, UnsafeProjectPath


def test_initialize_creates_standard_workspace_directories(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "资质整理项目")

    created = paths.initialize()

    assert paths.root.is_dir()
    assert paths.original_documents.is_dir()
    assert paths.merged_documents.is_dir()
    assert paths.stamped_documents.is_dir()
    assert paths.completed_archives.is_dir()
    assert paths.reports.is_dir()
    assert paths.system_data.is_dir()
    assert paths.completed_archives / "合并完成" in created
    assert paths.completed_archives / "已盖章的" in created
    assert paths.completed_archives / "报告清单" in created
    assert paths.system_data / "config" in created
    assert paths.system_data / "logs" in created
    assert paths.system_data / "temp" in created
    assert paths.system_data / "work" in created
    assert paths.system_data / "seals" in created
    assert not (paths.root / "查询结果").exists()
    assert not (paths.system_data / "database").exists()
    assert not (paths.system_data / "backups").exists()


def test_initialize_preserves_existing_files(tmp_path: Path) -> None:
    root = tmp_path / "资质整理项目"
    existing_file = root / "合并完成" / "历史合并文件.pdf"
    existing_file.parent.mkdir(parents=True)
    existing_file.write_bytes(b"unchanged")

    ProjectPaths(root).initialize()

    assert existing_file.read_bytes() == b"unchanged"


def test_resolve_relative_rejects_paths_outside_project_root(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "资质整理项目")

    with pytest.raises(UnsafeProjectPath):
        paths.resolve_relative(Path("..") / "outside.pdf")
