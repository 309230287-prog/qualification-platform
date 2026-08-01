from __future__ import annotations

import csv
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.services.archive_service import archive_merged_outputs, archive_processed_outputs
from app.services.input_source_state_service import (
    InputSourceState,
    MergedSourceType,
    is_archive_rework_source,
    load_current_input_source,
    save_current_input_source,
)
from app.services.merge_result_state_service import (
    MergeResultState,
    load_current_merge_result,
    mark_current_merge_result_archived,
    save_current_merge_result,
)
from app.services.product_merge_service import MergeIssue, merge_product_folders
from app.services.stamp_retry_service import (
    PendingStampRetry,
    RetryFailure,
    clear_pending_stamp_retry,
    load_pending_stamp_retry,
    save_pending_stamp_retry,
)
from app.services.stamp_service import StampFailure, stamp_folder_with_a4_normalization


class ProcessMode(StrEnum):
    SOURCE = "source"
    MERGED = "merged"


class ProcessError(ValueError):
    """Raised when the requested Phase One workflow cannot begin safely."""


@dataclass(frozen=True)
class WorkspaceMergeResult:
    batch_name: str
    merged_count: int
    failed_count: int
    merged_directory: Path
    report_path: Path
    issues: tuple[MergeIssue, ...]


@dataclass(frozen=True)
class MergedArchiveProcessResult:
    batch_name: str
    merged_count: int
    merged_archive_dir: Path
    already_archived: bool


@dataclass(frozen=True)
class ProcessResult:
    mode: ProcessMode
    merged_count: int
    stamped_count: int
    failed_count: int
    batch_name: str
    report_path: Path
    archive_dir: Path
    merged_archive_dir: Path
    report_archive_dir: Path
    archive_counts: dict[str, int]
    delivery_batch_id: str | None = None
    merged_source_files: dict[str, Path] = field(default_factory=dict)
    failed_files: dict[str, str] = field(default_factory=dict)

    @property
    def completion_status(self) -> str:
        if self.failed_count == 0:
            return "completed"
        if self.stamped_count > 0:
            return "partial"
        return "failed"


def generate_batch_name(
    paths: ProjectPaths, stamp_name: str, *, now: datetime | None = None
) -> str:
    timestamp = now or datetime.now()
    base_name = f"{timestamp:%Y%m%d_%H%M%S}_资质整理"
    merged_root = paths.completed_archives / "合并完成"
    stamped_root = paths.completed_archives / "已盖章的" / stamp_name
    report_root = paths.completed_archives / "处理报告" / stamp_name

    sequence = 1
    while True:
        candidate = base_name if sequence == 1 else f"{base_name}_{sequence:02d}"
        targets = (
            merged_root / candidate,
            stamped_root / candidate,
            report_root / candidate,
        )
        if not any(target.exists() for target in targets):
            return candidate
        sequence += 1


def generate_merged_batch_name(paths: ProjectPaths, *, now: datetime | None = None) -> str:
    timestamp = now or datetime.now()
    base_name = f"{timestamp:%Y%m%d_%H%M%S}_资质整理"
    merged_root = paths.completed_archives / "合并完成"
    sequence = 1
    while True:
        candidate = base_name if sequence == 1 else f"{base_name}_{sequence:02d}"
        if not (merged_root / candidate).exists():
            return candidate
        sequence += 1


def merge_workspace_sources(
    paths: ProjectPaths,
    *,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
) -> WorkspaceMergeResult:
    """Merge the imported source folders and stop before stamping or archiving."""
    if not paths.original_documents.is_dir():
        raise ProcessError("工作区未找到“原始资质文档”目录，请重新初始化工作区。")
    if any(paths.merged_documents.iterdir()):
        raise ProcessError("“合并完成”已有文件，请先清空工作区后再开始合并。")

    merge_result = merge_product_folders(
        paths.original_documents, paths.merged_documents, on_progress=on_progress
    )
    merged_count = len(merge_result.products)
    if not merged_count:
        raise ProcessError(
            "没有生成可合并的 PDF 文件，请查看合并报告："
            f"{merge_result.report_path}"
        )

    failed_count = len(merge_result.failed_products)
    batch_name = generate_merged_batch_name(paths)
    result = WorkspaceMergeResult(
        batch_name=batch_name,
        merged_count=merged_count,
        failed_count=failed_count,
        merged_directory=paths.merged_documents,
        report_path=merge_result.report_path,
        issues=merge_result.issues,
    )
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.WORKSPACE,
            source_reference=paths.merged_documents.resolve(),
            workspace_directory=paths.merged_documents.resolve(),
        ),
    )
    save_current_merge_result(
        paths,
        MergeResultState(
            batch_name=batch_name,
            merged_count=merged_count,
            failed_count=failed_count,
            merged_directory=paths.merged_documents.resolve(),
            report_path=merge_result.report_path.resolve(),
            issues=tuple(
                {
                    "product": item.product,
                    "status": item.status,
                    "reason": item.reason,
                    "path": item.path,
                    "suggested_action": item.suggested_action,
                }
                for item in merge_result.issues
            ),
        ),
    )
    return result


def retry_failed_workspace_merges(
    paths: ProjectPaths,
    *,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
) -> WorkspaceMergeResult:
    """Retry only products listed as failed by the latest workspace merge report."""
    current = load_current_merge_result(paths)
    if current is None or current.report_path is None or not current.report_path.is_file():
        raise ProcessError("没有找到可重试的合并失败清单。")

    failed_products = _failed_product_names_from_report(current.report_path)
    if not failed_products:
        raise ProcessError("当前合并批次没有需要重试的失败产品。")

    retry_result = merge_product_folders(
        paths.original_documents,
        paths.merged_documents,
        on_progress=on_progress,
        product_names=failed_products,
    )
    merged_count = len(list(paths.merged_documents.glob("*.pdf")))
    updated = MergeResultState(
        batch_name=current.batch_name,
        merged_count=merged_count,
        failed_count=len(retry_result.failed_products),
        merged_directory=paths.merged_documents.resolve(),
        report_path=retry_result.report_path.resolve(),
        issues=tuple(
            {
                "product": item.product,
                "status": item.status,
                "reason": item.reason,
                "path": item.path,
                "suggested_action": item.suggested_action,
            }
            for item in retry_result.issues
        ),
        archived=current.archived,
        merged_archive_dir=current.merged_archive_dir,
    )
    save_current_merge_result(paths, updated)
    return WorkspaceMergeResult(
        batch_name=updated.batch_name,
        merged_count=updated.merged_count,
        failed_count=updated.failed_count,
        merged_directory=paths.merged_documents,
        report_path=retry_result.report_path,
        issues=retry_result.issues,
    )


def _failed_product_names_from_report(report_path: Path) -> set[str]:
    try:
        with Path(report_path).open(encoding="utf-8-sig", newline="") as report_file:
            rows = csv.DictReader(report_file)
            return {
                str(row.get("product", "")).strip()
                for row in rows
                if str(row.get("status", "")).strip().lower() == "failed"
                and str(row.get("product", "")).strip()
            }
    except (OSError, csv.Error) as exc:
        raise ProcessError(f"无法读取合并失败清单：{exc}") from None


def archive_current_merged_outputs(paths: ProjectPaths) -> MergedArchiveProcessResult:
    """Archive the current merged workspace without starting the stamping flow."""
    document_dir = paths.merged_documents
    merged_files = sorted(document_dir.glob("*.pdf"), key=lambda path: path.name.lower())
    if not merged_files:
        raise ProcessError("当前工作区“合并完成”中没有可归档的 PDF 文件。")

    source_state = load_current_input_source(paths)
    if (
        source_state is not None
        and is_archive_rework_source(source_state.source_type)
        and source_state.workspace_directory.resolve() == document_dir.resolve()
    ):
        archive_reference = _validate_merged_archive_reference(paths, source_state.source_reference)
        _require_matching_merged_pdfs(document_dir, archive_reference)
        return MergedArchiveProcessResult(
            batch_name=archive_reference.name,
            merged_count=len(merged_files),
            merged_archive_dir=archive_reference,
            already_archived=True,
        )

    current_result = load_current_merge_result(paths)
    if (
        current_result is None
        or current_result.merged_directory.resolve() != document_dir.resolve()
        or current_result.merged_count != len(merged_files)
    ):
        current_result = MergeResultState(
            batch_name=generate_merged_batch_name(paths),
            merged_count=len(merged_files),
            failed_count=0,
            merged_directory=document_dir.resolve(),
            report_path=None,
        )
        save_current_merge_result(paths, current_result)

    if current_result.archived and current_result.merged_archive_dir is not None:
        archive_reference = _validate_merged_archive_reference(
            paths, current_result.merged_archive_dir
        )
        _require_matching_merged_pdfs(document_dir, archive_reference)
        return MergedArchiveProcessResult(
            batch_name=current_result.batch_name,
            merged_count=len(merged_files),
            merged_archive_dir=archive_reference,
            already_archived=True,
        )

    archive_result = archive_merged_outputs(
        document_dir,
        paths.completed_archives,
        batch_name=current_result.batch_name,
    )
    mark_current_merge_result_archived(paths, current_result, archive_result.merged_archive_dir)
    save_current_input_source(
        paths,
        InputSourceState(
            source_type=MergedSourceType.ARCHIVE,
            source_reference=archive_result.merged_archive_dir.resolve(),
            workspace_directory=document_dir.resolve(),
        ),
    )
    return MergedArchiveProcessResult(
        batch_name=current_result.batch_name,
        merged_count=archive_result.merged_count,
        merged_archive_dir=archive_result.merged_archive_dir,
        already_archived=False,
    )


def process_qualifications(
    paths: ProjectPaths,
    input_dir: Path,
    stamp_png: Path,
    *,
    mode: ProcessMode,
    batch_name: str | None = None,
    stamp_width_mm: float = 55.0,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
    reuse_merged_archive: Path | None = None,
    reuse_merged_files: dict[str, Path] | None = None,
    delivery_batch_id: str | None = None,
    previous_retry_failures: dict[str, RetryFailure] | None = None,
) -> ProcessResult:
    """Run one non-destructive Phase One batch through merge, stamp, and archive."""
    input_dir = Path(input_dir)
    stamp_png = Path(stamp_png)
    _validate_input_directory(input_dir)
    _validate_stamp(stamp_png)
    _validate_stamp_width(stamp_width_mm)
    batch_name = (
        generate_batch_name(paths, stamp_png.stem)
        if batch_name is None
        else _validate_batch_name(batch_name)
    )

    if mode is ProcessMode.SOURCE:
        merge_result = merge_product_folders(
            input_dir, paths.merged_documents, on_progress=on_progress
        )
        document_dir = paths.merged_documents
        merged_count = len(merge_result.products)
        report_path = merge_result.report_path
        if merge_result.failed_products:
            raise ProcessError(_merge_failure_message(merge_result, "已停止盖章和归档"))

    elif mode is ProcessMode.MERGED:
        document_dir = input_dir
        merged_count = len(list(document_dir.glob("*.pdf")))
        if not merged_count:
            raise ProcessError("已合并文件夹内没有 PDF 文件。")
        report_path = _write_premerged_report(document_dir, paths.reports, batch_name)
    else:
        raise ProcessError("不支持的处理模式。")

    merged_dir_for_archive: Path | None = document_dir
    merged_source_files: dict[str, Path] = {}
    merged_archive_reference = (
        _validate_merged_archive_reference(paths, reuse_merged_archive)
        if reuse_merged_archive is not None
        else None
    )
    if reuse_merged_files:
        merged_source_files = _validate_delivery_merged_sources(
            paths, document_dir, reuse_merged_files
        )
        if not delivery_batch_id:
            raise ProcessError("交付批次编号缺失，不能继续盖章。")
        merged_dir_for_archive = None
        merged_archive_reference = None
    elif merged_archive_reference is not None:
        merged_dir_for_archive = None
    elif mode is ProcessMode.MERGED:
        source_state = load_current_input_source(paths)
        if (
            source_state is not None
            and source_state.source_type is MergedSourceType.DELIVERY
            and source_state.workspace_directory.resolve() == document_dir.resolve()
        ):
            if not source_state.delivery_batch_id or not source_state.source_files:
                raise ProcessError("交付批次盖章上下文不完整，请返回资质搜索重新选择。")
            delivery_batch_id = source_state.delivery_batch_id
            merged_source_files = _validate_delivery_merged_sources(
                paths,
                document_dir,
                {name: Path(path) for name, path in source_state.source_files.items()},
            )
            merged_dir_for_archive = None
        elif source_state is not None and is_archive_rework_source(source_state.source_type):
            workspace_matches = source_state.workspace_directory.resolve() == document_dir.resolve()
            if workspace_matches:
                source_reference = _validate_merged_archive_reference(
                    paths, source_state.source_reference
                )
                _require_matching_merged_pdfs(document_dir, source_reference)
                merged_dir_for_archive = None
                merged_archive_reference = source_reference

    if not merged_count:
        raise ProcessError("没有生成可盖章的 PDF 文件，请查看合并报告。")

    stamped = stamp_folder_with_a4_normalization(
        document_dir,
        stamp_png,
        paths.stamped_documents,
        stamp_width_mm=stamp_width_mm,
        on_progress=on_progress,
    )
    if stamped.failed:
        _record_stamp_failures(report_path, stamped.failed)
    if on_progress is not None:
        on_progress(("archive", 0, 1, "", "正在归档"))
    archive_result = archive_processed_outputs(
        paths.stamped_documents,
        report_path,
        paths.completed_archives,
        batch_name=batch_name,
        stamp_name=stamp_png.stem,
        merged_dir=merged_dir_for_archive,
    )
    stable_merged_archive = (
        (paths.completed_archives / "合并完成").resolve()
        if merged_source_files
        else merged_archive_reference or archive_result.merged_archive_dir.resolve()
    )
    if stamped.failed:
        failed_at = datetime.now().isoformat(timespec="seconds")
        save_pending_stamp_retry(
            paths,
            PendingStampRetry(
                original_batch_name=batch_name,
                merged_archive_dir=stable_merged_archive,
                stamp_name=stamp_png.stem,
                stamp_png=stamp_png,
                stamp_width_mm=stamp_width_mm,
                failures=tuple(
                    _build_retry_failure(
                        item,
                        failed_at=failed_at,
                        previous=(previous_retry_failures or {}).get(item.source_pdf.name),
                    )
                    for item in stamped.failed
                ),
                delivery_batch_id=delivery_batch_id,
                source_files=(
                    {name: str(path) for name, path in merged_source_files.items()}
                    if merged_source_files
                    else None
                ),
            ),
        )
    if (
        merged_dir_for_archive is not None
        and document_dir.resolve() == paths.merged_documents.resolve()
        and archive_result.merged_archive_dir.is_dir()
    ):
        save_current_input_source(
            paths,
            InputSourceState(
                source_type=MergedSourceType.ARCHIVE,
                source_reference=archive_result.merged_archive_dir.resolve(),
                workspace_directory=paths.merged_documents.resolve(),
            ),
        )
    if on_progress is not None:
        on_progress(("archive", 1, 1, "", "归档完成"))
    return ProcessResult(
        mode=mode,
        merged_count=merged_count,
        stamped_count=len(stamped.succeeded),
        batch_name=batch_name,
        failed_count=len(stamped.failed),
        report_path=report_path,
        archive_dir=archive_result.stamped_archive_dir,
        merged_archive_dir=stable_merged_archive,
        report_archive_dir=archive_result.report_archive_dir,
        archive_counts=archive_result.counts,
        delivery_batch_id=delivery_batch_id,
        merged_source_files=merged_source_files,
        failed_files={
            item.source_pdf.name: item.error for item in stamped.failed
        },
    )


def retry_failed_qualifications(
    paths: ProjectPaths,
    *,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
) -> ProcessResult:
    pending = load_pending_stamp_retry(paths)
    if pending is None:
        raise ProcessError("当前没有需要重试的盖章失败文件。")

    temp_root = paths.system_data / "temp"
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp_root, prefix="stamp-retry-") as temp_directory:
        retry_input = Path(temp_directory) / "merged"
        retry_input.mkdir()
        for failure in pending.failures:
            source_pdf = (
                Path(pending.source_files[failure.file_name])
                if pending.source_files and failure.file_name in pending.source_files
                else pending.merged_archive_dir / failure.file_name
            )
            if not source_pdf.is_file():
                raise ProcessError(f"失败重试母版缺少文件：{failure.file_name}")
            shutil.copy2(source_pdf, retry_input / failure.file_name)

        result = process_qualifications(
            paths,
            retry_input,
            pending.stamp_png,
            mode=ProcessMode.MERGED,
            stamp_width_mm=pending.stamp_width_mm,
            on_progress=on_progress,
            reuse_merged_archive=pending.merged_archive_dir,
            reuse_merged_files=(
                {name: Path(path) for name, path in pending.source_files.items()}
                if pending.source_files
                else None
            ),
            delivery_batch_id=pending.delivery_batch_id,
            previous_retry_failures={item.file_name: item for item in pending.failures},
        )

    if result.failed_count == 0:
        clear_pending_stamp_retry(paths)
    return result


def _build_retry_failure(
    failure: StampFailure,
    *,
    failed_at: str,
    previous: RetryFailure | None,
) -> RetryFailure:
    if previous is None:
        return RetryFailure(
            file_name=failure.source_pdf.name,
            error=failure.error,
            product_name=failure.source_pdf.stem,
            retry_count=0,
            first_failed_at=failed_at,
            last_failed_at=failed_at,
        )
    return RetryFailure(
        file_name=failure.source_pdf.name,
        error=failure.error,
        product_name=previous.product_name or failure.source_pdf.stem,
        retry_count=previous.retry_count + 1,
        first_failed_at=previous.first_failed_at or failed_at,
        last_failed_at=failed_at,
    )


def _merge_failure_message(merge_result: object, action: str) -> str:
    failed_products = getattr(merge_result, "failed_products")
    failed_file_count = getattr(merge_result, "failed_file_count")
    report_path = getattr(merge_result, "report_path")
    return (
        f"合并失败：{len(failed_products)} 个产品、{failed_file_count} 个文件未完成，"
        f"{action}。请查看合并报告：{report_path}"
    )


def _validate_input_directory(input_dir: Path) -> None:
    if not input_dir.is_dir():
        raise ProcessError("待处理文件夹不可用，请重新选择。")


def _validate_stamp(stamp_png: Path) -> None:
    if not stamp_png.is_file() or stamp_png.suffix.lower() != ".png":
        raise ProcessError("电子章必须是可读取的 PNG 文件。")


def _validate_stamp_width(stamp_width_mm: float) -> None:
    if not 10 <= stamp_width_mm <= 100:
        raise ProcessError("电子章宽度必须在 10mm 到 100mm 之间。")


def _validate_batch_name(batch_name: str) -> str:
    clean_name = batch_name.strip()
    if not clean_name or Path(clean_name).name != clean_name:
        raise ProcessError("归档批次名称不可用。")
    return clean_name


def _validate_merged_archive_reference(paths: ProjectPaths, archive_dir: Path) -> Path:
    archive_dir = Path(archive_dir).resolve()
    if not archive_dir.is_dir():
        raise ProcessError("失败重试引用的合并母版不存在。")

    repository_cache_root = paths.system_data / "repository-cache"
    allowed_roots = (
        (paths.completed_archives / "合并完成").resolve(),
        (repository_cache_root / "wecom" / "merged-rework").resolve(),
        (repository_cache_root / "lan" / "merged-rework").resolve(),
    )
    for allowed_root in allowed_roots:
        try:
            archive_dir.relative_to(allowed_root)
        except ValueError:
            continue
        return archive_dir

    raise ProcessError("失败重试引用的合并母版不属于当前工作区归档。")


def _require_matching_merged_pdfs(workspace_dir: Path, archive_dir: Path) -> None:
    workspace_files = {path.name: path for path in workspace_dir.glob("*.pdf") if path.is_file()}
    archive_files = {path.name: path for path in archive_dir.glob("*.pdf") if path.is_file()}
    if not workspace_files or set(workspace_files) != set(archive_files):
        raise ProcessError("历史合并归档与当前工作区文件清单不一致，不能按已归档处理。")
    for name, workspace_file in workspace_files.items():
        archive_file = archive_files[name]
        if workspace_file.stat().st_size != archive_file.stat().st_size:
            raise ProcessError(f"历史合并归档文件内容不一致：{name}")
        with (
            workspace_file.open("rb") as workspace_handle,
            archive_file.open("rb") as archive_handle,
        ):
            while True:
                workspace_chunk = workspace_handle.read(1024 * 1024)
                archive_chunk = archive_handle.read(1024 * 1024)
                if workspace_chunk != archive_chunk:
                    raise ProcessError(f"历史合并归档文件内容不一致：{name}")
                if not workspace_chunk:
                    break


def _validate_delivery_merged_sources(
    paths: ProjectPaths,
    workspace_dir: Path,
    source_files: dict[str, Path],
) -> dict[str, Path]:
    workspace_files = {
        path.name: path.resolve() for path in workspace_dir.glob("*.pdf") if path.is_file()
    }
    normalized_sources = {
        str(name): Path(path).resolve() for name, path in source_files.items()
    }
    if not workspace_files or set(workspace_files) != set(normalized_sources):
        raise ProcessError("交付批次合并文件与当前盖章文件清单不一致。")
    merged_root = (paths.completed_archives / "合并完成").resolve()
    for name, source_file in normalized_sources.items():
        if Path(name).name != name or source_file.name != name or not source_file.is_file():
            raise ProcessError(f"交付批次来源文件不可用：{name}")
        try:
            source_file.relative_to(merged_root)
        except ValueError as exc:
            raise ProcessError(f"交付批次来源不属于合并完成归档：{name}") from exc
        _require_matching_file(workspace_files[name], source_file, name)
    return normalized_sources


def _require_matching_file(workspace_file: Path, archive_file: Path, name: str) -> None:
    if workspace_file.stat().st_size != archive_file.stat().st_size:
        raise ProcessError(f"历史合并归档文件内容不一致：{name}")
    with workspace_file.open("rb") as workspace_handle, archive_file.open("rb") as archive_handle:
        while True:
            workspace_chunk = workspace_handle.read(1024 * 1024)
            archive_chunk = archive_handle.read(1024 * 1024)
            if workspace_chunk != archive_chunk:
                raise ProcessError(f"历史合并归档文件内容不一致：{name}")
            if not workspace_chunk:
                break


def _write_premerged_report(document_dir: Path, reports_dir: Path, batch_name: str) -> Path:
    report_path = reports_dir / f"{batch_name}_已合并文件报告.csv"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_report = report_path.with_name(f".{report_path.name}.{uuid4().hex}.tmp")
    try:
        with temporary_report.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=["product", "file", "status", "pages", "error"]
            )
            writer.writeheader()
            for pdf_path in sorted(document_dir.glob("*.pdf"), key=lambda path: path.name.lower()):
                writer.writerow(
                    {
                        "product": pdf_path.stem,
                        "file": pdf_path.name,
                        "status": "pdf",
                        "pages": "",
                        "error": "",
                    }
                )
        os.replace(temporary_report, report_path)
    finally:
        temporary_report.unlink(missing_ok=True)
    return report_path


def _record_stamp_failures(report_path: Path, failures: tuple[StampFailure, ...]) -> None:
    fieldnames = ["product", "file", "status", "pages", "error"]
    with report_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))

    for failure in failures:
        rows.append(
            {
                "product": failure.source_pdf.stem,
                "file": failure.source_pdf.name,
                "status": "failed",
                "pages": "",
                "error": failure.error,
            }
        )

    temporary_report = report_path.with_name(f".{report_path.name}.{uuid4().hex}.tmp")
    try:
        with temporary_report.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary_report, report_path)
    finally:
        temporary_report.unlink(missing_ok=True)
