from __future__ import annotations

import shutil
import tempfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    RepositoryAdapter,
    RepositoryStatus,
    _normalize_relative_path,
)
from app.services.input_source_state_service import MergedSourceType
from app.services.remote_download_integrity import (
    RemoteDownloadIntegrityError,
    verify_download_result,
    verify_download_set,
)
from app.services.workspace_import_service import (
    WorkspaceImportError,
    WorkspaceImportResult,
    import_downloaded_premerged_pdfs,
)

_ALLOWED_CACHE_SCOPES = frozenset({"wecom", "lan"})


def import_remote_merged_archive_pdfs(
    paths: ProjectPaths,
    adapter: RepositoryAdapter,
    remote_batch_directory: str,
    selected_remote_pdfs: list[str],
) -> WorkspaceImportResult:
    return _import_repository_merged_archive_pdfs(
        paths,
        adapter,
        remote_batch_directory,
        selected_remote_pdfs,
        cache_scope="wecom",
    )


def import_lan_merged_archive_pdfs(
    paths: ProjectPaths,
    adapter: RepositoryAdapter,
    remote_batch_directory: str,
    selected_remote_pdfs: list[str],
) -> WorkspaceImportResult:
    return _import_repository_merged_archive_pdfs(
        paths,
        adapter,
        remote_batch_directory,
        selected_remote_pdfs,
        cache_scope="lan",
    )


def _import_repository_merged_archive_pdfs(
    paths: ProjectPaths,
    adapter: RepositoryAdapter,
    remote_batch_directory: str,
    selected_remote_pdfs: list[str],
    *,
    cache_scope: str,
) -> WorkspaceImportResult:
    if any(paths.merged_documents.iterdir()):
        raise WorkspaceImportError("工作区的“合并完成”已有内容，请先清空工作区后再导入。")

    normalized_scope = _normalize_cache_scope(cache_scope)
    normalized_batch = _normalize_remote_batch_directory(remote_batch_directory)
    available_pdfs = _list_top_level_batch_pdfs(adapter, normalized_batch)
    if not available_pdfs:
        raise WorkspaceImportError("远端合并批次内未发现顶层 PDF 文件。")

    selected_pdfs = _normalize_selected_remote_pdfs(
        normalized_batch,
        selected_remote_pdfs,
        available_pdfs,
    )

    temp_root = paths.resolve_relative(Path("系统数据") / "temp")
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_root, prefix="remote-merged-") as temporary_directory:
        staging_root = Path(temporary_directory) / "merged"
        staging_root.mkdir(parents=True, exist_ok=True)

        downloaded_targets: list[Path] = []
        for remote_ref in selected_pdfs:
            local_target = staging_root / PurePosixPath(remote_ref).name
            result = adapter.download(remote_ref, local_target)
            if result.status is not RepositoryStatus.OK:
                status_message = _status_message(result.status, result.message)
                raise WorkspaceImportError(
                    f"远端已合并文件下载失败：{remote_ref}：{status_message}"
                )
            try:
                verify_download_result(remote_ref, local_target, result)
            except RemoteDownloadIntegrityError as exc:
                raise WorkspaceImportError(
                    f"远端已合并文件完整性校验失败：{exc}"
                ) from exc
            downloaded_targets.append(local_target)
        try:
            verify_download_set(staging_root, downloaded_targets)
        except RemoteDownloadIntegrityError as exc:
            raise WorkspaceImportError(
                f"远端已合并文件完整性校验失败：{exc}"
            ) from exc

        reference_dir = _persist_remote_reference_batch(
            paths,
            normalized_batch,
            staging_root,
            cache_scope=normalized_scope,
        )
        try:
            return import_downloaded_premerged_pdfs(
                paths,
                staging_root,
                source_type=MergedSourceType.REMOTE_ARCHIVE,
                source_reference=reference_dir,
            )
        except Exception:
            _cleanup_reference_batch(reference_dir)
            raise


def _normalize_cache_scope(cache_scope: str) -> str:
    normalized_scope = str(cache_scope).strip().casefold()
    if normalized_scope not in _ALLOWED_CACHE_SCOPES:
        raise WorkspaceImportError(f"远端合并返工缓存范围不受支持：{cache_scope}")
    return normalized_scope


def _normalize_remote_batch_directory(remote_batch_directory: str) -> str:
    try:
        normalized = _normalize_relative_path(remote_batch_directory)
    except ValueError as exc:
        raise WorkspaceImportError(f"远端合并批次路径非法：{exc}") from exc

    parts = PurePosixPath(normalized).parts
    if len(parts) != 2 or parts[0] != "合并完成":
        raise WorkspaceImportError("远端历史返工只能选择“合并完成/日期批次”目录。")
    return normalized


def _list_top_level_batch_pdfs(adapter: RepositoryAdapter, normalized_batch: str) -> dict[str, str]:
    listing = adapter.list_sources(normalized_batch)
    if listing.status is not RepositoryStatus.OK:
        status_message = _status_message_for_batch(listing.status, listing.message)
        raise WorkspaceImportError(f"远端合并批次读取失败：{normalized_batch}：{status_message}")

    available: dict[str, str] = {}
    batch_path = PurePosixPath(normalized_batch)
    for entry in listing.entries:
        try:
            relative_path = _normalize_relative_path(entry.relative_path)
        except ValueError as exc:
            raise WorkspaceImportError(f"远端合并批次路径非法：{exc}") from exc

        entry_path = PurePosixPath(relative_path)
        if entry_path.parent != batch_path:
            raise WorkspaceImportError(f"远端合并批次路径非法：{relative_path}")
        if entry.is_directory or entry_path.suffix.casefold() != ".pdf":
            continue

        dedupe_key = relative_path.casefold()
        if dedupe_key in available:
            raise WorkspaceImportError(f"同一次导入中存在重复远端条目：{relative_path}")
        available[dedupe_key] = relative_path
    return available


def _normalize_selected_remote_pdfs(
    normalized_batch: str,
    selected_remote_pdfs: list[str],
    available_pdfs: dict[str, str],
) -> tuple[str, ...]:
    if not selected_remote_pdfs:
        raise WorkspaceImportError("请先选择至少一个远端已合并 PDF。")

    batch_path = PurePosixPath(normalized_batch)
    seen: set[str] = set()
    selected: list[str] = []
    for remote_pdf in selected_remote_pdfs:
        try:
            normalized = _normalize_relative_path(remote_pdf)
        except ValueError as exc:
            raise WorkspaceImportError(f"远端已合并文件路径非法：{exc}") from exc

        pdf_path = PurePosixPath(normalized)
        if pdf_path.parent != batch_path:
            raise WorkspaceImportError("远端历史返工只能选择批次目录顶层的 PDF。")
        if pdf_path.suffix.casefold() != ".pdf":
            raise WorkspaceImportError(f"只支持选择 PDF 文件：{pdf_path.name}")

        dedupe_key = normalized.casefold()
        if dedupe_key in seen:
            raise WorkspaceImportError(f"同一次导入中存在重复远端条目：{normalized}")
        if dedupe_key not in available_pdfs:
            raise WorkspaceImportError(f"所选 PDF 不存在或不在批次目录顶层：{pdf_path.name}")
        seen.add(dedupe_key)
        selected.append(available_pdfs[dedupe_key])
    return tuple(selected)


def _persist_remote_reference_batch(
    paths: ProjectPaths,
    normalized_batch: str,
    staging_root: Path,
    *,
    cache_scope: str = "wecom",
) -> Path:
    batch_name = PurePosixPath(normalized_batch).name
    normalized_scope = _normalize_cache_scope(cache_scope)
    cache_root = paths.system_data / "repository-cache" / normalized_scope / "merged-rework"
    session_root = cache_root / uuid4().hex
    reference_dir = session_root / "合并完成" / batch_name
    try:
        reference_dir.mkdir(parents=True, exist_ok=False)
        staged_pdfs = sorted(
            (
                path
                for path in staging_root.iterdir()
                if path.is_file() and path.suffix.casefold() == ".pdf"
            ),
            key=lambda path: path.name.casefold(),
        )
        for staged_pdf in staged_pdfs:
            shutil.copy2(staged_pdf, reference_dir / staged_pdf.name)
    except Exception:
        _cleanup_reference_batch(reference_dir)
        raise
    return reference_dir.resolve()


def _cleanup_reference_batch(reference_dir: Path) -> None:
    reference_dir = Path(reference_dir)
    cleanup_root = reference_dir.parents[1] if len(reference_dir.parents) >= 2 else reference_dir
    shutil.rmtree(cleanup_root, ignore_errors=True)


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


def _status_message_for_batch(status: RepositoryStatus, message: str) -> str:
    if status is RepositoryStatus.NOT_FOUND:
        return "批次目录不存在或不是目录。"
    if status is RepositoryStatus.INVALID_PATH:
        return "远端路径非法。"
    return _status_message(status, message)
