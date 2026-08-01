from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PIL import Image
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import ArrayObject, FloatObject, NameObject, RectangleObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.core.native_tools import (
    find_pdftoppm as _find_pdftoppm,
)
from app.core.native_tools import (
    run_hidden_subprocess,
)

A4_WIDTH_PT = 595.275590551
A4_HEIGHT_PT = 841.88976378
BOX_MATCH_TOLERANCE_PT = 0.01
POPPLER_REBUILD_DPI = 150
POPPLER_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class PageSize:
    page_number: int
    width_pt: float
    height_pt: float
    is_a4: bool


@dataclass(frozen=True)
class A4Inspection:
    page_count: int
    pages: tuple[PageSize, ...]
    non_a4_page_numbers: tuple[int, ...]


@dataclass(frozen=True)
class A4NormalizationResult:
    output_path: Path
    page_count: int
    normalized_page_numbers: tuple[int, ...]


def _is_a4(width_pt: float, height_pt: float, tolerance_pt: float) -> bool:
    return (
        abs(width_pt - A4_WIDTH_PT) <= tolerance_pt
        and abs(height_pt - A4_HEIGHT_PT) <= tolerance_pt
    )


def _is_full_a4_page(page, tolerance_pt: float) -> bool:
    media_box = page.mediabox
    crop_box = page.cropbox
    return (
        int(page.rotation or 0) % 360 == 0
        and _is_a4(float(media_box.width), float(media_box.height), tolerance_pt)
        and abs(float(crop_box.left) - float(media_box.left)) <= BOX_MATCH_TOLERANCE_PT
        and abs(float(crop_box.bottom) - float(media_box.bottom)) <= BOX_MATCH_TOLERANCE_PT
        and abs(float(crop_box.right) - float(media_box.right)) <= BOX_MATCH_TOLERANCE_PT
        and abs(float(crop_box.top) - float(media_box.top)) <= BOX_MATCH_TOLERANCE_PT
    )


def inspect_a4_pages(pdf_path: Path, tolerance_pt: float) -> A4Inspection:
    reader = PdfReader(Path(pdf_path))
    try:
        pages = tuple(
            PageSize(
                page_number=index,
                width_pt=float(page.mediabox.width),
                height_pt=float(page.mediabox.height),
                is_a4=_is_full_a4_page(page, tolerance_pt),
            )
            for index, page in enumerate(reader.pages, start=1)
        )
        return A4Inspection(
            page_count=len(pages),
            pages=pages,
            non_a4_page_numbers=tuple(page.page_number for page in pages if not page.is_a4),
        )
    finally:
        reader.close()


def _target_a4_size(width_pt: float, height_pt: float) -> tuple[float, float]:
    return A4_WIDTH_PT, A4_HEIGHT_PT


def _rotation_to_content_transformation(page) -> Transformation:
    rotation = -page.rotation
    media_box = RectangleObject(page.mediabox)
    transformation = (
        Transformation()
        .translate(
            -float(media_box.left + media_box.width / 2),
            -float(media_box.bottom + media_box.height / 2),
        )
        .rotate(rotation)
    )
    first_point = transformation.apply_on(media_box.lower_left)
    second_point = transformation.apply_on(media_box.upper_right)
    return transformation.translate(
        -min(first_point[0], second_point[0]),
        -min(first_point[1], second_point[1]),
    )


def _rotate_annotation_coordinates(page) -> None:
    if not page.rotation or "/Annots" not in page:
        return

    transformation = _rotation_to_content_transformation(page)
    for annotation_reference in page["/Annots"]:
        annotation = annotation_reference.get_object()
        if "/Rect" in annotation:
            rectangle = RectangleObject(annotation["/Rect"])
            first_point = transformation.apply_on(rectangle.lower_left)
            second_point = transformation.apply_on(rectangle.upper_right)
            annotation[NameObject("/Rect")] = RectangleObject(
                (
                    min(first_point[0], second_point[0]),
                    min(first_point[1], second_point[1]),
                    max(first_point[0], second_point[0]),
                    max(first_point[1], second_point[1]),
                )
            )
        if "/QuadPoints" in annotation:
            transformed_quad_points = ArrayObject()
            quad_points = annotation["/QuadPoints"]
            for index in range(0, len(quad_points), 2):
                x, y = transformation.apply_on(
                    (float(quad_points[index]), float(quad_points[index + 1]))
                )
                transformed_quad_points.extend((FloatObject(x), FloatObject(y)))
            annotation[NameObject("/QuadPoints")] = transformed_quad_points


def _transfer_rotation_to_content(page) -> None:
    if not page.rotation:
        return
    _rotate_annotation_coordinates(page)
    page.transfer_rotation_to_content()


def _orient_page_content_to_portrait(page) -> None:
    _transfer_rotation_to_content(page)
    visible_box = page.cropbox
    if float(visible_box.width) > float(visible_box.height):
        page.rotate(90)
        _transfer_rotation_to_content(page)


def _publish_without_overwrite(temporary_output: Path, output_path: Path) -> None:
    # On Windows, rename rejects an existing destination instead of replacing it.
    os.rename(temporary_output, output_path)


def _normalize_pdf_with_pypdf(
    source_path: Path, output_path: Path, tolerance_pt: float
) -> A4NormalizationResult:
    reader = PdfReader(source_path)
    writer = PdfWriter()
    normalized_page_numbers: list[int] = []

    try:
        for page_number, source_page in enumerate(reader.pages, start=1):
            if _is_full_a4_page(source_page, tolerance_pt):
                writer.add_page(source_page)
                continue

            _orient_page_content_to_portrait(source_page)
            visible_box = source_page.cropbox
            visible_width_pt = float(visible_box.width)
            visible_height_pt = float(visible_box.height)
            target_width, target_height = _target_a4_size(visible_width_pt, visible_height_pt)
            scale = min(
                target_width / visible_width_pt,
                target_height / visible_height_pt,
            )
            translate_x = (target_width - visible_width_pt * scale) / 2 - float(
                visible_box.left
            ) * scale
            translate_y = (target_height - visible_height_pt * scale) / 2 - float(
                visible_box.bottom
            ) * scale
            target_page = writer.add_blank_page(width=target_width, height=target_height)
            target_page.merge_transformed_page(
                source_page,
                Transformation().scale(scale).translate(translate_x, translate_y),
            )
            normalized_page_numbers.append(page_number)

        with output_path.open("wb") as output_file:
            writer.write(output_file)

        inspection = inspect_a4_pages(output_path, tolerance_pt)
        if inspection.non_a4_page_numbers:
            raise ValueError("A4 标准化结果仍存在非 A4 页面。")

        return A4NormalizationResult(
            output_path=output_path,
            page_count=inspection.page_count,
            normalized_page_numbers=tuple(normalized_page_numbers),
        )
    except Exception:
        output_path.unlink(missing_ok=True)
        raise
    finally:
        try:
            writer.close()
        finally:
            reader.close()


def _rebuild_pdf_to_a4_via_poppler(
    source_path: Path, output_path: Path, tolerance_pt: float
) -> A4NormalizationResult:
    pdftoppm = _find_pdftoppm()
    if not pdftoppm:
        raise RuntimeError("未找到 pdftoppm，无法重建异常 PDF。")

    with tempfile.TemporaryDirectory() as temporary_directory:
        temporary_dir = Path(temporary_directory)
        image_prefix = temporary_dir / f"a4-rebuild-{uuid4().hex}"
        run_hidden_subprocess(
            [
                pdftoppm,
                "-r",
                str(POPPLER_REBUILD_DPI),
                "-png",
                str(source_path),
                str(image_prefix),
            ],
            check=True,
            capture_output=True,
            timeout=POPPLER_TIMEOUT_SECONDS,
        )
        image_paths = sorted(
            temporary_dir.glob(f"{image_prefix.name}-*.png"),
            key=lambda item: int(item.stem.rsplit("-", maxsplit=1)[1]),
        )
        if not image_paths:
            raise ValueError(f"Poppler 未能渲染 PDF 页面：{source_path.name}")

        try:
            pdf_canvas = canvas.Canvas(str(output_path))
            for image_path in image_paths:
                with Image.open(image_path) as source_image:
                    image = source_image.convert("RGB")
                    if image.width > image.height:
                        image = image.transpose(Image.Transpose.ROTATE_90)
                    page_width, page_height = _target_a4_size(image.width, image.height)
                    scale = min(page_width / image.width, page_height / image.height)
                    draw_width = image.width * scale
                    draw_height = image.height * scale
                    pdf_canvas.setPageSize((page_width, page_height))
                    pdf_canvas.drawImage(
                        ImageReader(image),
                        (page_width - draw_width) / 2,
                        (page_height - draw_height) / 2,
                        width=draw_width,
                        height=draw_height,
                    )
                    pdf_canvas.showPage()
            pdf_canvas.save()

            inspection = inspect_a4_pages(output_path, tolerance_pt)
            if inspection.non_a4_page_numbers:
                raise ValueError("Poppler 重建结果仍存在非 A4 页面。")
            return A4NormalizationResult(
                output_path=output_path,
                page_count=inspection.page_count,
                normalized_page_numbers=tuple(range(1, inspection.page_count + 1)),
            )
        except Exception:
            output_path.unlink(missing_ok=True)
            raise


def normalize_pdf_to_a4(
    source_path: Path, output_path: Path, tolerance_pt: float
) -> A4NormalizationResult:
    source_path = Path(source_path)
    output_path = Path(output_path)
    if output_path.exists():
        raise FileExistsError("A4 标准化输出已存在，不能覆盖。")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
    try:
        try:
            result = _normalize_pdf_with_pypdf(source_path, temporary_output, tolerance_pt)
        except Exception:
            temporary_output.unlink(missing_ok=True)
            result = _rebuild_pdf_to_a4_via_poppler(source_path, temporary_output, tolerance_pt)

        _publish_without_overwrite(temporary_output, output_path)
        return A4NormalizationResult(
            output_path=output_path,
            page_count=result.page_count,
            normalized_page_numbers=result.normalized_page_numbers,
        )
    except Exception:
        temporary_output.unlink(missing_ok=True)
        raise
