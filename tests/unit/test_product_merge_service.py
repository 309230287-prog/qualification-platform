from __future__ import annotations

import csv
import subprocess
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

import app.services.product_merge_service as product_merge_service
from app.services.product_merge_service import merge_product_folder, merge_product_folders


def _write_pdf(path: Path, page_widths: list[float], password: str | None = None) -> None:
    source = BytesIO()
    pdf_canvas = canvas.Canvas(source, pagesize=(page_widths[0], 842))
    for width in page_widths:
        pdf_canvas.setPageSize((width, 842))
        pdf_canvas.setFillColorRGB(0, 0, 0)
        pdf_canvas.rect(36, 36, 72, 72, fill=1, stroke=0)
        pdf_canvas.showPage()
    pdf_canvas.save()
    source.seek(0)

    reader = PdfReader(source)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    if password is not None:
        writer.encrypt(user_password=password)
    with path.open("wb") as output_file:
        writer.write(output_file)
    writer.close()
    reader.close()


def _write_image(path: Path, size: tuple[int, int] = (120, 80)) -> None:
    Image.new("RGB", size, color="red").save(path)


def test_merge_product_folder_merges_pdf_and_nested_image_in_relative_path_order(
    tmp_path: Path,
) -> None:
    product_dir = tmp_path / "产品A"
    nested_dir = product_dir / "02-嵌套"
    nested_dir.mkdir(parents=True)
    _write_pdf(product_dir / "01-营业执照.pdf", [501])
    _write_image(nested_dir / "01-检测图.jpg")
    _write_pdf(product_dir / "03-检测报告.pdf", [603])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"

    result = merge_product_folder(product_dir, output_pdf)

    reader = PdfReader(output_pdf)
    assert result.output_path == output_pdf
    assert result.page_count == 3
    assert [float(page.mediabox.width) for page in reader.pages] == pytest.approx(
        [595.275590551, 595.275590551, 595.275590551], abs=0.01
    )
    assert [float(page.mediabox.height) for page in reader.pages] == pytest.approx(
        [841.88976378, 841.88976378, 841.88976378], abs=0.01
    )
    assert [record.status for record in result.records] == ["pdf", "image", "pdf"]
    assert [record.file for record in result.records] == [
        "01-营业执照.pdf",
        "02-嵌套\\01-检测图.jpg",
        "03-检测报告.pdf",
    ]
    reader.close()


def test_merge_product_folder_removes_visually_blank_pdf_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    source_pdf = product_dir / "检测报告.pdf"
    _write_pdf(source_pdf, [595, 595, 595])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"

    visible_page = Image.new("RGB", (595, 842), "white")
    visible_page.putpixel((100, 100), (0, 0, 0))
    blank_page = Image.new("RGB", (595, 842), "white")
    monkeypatch.setattr(
        product_merge_service,
        "_render_pdf_pages_for_blank_detection",
        lambda *_: [visible_page, blank_page, visible_page.copy()],
        raising=False,
    )

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 2
    assert result.records[0].pages == 2
    reader = PdfReader(output_pdf)
    assert len(reader.pages) == 2
    reader.close()


def test_merge_product_folder_warns_when_blank_detection_has_no_poppler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    _write_pdf(product_dir / "检测报告.pdf", [595])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    monkeypatch.setattr(product_merge_service, "_find_pdftoppm", lambda: None)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 1
    assert result.records[0].status == "pdf-blank-check-skipped"
    assert result.records[0].error == "未找到 pdftoppm，未执行空白页检测。"
    assert output_pdf.is_file()


def test_merge_product_folder_warns_when_blank_detection_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    _write_pdf(product_dir / "检测报告.pdf", [595])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    monkeypatch.setattr(product_merge_service, "_find_pdftoppm", lambda: "pdftoppm.exe")

    def time_out(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="pdftoppm.exe", timeout=120)

    monkeypatch.setattr(product_merge_service, "run_hidden_subprocess", time_out)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 1
    assert result.records[0].status == "pdf-blank-check-skipped"
    assert result.records[0].error == "空白页检测超过 120 秒，已跳过。"
    assert output_pdf.is_file()


def test_merge_product_folder_rejects_pdf_when_every_page_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    source_pdf = product_dir / "空白扫描.pdf"
    _write_pdf(source_pdf, [595, 595])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    blank_page = Image.new("RGB", (595, 842), "white")
    monkeypatch.setattr(
        product_merge_service,
        "_render_pdf_pages_for_blank_detection",
        lambda *_: [blank_page, blank_page.copy()],
    )

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 0
    assert result.records[0].status == "failed"
    assert "没有可合并页面" in result.records[0].error
    assert not output_pdf.exists()


def test_merge_product_folder_opens_empty_password_encrypted_pdf(tmp_path: Path) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    _write_pdf(product_dir / "检测报告.pdf", [520], password="")
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 1
    assert [record.status for record in result.records] == ["pdf-empty-password"]
    reader = PdfReader(output_pdf)
    assert len(reader.pages) == 1
    reader.close()


def test_merge_product_folder_rejects_partial_product_when_any_input_fails(tmp_path: Path) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    (product_dir / "01-损坏.pdf").write_bytes(b"not a PDF")
    _write_pdf(product_dir / "02-可读.pdf", [520])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 0
    assert [record.status for record in result.records] == ["failed", "pdf"]
    assert result.records[0].pages == 0
    assert result.records[0].error
    assert not output_pdf.exists()


def test_merge_product_folder_uses_poppler_fallback_for_unreadable_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    unreadable_pdf = product_dir / "扫描件.pdf"
    unreadable_pdf.write_bytes(b"not a PDF")
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"

    def rebuild(writer: PdfWriter, source_path: Path, temp_dir: Path) -> int:
        assert source_path == unreadable_pdf
        writer.add_blank_page(width=595, height=842)
        return 1

    monkeypatch.setattr("app.services.product_merge_service._append_pdf_pages_via_poppler", rebuild)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 1
    assert [record.status for record in result.records] == ["pdf-rebuilt-poppler"]


def test_merge_product_folder_never_overwrites_existing_output(tmp_path: Path) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    _write_pdf(product_dir / "检测报告.pdf", [520])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    output_pdf.parent.mkdir()
    output_pdf.write_bytes(b"already exists")

    with pytest.raises(FileExistsError, match="已存在"):
        merge_product_folder(product_dir, output_pdf)

    assert output_pdf.read_bytes() == b"already exists"


def test_merge_product_folders_writes_utf8_sig_report_with_required_statuses(
    tmp_path: Path,
) -> None:
    root_dir = tmp_path / "原始资质文档"
    product_a = root_dir / "产品A"
    product_b = root_dir / "产品B"
    product_a.mkdir(parents=True)
    product_b.mkdir()
    _write_pdf(product_a / "可读.pdf", [520])
    _write_image(product_b / "图片.png")
    (product_b / "损坏.pdf").write_bytes(b"not a PDF")
    output_dir = tmp_path / "合并完成"

    result = merge_product_folders(root_dir, output_dir)

    assert [item.product for item in result.products] == ["产品A"]
    assert result.failed_products == ("产品B",)
    assert result.failed_file_count == 1
    assert (output_dir / "产品A.pdf").is_file()
    assert not (output_dir / "产品B.pdf").exists()
    report_path = output_dir / "merge_report.csv"
    assert report_path.read_bytes().startswith(b"\xef\xbb\xbf")
    with report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert list(records[0]) == ["product", "file", "status", "pages", "error"]
    assert {(record["product"], record["status"]) for record in records} == {
        ("产品A", "pdf"),
        ("产品B", "failed"),
        ("产品B", "image"),
    }


def test_merge_product_folders_reports_product_without_supported_files(tmp_path: Path) -> None:
    root_dir = tmp_path / "原始资质文档"
    valid_product = root_dir / "产品A"
    unsupported_product = root_dir / "产品B"
    valid_product.mkdir(parents=True)
    unsupported_product.mkdir()
    _write_pdf(valid_product / "检测报告.pdf", [520])
    (unsupported_product / "说明.txt").write_text("unsupported", encoding="utf-8")
    events: list[tuple[str, int, int, str, str]] = []

    result = merge_product_folders(root_dir, tmp_path / "合并完成", on_progress=events.append)

    assert [item.product for item in result.products] == ["产品A"]
    assert result.failed_products == ("产品B",)
    assert result.failed_file_count == 1
    assert events[0] == ("merge", 0, 2, "产品A", "正在合并")
    assert events[-1] == ("merge", 2, 2, "产品B", "合并失败")
    with result.report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert records[-1]["product"] == "产品B"
    assert records[-1]["status"] == "failed"
    assert records[-1]["error"] == "未找到支持的 PDF 或图片文件"
    assert result.issues[0].product == "产品B"
    assert result.issues[0].reason == "未找到支持的 PDF 或图片文件"


def test_merge_product_folders_preserves_existing_report_and_writes_a_new_one(
    tmp_path: Path,
) -> None:
    root_dir = tmp_path / "原始资质文档"
    product_dir = root_dir / "产品A"
    product_dir.mkdir(parents=True)
    _write_pdf(product_dir / "检测报告.pdf", [520])
    output_dir = tmp_path / "合并完成"
    output_dir.mkdir()
    existing_report_path = output_dir / "merge_report.csv"
    existing_report_bytes = b"existing report must remain untouched\x00\xff"
    existing_report_path.write_bytes(existing_report_bytes)

    result = merge_product_folders(root_dir, output_dir)

    assert existing_report_path.read_bytes() == existing_report_bytes
    assert result.report_path != existing_report_path
    assert result.report_path.is_file()
    with result.report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert [(record["product"], record["status"]) for record in records] == [
        ("产品A", "pdf"),
    ]


def test_merge_product_folders_records_supported_file_permission_error_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_dir = tmp_path / "原始资质文档"
    failed_product = root_dir / "产品A"
    successful_product = root_dir / "产品B"
    failed_product.mkdir(parents=True)
    successful_product.mkdir()
    _write_pdf(successful_product / "检测报告.pdf", [603])
    output_dir = tmp_path / "合并完成"
    original_supported_files = product_merge_service._supported_files

    def supported_files(product_dir: Path) -> list[Path]:
        if Path(product_dir) == failed_product:
            raise PermissionError("access denied")
        return original_supported_files(product_dir)

    monkeypatch.setattr(product_merge_service, "_supported_files", supported_files)

    result = merge_product_folders(root_dir, output_dir)

    assert [item.product for item in result.products] == ["产品B"]
    assert (output_dir / "产品B.pdf").is_file()
    with result.report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert any(
        record["product"] == "产品A"
        and record["status"] == "failed"
        and "PermissionError" in record["error"]
        for record in records
    )


def test_merge_product_folders_records_root_directory_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_dir = tmp_path / "原始资质文档"
    root_dir.mkdir()
    output_dir = tmp_path / "合并完成"
    original_iterdir = Path.iterdir

    def iterdir(path: Path):
        if path == root_dir:
            raise PermissionError("root directory access denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)

    result = merge_product_folders(root_dir, output_dir)

    assert result.products == ()
    with result.report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert records == [
        {
            "product": root_dir.name,
            "file": "<root directory scan>",
            "status": "failed",
            "pages": "0",
            "error": "PermissionError: root directory access denied",
        }
    ]


def test_merge_product_folders_records_all_files_for_unexpected_product_error_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_dir = tmp_path / "原始资质文档"
    failed_product = root_dir / "产品A"
    successful_product = root_dir / "产品B"
    failed_product.mkdir(parents=True)
    successful_product.mkdir()
    _write_pdf(failed_product / "01-营业执照.pdf", [501])
    _write_image(failed_product / "02-检测图.jpg")
    _write_pdf(successful_product / "检测报告.pdf", [603])
    output_dir = tmp_path / "合并完成"
    original_merge_product_folder = product_merge_service.merge_product_folder

    def merge_one_product(product_dir: Path, output_path: Path):
        if Path(product_dir) == failed_product:
            raise RuntimeError("temporary output failed")
        return original_merge_product_folder(product_dir, output_path)

    monkeypatch.setattr(product_merge_service, "merge_product_folder", merge_one_product)

    result = merge_product_folders(root_dir, output_dir)

    assert [item.product for item in result.products] == ["产品B"]
    assert (output_dir / "产品B.pdf").is_file()
    with result.report_path.open(encoding="utf-8-sig", newline="") as report_file:
        records = list(csv.DictReader(report_file))
    assert [(record["product"], record["file"], record["status"]) for record in records] == [
        ("产品A", "01-营业执照.pdf", "failed"),
        ("产品A", "02-检测图.jpg", "failed"),
        ("产品B", "检测报告.pdf", "pdf"),
    ]
    assert all(record["error"] == "RuntimeError: temporary output failed" for record in records[:2])


def test_merge_product_folder_discards_partial_pages_before_poppler_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    source_pdf = product_dir / "扫描件.pdf"
    source_pdf.write_bytes(b"placeholder")
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    original_reader = product_merge_service.PdfReader
    first_page = PdfWriter().add_blank_page(width=501, height=842)

    class ReaderThatFailsDuringIteration:
        is_encrypted = False

        @property
        def pages(self):
            yield first_page
            raise RuntimeError("page iteration failed")

        def close(self) -> None:
            pass

    def reader(path: Path):
        if Path(path) == source_pdf:
            return ReaderThatFailsDuringIteration()
        return original_reader(path)

    def rebuild(writer: PdfWriter, file_path: Path, temp_dir: Path) -> int:
        assert file_path == source_pdf
        writer.add_blank_page(width=701, height=842)
        writer.add_blank_page(width=702, height=842)
        return 2

    monkeypatch.setattr(product_merge_service, "PdfReader", reader)
    monkeypatch.setattr(product_merge_service, "_append_pdf_pages_via_poppler", rebuild)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 2
    assert [record.status for record in result.records] == ["pdf-rebuilt-poppler"]
    reader = PdfReader(output_pdf)
    assert [float(page.mediabox.width) for page in reader.pages] == pytest.approx(
        [595.275590551, 595.275590551], abs=0.01
    )
    assert [float(page.mediabox.height) for page in reader.pages] == pytest.approx(
        [841.88976378, 841.88976378], abs=0.01
    )
    reader.close()


def test_merge_product_folder_rebuilds_pdf_when_serialization_triggers_decode_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    source_pdf = product_dir / "异常编码.pdf"
    _write_pdf(source_pdf, [501])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    original_write = product_merge_service.PdfWriter.write
    failed_once = False

    def fail_first_serialization(self, stream):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise AttributeError("'NoneType' object has no attribute 'decode'")
        return original_write(self, stream)

    def rebuild(writer: PdfWriter, file_path: Path, temp_dir: Path) -> int:
        assert file_path == source_pdf
        writer.add_blank_page(width=612, height=792)
        return 1

    monkeypatch.setattr(product_merge_service.PdfWriter, "write", fail_first_serialization)
    monkeypatch.setattr(product_merge_service, "_append_pdf_pages_via_poppler", rebuild)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 1
    assert [record.status for record in result.records] == ["pdf-rebuilt-poppler"]
    assert output_pdf.is_file()


def test_poppler_rebuilt_page_is_normalized_to_a4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    source_pdf = product_dir / "扫描件.pdf"
    source_pdf.write_bytes(b"not a PDF")
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    pixel_width, pixel_height = 320, 160

    def run_poppler(command: list[str], **_: object) -> None:
        prefix = Path(command[-1])
        _write_image(
            prefix.with_name(f"{prefix.name}-1.png"),
            size=(pixel_width, pixel_height),
        )

    monkeypatch.setattr(product_merge_service, "_find_pdftoppm", lambda: "pdftoppm")
    monkeypatch.setattr(product_merge_service, "run_hidden_subprocess", run_poppler)

    result = merge_product_folder(product_dir, output_pdf)

    assert [record.status for record in result.records] == ["pdf-rebuilt-poppler"]
    reader = PdfReader(output_pdf)
    page = reader.pages[0]

    assert float(page.mediabox.width) == pytest.approx(595.275590551, abs=0.01)
    assert float(page.mediabox.height) == pytest.approx(841.88976378, abs=0.01)
    reader.close()


def test_merge_product_folder_records_poppler_timeout_and_rejects_partial_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    product_dir = tmp_path / "产品A"
    product_dir.mkdir()
    timed_out_pdf = product_dir / "01-扫描件.pdf"
    timed_out_pdf.write_bytes(b"not a PDF")
    _write_pdf(product_dir / "02-可读.pdf", [603])
    output_pdf = tmp_path / "合并完成" / "产品A.pdf"
    run_kwargs: dict[str, object] = {}

    def run_poppler(command: list[str], **kwargs: object) -> None:
        run_kwargs.update(kwargs)
        raise subprocess.TimeoutExpired(command, timeout=1)

    monkeypatch.setattr(product_merge_service, "_find_pdftoppm", lambda: "pdftoppm")
    monkeypatch.setattr(product_merge_service, "run_hidden_subprocess", run_poppler)

    result = merge_product_folder(product_dir, output_pdf)

    assert result.page_count == 0
    assert [record.status for record in result.records] == [
        "failed",
        "pdf-blank-check-skipped",
    ]
    assert "TimeoutExpired" in result.records[0].error
    assert "空白页检测超过 120 秒" in result.records[1].error
    assert run_kwargs["timeout"] == product_merge_service.POPPLER_TIMEOUT_SECONDS
    assert not output_pdf.exists()


def test_append_pdf_pages_rolls_back_product_writer_when_second_add_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "扫描件.pdf"
    _write_pdf(source_pdf, [501, 502])
    original_writer = PdfWriter

    class ProductWriterThatFailsOnSecondAdd:
        def __init__(self) -> None:
            self._writer = original_writer()
            self._add_page_calls = 0

        @property
        def pages(self):
            return self._writer.pages

        def add_page(self, page):
            self._add_page_calls += 1
            if self._add_page_calls == 2:
                raise RuntimeError("second add_page failed")
            return self._writer.add_page(page)

        def remove_page(self, page_index):
            return self._writer.remove_page(page_index)

        def close(self) -> None:
            self._writer.close()

    product_writer = ProductWriterThatFailsOnSecondAdd()

    def poppler_must_not_run(*_: object) -> int:
        pytest.fail("Poppler fallback must not run for product writer errors")

    monkeypatch.setattr(
        product_merge_service, "_append_pdf_pages_via_poppler", poppler_must_not_run
    )

    try:
        with pytest.raises(RuntimeError, match="second add_page failed"):
            product_merge_service._append_pdf_pages(product_writer, source_pdf, tmp_path)

        assert len(product_writer.pages) == 0
    finally:
        product_writer.close()


def test_merge_product_folders_reports_each_supported_product_progress(tmp_path: Path) -> None:
    root_dir = tmp_path / "source"
    (root_dir / "产品A").mkdir(parents=True)
    (root_dir / "产品B").mkdir()
    _write_pdf(root_dir / "产品A" / "A.pdf", [595])
    _write_pdf(root_dir / "产品B" / "B.pdf", [595])
    events: list[tuple[str, int, int, str, str]] = []

    merge_product_folders(root_dir, tmp_path / "output", on_progress=events.append)

    assert events[0] == ("merge", 0, 2, "产品A", "正在合并")
    assert events[-1] == ("merge", 2, 2, "产品B", "合并完成")


def test_merge_product_folders_reports_failed_product_progress(tmp_path: Path) -> None:
    root_dir = tmp_path / "source"
    product_dir = root_dir / "产品A"
    product_dir.mkdir(parents=True)
    (product_dir / "损坏.pdf").write_bytes(b"not a PDF")
    events: list[tuple[str, int, int, str, str]] = []

    result = merge_product_folders(root_dir, tmp_path / "output", on_progress=events.append)

    assert result.products == ()
    assert result.failed_products == ("产品A",)
    assert result.failed_file_count == 1
    assert events[-1] == ("merge", 1, 1, "产品A", "合并失败")
