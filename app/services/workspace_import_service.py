from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.input_source_state_service import (
    InputSourceState,
    MergedSourceType,
    clear_current_input_source,
    save_current_input_source,
)
from app.services.product_merge_service import preprocess_merged_pdf
from app.services.scan_service import SourceDirectoryError, scan_source_directory


class WorkspaceImportError(ValueError):
    """Raised when external documents cannot be safely imported into a workspace."""


@dataclass(frozen=True)
class WorkspaceImportResult:
    source_directory: Path
    destination_directory: Path
    product_count: int
    file_count: int
    using_workspace_files: bool = False
    source_type: MergedSourceType | None = None
    source_reference: Path | None = None


def import_source_directory(
    paths: ProjectPaths,
    source_directory: Path,
    *,
    allow_workspace_internal_source: bool = False,
) -> WorkspaceImportResult:
    source_directory = _validate_external_directory(
        paths,
        source_directory,
        allow_workspace_internal_source=allow_workspace_internal_source,
    )
    _require_empty_destination(paths.original_documents, "原始资质文档")

    try:
        manifest = scan_source_directory(source_directory)
    except (OSError, SourceDirectoryError) as exc:
        raise WorkspaceImportError("待合并资料目录不可用，请重新选择。") from exc
    if not manifest.products:
        raise WorkspaceImportError("待合并资料目录未发现产品文件夹。")

    source_products = [product.source_directory for product in manifest.products]
    _copy_directories_into_workspace(paths, source_products, paths.original_documents)
    return WorkspaceImportResult(
        source_directory=source_directory,
        destination_directory=paths.original_documents,
        product_count=len(source_products),
        file_count=_count_files(paths.original_documents),
    )


def import_premerged_pdfs(paths: ProjectPaths, source_directory: Path) -> WorkspaceImportResult:
    source_directory = Path(source_directory)
    if not source_directory.is_dir():
        raise WorkspaceImportError("导入来源目录不存在或不是文件夹。")

    source_directory = source_directory.resolve()
    using_workspace_files = source_directory == paths.merged_documents.resolve()
    completed_archives = paths.completed_archives.resolve()
    using_archive_files = _is_within(source_directory, completed_archives)
    using_merged_archive = _is_within(
        source_directory, (paths.completed_archives / "合并完成").resolve()
    )
    if using_archive_files and not using_merged_archive:
        raise WorkspaceImportError("归档返工只能选择“归档/已完成文件/合并完成”下的批次目录。")

    if using_workspace_files:
        source_type = MergedSourceType.WORKSPACE
    elif using_merged_archive:
        source_type = MergedSourceType.ARCHIVE
    else:
        source_type = MergedSourceType.EXTERNAL

    if not using_workspace_files:
        if not using_archive_files:
            source_directory = _validate_external_directory(paths, source_directory)
        _require_empty_destination(paths.merged_documents, "合并完成")

    source_pdfs = sorted(
        (
            path
            for path in source_directory.iterdir()
            if path.is_file() and not path.is_symlink() and path.suffix.casefold() == ".pdf"
        ),
        key=lambda path: path.name.casefold(),
    )
    if not source_pdfs:
        raise WorkspaceImportError("已合并资料目录未发现 PDF 文件。")

    if not using_workspace_files:
        _copy_files_into_workspace(
            paths,
            source_pdfs,
            paths.merged_documents,
            preprocess=source_type is MergedSourceType.EXTERNAL,
        )
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=source_type,
            source_reference=source_directory,
            workspace_directory=paths.merged_documents,
        ),
    )
    return WorkspaceImportResult(
        source_directory=source_directory,
        destination_directory=paths.merged_documents,
        product_count=len(source_pdfs),
        file_count=len(source_pdfs),
        using_workspace_files=using_workspace_files,
        source_type=source_type,
        source_reference=source_directory,
    )


def import_downloaded_premerged_pdfs(
    paths: ProjectPaths,
    source_directory: Path,
    *,
    source_type: MergedSourceType,
    source_reference: Path,
) -> WorkspaceImportResult:
    source_directory = _validate_external_directory(
        paths,
        source_directory,
        allow_workspace_internal_source=True,
    )
    source_reference = Path(source_reference).resolve()
    _require_empty_destination(paths.merged_documents, "合并完成")

    source_pdfs = _collect_top_level_pdfs(source_directory)
    if not source_pdfs:
        raise WorkspaceImportError("已合并资料目录未发现 PDF 文件。")

    _copy_files_into_workspace(
        paths,
        source_pdfs,
        paths.merged_documents,
        preprocess=False,
    )
    try:
        save_current_input_source(
            paths,
            InputSourceState(
                source_type=source_type,
                source_reference=source_reference,
                workspace_directory=paths.merged_documents,
            ),
        )
    except Exception:
        clear_current_input_source(paths)
        _rollback_imported_files(paths.merged_documents, source_pdfs)
        raise
    return WorkspaceImportResult(
        source_directory=source_directory,
        destination_directory=paths.merged_documents,
        product_count=len(source_pdfs),
        file_count=len(source_pdfs),
        using_workspace_files=False,
        source_type=source_type,
        source_reference=source_reference,
    )


def import_selected_premerged_pdfs(
    paths: ProjectPaths, source_files: list[Path]
) -> WorkspaceImportResult:
    if not source_files:
        raise WorkspaceImportError("请先选择至少一个已合并 PDF。")

    resolved_files = [Path(source_file).resolve() for source_file in source_files]
    for source_file in resolved_files:
        if not source_file.is_file() or source_file.suffix.casefold() != ".pdf":
            raise WorkspaceImportError(f"选中的文件不是有效 PDF：{source_file.name}")

    completed_archives = paths.completed_archives.resolve()
    parent_directories = {
        source_file.parent.resolve()
        for source_file in sorted(resolved_files, key=lambda item: str(item.parent).casefold())
    }
    if len(parent_directories) != 1:
        raise WorkspaceImportError("一次只能从同一个合并批次中选择 PDF 进入盖章流程。")

    source_directory = next(iter(parent_directories))
    using_archive_files = _is_within(source_directory, completed_archives)
    using_merged_archive = _is_within(
        source_directory, (paths.completed_archives / "合并完成").resolve()
    )
    if using_archive_files and not using_merged_archive:
        raise WorkspaceImportError("归档返工只能选择“归档/已完成文件/合并完成”下的批次目录。")

    if source_directory == paths.merged_documents.resolve():
        source_type = MergedSourceType.WORKSPACE
    elif using_merged_archive:
        source_type = MergedSourceType.ARCHIVE
    else:
        source_type = MergedSourceType.EXTERNAL

    if not using_archive_files and source_type is MergedSourceType.EXTERNAL:
        _validate_external_directory(paths, source_directory)

    destination_directory = _phase2_handoff_directory(paths)
    _copy_files_into_workspace(
        paths,
        resolved_files,
        destination_directory,
        preprocess=source_type is MergedSourceType.EXTERNAL,
        replace=True,
    )

    save_current_input_source(
        paths,
        InputSourceState(
            source_type=source_type,
            source_reference=source_directory,
            workspace_directory=destination_directory,
        ),
    )
    return WorkspaceImportResult(
        source_directory=source_directory,
        destination_directory=destination_directory,
        product_count=len(resolved_files),
        file_count=len(resolved_files),
        using_workspace_files=False,
        source_type=source_type,
        source_reference=source_directory,
    )


def import_delivery_premerged_pdfs(
    paths: ProjectPaths,
    source_files: list[Path],
    *,
    delivery_batch_id: str,
) -> WorkspaceImportResult:
    if not delivery_batch_id.strip():
        raise WorkspaceImportError("交付批次编号不能为空。")
    if not source_files:
        raise WorkspaceImportError("请先选择至少一个已合并 PDF。")

    merged_archive_root = (paths.completed_archives / "合并完成").resolve()
    unique_by_name: dict[str, Path] = {}
    hashes_by_name: dict[str, str] = {}
    for raw_path in source_files:
        source_file = Path(raw_path).resolve()
        if not source_file.is_file() or source_file.suffix.casefold() != ".pdf":
            raise WorkspaceImportError(f"选中的文件不是有效 PDF：{source_file.name}")
        if not _is_within(source_file, merged_archive_root):
            raise WorkspaceImportError("交付换章只能使用“合并完成”正式归档中的 PDF。")
        digest = _sha256(source_file)
        existing_hash = hashes_by_name.get(source_file.name.casefold())
        if existing_hash is not None and existing_hash != digest:
            raise WorkspaceImportError(
                f"选中项存在同名但内容不同的文件：{source_file.name}，请先调整选择。"
            )
        key = source_file.name.casefold()
        hashes_by_name[key] = digest
        unique_by_name.setdefault(key, source_file)

    selected_files = sorted(unique_by_name.values(), key=lambda path: path.name.casefold())
    destination_directory = _phase2_handoff_directory(paths)
    _copy_files_into_workspace(
        paths,
        selected_files,
        destination_directory,
        preprocess=False,
        replace=True,
    )
    source_file_map = {
        source_file.name: str(source_file) for source_file in selected_files
    }
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.DELIVERY,
            source_reference=merged_archive_root,
            workspace_directory=destination_directory,
            delivery_batch_id=delivery_batch_id,
            source_files=source_file_map,
        ),
    )
    return WorkspaceImportResult(
        source_directory=merged_archive_root,
        destination_directory=destination_directory,
        product_count=len(selected_files),
        file_count=len(selected_files),
        using_workspace_files=False,
        source_type=MergedSourceType.DELIVERY,
        source_reference=merged_archive_root,
    )


def _collect_top_level_pdfs(source_directory: Path) -> list[Path]:
    return sorted(
        (
            path
            for path in source_directory.iterdir()
            if path.is_file() and not path.is_symlink() and path.suffix.casefold() == ".pdf"
        ),
        key=lambda path: path.name.casefold(),
    )


def _validate_external_directory(
    paths: ProjectPaths,
    source_directory: Path,
    *,
    allow_workspace_internal_source: bool = False,
) -> Path:
    source_directory = Path(source_directory)
    if not source_directory.is_dir():
        raise WorkspaceImportError("导入来源目录不存在或不是文件夹。")

    source_root = source_directory.resolve()
    workspace_root = paths.root.resolve()
    if _is_within(source_root, workspace_root) or _is_within(workspace_root, source_root):
        if allow_workspace_internal_source:
            allowed_temp_root = paths.resolve_relative(Path("系统数据") / "temp").resolve()
            if _is_within(source_root, allowed_temp_root):
                return source_root
        raise WorkspaceImportError("导入来源不能位于当前工作区内部或包含当前工作区。")
    return source_root


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_empty_destination(destination: Path, label: str) -> None:
    if any(destination.iterdir()):
        raise WorkspaceImportError(f"工作区的“{label}”已有内容，请先清空工作区后再导入。")


def _copy_directories_into_workspace(
    paths: ProjectPaths, source_directories: list[Path], destination: Path
) -> None:
    with _staging_directory(paths) as temporary_directory:
        staging_root = Path(temporary_directory)
        staged_items: list[Path] = []
        for source_directory in source_directories:
            staged_directory = staging_root / source_directory.name
            shutil.copytree(
                source_directory,
                staged_directory,
                copy_function=shutil.copy2,
                ignore=_ignore_symlinks,
            )
            staged_items.append(staged_directory)
        _publish_staged_items(staged_items, destination)


def _copy_files_into_workspace(
    paths: ProjectPaths,
    source_files: list[Path],
    destination: Path,
    *,
    preprocess: bool = False,
    replace: bool = False,
) -> None:
    with _staging_directory(paths) as temporary_directory:
        staging_root = Path(temporary_directory)
        staged_items: list[Path] = []
        for source_file in source_files:
            staged_file = staging_root / source_file.name
            try:
                if preprocess:
                    preprocess_merged_pdf(source_file, staged_file)
                else:
                    shutil.copy2(source_file, staged_file)
            except Exception as exc:
                raise WorkspaceImportError(f"PDF 预处理失败：{source_file.name}：{exc}") from exc
            staged_items.append(staged_file)
        _publish_staged_items(staged_items, destination, replace=replace)


def _staging_directory(paths: ProjectPaths):
    temp_root = paths.resolve_relative(Path("系统数据") / "temp")
    temp_root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=temp_root, prefix="import-")


def _rollback_imported_files(destination: Path, source_files: list[Path]) -> None:
    for source_file in reversed(source_files):
        published_item = destination / source_file.name
        if published_item.exists():
            _remove_published_item(destination, published_item)


def _phase2_handoff_directory(paths: ProjectPaths) -> Path:
    destination = paths.system_data / "phase2-handoff" / "merged"
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def _ignore_symlinks(directory: str, names: list[str]) -> set[str]:
    directory_path = Path(directory)
    cloud_control_names = {".wedrive", ".temp"}
    return {
        name
        for name in names
        if name.casefold() in cloud_control_names or (directory_path / name).is_symlink()
    }


def _publish_staged_items(
    staged_items: list[Path], destination: Path, *, replace: bool = False
) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    existing_items: list[Path] = []
    if replace:
        existing_items = list(destination.iterdir())
        for existing_item in existing_items:
            _remove_published_item(destination, existing_item)
    published: list[Path] = []
    try:
        for staged_item in staged_items:
            target = destination / staged_item.name
            if target.exists():
                raise WorkspaceImportError(f"工作区中已有同名资料：{target.name}")
            os.rename(staged_item, target)
            published.append(target)
    except Exception:
        for published_item in reversed(published):
            _remove_published_item(destination, published_item)
        raise


def _remove_published_item(destination: Path, published_item: Path) -> None:
    try:
        published_item.resolve().relative_to(destination.resolve())
    except ValueError as exc:
        raise WorkspaceImportError("导入回滚路径超出工作区。") from exc

    if published_item.is_dir():
        shutil.rmtree(published_item)
    else:
        published_item.unlink(missing_ok=True)


def _count_files(directory: Path) -> int:
    return sum(path.is_file() and not path.is_symlink() for path in directory.rglob("*"))
