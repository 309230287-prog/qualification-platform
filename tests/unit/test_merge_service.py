from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

from app.services.merge_service import PdfMergeError, merge_pdf_files


def _write_pdf(path: Path, page_widths: list[float]) -> None:
    writer = PdfWriter()
    for width in page_widths:
        writer.add_blank_page(width=width, height=842)
    with path.open("wb") as output_file:
        writer.write(output_file)


def test_merge_pdf_files_preserves_input_page_order_and_writes_new_output(tmp_path: Path) -> None:
    first_pdf = tmp_path / "01-检测报告.pdf"
    second_pdf = tmp_path / "02-营业执照.pdf"
    output_pdf = tmp_path / "result" / "产品A.pdf"
    _write_pdf(first_pdf, [510, 511])
    _write_pdf(second_pdf, [612])

    result = merge_pdf_files([first_pdf, second_pdf], output_pdf)

    reader = PdfReader(output_pdf)
    assert result.source_file_count == 2
    assert result.page_count == 3
    assert output_pdf.is_file()
    assert [float(page.mediabox.width) for page in reader.pages] == [510, 511, 612]
    assert PdfReader(first_pdf).pages[0].mediabox.width == 510


def test_merge_pdf_files_removes_partial_output_when_a_source_is_invalid(tmp_path: Path) -> None:
    valid_pdf = tmp_path / "valid.pdf"
    invalid_pdf = tmp_path / "invalid.pdf"
    output_pdf = tmp_path / "result.pdf"
    _write_pdf(valid_pdf, [595])
    invalid_pdf.write_bytes(b"not a PDF")

    with pytest.raises(PdfMergeError, match="无法读取 PDF"):
        merge_pdf_files([valid_pdf, invalid_pdf], output_pdf)

    assert not output_pdf.exists()
