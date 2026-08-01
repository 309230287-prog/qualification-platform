from __future__ import annotations

import sys
from pathlib import Path


def application_root() -> Path:
    """Return the root used for bundled application resources."""
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        return Path(bundle_root)
    return Path(__file__).resolve().parents[2]


def resource_path(relative_path: str | Path) -> Path:
    relative = Path(relative_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Resource path must be relative to the application root.")
    return application_root() / relative
