from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.core.paths import ProjectPaths
from app.services.stamp_library_service import (
    StampLibraryError,
    delete_stamp,
    import_stamp_png,
    list_stamp_pngs,
    resolve_stamp_png,
)


def _write_stamp(path: Path) -> bytes:
    image = Image.new("RGBA", (120, 120), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((15, 15, 105, 105), outline=(220, 0, 0, 255), width=5)
    image.save(path)
    return path.read_bytes()


def test_import_stamp_png_copies_valid_image_without_changing_source(tmp_path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    source = tmp_path / "广供检测章.png"
    original = _write_stamp(source)

    imported = import_stamp_png(paths, source)

    assert source.read_bytes() == original
    assert imported.path == paths.system_data / "seals" / source.name
    assert imported.path.read_bytes() == original
    assert imported.name == "广供检测章"
    assert imported.seal_id.startswith("SEAL-")
    assert imported.seal_version_id.startswith("SEALVER-")
    assert imported.status == "active"
    assert [item.filename for item in list_stamp_pngs(paths)] == [source.name]
    assert resolve_stamp_png(paths, seal_id=imported.seal_id) == imported.path


def test_import_stamp_png_rejects_duplicate_filename_case_insensitively(tmp_path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    first = tmp_path / "Stamp.png"
    second_dir = tmp_path / "other"
    second_dir.mkdir()
    second = second_dir / "stamp.PNG"
    _write_stamp(first)
    _write_stamp(second)
    import_stamp_png(paths, first)

    with pytest.raises(StampLibraryError, match="同名"):
        import_stamp_png(paths, second)


def test_import_stamp_png_rejects_invalid_or_invisible_png(tmp_path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    invisible = tmp_path / "empty.png"
    Image.new("RGBA", (80, 80), (255, 255, 255, 0)).save(invisible)

    with pytest.raises(StampLibraryError, match="可见内容"):
        import_stamp_png(paths, invisible)

    assert list((paths.system_data / "seals").iterdir()) == []


def test_delete_stamp_keeps_hash_in_history_and_same_name_gets_new_identity(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    source = tmp_path / "检测章.png"
    original = _write_stamp(source)
    first = import_stamp_png(paths, source)

    deleted = delete_stamp(paths, seal_id=first.seal_id, operator="管理员")

    assert deleted.status == "deleted"
    assert deleted.path.read_bytes() == original
    assert list_stamp_pngs(paths) == ()
    assert list_stamp_pngs(paths, include_history=True)[0].sha256 == first.sha256
    source.unlink()
    _write_stamp(source)
    second = import_stamp_png(paths, source)
    assert second.seal_id != first.seal_id


def test_resolve_stamp_rejects_forged_or_deleted_identity(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    source = tmp_path / "检测章.png"
    _write_stamp(source)
    imported = import_stamp_png(paths, source)

    with pytest.raises(StampLibraryError, match="不存在"):
        resolve_stamp_png(paths, seal_id="SEAL-forged")
    delete_stamp(paths, seal_id=imported.seal_id, operator="管理员")
    with pytest.raises(StampLibraryError, match="不可用"):
        resolve_stamp_png(paths, seal_id=imported.seal_id)
