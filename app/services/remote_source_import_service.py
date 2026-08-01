from __future__ import annotations

import tempfile
from pathlib import Path, PurePosixPath

from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    RepositoryAdapter,
    RepositoryStatus,
    _normalize_relative_path,
)
from app.services.remote_download_integrity import (
    RemoteDownloadIntegrityError,
    verify_download_result,
    verify_download_set,
)
from app.services.workspace_import_service import (
    WorkspaceImportError,
    WorkspaceImportResult,
    import_source_directory,
)

_MAX_REMOTE_DIRECTORY_DEPTH = 64


def import_remote_source_directories(
    paths: ProjectPaths,
    adapter: RepositoryAdapter,
    remote_directories: list[str],
) -> WorkspaceImportResult:
    if any(paths.original_documents.iterdir()):
        raise WorkspaceImportError("工作区的“原始资质文档”已有内容，请先清空工作区后再导入。")

    selected_directories = _normalize_selected_directories(remote_directories)
    temp_root = paths.resolve_relative(Path("系统数据") / "temp")
    temp_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=temp_root, prefix="remote-source-") as temporary_directory:
        staging_root = Path(temporary_directory)
        download_plan: dict[str, tuple[str, str]] = {}
        for selected_directory in selected_directories:
            _collect_directory_downloads(
                adapter,
                selected_directory,
                selected_directory,
                download_plan,
                active_directory_markers=set(),
                depth=0,
            )

        if not download_plan:
            raise WorkspaceImportError("远端待合并资料未发现可下载文件。")

        downloaded_targets: list[Path] = []
        for _, (remote_ref, target_relative_path) in sorted(download_plan.items()):
            local_target = _build_local_target(staging_root, target_relative_path)
            result = adapter.download(remote_ref, local_target)
            if result.status is not RepositoryStatus.OK:
                status_message = _status_message(result.status, result.message)
                raise WorkspaceImportError(f"远端文件下载失败：{remote_ref}：{status_message}")
            try:
                verify_download_result(remote_ref, local_target, result)
            except RemoteDownloadIntegrityError as exc:
                raise WorkspaceImportError(f"远端文件完整性校验失败：{exc}") from exc
            downloaded_targets.append(local_target)
        try:
            verify_download_set(staging_root, downloaded_targets)
        except RemoteDownloadIntegrityError as exc:
            raise WorkspaceImportError(f"远端文件完整性校验失败：{exc}") from exc

        return import_source_directory(
            paths,
            staging_root,
            allow_workspace_internal_source=True,
        )


def _normalize_selected_directories(remote_directories: list[str]) -> tuple[str, ...]:
    if not remote_directories:
        raise WorkspaceImportError("请先选择至少一个远端产品文件夹。")

    seen: set[str] = set()
    normalized_directories: list[str] = []
    for remote_directory in remote_directories:
        try:
            normalized = _normalize_relative_path(remote_directory)
        except ValueError as exc:
            raise WorkspaceImportError(f"远端资料路径非法：{exc}") from exc

        if len(PurePosixPath(normalized).parts) != 1:
            raise WorkspaceImportError("远端待合并资料只能选择源文件根目录下的产品文件夹。")

        dedupe_key = normalized.casefold()
        if dedupe_key in seen:
            raise WorkspaceImportError(f"同一次导入中存在重复远端条目：{normalized}")
        seen.add(dedupe_key)
        normalized_directories.append(normalized)
    return tuple(normalized_directories)


def _collect_directory_downloads(
    adapter: RepositoryAdapter,
    selected_root: str,
    current_directory: str,
    download_plan: dict[str, tuple[str, str]],
    *,
    active_directory_markers: set[str],
    depth: int,
) -> None:
    if depth > _MAX_REMOTE_DIRECTORY_DEPTH:
        raise WorkspaceImportError(
            f"远端产品文件夹读取失败：{selected_root}：目录层级过深或存在目录循环。"
        )

    visit_marker = _build_directory_visit_marker(adapter, current_directory)
    if visit_marker is not None:
        if visit_marker in active_directory_markers:
            raise WorkspaceImportError(
                f"远端产品文件夹读取失败：{selected_root}：检测到目录循环，请检查目录链接或快捷方式。"
            )
        active_directory_markers.add(visit_marker)

    try:
        listing = adapter.list_sources(current_directory)
        if listing.status is not RepositoryStatus.OK:
            status_message = _status_message_for_directory(listing.status, listing.message)
            raise WorkspaceImportError(f"远端产品文件夹读取失败：{selected_root}：{status_message}")

        for entry in listing.entries:
            relative_path = _normalize_listed_relative_path(entry.relative_path)
            if not relative_path.startswith(f"{selected_root}/"):
                raise WorkspaceImportError(f"远端资料路径非法：{relative_path}")

            if entry.is_directory:
                _collect_directory_downloads(
                    adapter,
                    selected_root,
                    relative_path,
                    download_plan,
                    active_directory_markers=active_directory_markers,
                    depth=depth + 1,
                )
                continue

            plan_key = relative_path.casefold()
            if plan_key in download_plan:
                raise WorkspaceImportError(f"同一次导入中存在重复下载目标：{relative_path}")
            download_plan[plan_key] = (relative_path, relative_path)
    finally:
        if visit_marker is not None:
            active_directory_markers.discard(visit_marker)


def _build_directory_visit_marker(adapter: RepositoryAdapter, current_directory: str) -> str | None:
    adapter_root = getattr(adapter, "root", None)
    if adapter_root is None:
        return None

    root_path = Path(adapter_root)
    resolved_root = root_path.resolve(strict=False)
    normalized = _normalize_relative_path(current_directory, allow_empty=True)
    if normalized:
        candidate = root_path.joinpath(*PurePosixPath(normalized).parts)
    else:
        candidate = root_path
    resolved_candidate = candidate.resolve(strict=False)
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise WorkspaceImportError(f"远端资料路径非法：{current_directory}") from exc
    return str(resolved_candidate).casefold()


def _normalize_listed_relative_path(relative_path: str) -> str:
    try:
        return _normalize_relative_path(relative_path)
    except ValueError as exc:
        raise WorkspaceImportError(f"远端资料路径非法：{exc}") from exc


def _build_local_target(staging_root: Path, target_relative_path: str) -> Path:
    relative = PurePosixPath(target_relative_path)
    target_path = staging_root.joinpath(*relative.parts)
    resolved_root = staging_root.resolve()
    resolved_target = target_path.resolve(strict=False)
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise WorkspaceImportError(f"远端资料路径非法：{target_relative_path}") from exc
    return target_path


def _status_message(status: RepositoryStatus, message: str) -> str:
    if message:
        return message
    if status is RepositoryStatus.UNAVAILABLE:
        return "远端资料库当前不可用。"
    if status is RepositoryStatus.NOT_FOUND:
        return "文件不存在。"
    if status is RepositoryStatus.PERMISSION_DENIED:
        return "没有权限访问远端文件。"
    if status is RepositoryStatus.INVALID_PATH:
        return "远端路径非法。"
    if status is RepositoryStatus.CONFLICT:
        return "本地暂存目标冲突。"
    if status is RepositoryStatus.VERIFICATION_FAILED:
        return "文件校验失败。"
    return "远端文件读取失败。"


def _status_message_for_directory(status: RepositoryStatus, message: str) -> str:
    if status is RepositoryStatus.NOT_FOUND:
        return "产品文件夹不存在或不是目录。"
    if status is RepositoryStatus.INVALID_PATH:
        return "远端路径非法。"
    return _status_message(status, message)
