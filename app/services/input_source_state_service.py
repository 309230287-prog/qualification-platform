from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from app.core.paths import ProjectPaths


class MergedSourceType(StrEnum):
    EXTERNAL = "external_merged"
    WORKSPACE = "workspace_merged"
    ARCHIVE = "archive_merged"
    REMOTE_ARCHIVE = "remote_archive_merged"
    DELIVERY = "delivery_merged"


@dataclass(frozen=True)
class InputSourceState:
    source_type: MergedSourceType
    source_reference: Path
    workspace_directory: Path
    delivery_batch_id: str | None = None
    source_files: dict[str, str] | None = None


def is_archive_rework_source(source_type: MergedSourceType) -> bool:
    return source_type in {MergedSourceType.ARCHIVE, MergedSourceType.REMOTE_ARCHIVE}


def current_input_source_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "current-input-source.json"


def save_current_input_source(paths: ProjectPaths, state: InputSourceState) -> Path:
    target = current_input_source_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source_type": state.source_type.value,
        "source_reference": str(state.source_reference),
        "workspace_directory": str(state.workspace_directory),
    }
    if state.delivery_batch_id is not None:
        payload["delivery_batch_id"] = state.delivery_batch_id
    if state.source_files:
        payload["source_files"] = state.source_files
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f"{target.stem}-",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            json.dump(payload, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
            temporary_name = temporary_file.name
        os.replace(temporary_name, target)
    finally:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)
    return target


def load_current_input_source(paths: ProjectPaths) -> InputSourceState | None:
    target = current_input_source_path(paths)
    if not target.is_file():
        return None
    payload = json.loads(target.read_text(encoding="utf-8"))
    return InputSourceState(
        source_type=MergedSourceType(payload["source_type"]),
        source_reference=Path(payload["source_reference"]),
        workspace_directory=Path(payload["workspace_directory"]),
        delivery_batch_id=payload.get("delivery_batch_id"),
        source_files=(
            {
                str(name): str(path)
                for name, path in dict(payload.get("source_files") or {}).items()
            }
            or None
        ),
    )


def clear_current_input_source(paths: ProjectPaths) -> None:
    current_input_source_path(paths).unlink(missing_ok=True)
