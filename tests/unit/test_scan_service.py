from pathlib import Path

import pytest

from app.services.scan_service import SourceDirectoryError, scan_source_directory


def test_scan_source_directory_builds_a_deterministic_product_manifest(tmp_path: Path) -> None:
    source = tmp_path / "待合并资料"
    product_two = source / "产品2"
    product_ten = source / "产品10"
    (product_two / "nested").mkdir(parents=True)
    product_ten.mkdir(parents=True)

    (product_two / "10.pdf").write_bytes(b"pdf-ten")
    (product_two / "2.JPG").write_bytes(b"image-two")
    (product_two / "nested" / "3.png").write_bytes(b"image-three")
    (product_two / "说明.txt").write_text("keep but do not merge", encoding="utf-8")
    (product_two / "~$临时文件.pdf").write_bytes(b"ignored")
    (product_ten / "source.tiff").write_bytes(b"image-four")
    (source / "产品空文件夹").mkdir()

    manifest = scan_source_directory(source)

    assert [product.name for product in manifest.products] == ["产品2", "产品10", "产品空文件夹"]
    assert [file.relative_path.as_posix() for file in manifest.products[0].supported_files] == [
        "2.JPG",
        "10.pdf",
        "nested/3.png",
    ]
    assert [path.as_posix() for path in manifest.products[0].unsupported_files] == ["说明.txt"]
    assert manifest.products[2].status == "failed"
    assert manifest.summary.product_count == 3
    assert manifest.summary.pdf_count == 1
    assert manifest.summary.image_count == 3
    assert manifest.summary.unsupported_file_count == 1
    assert manifest.summary.failed_product_count == 1
    assert manifest.summary.total_supported_bytes == len(b"pdf-tenimage-twoimage-threeimage-four")


def test_scan_source_directory_rejects_a_missing_source_directory(tmp_path: Path) -> None:
    with pytest.raises(SourceDirectoryError, match="不存在或不是文件夹"):
        scan_source_directory(tmp_path / "missing")
