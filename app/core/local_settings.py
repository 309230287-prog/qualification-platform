from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

CURRENT_SETTINGS_SCHEMA = 2
COLLABORATION_FEATURE = "multi_repository_collaboration"


@dataclass(frozen=True)
class LocalCachePolicy:
    auto_sync: bool = True
    keep_uploaded_days: int = 30


@dataclass(frozen=True)
class MachineSettings:
    schema_version: int = CURRENT_SETTINGS_SCHEMA
    last_project_root: Path | None = None
    terminal_id: str = ""
    terminal_name: str = ""
    mode: str = "standalone"
    active_repository: str = "local"
    admin_config_source: str | None = None
    local_cache_policy: LocalCachePolicy = field(default_factory=LocalCachePolicy)
    feature_flags: dict[str, bool] = field(default_factory=lambda: {COLLABORATION_FEATURE: False})
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> MachineSettings:
        schema_version = payload.get("schema_version", 1)
        if not isinstance(schema_version, int) or schema_version < 1:
            raise ValueError("本机设置的 schema_version 无效。")
        if schema_version > CURRENT_SETTINGS_SCHEMA:
            raise ValueError("本机设置来自更高版本的平台，当前版本无法安全读取。")

        project_root = payload.get("last_project_root")
        if project_root is not None and not isinstance(project_root, str):
            raise ValueError("本机设置的工作区路径无效。")

        cache_payload = payload.get("local_cache_policy") or {}
        if not isinstance(cache_payload, Mapping):
            raise ValueError("本机缓存策略格式无效。")
        keep_uploaded_days = cache_payload.get("keep_uploaded_days", 30)
        if not isinstance(keep_uploaded_days, int) or keep_uploaded_days < 0:
            raise ValueError("本机缓存保留天数无效。")

        raw_flags = payload.get("feature_flags") or {}
        if not isinstance(raw_flags, Mapping):
            raise ValueError("本机功能开关格式无效。")
        feature_flags = {COLLABORATION_FEATURE: False}
        feature_flags.update({str(key): bool(value) for key, value in raw_flags.items()})

        known_keys = {
            "schema_version",
            "last_project_root",
            "terminal_id",
            "terminal_name",
            "mode",
            "active_repository",
            "admin_config_source",
            "local_cache_policy",
            "feature_flags",
        }
        return cls(
            last_project_root=Path(project_root) if project_root else None,
            terminal_id=str(payload.get("terminal_id") or ""),
            terminal_name=str(payload.get("terminal_name") or ""),
            mode=str(payload.get("mode") or "standalone"),
            active_repository=str(payload.get("active_repository") or "local"),
            admin_config_source=(
                str(payload["admin_config_source"]) if payload.get("admin_config_source") else None
            ),
            local_cache_policy=LocalCachePolicy(
                auto_sync=bool(cache_payload.get("auto_sync", True)),
                keep_uploaded_days=keep_uploaded_days,
            ),
            feature_flags=feature_flags,
            extra={key: value for key, value in payload.items() if key not in known_keys},
        )

    def to_payload(self) -> dict[str, Any]:
        payload = dict(self.extra)
        payload.update(
            {
                "schema_version": CURRENT_SETTINGS_SCHEMA,
                "last_project_root": (
                    str(self.last_project_root) if self.last_project_root else None
                ),
                "terminal_id": self.terminal_id,
                "terminal_name": self.terminal_name,
                "mode": self.mode,
                "active_repository": self.active_repository,
                "admin_config_source": self.admin_config_source,
                "local_cache_policy": {
                    "auto_sync": self.local_cache_policy.auto_sync,
                    "keep_uploaded_days": self.local_cache_policy.keep_uploaded_days,
                },
                "feature_flags": dict(self.feature_flags),
            }
        )
        return payload


class LocalSettingsStore:
    """Persist machine-local settings without writing into user document folders."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> MachineSettings:
        if not self.path.exists():
            return MachineSettings()

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("本机设置文件必须是 JSON 对象。")
        return MachineSettings.from_payload(payload)

    def save(self, settings: MachineSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not settings.terminal_id or not settings.terminal_name:
            settings = replace(
                settings,
                terminal_id=settings.terminal_id or f"QP-{uuid4().hex[:8].upper()}",
                terminal_name=settings.terminal_name
                or os.environ.get("COMPUTERNAME")
                or "本机终端",
            )
        payload = settings.to_payload()

        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.path.parent,
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            json.dump(payload, temporary_file, ensure_ascii=False, indent=2)
            temporary_file.write("\n")
            temporary_path = Path(temporary_file.name)

        temporary_path.replace(self.path)

    def load_project_root(self) -> Path | None:
        return self.load().last_project_root

    def save_project_root(self, project_root: Path) -> None:
        settings = self.load()
        resolved_root = Path(project_root).expanduser().resolve()
        self.save(replace(settings, last_project_root=resolved_root))
