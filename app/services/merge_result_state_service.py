from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from app.core.paths import ProjectPaths


@dataclass(frozen=True)
class MergeResultState:
    batch_name: str
    merged_count: int
    failed_count: int
    merged_directory: Path
    report_path: Path | None
    issues: tuple[dict[str, str], ...] = ()
    archived: bool = False
    merged_archive_dir: Path | None = None


def current_merge_result_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "current-merge-result.json"


def save_current_merge_result(paths: ProjectPaths, state: MergeResultState) -> Path:
    target = current_merge_result_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "batch_name": state.batch_name,
        "merged_count": state.merged_count,
        "failed_count": state.failed_count,
        "merged_directory": str(state.merged_directory),
        "report_path": str(state.report_path) if state.report_path is not None else None,
        "issues": list(state.issues),
        "archived": state.archived,
        "merged_archive_dir": (
            str(state.merged_archive_dir) if state.merged_archive_dir is not None else None
        ),
    }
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


def load_current_merge_result(paths: ProjectPaths) -> MergeResultState | None:
    target = current_merge_result_path(paths)
    if not target.is_file():
        return None
    payload = json.loads(target.read_text(encoding="utf-8"))
    report_path = payload.get("report_path")
    archive_dir = payload.get("merged_archive_dir")
    raw_issues = payload.get("issues", [])
    issues = tuple(
        {str(key): str(value) for key, value in item.items()}
        for item in raw_issues
        if isinstance(item, dict)
    )
    return MergeResultState(
        batch_name=str(payload["batch_name"]),
        merged_count=int(payload["merged_count"]),
        failed_count=int(payload.get("failed_count", 0)),
        merged_directory=Path(payload["merged_directory"]),
        report_path=Path(report_path) if report_path else None,
        issues=issues,
        archived=bool(payload.get("archived", False)),
        merged_archive_dir=Path(archive_dir) if archive_dir else None,
    )


def mark_current_merge_result_archived(
    paths: ProjectPaths, state: MergeResultState, merged_archive_dir: Path
) -> MergeResultState:
    updated = replace(
        state,
        archived=True,
        merged_archive_dir=Path(merged_archive_dir),
    )
    save_current_merge_result(paths, updated)
    return updated


def clear_current_merge_result(paths: ProjectPaths) -> None:
    current_merge_result_path(paths).unlink(missing_ok=True)
