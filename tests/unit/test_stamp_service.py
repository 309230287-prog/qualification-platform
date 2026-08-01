import hashlib
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.pdfgen import canvas

from app.services import stamp_service
from app.services.stamp_service import (
    StampPlacementError,
    calculate_stamp_rect,
    stamp_folder_with_a4_normalization,
    stamp_pdf,
)

PAGE_WIDTH_PT = 1_000.0
PAGE_HEIGHT_PT = 800.0
POINTS_PER_MM = 72 / 25.4
A4_PORTRAIT_WIDTH_PT = 595.275590551
A4_PORTRAIT_HEIGHT_PT = 841.88976378


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_pdf(path: Path, page_size: tuple[float, float]) -> None:
    document = canvas.Canvas(str(path), pagesize=page_size)
    document.setFont("Helvetica", 12)
    top = int(page_size[1] * 0.76)
    bottom = int(page_size[1] * 0.24)
    for y in range(top, bottom, -28):
        document.drawString(72, y, "Qualification document body text " * 3)
    document.showPage()
    document.save()


def _write_password_protected_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=595.28, height=841.89)
    writer.encrypt("secret")
    with path.open("wb") as output:
        writer.write(output)


def _write_stamp_png(path: Path) -> None:
    image = Image.new("RGBA", (80, 80), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((6, 6, 74, 74), fill=(200, 0, 0, 255), outline=(150, 0, 0, 255), width=3)
    image.save(path)


def _page_image_with_body_seal_and_qr() -> tuple[
    Image.Image,
    tuple[int, int, int, int],
    tuple[int, int, int, int],
    tuple[int, int, int, int],
]:
    image = Image.new("RGB", (int(PAGE_WIDTH_PT), int(PAGE_HEIGHT_PT)), "white")
    drawing = ImageDraw.Draw(image)
    body_bounds = (80, 70, 920, 730)
    red_seal_bounds = (690, 120, 850, 280)
    qr_bounds = (680, 465, 870, 655)

    drawing.rectangle(body_bounds, outline=(180, 180, 180), width=2)
    for y in range(120, 690, 28):
        drawing.line((120, y, 620, y), fill=(80, 80, 80), width=2)

    drawing.ellipse(red_seal_bounds, fill=(205, 15, 15), outline=(150, 0, 0), width=3)

    cell_size = 10
    for row in range((qr_bounds[3] - qr_bounds[1]) // cell_size):
        for column in range((qr_bounds[2] - qr_bounds[0]) // cell_size):
            if (row * 7 + column * 11) % 3 != 0:
                left = qr_bounds[0] + column * cell_size
                top = qr_bounds[1] + row * cell_size
                drawing.rectangle(
                    (left, top, left + cell_size - 1, top + cell_size - 1),
                    fill=(20, 20, 20),
                )

    return image, body_bounds, red_seal_bounds, qr_bounds


def _pdf_rect_to_image_rect(
    rect: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    x, y, width, height = rect
    return x, PAGE_HEIGHT_PT - y - height, x + width, PAGE_HEIGHT_PT - y


def _rectangles_overlap(
    first: tuple[float, float, float, float], second: tuple[float, float, float, float]
) -> bool:
    return (
        first[0] < second[2]
        and second[0] < first[2]
        and first[1] < second[3]
        and second[1] < first[3]
    )


def test_calculate_stamp_rect_uses_body_content_and_avoids_red_seal_and_qr_block() -> None:
    page_image, body_bounds, red_seal_bounds, qr_bounds = _page_image_with_body_seal_and_qr()

    rect = calculate_stamp_rect(PAGE_WIDTH_PT, PAGE_HEIGHT_PT, page_image=page_image)

    image_rect = _pdf_rect_to_image_rect(rect)
    expected_stamp_width_pt = 55 * POINTS_PER_MM
    assert rect[2] == pytest.approx(expected_stamp_width_pt, abs=0.01)
    assert rect[3] == pytest.approx(expected_stamp_width_pt, abs=0.01)
    assert body_bounds[0] <= image_rect[0]
    assert body_bounds[1] <= image_rect[1]
    assert image_rect[2] <= body_bounds[2]
    assert image_rect[3] <= body_bounds[3]
    assert not _rectangles_overlap(image_rect, red_seal_bounds)
    assert not _rectangles_overlap(image_rect, qr_bounds)


def test_stamp_folder_with_a4_normalization_outputs_portrait_a4_without_mutating_source(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source_pdf = source_dir / "oversized-landscape.pdf"
    stamp_png = tmp_path / "stamp.png"
    output_dir = tmp_path / "stamped"
    _write_pdf(source_pdf, (1_200, 700))
    _write_stamp_png(stamp_png)
    source_sha256 = _file_sha256(source_pdf)

    stamp_folder_with_a4_normalization(source_dir, stamp_png, output_dir)

    output_pdf = output_dir / source_pdf.name
    reader = PdfReader(output_pdf)
    page = reader.pages[0]
    assert output_pdf.is_file()
    assert len(reader.pages) == 1
    assert float(page.mediabox.width) == pytest.approx(A4_PORTRAIT_WIDTH_PT, abs=0.01)
    assert float(page.mediabox.height) == pytest.approx(A4_PORTRAIT_HEIGHT_PT, abs=0.01)
    assert _file_sha256(source_pdf) == source_sha256


def test_stamp_pdf_rejects_existing_output_without_overwriting(tmp_path: Path) -> None:
    source_pdf = tmp_path / "source.pdf"
    stamp_png = tmp_path / "stamp.png"
    output_pdf = tmp_path / "stamped.pdf"
    original_output = b"existing stamped output"
    _write_pdf(source_pdf, (595.28, 841.89))
    _write_stamp_png(stamp_png)
    output_pdf.write_bytes(original_output)

    with pytest.raises(FileExistsError):
        stamp_pdf(source_pdf, stamp_png, output_pdf)

    assert output_pdf.read_bytes() == original_output


def test_stamp_pdf_rejects_password_protected_pdf_when_empty_password_fails(
    tmp_path: Path,
) -> None:
    source_pdf = tmp_path / "password-protected.pdf"
    stamp_png = tmp_path / "stamp.png"
    output_pdf = tmp_path / "stamped.pdf"
    _write_password_protected_pdf(source_pdf)
    _write_stamp_png(stamp_png)

    with pytest.raises(PdfReadError, match="空密码"):
        stamp_pdf(source_pdf, stamp_png, output_pdf)
    assert not output_pdf.exists()


def test_stamp_pdf_rejects_output_when_page_analysis_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    stamp_png = tmp_path / "stamp.png"
    output_pdf = tmp_path / "stamped.pdf"
    _write_pdf(source_pdf, (595.28, 841.89))
    _write_stamp_png(stamp_png)
    monkeypatch.setattr(stamp_service, "_render_pdf_pages", lambda *_: [])

    with pytest.raises(StampPlacementError, match="页面分析"):
        stamp_pdf(source_pdf, stamp_png, output_pdf)

    assert not output_pdf.exists()


def test_stamp_pdf_rejects_output_when_body_content_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    stamp_png = tmp_path / "stamp.png"
    output_pdf = tmp_path / "stamped.pdf"
    _write_pdf(source_pdf, (595.28, 841.89))
    _write_stamp_png(stamp_png)
    monkeypatch.setattr(stamp_service, "_find_content_bbox", lambda _: None)

    with pytest.raises(StampPlacementError, match="正文"):
        stamp_pdf(source_pdf, stamp_png, output_pdf)

    assert not output_pdf.exists()


def test_stamp_folder_records_failure_and_continues_when_one_pdf_cannot_be_opened(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_pdf(source_dir / "01-normal.pdf", (595.28, 841.89))
    _write_password_protected_pdf(source_dir / "02-protected.pdf")
    stamp_png = tmp_path / "stamp.png"
    output_dir = tmp_path / "stamped"
    _write_stamp_png(stamp_png)

    result = stamp_folder_with_a4_normalization(source_dir, stamp_png, output_dir)

    assert (output_dir / "01-normal.pdf").is_file()
    assert not (output_dir / "02-protected.pdf").exists()
    assert len(result.succeeded) == 1
    assert len(result.failed) == 1
    assert result.failed[0].source_pdf.name == "02-protected.pdf"
    assert "空密码" in result.failed[0].error


def test_stamp_folder_replaces_old_workspace_outputs_for_a_new_stamp(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_pdf(source_dir / "01.pdf", (595.28, 841.89))
    _write_pdf(source_dir / "02.pdf", (595.28, 841.89))
    stamp_png = tmp_path / "stamp.png"
    output_dir = tmp_path / "stamped"
    output_dir.mkdir()
    existing_output = output_dir / "01.pdf"
    _write_pdf(existing_output, (595.28, 841.89))
    existing_bytes = existing_output.read_bytes()
    (output_dir / "old-only.pdf").write_bytes(b"old stamp batch")
    _write_stamp_png(stamp_png)

    result = stamp_folder_with_a4_normalization(source_dir, stamp_png, output_dir)

    assert existing_output.read_bytes() != existing_bytes
    assert (output_dir / "02.pdf").is_file()
    assert not (output_dir / "old-only.pdf").exists()
    assert len(result.succeeded) == 2
    assert not result.failed


def test_stamp_folder_reports_each_pdf_progress(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    _write_pdf(source_dir / "01.pdf", (595.28, 841.89))
    _write_pdf(source_dir / "02.pdf", (595.28, 841.89))
    stamp_png = tmp_path / "stamp.png"
    _write_stamp_png(stamp_png)
    events: list[tuple[str, int, int, str, str]] = []

    stamp_folder_with_a4_normalization(
        source_dir, stamp_png, tmp_path / "stamped", on_progress=events.append
    )

    assert events[0] == ("stamp", 0, 2, "01.pdf", "正在盖章")
    assert events[-1] == ("stamp", 2, 2, "02.pdf", "盖章完成")


def test_load_visible_stamp_image_crops_transparent_padding(tmp_path: Path) -> None:
    stamp_png = tmp_path / "padded-stamp.png"
    image = Image.new("RGBA", (200, 200), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((50, 70, 150, 130), fill=(200, 0, 0, 255))
    image.save(stamp_png)

    visible_stamp = stamp_service.load_visible_stamp_image(stamp_png)

    assert visible_stamp.size == (101, 61)


def test_stamp_pdf_uses_visible_stamp_aspect_ratio_after_transparent_crop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "stamped.pdf"
    stamp_png = tmp_path / "padded-stamp.png"
    _write_pdf(source_pdf, (595.28, 841.89))
    image = Image.new("RGBA", (200, 200), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((50, 70, 150, 130), fill=(200, 0, 0, 255))
    image.save(stamp_png)
    captured: dict[str, float] = {}

    monkeypatch.setattr(
        stamp_service,
        "_render_pdf_pages",
        lambda *_: [Image.new("RGB", (595, 842), "white")],
    )

    def capture_rect(
        page_width: float,
        page_height: float,
        stamp_width_mm: float = 55,
        margin_mm: float = 14,
        page_image: Image.Image | None = None,
        stamp_aspect_ratio: float = 1.0,
    ) -> tuple[float, float, float, float]:
        captured["width_mm"] = stamp_width_mm
        captured["aspect_ratio"] = stamp_aspect_ratio
        width = stamp_width_mm * POINTS_PER_MM
        return 20, 20, width, width * stamp_aspect_ratio

    monkeypatch.setattr(stamp_service, "calculate_stamp_rect", capture_rect)

    stamp_pdf(source_pdf, stamp_png, output_pdf, stamp_width_mm=38)

    assert captured == {"width_mm": 38, "aspect_ratio": pytest.approx(61 / 101)}
    assert output_pdf.is_file()


def test_calculate_stamp_rect_preserves_requested_png_aspect_ratio() -> None:
    rect = calculate_stamp_rect(
        PAGE_WIDTH_PT,
        PAGE_HEIGHT_PT,
        stamp_width_mm=60,
        stamp_aspect_ratio=0.5,
    )

    assert rect is not None
    _, _, width, height = rect
    assert width == pytest.approx(60 * POINTS_PER_MM)
    assert height == pytest.approx(30 * POINTS_PER_MM)


def test_stamp_pdf_uses_requested_width_and_png_aspect_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "stamped.pdf"
    stamp_png = tmp_path / "wide-stamp.png"
    _write_pdf(source_pdf, (595.28, 841.89))
    Image.new("RGBA", (120, 60), (200, 0, 0, 255)).save(stamp_png)
    captured: dict[str, float] = {}

    monkeypatch.setattr(
        stamp_service,
        "_render_pdf_pages",
        lambda *_: [Image.new("RGB", (595, 842), "white")],
    )

    def capture_rect(
        page_width: float,
        page_height: float,
        stamp_width_mm: float = 55,
        margin_mm: float = 14,
        page_image: Image.Image | None = None,
        stamp_aspect_ratio: float = 1.0,
    ) -> tuple[float, float, float, float]:
        captured["width_mm"] = stamp_width_mm
        captured["aspect_ratio"] = stamp_aspect_ratio
        width = stamp_width_mm * POINTS_PER_MM
        return 20, 20, width, width * stamp_aspect_ratio

    monkeypatch.setattr(stamp_service, "calculate_stamp_rect", capture_rect)

    stamp_pdf(source_pdf, stamp_png, output_pdf, stamp_width_mm=42)

    assert captured == {"width_mm": 42, "aspect_ratio": 0.5}
    assert output_pdf.is_file()
