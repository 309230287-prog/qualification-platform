from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.paths import ProjectPaths
from app.core.repository_config import RepositoryConfig


def repository_config_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "config" / "repository-config.json"


def load_repository_config(paths: ProjectPaths) -> RepositoryConfig:
    path = repository_config_path(paths)
    if not path.is_file():
        return RepositoryConfig()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("本机资料库配置已损坏，请重新配置。") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("本机资料库配置必须是 JSON 对象。")
    return RepositoryConfig.from_payload(payload)


def save_repository_config(
    paths: ProjectPaths,
    payload: Mapping[str, Any] | RepositoryConfig,
) -> RepositoryConfig:
    config = (
        payload if isinstance(payload, RepositoryConfig) else RepositoryConfig.from_payload(payload)
    )
    path = repository_config_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            json.dump(config.to_payload(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            temporary_name = handle.name
        os.replace(temporary_name, path)
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)
    return config
