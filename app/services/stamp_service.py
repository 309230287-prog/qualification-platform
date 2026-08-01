from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image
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
from app.services.a4_service import normalize_pdf_to_a4

POINTS_PER_MM = 72 / 25.4
STAMP_WIDTH_MM = 55
MIN_STAMP_WIDTH_MM = 10
MAX_STAMP_WIDTH_MM = 100
MARGIN_MM = 14
RASTER_DPI = 150
ANALYSIS_DPI = 72
POPPLER_TIMEOUT_SECONDS = 120
A4_TOLERANCE_PT = 0.01


class StampPlacementError(RuntimeError):
    """Raised when a page cannot be analysed safely for automatic stamping."""


@dataclass(frozen=True)
class StampFailure:
    source_pdf: Path
    error: str


@dataclass(frozen=True)
class StampFolderResult:
    succeeded: tuple[tuple[Path, Path], ...]
    failed: tuple[StampFailure, ...]


def calculate_stamp_rect(
    page_width: float,
    page_height: float,
    stamp_width_mm: float = STAMP_WIDTH_MM,
    margin_mm: float = MARGIN_MM,
    page_image: Image.Image | None = None,
    stamp_aspect_ratio: float = 1.0,
) -> tuple[float, float, float, float] | None:
    """Return a stamp rectangle only when a content-bearing image has a safe body area."""
    margin = margin_mm * POINTS_PER_MM
    stamp_width = stamp_width_mm * POINTS_PER_MM
    stamp_height = stamp_width * stamp_aspect_ratio

    max_width = max(page_width - (2 * margin), page_width * 0.3)
    max_height = max(page_height - (2 * margin), page_height * 0.3)
    scale = min(1.0, max_width / stamp_width, max_height / stamp_height)
    stamp_width *= scale
    stamp_height *= scale

    if page_image is not None:
        return _choose_body_rect(
            page_image, page_width, page_height, stamp_width, stamp_height, margin
        )

    x = margin
    y = max(margin, page_height - stamp_height - margin)
    if x + stamp_width > page_width:
        x = max(0, page_width - stamp_width)
    if y + stamp_height > page_height:
        y = max(0, page_height - stamp_height)

    return x, y, stamp_width, stamp_height


def _choose_body_rect(
    page_image: Image.Image,
    page_width: float,
    page_height: float,
    stamp_width: float,
    stamp_height: float,
    margin: float,
) -> tuple[float, float, float, float] | None:
    image = page_image.convert("RGB")
    scale_x = image.width / page_width
    scale_y = image.height / page_height
    stamp_w_px = max(1, round(stamp_width * scale_x))
    stamp_h_px = max(1, round(stamp_height * scale_y))
    margin_px = max(0, round(margin * min(scale_x, scale_y) / 2))

    content_bbox = _find_content_bbox(image)
    if not content_bbox:
        return None

    left, top, right, bottom = content_bbox
    if right - left < stamp_w_px or bottom - top < stamp_h_px:
        return None

    red_pixels = _find_red_pixels(image)
    candidates = _generate_body_candidates(
        left, top, right, bottom, stamp_w_px, stamp_h_px, margin_px
    )

    best: tuple[int, int] | None = None
    best_score: tuple[int, int, int, int] | None = None
    for candidate_x, candidate_y in candidates:
        candidate_x = min(max(left, candidate_x), right - stamp_w_px)
        candidate_y = min(max(top, candidate_y), bottom - stamp_h_px)
        red_overlap = _count_red_overlap(
            red_pixels, candidate_x, candidate_y, stamp_w_px, stamp_h_px, margin_px
        )
        dark_overlap = _count_dark_overlap(
            image, candidate_x, candidate_y, stamp_w_px, stamp_h_px, margin_px
        )
        content_score = _count_nonwhite_pixels(
            image, candidate_x, candidate_y, stamp_w_px, stamp_h_px
        )
        edge_preference = candidate_y + abs(candidate_x - right)
        score = (red_overlap, dark_overlap, -content_score, edge_preference)
        if best_score is None or score < best_score:
            best = (candidate_x, candidate_y)
            best_score = score

    if best is None:
        return None

    image_x, image_y = best
    pdf_x = image_x / scale_x
    pdf_y = page_height - ((image_y + stamp_h_px) / scale_y)
    return pdf_x, pdf_y, stamp_width, stamp_height


def _generate_body_candidates(
    left: int,
    top: int,
    right: int,
    bottom: int,
    stamp_width: int,
    stamp_height: int,
    margin: int,
) -> list[tuple[int, int]]:
    x_min = left + margin
    y_min = top + margin
    x_max = right - stamp_width - margin
    y_max = bottom - stamp_height - margin
    if x_max < x_min:
        x_min = left
        x_max = right - stamp_width
    if y_max < y_min:
        y_min = top
        y_max = bottom - stamp_height

    fixed = [
        (x_min, y_min),
        (x_max, y_min),
        (x_min, y_max),
        (x_max, y_max),
        ((left + right - stamp_width) // 2, (top + bottom - stamp_height) // 2),
        ((left + right - stamp_width) // 2, y_min),
        ((left + right - stamp_width) // 2, y_max),
    ]

    step = max(12, min(stamp_width, stamp_height) // 4)
    grid = []
    for y in range(y_min, y_max + 1, step):
        for x in range(x_min, x_max + 1, step):
            grid.append((x, y))
    if (x_max, y_max) not in grid:
        grid.append((x_max, y_max))

    seen: set[tuple[int, int]] = set()
    candidates = []
    for candidate in fixed + grid:
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)
    return candidates


def _find_content_bbox(image: Image.Image) -> tuple[int, int, int, int] | None:
    pixels = image.load()
    left, top = image.width, image.height
    right, bottom = 0, 0

    for y in range(image.height):
        for x in range(image.width):
            r, g, b = pixels[x, y]
            if min(r, g, b) < 245:
                left = min(left, x)
                top = min(top, y)
                right = max(right, x + 1)
                bottom = max(bottom, y + 1)

    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _find_red_pixels(image: Image.Image) -> set[tuple[int, int]]:
    pixels = image.load()
    red_pixels: set[tuple[int, int]] = set()

    for y in range(image.height):
        for x in range(image.width):
            r, g, b = pixels[x, y]
            if r > 120 and r - g > 25 and r - b > 20:
                red_pixels.add((x, y))

    return red_pixels


def _count_red_overlap(
    red_pixels: set[tuple[int, int]],
    x: int,
    y: int,
    width: int,
    height: int,
    padding: int = 0,
) -> int:
    return sum(
        1
        for px, py in red_pixels
        if x - padding <= px < x + width + padding and y - padding <= py < y + height + padding
    )


def _count_nonwhite_pixels(image: Image.Image, x: int, y: int, width: int, height: int) -> int:
    pixels = image.load()
    count = 0
    x_end = min(image.width, x + width)
    y_end = min(image.height, y + height)
    for py in range(max(0, y), y_end, 3):
        for px in range(max(0, x), x_end, 3):
            r, g, b = pixels[px, py]
            if min(r, g, b) < 245:
                count += 1
    return count


def _count_dark_overlap(
    image: Image.Image, x: int, y: int, width: int, height: int, padding: int = 0
) -> int:
    pixels = image.load()
    count = 0
    x_start = max(0, x - padding)
    y_start = max(0, y - padding)
    x_end = min(image.width, x + width + padding)
    y_end = min(image.height, y + height + padding)
    for py in range(y_start, y_end, 2):
        for px in range(x_start, x_end, 2):
            r, g, b = pixels[px, py]
            if r < 90 and g < 90 and b < 90:
                count += 1
    return count


def load_visible_stamp_image(stamp_png: Path) -> Image.Image:
    """Load a stamp PNG and remove fully transparent outer padding."""
    with Image.open(stamp_png) as source:
        image = source.convert("RGBA")

    visible_bounds = image.getchannel("A").getbbox()
    if visible_bounds is None:
        raise ValueError("电子章 PNG 没有可见内容。")
    visible_stamp = image.crop(visible_bounds)
    if visible_stamp.width <= 0 or visible_stamp.height <= 0:
        raise ValueError("电子章 PNG 尺寸无效。")
    return visible_stamp


def _stamp_aspect_ratio(stamp_png: Path) -> float:
    image = load_visible_stamp_image(stamp_png)
    return image.height / image.width


def _validate_stamp_width(stamp_width_mm: float) -> None:
    if not MIN_STAMP_WIDTH_MM <= stamp_width_mm <= MAX_STAMP_WIDTH_MM:
        raise ValueError("电子章宽度必须在 10mm 到 100mm 之间。")


def _make_stamp_overlay(
    stamp_path: Path,
    page_width: float,
    page_height: float,
    rect: tuple[float, float, float, float] | None = None,
) -> BytesIO:
    placement = rect or calculate_stamp_rect(page_width, page_height)
    if placement is None:
        raise StampPlacementError("未识别到可安全盖章的正文区域。")
    x, y, stamp_width, stamp_height = placement
    packet = BytesIO()
    document = canvas.Canvas(packet, pagesize=(page_width, page_height))

    image_reader = ImageReader(load_visible_stamp_image(stamp_path))

    document.drawImage(
        image_reader,
        x,
        y,
        width=stamp_width,
        height=stamp_height,
        mask="auto",
        preserveAspectRatio=True,
        anchor="c",
    )
    document.save()
    packet.seek(0)
    return packet


def _temporary_output_path(output_pdf: Path) -> Path:
    return output_pdf.with_name(f".{output_pdf.name}.{uuid4().hex}.tmp")


def _publish_without_overwrite(temporary_output: Path, output_pdf: Path) -> None:
    # Windows os.rename rejects an existing destination rather than replacing it.
    os.rename(temporary_output, output_pdf)


def stamp_pdf(
    source_pdf: Path,
    stamp_png: Path,
    output_pdf: Path,
    *,
    stamp_width_mm: float = STAMP_WIDTH_MM,
) -> None:
    source_pdf = Path(source_pdf)
    stamp_png = Path(stamp_png)
    output_pdf = Path(output_pdf)
    _validate_stamp_width(stamp_width_mm)
    stamp_aspect_ratio = _stamp_aspect_ratio(stamp_png)
    if output_pdf.exists():
        raise FileExistsError("盖章输出已存在，不能覆盖。")

    try:
        reader = PdfReader(source_pdf)
    except PdfReadError:
        _stamp_pdf_via_raster(
            source_pdf,
            stamp_png,
            output_pdf,
            stamp_width_mm=stamp_width_mm,
            stamp_aspect_ratio=stamp_aspect_ratio,
        )
        return

    writer = PdfWriter()
    try:
        if reader.is_encrypted:
            if not reader.decrypt(""):
                raise PdfReadError("PDF 不能使用空密码打开。")

        with tempfile.TemporaryDirectory() as temp_dir:
            analysis_images = _render_pdf_pages(source_pdf, Path(temp_dir), ANALYSIS_DPI)
            page_count = len(reader.pages)
            if len(analysis_images) != page_count:
                raise StampPlacementError("页面分析失败，不能安全自动盖章。")

            for page_index, page in enumerate(reader.pages):
                page_width = float(page.mediabox.width)
                page_height = float(page.mediabox.height)
                page_image = analysis_images[page_index]
                rect = calculate_stamp_rect(
                    page_width,
                    page_height,
                    stamp_width_mm=stamp_width_mm,
                    page_image=page_image,
                    stamp_aspect_ratio=stamp_aspect_ratio,
                )
                if rect is None:
                    raise StampPlacementError("未识别到可安全盖章的正文区域。")
                overlay_packet = _make_stamp_overlay(stamp_png, page_width, page_height, rect)
                overlay = PdfReader(overlay_packet)
                try:
                    page.merge_page(overlay.pages[0])
                    writer.add_page(page)
                finally:
                    overlay.close()
                    overlay_packet.close()

        _write_and_publish(writer, output_pdf)
    finally:
        try:
            writer.close()
        finally:
            reader.close()


def _write_and_publish(writer: PdfWriter, output_pdf: Path) -> None:
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = _temporary_output_path(output_pdf)
    try:
        with temporary_output.open("wb") as handle:
            writer.write(handle)
        _publish_without_overwrite(temporary_output, output_pdf)
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise


def _render_pdf_pages(source_pdf: Path, temp_dir: Path, dpi: int) -> list[Image.Image]:
    pdftoppm = _find_pdftoppm()
    if not pdftoppm:
        return []

    prefix = temp_dir / "analysis"
    try:
        run_hidden_subprocess(
            [pdftoppm, "-r", str(dpi), "-png", str(source_pdf), str(prefix)],
            check=True,
            capture_output=True,
            timeout=POPPLER_TIMEOUT_SECONDS,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []

    images: list[Image.Image] = []
    for image_path in sorted(temp_dir.glob("analysis-*.png")):
        with Image.open(image_path) as image:
            images.append(image.copy())
    return images


def _stamp_pdf_via_raster(
    source_pdf: Path,
    stamp_png: Path,
    output_pdf: Path,
    *,
    stamp_width_mm: float,
    stamp_aspect_ratio: float,
) -> None:
    pdftoppm = _find_pdftoppm()
    if not pdftoppm:
        raise RuntimeError("pdftoppm was not found, and this PDF cannot be parsed directly.")

    if output_pdf.exists():
        raise FileExistsError("盖章输出已存在，不能覆盖。")

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = _temporary_output_path(output_pdf)
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            prefix = Path(temp_dir) / "page"
            run_hidden_subprocess(
                [pdftoppm, "-r", str(RASTER_DPI), "-png", str(source_pdf), str(prefix)],
                check=True,
                capture_output=True,
                timeout=POPPLER_TIMEOUT_SECONDS,
            )

            page_images = sorted(Path(temp_dir).glob("page-*.png"))
            if not page_images:
                raise RuntimeError(f"No pages were rendered from {source_pdf}")

            document = canvas.Canvas(str(temporary_output))
            try:
                stamp_reader = ImageReader(load_visible_stamp_image(stamp_png))

                for page_image in page_images:
                    with Image.open(page_image) as image:
                        page_width = image.width * 72 / RASTER_DPI
                        page_height = image.height * 72 / RASTER_DPI
                        rect = calculate_stamp_rect(
                            page_width,
                            page_height,
                            stamp_width_mm=stamp_width_mm,
                            page_image=image,
                            stamp_aspect_ratio=stamp_aspect_ratio,
                        )
                        if rect is None:
                            raise StampPlacementError("未识别到可安全盖章的正文区域。")
                        page_reader = ImageReader(image.copy())

                    document.setPageSize((page_width, page_height))
                    document.drawImage(page_reader, 0, 0, width=page_width, height=page_height)
                    x, y, stamp_width, stamp_height = rect
                    document.drawImage(
                        stamp_reader,
                        x,
                        y,
                        width=stamp_width,
                        height=stamp_height,
                        mask="auto",
                        preserveAspectRatio=True,
                        anchor="c",
                    )
                    document.showPage()
            finally:
                document.save()

        _publish_without_overwrite(temporary_output, output_pdf)
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise


def _assert_pdf_openable_with_empty_password(source_pdf: Path) -> None:
    reader = PdfReader(source_pdf)
    try:
        if reader.is_encrypted and not reader.decrypt(""):
            raise PdfReadError("PDF 不能使用空密码打开。")
        _ = len(reader.pages)
    finally:
        reader.close()


def stamp_folder_with_a4_normalization(
    folder: Path,
    stamp_png: Path,
    output_dir: Path,
    *,
    stamp_width_mm: float = STAMP_WIDTH_MM,
    on_progress: Callable[[tuple[str, int, int, str, str]], None] | None = None,
) -> StampFolderResult:
    folder = Path(folder)
    stamp_png = Path(stamp_png)
    output_dir = Path(output_dir)
    _validate_stamp_width(stamp_width_mm)
    pdfs = sorted(folder.glob("*.pdf"))

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as temp_dir:
        temp_path = Path(temp_dir)
        staged_dir = temp_path / "stamped"
        normalized_dir = temp_path / "normalized"
        staged_dir.mkdir(parents=True)
        succeeded: list[tuple[Path, Path]] = []
        failed: list[StampFailure] = []
        output_dir.mkdir(parents=True, exist_ok=True)
        total = len(pdfs)
        for index, source_pdf in enumerate(pdfs, start=1):
            destination = output_dir / source_pdf.name
            _emit_progress(on_progress, "stamp", index - 1, total, source_pdf.name, "正在盖章")
            try:
                _assert_pdf_openable_with_empty_password(source_pdf)
                normalized_pdf = normalized_dir / source_pdf.name
                staged_pdf = staged_dir / source_pdf.name
                normalize_pdf_to_a4(source_pdf, normalized_pdf, tolerance_pt=A4_TOLERANCE_PT)
                stamp_pdf(
                    normalized_pdf,
                    stamp_png,
                    staged_pdf,
                    stamp_width_mm=stamp_width_mm,
                )
                succeeded.append((source_pdf, destination))
                _emit_progress(on_progress, "stamp", index, total, source_pdf.name, "盖章完成")
            except (OSError, PdfReadError, RuntimeError, ValueError) as exc:
                error = str(exc) or type(exc).__name__
                failed.append(StampFailure(source_pdf=source_pdf, error=error))
                _emit_progress(
                    on_progress,
                    "stamp",
                    index,
                    total,
                    source_pdf.name,
                    f"盖章失败，已跳过：{error}",
                )

        _replace_stamped_output_directory(staged_dir, output_dir)
        return StampFolderResult(succeeded=tuple(succeeded), failed=tuple(failed))


def _replace_stamped_output_directory(staged_dir: Path, output_dir: Path) -> None:
    backup_dir = output_dir.with_name(f".{output_dir.name}.{uuid4().hex}.backup")
    had_existing_output = output_dir.exists()
    try:
        if had_existing_output:
            os.rename(output_dir, backup_dir)
        os.rename(staged_dir, output_dir)
    except Exception:
        if backup_dir.exists() and not output_dir.exists():
            os.rename(backup_dir, output_dir)
        raise
    finally:
        if backup_dir.exists():
            shutil.rmtree(backup_dir)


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
