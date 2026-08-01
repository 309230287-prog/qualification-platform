from pathlib import Path

from pypdf import PdfReader, PdfWriter

from app.services.merge_service import merge_pdf_files


def _write_empty_password_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.encrypt(user_password="")
    with path.open("wb") as output_file:
        writer.write(output_file)


def test_merge_pdf_files_reads_an_empty_password_encrypted_pdf(tmp_path: Path) -> None:
    encrypted_pdf = tmp_path / "空密码检测报告.pdf"
    output_pdf = tmp_path / "产品A.pdf"
    _write_empty_password_pdf(encrypted_pdf)

    result = merge_pdf_files([encrypted_pdf], output_pdf)

    assert result.page_count == 1
    assert len(PdfReader(output_pdf).pages) == 1
