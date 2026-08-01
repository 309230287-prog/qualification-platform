from pathlib import Path

from pypdf import PdfReader, PdfWriter

from app.services.a4_service import inspect_a4_pages


def _write_pages(path: Path, page_sizes: list[tuple[float, float]]) -> None:
    writer = PdfWriter()
    for width, height in page_sizes:
        writer.add_blank_page(width=width, height=height)
    with path.open("wb") as output_file:
        writer.write(output_file)


def test_inspect_a4_pages_accepts_only_portrait_a4_within_tolerance(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "a4.pdf"
    _write_pages(pdf_path, [(595.28, 841.89), (841.89, 595.28)])

    inspection = inspect_a4_pages(pdf_path, tolerance_pt=2.0)

    assert inspection.page_count == 2
    assert inspection.non_a4_page_numbers == (2,)


def test_inspect_a4_pages_rejects_rotated_portrait_a4(tmp_path: Path) -> None:
    pdf_path = tmp_path / "rotated-a4.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=595.28, height=841.89)
    page.rotation = 90
    with pdf_path.open("wb") as output_file:
        writer.write(output_file)

    inspection = inspect_a4_pages(pdf_path, tolerance_pt=2.0)

    assert inspection.non_a4_page_numbers == (1,)
    reader = PdfReader(pdf_path)
    try:
        assert reader.pages[0].rotation == 90
    finally:
        reader.close()


def test_inspect_a4_pages_reports_non_a4_pages_with_original_dimensions(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed-size.pdf"
    _write_pages(pdf_path, [(595.28, 841.89), (612, 792)])

    inspection = inspect_a4_pages(pdf_path, tolerance_pt=2.0)

    assert inspection.non_a4_page_numbers == (2,)
    assert inspection.pages[1].width_pt == 612
    assert inspection.pages[1].height_pt == 792
