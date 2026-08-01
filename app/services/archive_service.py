from __future__ import annotations

import csv
import hashlib
import os
import shutil
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

NORMAL_STATUS = "normal"
REVIEW_REQUIRED_STATUS = "review_required"
MANUAL_ACTION_REQUIRED_STATUS = "manual_action_required"
MERGED_DIR = "合并完成"
STAMPED_DIR = "已盖章的"
REPORT_DIR = "报告清单"

NORMAL_STATUSES = {"pdf"}
REVIEW_STATUSES = {
    "pdf-empty-password",
    "pdf-rebuilt-poppler",
    "pdf-blank-check-skipped",
    "image",
}
FAILED_STATUSES = {"failed"}
KNOWN_STATUSES = NORMAL_STATUSES | REVIEW_STATUSES | FAILED_STATUSES


@dataclass(frozen=True)
class ArchiveResult:
    counts: dict[str, int]
    merged_archive_dir: Path
    stamped_archive_dir: Path
    report_archive_dir: Path


@dataclass(frozen=True)
class MergedOnlyArchiveResult:
    merged_count: int
    merged_archive_dir: Path


def archive_merged_outputs(
    merged_dir: Path,
    completed_archives_root: Path,
    *,
    batch_name: str,
) -> MergedOnlyArchiveResult:
    """Archive merged masters without creating stamp-specific archive output."""
    merged_dir = Path(merged_dir)
    completed_archives_root = Path(completed_archives_root)
    batch_name = _validate_batch_name(batch_name)
    merged_archive_dir = completed_archives_root / MERGED_DIR / batch_name

    if merged_archive_dir.exists():
        raise FileExistsError(f"合并完成归档批次已存在：{merged_archive_dir}")

    merged_entries = _build_merged_archive_entries(merged_dir, merged_archive_dir)
    if not merged_entries:
        raise ValueError("合并完成目录中没有可归档的 PDF 文件。")

    targets = [target for _, target in merged_entries]
    _reject_existing_targets(targets)
    completed_archives_root.parent.mkdir(parents=True, exist_ok=True)
    published: list[Path] = []
    with tempfile.TemporaryDirectory(dir=completed_archives_root.parent) as temporary_directory:
        staged_root = Path(temporary_directory) / "archive"
        staged_files: list[tuple[Path, Path]] = []
        for source, target in merged_entries:
            staged_target = staged_root / target.relative_to(completed_archives_root)
            _copy_without_overwrite(source, staged_target)
            staged_files.append((staged_target, target))

        publication_manifest = _build_publication_manifest(staged_files)
        try:
            for staged_path, target in staged_files:
                _publish_staged_file(staged_path, target)
                published.append(target)
            _verify_published_files(publication_manifest)
        except Exception:
            for target in published:
                target.unlink(missing_ok=True)
            _remove_empty_archive_directories(completed_archives_root, targets)
            raise

    return MergedOnlyArchiveResult(
        merged_count=len(merged_entries),
        merged_archive_dir=merged_archive_dir,
    )


def archive_processed_outputs(
    stamped_dir: Path,
    report_csv: Path,
    completed_archives_root: Path,
    *,
    batch_name: str,
    stamp_name: str,
    merged_dir: Path | None = None,
) -> ArchiveResult:
    """Archive merged masters independently from stamp-specific finished files."""
    stamped_dir = Path(stamped_dir)
    report_csv = Path(report_csv)
    completed_archives_root = Path(completed_archives_root)
    merged_dir = Path(merged_dir) if merged_dir is not None else None
    batch_name = _validate_batch_name(batch_name)
    stamp_name = _validate_stamp_name(stamp_name)

    merged_archive_dir = completed_archives_root / MERGED_DIR / batch_name
    stamped_archive_dir = completed_archives_root / STAMPED_DIR / stamp_name / batch_name
    report_archive_dir = completed_archives_root / REPORT_DIR / stamp_name / batch_name
    product_statuses = _load_product_statuses(report_csv)
    entries = _build_archive_entries(stamped_dir, stamped_archive_dir, product_statuses)
    merged_entries = _build_merged_archive_entries(merged_dir, merged_archive_dir)
    merged_entries = _exclude_reusable_merged_archive(merged_entries, merged_archive_dir)
    new_targets = (
        [target for _, _, source, target in entries if source is not None]
        + [target for _, target in merged_entries]
        + [report_archive_dir / report_csv.name, report_archive_dir / "archive_summary.csv"]
    )
    _reject_existing_targets(new_targets)

    counts, summary_rows = _build_summary(entries, product_statuses)
    completed_archives_root.parent.mkdir(parents=True, exist_ok=True)
    published: list[Path] = []
    with tempfile.TemporaryDirectory(dir=completed_archives_root.parent) as temporary_directory:
        staged_root = Path(temporary_directory) / "archive"
        staged_files = _stage_archive_files(
            entries,
            merged_entries,
            report_csv,
            staged_root,
            completed_archives_root,
            report_archive_dir,
            summary_rows,
        )
        publication_manifest = _build_publication_manifest(staged_files)
        try:
            for staged_path, target in staged_files:
                _publish_staged_file(staged_path, target)
                published.append(target)
            _verify_published_files(publication_manifest)
        except Exception:
            for target in published:
                target.unlink(missing_ok=True)
            _remove_empty_archive_directories(completed_archives_root, new_targets)
            raise

    return ArchiveResult(
        counts=counts,
        merged_archive_dir=merged_archive_dir,
        stamped_archive_dir=stamped_archive_dir,
        report_archive_dir=report_archive_dir,
    )


def _validate_batch_name(batch_name: str) -> str:
    return _validate_directory_name(batch_name, "Archive batch name is invalid.")


def _validate_stamp_name(stamp_name: str) -> str:
    return _validate_directory_name(stamp_name, "Archive stamp name is invalid.")


def _validate_directory_name(value: str, error_message: str) -> str:
    clean_name = value.strip()
    forbidden = '<>:"/\\|?*'
    if (
        not clean_name
        or clean_name in {".", ".."}
        or Path(clean_name).name != clean_name
        or any(character in clean_name for character in forbidden)
        or any(ord(character) < 32 for character in clean_name)
    ):
        raise ValueError(error_message)
    return clean_name


def _build_summary(
    entries: list[tuple[str, str, Path | None, Path | None]],
    product_statuses: dict[str, set[str]],
) -> tuple[dict[str, int], list[dict[str, str]]]:
    summary_rows: list[dict[str, str]] = []
    counts = {
        NORMAL_STATUS: 0,
        REVIEW_REQUIRED_STATUS: 0,
        MANUAL_ACTION_REQUIRED_STATUS: 0,
    }
    for product, quality_status, source, _ in entries:
        counts[quality_status] += 1
        summary_rows.append(
            {
                "product": product,
                "quality_status": quality_status,
                "output_exists": "yes" if source is not None else "no",
                "statuses": "|".join(sorted(product_statuses[product])),
            }
        )
    return counts, summary_rows


def _stage_archive_files(
    entries: list[tuple[str, str, Path | None, Path | None]],
    merged_entries: list[tuple[Path, Path]],
    report_csv: Path,
    staged_root: Path,
    completed_archives_root: Path,
    report_archive_dir: Path,
    summary_rows: list[dict[str, str]],
) -> list[tuple[Path, Path]]:
    staged_files: list[tuple[Path, Path]] = []
    for _, _, source, target in entries:
        if source is None or target is None:
            continue
        staged_target = staged_root / target.relative_to(completed_archives_root)
        _copy_without_overwrite(source, staged_target)
        staged_files.append((staged_target, target))

    for source, target in merged_entries:
        staged_target = staged_root / target.relative_to(completed_archives_root)
        _copy_without_overwrite(source, staged_target)
        staged_files.append((staged_target, target))

    report_relative_dir = report_archive_dir.relative_to(completed_archives_root)
    staged_report = staged_root / report_relative_dir / report_csv.name
    _copy_without_overwrite(report_csv, staged_report)
    staged_files.append((staged_report, report_archive_dir / report_csv.name))

    staged_summary = staged_root / report_relative_dir / "archive_summary.csv"
    _write_summary_without_overwrite(staged_summary, summary_rows)
    staged_files.append((staged_summary, report_archive_dir / "archive_summary.csv"))
    return staged_files


def _load_product_statuses(report_csv: Path) -> dict[str, set[str]]:
    statuses: dict[str, set[str]] = defaultdict(set)
    with report_csv.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            product = row.get("product", "").strip()
            status = row.get("status", "").strip()
            if product:
                statuses[product].add(status)
    return statuses


def _build_archive_entries(
    stamped_dir: Path, stamped_archive_dir: Path, product_statuses: dict[str, set[str]]
) -> list[tuple[str, str, Path | None, Path | None]]:
    entries: list[tuple[str, str, Path | None, Path | None]] = []
    for product in sorted(product_statuses):
        output_pdf = stamped_dir / f"{product}.pdf"
        output_exists = output_pdf.is_file()
        level = _quality_status(product_statuses[product], output_exists)
        source = output_pdf if output_exists else None
        target = None if source is None else stamped_archive_dir / output_pdf.name
        entries.append((product, level, source, target))
    return entries


def _build_merged_archive_entries(
    merged_dir: Path | None, merged_archive_dir: Path
) -> list[tuple[Path, Path]]:
    if merged_dir is None:
        return []
    if not merged_dir.is_dir():
        raise FileNotFoundError(f"Merged PDF directory is unavailable: {merged_dir}")
    return [
        (source_pdf, merged_archive_dir / source_pdf.name)
        for source_pdf in sorted(merged_dir.glob("*.pdf"), key=lambda path: path.name.lower())
    ]


def _exclude_reusable_merged_archive(
    merged_entries: list[tuple[Path, Path]], merged_archive_dir: Path
) -> list[tuple[Path, Path]]:
    if not merged_archive_dir.exists():
        return merged_entries
    if not merged_archive_dir.is_dir():
        raise FileExistsError(f"合并归档路径已被文件占用：{merged_archive_dir}")

    expected_names = {source.name for source, _ in merged_entries}
    archived_files = {
        path.name: path for path in merged_archive_dir.glob("*.pdf") if path.is_file()
    }
    if set(archived_files) != expected_names:
        raise FileExistsError(f"合并归档批次已存在且文件清单不同：{merged_archive_dir}")

    for source, _ in merged_entries:
        if not _files_are_identical(source, archived_files[source.name]):
            raise FileExistsError(f"合并归档批次已存在且文件内容不同：{source.name}")
    return []


def _files_are_identical(left: Path, right: Path) -> bool:
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as left_handle, right.open("rb") as right_handle:
        while True:
            left_chunk = left_handle.read(1024 * 1024)
            right_chunk = right_handle.read(1024 * 1024)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


def _quality_status(statuses: set[str], output_exists: bool) -> str:
    if not output_exists or not statuses or statuses & FAILED_STATUSES:
        return MANUAL_ACTION_REQUIRED_STATUS
    if statuses - KNOWN_STATUSES:
        return MANUAL_ACTION_REQUIRED_STATUS
    if statuses & REVIEW_STATUSES:
        return REVIEW_REQUIRED_STATUS
    return NORMAL_STATUS


def _reject_existing_targets(targets: list[Path]) -> None:
    for target in targets:
        if target.exists():
            raise FileExistsError(f"Archive target already exists: {target}")


def _copy_without_overwrite(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(source, temporary)
        _publish_without_overwrite(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _write_summary_without_overwrite(target: Path, rows: list[dict[str, str]]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["product", "quality_status", "output_exists", "statuses"],
            )
            writer.writeheader()
            writer.writerows(rows)
        _publish_without_overwrite(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_staged_file(staged_path: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.publish")
    try:
        # Creating the file inside the final directory makes Windows inherit the
        # final directory ACL instead of retaining a staging-directory ACL.
        shutil.copy2(staged_path, temporary)
        _publish_without_overwrite(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_without_overwrite(temporary: Path, target: Path) -> None:
    if target.exists():
        raise FileExistsError(f"Archive target already exists: {target}")
    os.rename(temporary, target)


def _build_publication_manifest(
    staged_files: list[tuple[Path, Path]],
) -> list[tuple[Path, int, str]]:
    return [
        (target, staged_path.stat().st_size, _sha256(staged_path))
        for staged_path, target in staged_files
    ]


def _verify_published_files(manifest: list[tuple[Path, int, str]]) -> None:
    for target, expected_size, expected_sha256 in manifest:
        if not target.is_file():
            raise OSError(f"归档复验失败，目标文件不存在：{target}")
        if target.stat().st_size != expected_size or _sha256(target) != expected_sha256:
            raise OSError(f"归档复验失败，文件内容不一致：{target}")
        if expected_size <= 0:
            raise OSError(f"归档复验失败，目标文件为空：{target}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_empty_archive_directories(completed_archives_root: Path, targets: list[Path]) -> None:
    root = completed_archives_root.resolve()
    directories = {target.parent for target in targets}
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        current = directory
        while current != root:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent
