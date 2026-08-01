from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths, UnsafeProjectPath
from app.services.input_source_state_service import clear_current_input_source
from app.services.merge_result_state_service import clear_current_merge_result


class WorkspaceCleanupError(ValueError):
    """Raised when the working directory cannot be safely cleared."""


@dataclass(frozen=True)
class WorkspaceCleanupDirectory:
    name: str
    path: Path
    file_count: int
    byte_count: int


@dataclass(frozen=True)
class WorkspaceCleanupPreview:
    directories: tuple[WorkspaceCleanupDirectory, ...]

    @property
    def total_files(self) -> int:
        return sum(directory.file_count for directory in self.directories)

    @property
    def total_bytes(self) -> int:
        return sum(directory.byte_count for directory in self.directories)


@dataclass(frozen=True)
class WorkspaceCleanupResult:
    removed_files: int
    removed_bytes: int


_WORKING_DIRECTORIES = (
    ("原始资质文档", "original_documents"),
    ("合并完成", "merged_documents"),
    ("已盖章的", "stamped_documents"),
)


def inspect_workspace_cleanup(paths: ProjectPaths) -> WorkspaceCleanupPreview:
    """Summarize only the fixed working directories that may be cleared."""
    return _inspect_workspace_cleanup(paths, tolerate_access_errors=True)


def _inspect_workspace_cleanup(
    paths: ProjectPaths, *, tolerate_access_errors: bool
) -> WorkspaceCleanupPreview:
    summaries = tuple(
        _summarize_directory(
            label,
            getattr(paths, attribute),
            tolerate_access_errors=tolerate_access_errors,
        )
        for label, attribute in _WORKING_DIRECTORIES
    )
    return WorkspaceCleanupPreview(directories=summaries)


def clear_workspace(
    paths: ProjectPaths, *, archive_dir: Path | None = None
) -> WorkspaceCleanupResult:
    """Clear fixed working directories, optionally validating a completed archive first."""
    if archive_dir is not None:
        _validate_completed_archive(paths, archive_dir)
    preview = _inspect_workspace_cleanup(paths, tolerate_access_errors=True)

    retired_root = _rotate_working_directories(paths)

    clear_current_input_source(paths)
    clear_current_merge_result(paths)

    _try_remove_retired_workspace(retired_root)

    remaining = inspect_workspace_cleanup(paths)
    if remaining.total_files:
        raise WorkspaceCleanupError("工作区未能完全清空，请检查文件是否被其他程序占用。")

    return WorkspaceCleanupResult(
        removed_files=preview.total_files,
        removed_bytes=preview.total_bytes,
    )


def _validate_completed_archive(paths: ProjectPaths, archive_dir: Path) -> None:
    archive_root = paths.completed_archives.resolve()
    completed_batch = Path(archive_dir).resolve()
    try:
        relative = completed_batch.relative_to(archive_root)
    except ValueError as exc:
        raise UnsafeProjectPath("归档目录不属于当前项目，不能清空工作区。") from exc

    parts = relative.parts
    is_merged_batch = len(parts) == 2 and parts[0] == "合并完成"
    is_stamped_batch = len(parts) == 3 and parts[0] == "已盖章的"
    if not (is_merged_batch or is_stamped_batch):
        raise WorkspaceCleanupError("必须选择当前项目中的有效归档批次目录。")
    if not completed_batch.is_dir():
        raise WorkspaceCleanupError("尚未完成归档，不能清空工作区。")


def _summarize_directory(
    name: str, directory: Path, *, tolerate_access_errors: bool = False
) -> WorkspaceCleanupDirectory:
    directory = Path(directory)
    if directory.exists() and not directory.is_dir():
        raise WorkspaceCleanupError(f"工作区目录被文件占用：{name}")

    file_count = 0
    byte_count = 0
    if directory.is_dir():
        try:
            for path in directory.rglob("*"):
                if path.is_file() or path.is_symlink():
                    file_count += 1
                    byte_count += path.stat().st_size
        except OSError as exc:
            if tolerate_access_errors:
                return WorkspaceCleanupDirectory(
                    name=name, path=directory, file_count=0, byte_count=0
                )
            raise WorkspaceCleanupError(f"无法读取工作区文件：{directory.name}") from exc

    return WorkspaceCleanupDirectory(
        name=name,
        path=directory,
        file_count=file_count,
        byte_count=byte_count,
    )


def _rotate_working_directories(paths: ProjectPaths) -> Path:
    """Atomically replace all active working roots with new empty directories."""
    temp_root = paths.resolve_relative(Path("系统数据") / "temp")
    temp_root.mkdir(parents=True, exist_ok=True)
    retired_root = Path(tempfile.mkdtemp(prefix="workspace-cleanup-", dir=temp_root))
    moved: list[tuple[Path, Path]] = []
    created: list[Path] = []

    try:
        for _label, attribute in _WORKING_DIRECTORIES:
            active = Path(getattr(paths, attribute))
            if active.exists() and not active.is_dir():
                raise WorkspaceCleanupError(f"工作区目录被文件占用：{active.name}")
            if not active.exists():
                active.mkdir(parents=True, exist_ok=True)
            retired = retired_root / active.name
            active.replace(retired)
            moved.append((active, retired))

        for active, _retired in moved:
            active.mkdir(parents=True, exist_ok=False)
            created.append(active)
    except Exception as exc:
        _rollback_working_directory_rotation(created, moved, retired_root)
        if isinstance(exc, WorkspaceCleanupError):
            raise
        raise WorkspaceCleanupError(
            "清空工作区失败，原工作区已恢复，请关闭占用资料的程序后重试。"
        ) from exc

    return retired_root


def _rollback_working_directory_rotation(
    created: list[Path], moved: list[tuple[Path, Path]], retired_root: Path
) -> None:
    rollback_errors: list[OSError] = []
    for active in reversed(created):
        try:
            active.rmdir()
        except OSError as exc:
            rollback_errors.append(exc)

    for active, retired in reversed(moved):
        try:
            if retired.exists() and not active.exists():
                retired.replace(active)
        except OSError as exc:
            rollback_errors.append(exc)

    try:
        retired_root.rmdir()
    except OSError:
        pass

    if rollback_errors:
        raise WorkspaceCleanupError(
            "清空工作区失败，并且自动恢复未完成；请不要继续导入，先联系维护人员。"
        ) from rollback_errors[0]


def _try_remove_retired_workspace(retired_root: Path) -> None:
    """Best-effort cleanup; inaccessible retired data must not block the new batch."""
    try:
        shutil.rmtree(retired_root)
    except OSError:
        # Keep it under 系统数据/temp for later administrator cleanup.
        return
