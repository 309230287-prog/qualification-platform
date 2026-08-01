from __future__ import annotations

import csv
import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.core.native_tools import (
    find_pdftoppm as _find_pdftoppm,
)
from app.core.native_tools import (
    run_hidden_subprocess,
)
from app.services.a4_service import A4_HEIGHT_PT, A4_WIDTH_PT, normalize_pdf_to_a4

PDF_EXTENSIONS = {".pdf"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
SKIP_FOLDER_NAMES = {"合并完成", "已盖章的", "验证样张", "页面尺寸检查_不修改"}
REBUILD_DPI = 150
BLANK_ANALYSIS_DPI = 72
BLANK_WHITE_THRESHOLD = 250
IMAGE_MARGIN_PT = 24
POPPLER_TIMEOUT_SECONDS = 120


class BlankPageDetectionUnavailable(RuntimeError):
    """Raised when a readable PDF cannot be checked for visually blank pages."""


@dataclass(frozen=True)
class MergeRecord:
    file: str
    status: str
    pages: int
    error: str


@dataclass(frozen=True)
class ProductMergeResult:
    product: str
    output_path: Path
    page_count: int
    records: tuple[MergeRecord, ...]


@dataclass(frozen=True)
class MergeIssue:
    product: str
    status: str
    reason: str
    path: str
    suggested_action: str


@dataclass(frozen=True)
class ProductFolderMergeResult:
    products: tuple[ProductMergeResult, ...]
    report_path: Path
    failed_products: tuple[str, ...]
    failed_file_count: int
    issues: tuple[MergeIssue, ...]


def preprocess_merged_pdf(source_path: Path, output_path: Path) -> tuple[int, str]:
    """Prepare one externally supplied merged PDF for stamping."""
    source_path = Path(source_path)
    output_path = Path(output_path)
    if output_path.exists():
        raise FileExistsError("预处理结果已存在，不能覆盖。")

    writer = PdfWriter()
    try:
        with tempfile.TemporaryDirectory() as temporary_directory:
            page_count, status, _ = _append_pdf_pages(
                writer, source_path, Path(temporary_directory)
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
        normalized_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.a4.tmp")
        try:
            with temporary_output.open("xb") as output_file:
                writer.write(output_file)
            normalize_pdf_to_a4(temporary_output, normalized_output, tolerance_pt=0.01)
            verified_reader = PdfReader(normalized_output)
            try:
                if len(verified_reader.pages) != page_count:
                    raise ValueError("预处理结果页数校验失败。")
            finally:
                verified_reader.close()
            _publish_without_overwrite(normalized_output, output_path)
        except Exception:
            normalized_output.unlink(missing_ok=True)
            raise
        finally:
            temporary_output.unlink(missing_ok=True)

        return page_count, status
    finally:
        writer.close()


def merge_product_folder(product_dir: Path, output_path: Path) -> ProductMergeResult:
    """Merge one product folder using the verified smart-stamping Skill rules."""
    product_dir = Path(product_dir)
    output_path = Path(output_path)
    if output_path.exists():
        raise FileExistsError("合并结果已存在，不能覆盖。")

    files = _supported_files(product_dir)
    records: list[MergeRecord] = []
    writer = PdfWriter()

    try:
        if not files:
            return ProductMergeResult(product_dir.name, output_path, 0, tuple(records))

        with tempfile.TemporaryDirectory() as temporary_directory:
            temp_dir = Path(temporary_directory)
            for file_path in files:
                relative_path = str(file_path.relative_to(product_dir))
                try:
                    if file_path.suffix.lower() in PDF_EXTENSIONS:
                        pages, status, warning = _append_pdf_pages(writer, file_path, temp_dir)
                    else:
                        pages = _append_image_page(writer, file_path)
                        status = "image"
                        warning = ""
                    records.append(MergeRecord(relative_path, status, pages, warning))
                except Exception as exc:
                    records.append(
                        MergeRecord(relative_path, "failed", 0, f"{type(exc).__name__}: {exc}")
                    )

        page_count = len(writer.pages)
        if any(record.status == "failed" for record in records):
            return ProductMergeResult(product_dir.name, output_path, 0, tuple(records))

        if page_count == 0:
            return ProductMergeResult(product_dir.name, output_path, 0, tuple(records))

        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
        normalized_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.a4.tmp")
        try:
            with temporary_output.open("wb") as output_file:
                writer.write(output_file)
            normalize_pdf_to_a4(temporary_output, normalized_output, tolerance_pt=0.01)
            verified_reader = PdfReader(normalized_output)
            try:
                verified_page_count = len(verified_reader.pages)
            finally:
                verified_reader.close()
            if verified_page_count != page_count:
                raise ValueError("合并结果页数校验失败。")
            _publish_without_overwrite(normalized_output, output_path)
        except Exception:
            normalized_output.unlink(missing_ok=True)
            raise
        finally:
            temporary_output.unlink(missing_ok=True)

        return ProductMergeResult(product_dir.name, output_path, page_count, tuple(records))
    finally:
        writer.close()


def merge_product_folders(
    root_dir: Path,
    output_dir: Path,
    *,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
    product_names: set[str] | None = None,
) -> ProductFolderMergeResult:
    root_dir = Path(root_dir)
    output_dir = Path(output_dir)
    products: list[ProductMergeResult] = []
    report_records: list[dict[str, str]] = []
    failed_products: list[str] = []
    issues: list[MergeIssue] = []
    failed_file_count = 0

    try:
        directory_entries = sorted(root_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        reason = f"{type(exc).__name__}: {exc}"
        report_records.append(
            _record_for_report(
                root_dir.name,
                MergeRecord("<root directory scan>", "failed", 0, reason),
            )
        )
        issues.append(
            MergeIssue(root_dir.name, "failed", reason, str(root_dir), "请检查目录权限后重试")
        )
        directory_entries = []

    available_product_dirs = {
        item.name: item
        for item in directory_entries
        if item.is_dir() and item.name not in SKIP_FOLDER_NAMES
    }
    if product_names is None:
        product_dirs = list(available_product_dirs.values())
    else:
        safe_names = sorted(
            name
            for name in product_names
            if name and Path(name).name == name and name not in SKIP_FOLDER_NAMES
        )
        product_dirs = [available_product_dirs.get(name, root_dir / name) for name in safe_names]
    total = len(product_dirs)
    for index, product_dir in enumerate(product_dirs, start=1):
        _emit_progress(on_progress, "merge", index - 1, total, product_dir.name, "正在合并")
        files: list[Path] = []
        try:
            files = _supported_files(product_dir)
            if not files:
                reason = "未找到支持的 PDF 或图片文件"
                report_records.append(
                    _record_for_report(
                        product_dir.name,
                        MergeRecord("<product folder>", "failed", 0, reason),
                    )
                )
                failed_products.append(product_dir.name)
                failed_file_count += 1
                issues.append(
                    MergeIssue(
                        product_dir.name,
                        "failed",
                        reason,
                        str(product_dir),
                        "请补充 PDF 或图片后重试",
                    )
                )
                _emit_progress(on_progress, "merge", index, total, product_dir.name, "合并失败")
                continue
            output_path = output_dir / f"{product_dir.name}.pdf"
            result = merge_product_folder(product_dir, output_path)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            failed_files = files or [None]
            for file_path in failed_files:
                report_records.append(
                    _record_for_report(
                        product_dir.name,
                        MergeRecord(
                            (
                                str(file_path.relative_to(product_dir))
                                if file_path is not None
                                else "<directory scan>"
                            ),
                            "failed",
                            0,
                            reason,
                        ),
                    )
                )
            failed_products.append(product_dir.name)
            failed_file_count += len(failed_files)
            issues.append(
                MergeIssue(
                    product_dir.name,
                    "failed",
                    reason,
                    str(files[0] if files else product_dir),
                    "请检查文件是否损坏、加密或被占用后重试",
                )
            )
            _emit_progress(on_progress, "merge", index, total, product_dir.name, "合并失败")
            continue

        for record in result.records:
            report_records.append(_record_for_report(product_dir.name, record))
        failed_records = [record for record in result.records if record.status == "failed"]
        if failed_records:
            failed_products.append(product_dir.name)
            failed_file_count += len(failed_records)
            first_failure = failed_records[0]
            issues.append(
                MergeIssue(
                    product_dir.name,
                    "failed",
                    first_failure.error,
                    str(product_dir / first_failure.file),
                    "请检查文件是否损坏、加密或被占用后重试",
                )
            )
            _emit_progress(on_progress, "merge", index, total, product_dir.name, "合并失败")
        elif result.page_count:
            products.append(result)
            _emit_progress(on_progress, "merge", index, total, product_dir.name, "合并完成")

    report_path = _write_report(output_dir, report_records)
    return ProductFolderMergeResult(
        tuple(products), report_path, tuple(failed_products), failed_file_count, tuple(issues)
    )


def _emit_progress(
    callback: Callable[[tuple[str, int, int, str, str]], None] | None,
    stage: str,
    completed: int,
    total: int,
    current_file: str,
    message: str,
) -> None:
    if callback is not None:
        callback((stage, completed, total, current_file, message))


def _render_pdf_pages_for_blank_detection(file_path: Path, temp_dir: Path) -> list[Image.Image]:
    pdftoppm = _find_pdftoppm()
    if not pdftoppm:
        raise BlankPageDetectionUnavailable("未找到 pdftoppm，未执行空白页检测。")

    prefix = temp_dir / f"blank-analysis-{uuid4().hex}"
    try:
        run_hidden_subprocess(
            [
                pdftoppm,
                "-r",
                str(BLANK_ANALYSIS_DPI),
                "-png",
                str(file_path),
                str(prefix),
            ],
            check=True,
            capture_output=True,
            timeout=POPPLER_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise BlankPageDetectionUnavailable(
            f"空白页检测超过 {POPPLER_TIMEOUT_SECONDS} 秒，已跳过。"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise BlankPageDetectionUnavailable("pdftoppm 执行失败，未执行空白页检测。") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise BlankPageDetectionUnavailable(
            f"空白页检测工具运行失败，已跳过：{type(exc).__name__}: {exc}"
        ) from exc

    images: list[Image.Image] = []
    image_paths = sorted(
        temp_dir.glob(f"{prefix.name}-*.png"),
        key=lambda item: int(item.stem.rsplit("-", maxsplit=1)[1]),
    )
    try:
        for image_path in image_paths:
            with Image.open(image_path) as image:
                images.append(image.copy())
    except (OSError, ValueError) as exc:
        raise BlankPageDetectionUnavailable(
            f"空白页检测结果读取失败，已跳过：{type(exc).__name__}: {exc}"
        ) from exc
    return images


def _blank_page_indexes(images: list[Image.Image], expected_page_count: int) -> set[int]:
    if len(images) != expected_page_count:
        raise BlankPageDetectionUnavailable(
            f"空白页检测得到 {len(images)} 页，与 PDF 的 {expected_page_count} 页不一致，已跳过。"
        )
    return {index for index, image in enumerate(images) if _is_visually_blank(image)}


def _is_visually_blank(image: Image.Image) -> bool:
    extrema = image.convert("RGB").getextrema()
    return all(channel_min >= BLANK_WHITE_THRESHOLD for channel_min, _ in extrema)


def _append_pdf_pages(writer: PdfWriter, file_path: Path, temp_dir: Path) -> tuple[int, str, str]:
    file_writer = PdfWriter()
    warning = ""
    try:
        try:
            reader = PdfReader(file_path)
            try:
                status = "pdf"
                if reader.is_encrypted:
                    if not reader.decrypt(""):
                        raise PdfReadError("PDF 无法使用空密码打开。")
                    status = "pdf-empty-password"
                source_pages = list(reader.pages)
                try:
                    analysis_images = _render_pdf_pages_for_blank_detection(file_path, temp_dir)
                    blank_page_indexes = _blank_page_indexes(analysis_images, len(source_pages))
                except BlankPageDetectionUnavailable as exc:
                    blank_page_indexes = set()
                    warning = str(exc)
                    status = "pdf-blank-check-skipped"
                for page_index, page in enumerate(source_pages):
                    if page_index not in blank_page_indexes:
                        file_writer.add_page(page)
                _validate_pdf_writer(file_writer)
            finally:
                reader.close()
        except Exception:
            file_writer.close()
            file_writer = PdfWriter()
            _append_pdf_pages_via_poppler(file_writer, file_path, temp_dir)
            status = "pdf-rebuilt-poppler"

        pages = len(file_writer.pages)
        if not pages:
            raise PdfReadError("PDF 没有可合并页面。")
        _append_pages_transactionally(writer, file_writer.pages)
        return pages, status, warning
    finally:
        file_writer.close()


def _validate_pdf_writer(writer: PdfWriter) -> None:
    """Force lazy pypdf object errors to surface before pages enter the product writer."""
    validation_output = BytesIO()
    writer.write(validation_output)


def _append_pages_transactionally(writer: PdfWriter, pages: object) -> None:
    initial_page_count = len(writer.pages)
    try:
        for page in pages:
            writer.add_page(page)
    except Exception:
        for page_index in range(len(writer.pages) - 1, initial_page_count - 1, -1):
            writer.remove_page(page_index)
        raise


def _append_pdf_pages_via_poppler(writer: PdfWriter, file_path: Path, temp_dir: Path) -> int:
    pdftoppm = _find_pdftoppm()
    if not pdftoppm:
        raise RuntimeError("未找到 pdftoppm，无法重建不可读 PDF。")

    prefix = temp_dir / f"rebuild-{uuid4().hex}"
    run_hidden_subprocess(
        [pdftoppm, "-r", str(REBUILD_DPI), "-png", str(file_path), str(prefix)],
        check=True,
        capture_output=True,
        timeout=POPPLER_TIMEOUT_SECONDS,
    )
    image_paths = sorted(
        temp_dir.glob(f"{prefix.name}-*.png"),
        key=lambda item: int(item.stem.rsplit("-", maxsplit=1)[1]),
    )
    if not image_paths:
        raise PdfReadError(f"Poppler 未能渲染 PDF 页面：{file_path.name}")

    appended_pages = 0
    for image_path in image_paths:
        with Image.open(image_path) as rendered_image:
            if _is_visually_blank(rendered_image):
                continue
        rendered_pdf = _rendered_image_to_pdf(image_path, REBUILD_DPI)
        reader = PdfReader(rendered_pdf)
        try:
            writer.add_page(reader.pages[0])
            appended_pages += 1
        finally:
            reader.close()
    return appended_pages


def _append_image_page(writer: PdfWriter, image_path: Path) -> int:
    image_pdf = _image_to_pdf(image_path)
    reader = PdfReader(image_pdf)
    try:
        writer.add_page(reader.pages[0])
    finally:
        reader.close()
    return 1


def _rendered_image_to_pdf(image_path: Path, dpi: int) -> BytesIO:
    with Image.open(image_path) as source_image:
        image = source_image.convert("RGB")
        page_width = image.width * 72 / dpi
        page_height = image.height * 72 / dpi
        output = BytesIO()
        pdf_canvas = canvas.Canvas(output, pagesize=(page_width, page_height))
        pdf_canvas.drawImage(ImageReader(image), 0, 0, width=page_width, height=page_height)
        pdf_canvas.save()
        output.seek(0)
        return output


def _image_to_pdf(image_path: Path) -> BytesIO:
    with Image.open(image_path) as source_image:
        image = ImageOps.exif_transpose(source_image).convert("RGB")
        if image.width > image.height:
            image = image.transpose(Image.Transpose.ROTATE_90)
        page_width, page_height = _a4_size_for_image(image.width, image.height)
        max_width = page_width - IMAGE_MARGIN_PT * 2
        max_height = page_height - IMAGE_MARGIN_PT * 2
        scale = min(max_width / image.width, max_height / image.height)
        draw_width = image.width * scale
        draw_height = image.height * scale
        x = (page_width - draw_width) / 2
        y = (page_height - draw_height) / 2

        output = BytesIO()
        pdf_canvas = canvas.Canvas(output, pagesize=(page_width, page_height))
        pdf_canvas.drawImage(ImageReader(image), x, y, width=draw_width, height=draw_height)
        pdf_canvas.save()
        output.seek(0)
        return output


def _a4_size_for_image(width: int, height: int) -> tuple[float, float]:
    return A4_WIDTH_PT, A4_HEIGHT_PT


def _supported_files(product_dir: Path) -> list[Path]:
    return [
        path
        for path in sorted(
            product_dir.rglob("*"),
            key=lambda item: str(item.relative_to(product_dir)).lower(),
        )
        if path.is_file() and path.suffix.lower() in PDF_EXTENSIONS | IMAGE_EXTENSIONS
    ]


def _publish_without_overwrite(temporary_output: Path, output_path: Path) -> None:
    # On Windows, rename rejects an existing destination instead of replacing it.
    os.rename(temporary_output, output_path)


def _record_for_report(product: str, record: MergeRecord) -> dict[str, str]:
    return {
        "product": product,
        "file": record.file,
        "status": record.status,
        "pages": str(record.pages),
        "error": record.error,
    }


def _write_report(output_dir: Path, records: list[dict[str, str]]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary_report = output_dir / f".merge_report.{uuid4().hex}.tmp"
    try:
        with temporary_report.open("x", newline="", encoding="utf-8-sig") as report_file:
            writer = csv.DictWriter(
                report_file, fieldnames=["product", "file", "status", "pages", "error"]
            )
            writer.writeheader()
            writer.writerows(records)

        report_index = 0
        while True:
            suffix = "" if report_index == 0 else f"_{report_index}"
            report_path = output_dir / f"merge_report{suffix}.csv"
            try:
                _publish_without_overwrite(temporary_report, report_path)
                return report_path
            except FileExistsError:
                report_index += 1
    except Exception:
        temporary_report.unlink(missing_ok=True)
        raise
