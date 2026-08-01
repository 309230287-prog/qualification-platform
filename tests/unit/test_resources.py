import sys
from pathlib import Path

import pytest

from app.core.resources import resource_path


def test_resource_path_resolves_web_file_from_project_root_in_development() -> None:
    web_index = resource_path("app/web/index.html")

    assert web_index == Path(__file__).parents[2] / "app" / "web" / "index.html"
    assert web_index.is_file()


def test_resource_path_resolves_from_pyinstaller_meipass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled_index = tmp_path / "app" / "web" / "index.html"
    bundled_index.parent.mkdir(parents=True)
    bundled_index.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert resource_path("app/web/index.html") == bundled_index
