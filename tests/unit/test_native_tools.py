import subprocess
import sys
from pathlib import Path

import pytest

from app.core import native_tools
from app.core.native_tools import find_pdftoppm


def test_run_hidden_subprocess_suppresses_windows_console_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> None:
        captured["command"] = command
        captured.update(kwargs)

    monkeypatch.setattr(native_tools.subprocess, "run", fake_run)

    native_tools.run_hidden_subprocess(["pdftoppm.exe", "input.pdf"])

    assert captured["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_prime_windows_platform_cache_suppresses_ver_console_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_popen(command: str, **kwargs: object) -> object:
        captured["command"] = command
        captured.update(kwargs)
        return object()

    def fake_system() -> str:
        native_tools.subprocess.Popen("ver", shell=True)
        return "Windows"

    monkeypatch.setattr(native_tools.os, "name", "nt")
    monkeypatch.setattr(native_tools.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(native_tools.platform, "system", fake_system)

    native_tools.prime_windows_platform_cache_without_console()

    assert captured["command"] == "ver"
    assert int(captured["creationflags"]) & subprocess.CREATE_NO_WINDOW
    assert native_tools.subprocess.Popen is fake_popen


def test_find_pdftoppm_prefers_the_pyinstaller_bundled_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "native" / "poppler" / "Library" / "bin" / "pdftoppm.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"bundled executable")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr("app.core.native_tools.shutil.which", lambda _: None)

    assert find_pdftoppm() == bundled


def test_find_pdftoppm_uses_path_only_after_bundled_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_executable = tmp_path / "path" / "pdftoppm.exe"
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(
        "app.core.native_tools.bundled_pdftoppm_path",
        lambda: tmp_path / "missing" / "pdftoppm.exe",
    )
    monkeypatch.setattr(
        "app.core.native_tools.development_pdftoppm_path",
        lambda: tmp_path / "missing-development" / "pdftoppm.exe",
    )
    monkeypatch.setattr("app.core.native_tools.shutil.which", lambda _: str(path_executable))

    assert find_pdftoppm() == path_executable
