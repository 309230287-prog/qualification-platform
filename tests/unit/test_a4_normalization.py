import hashlib
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    RectangleObject,
)

from app.services import a4_service
from app.services.a4_service import (
    A4_HEIGHT_PT,
    A4_WIDTH_PT,
    inspect_a4_pages,
    normalize_pdf_to_a4,
)


def _write_pages(path: Path, page_sizes: list[tuple[float, float]]) -> None:
    writer = PdfWriter()
    for width, height in page_sizes:
        writer.add_blank_page(width=width, height=height)
    with path.open("wb") as output_file:
        writer.write(output_file)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_page_with_visible_content(
    path: Path,
    media_size: tuple[float, float],
    crop_box: tuple[float, float, float, float],
    rotation: int = 0,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=media_size[0], height=media_size[1])
    page.cropbox.lower_left = crop_box[:2]
    page.cropbox.upper_right = crop_box[2:]
    page.rotation = rotation
    content = DecodedStreamObject()
    content.set_data(b"110 35 380 520 re f\n")
    page[NameObject("/Contents")] = content
    with path.open("wb") as output_file:
        writer.write(output_file)


def _write_rotated_page_with_annotation(path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page.rotation = 90
    content = DecodedStreamObject()
    content.set_data(b"110 35 380 520 re f\n")
    page[NameObject("/Contents")] = content
    annotation = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Highlight"),
            NameObject("/Rect"): RectangleObject((100, 200, 200, 300)),
            NameObject("/QuadPoints"): ArrayObject(
                [
                    FloatObject(100),
                    FloatObject(300),
                    FloatObject(200),
                    FloatObject(300),
                    FloatObject(100),
                    FloatObject(200),
                    FloatObject(200),
                    FloatObject(200),
                ]
            ),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(annotation)])
    with path.open("wb") as output_file:
        writer.write(output_file)


def _content_transformations(page) -> tuple[tuple[float, float, float, float, float, float], ...]:
    operations = ContentStream(page.get_contents(), page.pdf).operations
    return tuple(
        tuple(float(value) for value in operands)
        for operands, operator in operations
        if operator == b"cm"
    )


def _content_transformation(page) -> tuple[float, float, float, float, float, float]:
    return _content_transformations(page)[0]


def test_normalize_pdf_to_a4_converts_only_non_a4_pages(tmp_path: Path) -> None:
    source_pdf = tmp_path / "mixed-size.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792), (A4_WIDTH_PT, A4_HEIGHT_PT)])
    source_sha256 = _file_sha256(source_pdf)

    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    inspection = inspect_a4_pages(output_pdf, tolerance_pt=2.0)
    reader = PdfReader(output_pdf)
    assert result.normalized_page_numbers == (1,)
    assert result.page_count == 2
    assert inspection.non_a4_page_numbers == ()
    assert float(reader.pages[0].mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(reader.pages[0].mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert float(reader.pages[1].mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(reader.pages[1].mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert PdfReader(source_pdf).pages[0].mediabox.width == 612
    assert _file_sha256(source_pdf) == source_sha256


def test_landscape_a4_page_is_not_accepted_until_converted_to_portrait(
    tmp_path: Path,
) -> None:
    source_pdf = tmp_path / "landscape-a4.pdf"
    output_pdf = tmp_path / "portrait-a4.pdf"
    _write_page_with_visible_content(
        source_pdf,
        media_size=(A4_HEIGHT_PT, A4_WIDTH_PT),
        crop_box=(0, 0, A4_HEIGHT_PT, A4_WIDTH_PT),
    )

    source_inspection = inspect_a4_pages(source_pdf, tolerance_pt=2.0)
    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    output_page = PdfReader(output_pdf).pages[0]
    assert source_inspection.non_a4_page_numbers == (1,)
    assert result.normalized_page_numbers == (1,)
    assert float(output_page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert output_page.rotation == 0


def test_normalize_pdf_to_a4_clears_rotation_on_portrait_a4_page(tmp_path: Path) -> None:
    source_pdf = tmp_path / "rotated-portrait-a4.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_page_with_visible_content(
        source_pdf,
        media_size=(A4_WIDTH_PT, A4_HEIGHT_PT),
        crop_box=(0, 0, A4_WIDTH_PT, A4_HEIGHT_PT),
        rotation=90,
    )

    source_inspection = inspect_a4_pages(source_pdf, tolerance_pt=2.0)
    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    output_page = PdfReader(output_pdf).pages[0]
    assert source_inspection.non_a4_page_numbers == (1,)
    assert result.normalized_page_numbers == (1,)
    assert float(output_page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert output_page.rotation == 0


def test_normalize_pdf_to_a4_uses_visual_orientation_after_rotation(tmp_path: Path) -> None:
    source_pdf = tmp_path / "rotated.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_page_with_visible_content(
        source_pdf,
        media_size=(612, 792),
        crop_box=(0, 0, 612, 792),
        rotation=90,
    )

    normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    source_page = PdfReader(source_pdf).pages[0]
    output_page = PdfReader(output_pdf).pages[0]
    assert source_page.rotation == 90
    assert float(output_page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert output_page.rotation == 0
    transformations = _content_transformations(output_page)
    assert any(
        matrix == pytest.approx((0, -1, 1, 0, 0, 612), abs=0.01) for matrix in transformations
    )


def test_normalize_pdf_to_a4_rotates_annotation_coordinates_with_content(
    tmp_path: Path,
) -> None:
    source_pdf = tmp_path / "annotated-rotated.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_rotated_page_with_annotation(source_pdf)

    normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    output_page = PdfReader(output_pdf).pages[0]
    output_annotation = output_page["/Annots"][0].get_object()
    scale, _, _, _, translate_x, translate_y = _content_transformation(output_page)

    def expected_point(x: float, y: float) -> tuple[float, float]:
        return (
            (612 - x) * scale + translate_x,
            (792 - y) * scale + translate_y,
        )

    expected_rect_points = [expected_point(100, 200), expected_point(200, 300)]
    expected_rect = (
        min(point[0] for point in expected_rect_points),
        min(point[1] for point in expected_rect_points),
        max(point[0] for point in expected_rect_points),
        max(point[1] for point in expected_rect_points),
    )
    expected_quad_points = [
        coordinate
        for point in ((100, 300), (200, 300), (100, 200), (200, 200))
        for coordinate in expected_point(*point)
    ]

    assert [float(value) for value in output_annotation["/Rect"]] == pytest.approx(
        expected_rect,
        abs=0.01,
    )
    assert [float(value) for value in output_annotation["/QuadPoints"]] == pytest.approx(
        expected_quad_points,
        abs=0.01,
    )


def test_inspect_and_normalize_pdf_to_a4_rebuilds_smaller_crop_box(tmp_path: Path) -> None:
    source_pdf = tmp_path / "a4-cropped.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_page_with_visible_content(
        source_pdf,
        media_size=(A4_WIDTH_PT, A4_HEIGHT_PT),
        crop_box=(1, 1, A4_WIDTH_PT - 1, A4_HEIGHT_PT - 1),
    )

    source_inspection = inspect_a4_pages(source_pdf, tolerance_pt=2.0)
    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    output_page = PdfReader(output_pdf).pages[0]
    output_inspection = inspect_a4_pages(output_pdf, tolerance_pt=2.0)
    assert source_inspection.non_a4_page_numbers == (1,)
    assert result.normalized_page_numbers == (1,)
    assert output_inspection.non_a4_page_numbers == ()
    assert float(output_page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert float(output_page.cropbox.left) == pytest.approx(0, abs=0.01)
    assert float(output_page.cropbox.bottom) == pytest.approx(0, abs=0.01)
    assert float(output_page.cropbox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.cropbox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)


def test_normalize_pdf_to_a4_uses_crop_box_for_orientation_and_centering(
    tmp_path: Path,
) -> None:
    source_pdf = tmp_path / "cropped.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_page_with_visible_content(
        source_pdf,
        media_size=(1000, 600),
        crop_box=(100, 25, 500, 575),
    )

    normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    output_page = PdfReader(output_pdf).pages[0]
    scale, _, _, _, translate_x, translate_y = _content_transformation(output_page)
    expected_scale = A4_WIDTH_PT / 400
    expected_translate_x = -100 * expected_scale
    expected_translate_y = (A4_HEIGHT_PT - 550 * expected_scale) / 2 - 25 * expected_scale
    assert float(output_page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
    assert float(output_page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
    assert scale == pytest.approx(expected_scale, abs=0.01)
    assert translate_x == pytest.approx(expected_translate_x, abs=0.01)
    assert translate_y == pytest.approx(expected_translate_y, abs=0.01)


def test_a4_services_close_every_pdf_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792)])
    original_reader = a4_service.PdfReader

    class TrackingPdfReader(original_reader):
        closed_instances: list["TrackingPdfReader"] = []

        def close(self) -> None:
            type(self).closed_instances.append(self)
            super().close()

    monkeypatch.setattr(a4_service, "PdfReader", TrackingPdfReader)

    inspect_a4_pages(source_pdf, tolerance_pt=2.0)
    normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert len(TrackingPdfReader.closed_instances) == 3


def test_normalize_pdf_to_a4_publishes_without_hard_links_or_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792)])

    def reject_hard_links_or_copying(*args, **kwargs) -> None:
        pytest.fail("A4 发布不应依赖硬链接或文件复制。")

    monkeypatch.setattr(a4_service.os, "link", reject_hard_links_or_copying)
    monkeypatch.setattr(
        a4_service,
        "shutil",
        type("RejectCopying", (), {"copyfileobj": reject_hard_links_or_copying}),
        raising=False,
    )

    normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert output_pdf.is_file()
    assert inspect_a4_pages(output_pdf, tolerance_pt=2.0).non_a4_page_numbers == ()


def test_normalize_pdf_to_a4_removes_only_temporary_output_when_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792)])

    def fail_rename(source: Path, destination: Path) -> None:
        raise OSError("simulated rename failure")

    monkeypatch.setattr(a4_service.os, "rename", fail_rename)

    with pytest.raises(OSError, match="simulated rename failure"):
        a4_service.normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert not output_pdf.exists()
    assert list(tmp_path.glob(f".{output_pdf.name}.*.tmp")) == []


def test_normalize_pdf_to_a4_preserves_output_created_during_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    existing_output = b"output created by another process"
    _write_pages(source_pdf, [(612, 792)])

    def create_output_and_reject_rename(source: Path, destination: Path) -> None:
        output_pdf.write_bytes(existing_output)
        # Windows os.rename rejects an existing destination instead of replacing it.
        raise FileExistsError(destination)

    monkeypatch.setattr(a4_service.os, "rename", create_output_and_reject_rename)

    with pytest.raises(FileExistsError):
        a4_service.normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert output_pdf.read_bytes() == existing_output
    assert list(tmp_path.glob(f".{output_pdf.name}.*.tmp")) == []


def test_rebuild_pdf_to_a4_via_poppler_creates_a4_pages_without_mutating_source(
    tmp_path: Path,
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "rebuilt.pdf"
    _write_pages(source_pdf, [(612, 792), (792, 612)])
    source_sha256 = _file_sha256(source_pdf)

    result = a4_service._rebuild_pdf_to_a4_via_poppler(
        source_pdf,
        output_pdf,
        tolerance_pt=2.0,
    )

    inspection = inspect_a4_pages(output_pdf, tolerance_pt=2.0)
    assert result.page_count == 2
    assert result.normalized_page_numbers == (1, 2)
    assert inspection.non_a4_page_numbers == ()
    reader = PdfReader(output_pdf)
    try:
        assert all(
            float(page.mediabox.width) == pytest.approx(A4_WIDTH_PT, abs=0.01)
            and float(page.mediabox.height) == pytest.approx(A4_HEIGHT_PT, abs=0.01)
            for page in reader.pages
        )
    finally:
        reader.close()
    assert _file_sha256(source_pdf) == source_sha256


def test_normalize_pdf_to_a4_uses_poppler_rebuild_when_pypdf_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792)])

    def fail_pypdf(*args, **kwargs):
        raise AssertionError("pypdf content stream failure")

    monkeypatch.setattr(a4_service, "_normalize_pdf_with_pypdf", fail_pypdf)

    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert result.page_count == 1
    assert inspect_a4_pages(output_pdf, tolerance_pt=2.0).non_a4_page_numbers == ()


def test_normalize_pdf_to_a4_uses_poppler_for_none_decode_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_pdf = tmp_path / "source.pdf"
    output_pdf = tmp_path / "normalized.pdf"
    _write_pages(source_pdf, [(612, 792)])

    def fail_pypdf(*args, **kwargs):
        raise AttributeError("'NoneType' object has no attribute 'decode'")

    monkeypatch.setattr(a4_service, "_normalize_pdf_with_pypdf", fail_pypdf)

    result = normalize_pdf_to_a4(source_pdf, output_pdf, tolerance_pt=2.0)

    assert result.page_count == 1
    assert inspect_a4_pages(output_pdf, tolerance_pt=2.0).non_a4_page_numbers == ()
