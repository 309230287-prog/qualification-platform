from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path

from app.core.resources import resource_path

POPPLER_EXECUTABLE_RELATIVE_PATH = Path("Library/bin/pdftoppm.exe")


def run_hidden_subprocess(command: list[object], **kwargs: object):
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(command, **kwargs)


def prime_windows_platform_cache_without_console() -> None:
    if os.name != "nt":
        return

    original_popen = subprocess.Popen

    def hidden_popen(*args: object, **kwargs: object):
        creationflags = int(kwargs.get("creationflags", 0))
        kwargs["creationflags"] = creationflags | subprocess.CREATE_NO_WINDOW
        return original_popen(*args, **kwargs)

    subprocess.Popen = hidden_popen  # type: ignore[assignment]
    try:
        platform.system()
    finally:
        subprocess.Popen = original_popen


def bundled_pdftoppm_path() -> Path:
    return resource_path(Path("native/poppler") / POPPLER_EXECUTABLE_RELATIVE_PATH)


def development_pdftoppm_path() -> Path:
    configured_root = os.environ.get("QUALIFICATION_POPPLER_ROOT", "").strip()
    if configured_root:
        configured = Path(configured_root)
        candidates = (
            configured / POPPLER_EXECUTABLE_RELATIVE_PATH,
            configured / "bin" / "pdftoppm.exe",
            configured / "pdftoppm.exe",
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate

    return (
        Path.home()
        / ".cache"
        / "codex-runtimes"
        / "codex-primary-runtime"
        / "dependencies"
        / "native"
        / "poppler"
        / POPPLER_EXECUTABLE_RELATIVE_PATH
    )


def find_pdftoppm() -> Path | None:
    for candidate in (bundled_pdftoppm_path(), development_pdftoppm_path()):
        if candidate.is_file():
            return candidate

    found = shutil.which("pdftoppm")
    return Path(found) if found else None


def require_pdftoppm() -> Path:
    executable = find_pdftoppm()
    if executable is None:
        raise RuntimeError(
            "未找到内置 Poppler（pdftoppm.exe），安装包可能不完整，请重新安装资质整理平台。"
        )
    return executable


def open_local_path(path: Path) -> None:
    target = Path(path)
    if os.name == "nt":
        os.startfile(str(target))
        return

    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener is None:
        raise RuntimeError("当前系统不支持打开本地路径。")
    subprocess.Popen(
        [opener, str(target)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
