from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CURRENT_REPOSITORY_CONFIG_SCHEMA = 1
DEFAULT_READ_SCOPE_LOCAL = "local"
DEFAULT_READ_SCOPE_ALL_REMOTE = "all_remote"
RUNTIME_READ_SCOPE_OFFLINE_SNAPSHOT = "offline_snapshot"
READ_SCOPES = {
    DEFAULT_READ_SCOPE_LOCAL,
    "lan",
    "wecom",
    DEFAULT_READ_SCOPE_ALL_REMOTE,
    RUNTIME_READ_SCOPE_OFFLINE_SNAPSHOT,
}
REMOTE_REPOSITORY_IDS = ("lan", "wecom")
SYNC_MODES = {"auto", "manual"}
MODE_STANDALONE = "standalone"
MODE_CONNECTED = "connected"
_WINDOWS_INVALID_DIRECTORY_CHARS = set('<>:"/\\|?*')


def _normalize_path(raw_value: Any, field_name: str) -> Path | None:
    if raw_value in (None, ""):
        return None
    if isinstance(raw_value, Path):
        return raw_value.expanduser()
    if isinstance(raw_value, str):
        return Path(raw_value).expanduser()
    raise ValueError(f"{field_name} 路径无效。")


def _coerce_mapping(raw_value: Any, field_name: str) -> Mapping[str, Any]:
    if raw_value in (None, ""):
        return {}
    if not isinstance(raw_value, Mapping):
        raise ValueError(f"{field_name} 格式无效。")
    return raw_value


def _require_bool(raw_value: Any, field_name: str) -> bool:
    if not isinstance(raw_value, bool):
        raise ValueError(f"{field_name} 必须是布尔值。")
    return raw_value


def _read_bool(payload: Mapping[str, Any], key: str, default: bool, field_name: str) -> bool:
    if key not in payload:
        return default
    return _require_bool(payload[key], field_name)


def _normalize_targets(raw_value: Any) -> tuple[str, ...]:
    if raw_value in (None, ""):
        return ()
    if not isinstance(raw_value, Sequence) or isinstance(raw_value, (str, bytes)):
        raise ValueError("默认上传目标格式无效。")

    seen: set[str] = set()
    targets: list[str] = []
    for entry in raw_value:
        repository_id = str(entry or "").strip()
        if repository_id not in REMOTE_REPOSITORY_IDS:
            raise ValueError("默认上传目标包含不支持的资料库。")
        if repository_id in seen:
            continue
        seen.add(repository_id)
        targets.append(repository_id)
    return tuple(targets)


def _validate_windows_directory_name(name: str, field_name: str) -> str:
    if not isinstance(name, str):
        raise ValueError(f"{field_name} 无效。")
    if name != name.strip():
        raise ValueError(f"{field_name} 不能包含首尾空格。")
    if not name:
        raise ValueError(f"{field_name} 不能为空。")
    if name in {".", ".."}:
        raise ValueError(f"{field_name} 不能是当前目录或上级目录。")
    if any(character in _WINDOWS_INVALID_DIRECTORY_CHARS for character in name):
        raise ValueError(f"{field_name} 包含 Windows 非法目录字符。")
    if Path(name).parts != (name,):
        raise ValueError(f"{field_name} 必须是单层目录名。")
    if name.endswith(".") or name.endswith(" "):
        raise ValueError(f"{field_name} 不能以空格或句点结尾。")
    return name


@dataclass(frozen=True)
class SyncPolicy:
    mode: str = "auto"
    retry_failed: bool = True
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.mode not in SYNC_MODES:
            raise ValueError("自动同步策略无效。")
        _require_bool(self.retry_failed, "自动重试开关")

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> SyncPolicy:
        raw_payload = _coerce_mapping(payload, "自动同步策略")
        mode = str(raw_payload.get("mode") or "auto")
        known_keys = {"mode", "retry_failed"}
        return cls(
            mode=mode,
            retry_failed=_read_bool(raw_payload, "retry_failed", True, "自动重试开关"),
            extra={key: value for key, value in raw_payload.items() if key not in known_keys},
        )

    def to_payload(self) -> dict[str, Any]:
        payload = dict(self.extra)
        payload.update({"mode": self.mode, "retry_failed": self.retry_failed})
        return payload


@dataclass(frozen=True)
class RepositoryEndpoint:
    enabled: bool = False
    display_name: str = ""
    archive_root: Path | None = None
    source_root: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "资料库启用开关")
        if not isinstance(self.display_name, str):
            raise ValueError("资料库显示名称无效。")

        normalized_archive_root = _normalize_path(self.archive_root, "资料库归档总目录")
        normalized_source_root = _normalize_path(self.source_root, "资料库源文件目录")
        object.__setattr__(self, "archive_root", normalized_archive_root)
        object.__setattr__(self, "source_root", normalized_source_root)

        if self.enabled and normalized_archive_root is None:
            raise ValueError("已启用的资料库必须设置归档总目录。")

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any] | None,
        *,
        field_name: str,
        default_display_name: str,
        require_source_root_when_enabled: bool,
    ) -> RepositoryEndpoint:
        raw_payload = _coerce_mapping(payload, field_name)
        enabled = _read_bool(raw_payload, "enabled", False, f"{field_name}启用开关")
        display_name = str(raw_payload.get("display_name") or default_display_name)
        archive_root = _normalize_path(
            raw_payload.get("archive_root"),
            f"{field_name}归档总目录",
        )
        source_root = _normalize_path(
            raw_payload.get("source_root"),
            f"{field_name}源文件目录",
        )

        if enabled and archive_root is None:
            raise ValueError(f"{field_name}已启用时必须设置归档总目录。")
        if enabled and require_source_root_when_enabled and source_root is None:
            raise ValueError(f"{field_name}已启用时必须设置源文件目录。")

        known_keys = {"enabled", "display_name", "archive_root", "source_root"}
        return cls(
            enabled=enabled,
            display_name=display_name,
            archive_root=archive_root,
            source_root=source_root,
            extra={key: value for key, value in raw_payload.items() if key not in known_keys},
        )

    @property
    def merged_root(self) -> Path | None:
        if self.archive_root is None:
            return None
        return self.archive_root / "合并完成"

    @property
    def stamped_root(self) -> Path | None:
        if self.archive_root is None:
            return None
        return self.archive_root / "已盖章的"

    @property
    def database_root(self) -> Path | None:
        if self.archive_root is None:
            return None
        return self.archive_root / "数据库"

    def stamp_root(self, stamp_name: str) -> Path:
        validated_name = _validate_windows_directory_name(stamp_name, "印章名称")
        if self.stamped_root is None:
            raise ValueError("归档总目录未设置，无法推导印章归档目录。")
        candidate = self.stamped_root / validated_name
        relative_parts = candidate.relative_to(self.stamped_root).parts
        if len(relative_parts) != 1:
            raise ValueError("印章名称必须是单层目录名。")
        return candidate

    def to_payload(self) -> dict[str, Any]:
        payload = dict(self.extra)
        payload.update(
            {
                "enabled": self.enabled,
                "display_name": self.display_name,
                "archive_root": str(self.archive_root) if self.archive_root else None,
            }
        )
        if self.source_root is not None or "source_root" in payload:
            payload["source_root"] = str(self.source_root) if self.source_root else None
        return payload


@dataclass(frozen=True)
class RepositoryConfig:
    schema_version: int = CURRENT_REPOSITORY_CONFIG_SCHEMA
    config_version: int = 1
    mode: str = MODE_STANDALONE
    lan: RepositoryEndpoint = field(default_factory=RepositoryEndpoint)
    wecom: RepositoryEndpoint = field(default_factory=RepositoryEndpoint)
    default_upload_targets: tuple[str, ...] = ()
    default_read_scope: str = DEFAULT_READ_SCOPE_LOCAL
    sync_policy: SyncPolicy = field(default_factory=SyncPolicy)
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.schema_version, int) or self.schema_version < 1:
            raise ValueError("资料库配置的 schema_version 无效。")
        if self.schema_version > CURRENT_REPOSITORY_CONFIG_SCHEMA:
            raise ValueError("资料库配置来自更高版本的平台，当前版本无法安全读取。")
        if not isinstance(self.config_version, int) or self.config_version < 1:
            raise ValueError("资料库配置版本号无效。")
        if self.mode not in {MODE_STANDALONE, MODE_CONNECTED}:
            raise ValueError("资料库运行模式无效。")
        if not isinstance(self.lan, RepositoryEndpoint) or not isinstance(
            self.wecom, RepositoryEndpoint
        ):
            raise ValueError("资料库端点配置无效。")
        if not isinstance(self.sync_policy, SyncPolicy):
            raise ValueError("自动同步策略无效。")
        if self.default_read_scope not in READ_SCOPES:
            raise ValueError("默认搜索和监控资料库范围无效。")

        normalized_targets = _normalize_targets(self.default_upload_targets)
        object.__setattr__(self, "default_upload_targets", normalized_targets)
        self._validate_defaults()

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> RepositoryConfig:
        if not isinstance(payload, Mapping):
            raise ValueError("资料库配置必须是 JSON 对象。")

        schema_version = payload.get("schema_version", CURRENT_REPOSITORY_CONFIG_SCHEMA)
        config_version = payload.get("config_version", 1)

        lan = RepositoryEndpoint.from_payload(
            payload.get("lan"),
            field_name="局域网资料库",
            default_display_name="局域网资料库",
            require_source_root_when_enabled=False,
        )
        wecom = RepositoryEndpoint.from_payload(
            payload.get("wecom"),
            field_name="企业微信微盘",
            default_display_name="企业微信微盘",
            require_source_root_when_enabled=True,
        )
        default_upload_targets = _normalize_targets(payload.get("default_upload_targets"))

        has_enabled_remote = lan.enabled or wecom.enabled
        raw_mode = str(
            payload.get("mode") or (MODE_CONNECTED if has_enabled_remote else MODE_STANDALONE)
        )
        if raw_mode not in {MODE_STANDALONE, MODE_CONNECTED}:
            raise ValueError("资料库运行模式无效。")
        mode = MODE_CONNECTED if has_enabled_remote else MODE_STANDALONE

        raw_default_read_scope = payload.get("default_read_scope")
        default_read_scope = str(
            raw_default_read_scope
            or (DEFAULT_READ_SCOPE_ALL_REMOTE if has_enabled_remote else DEFAULT_READ_SCOPE_LOCAL)
        )

        settings = cls(
            schema_version=schema_version,
            config_version=config_version,
            mode=mode,
            lan=lan,
            wecom=wecom,
            default_upload_targets=default_upload_targets,
            default_read_scope=default_read_scope,
            sync_policy=SyncPolicy.from_payload(payload.get("sync_policy")),
            extra={
                key: value
                for key, value in payload.items()
                if key
                not in {
                    "schema_version",
                    "config_version",
                    "mode",
                    "lan",
                    "wecom",
                    "default_upload_targets",
                    "default_read_scope",
                    "sync_policy",
                }
            },
        )
        return settings

    def _validate_defaults(self) -> None:
        enabled_repositories = {
            repository_id
            for repository_id, endpoint in (("lan", self.lan), ("wecom", self.wecom))
            if endpoint.enabled
        }
        has_enabled_remote = bool(enabled_repositories)
        expected_mode = MODE_CONNECTED if has_enabled_remote else MODE_STANDALONE
        if self.mode != expected_mode:
            raise ValueError("资料库运行模式与启用的资料库状态不一致。")

        for repository_id in self.default_upload_targets:
            if repository_id not in enabled_repositories:
                raise ValueError("默认上传目标不能包含未启用的资料库。")

        if self.default_read_scope == RUNTIME_READ_SCOPE_OFFLINE_SNAPSHOT:
            raise ValueError("默认搜索和监控资料库不能使用 offline_snapshot。")

        if not has_enabled_remote:
            if self.default_read_scope != DEFAULT_READ_SCOPE_LOCAL:
                raise ValueError("默认搜索和监控资料库在单机模式下只能是 local。")
            return

        if self.default_read_scope == DEFAULT_READ_SCOPE_LOCAL:
            raise ValueError("默认搜索和监控资料库在联网模式下必须指向远端资料库。")

        if (
            self.default_read_scope in REMOTE_REPOSITORY_IDS
            and self.default_read_scope not in enabled_repositories
        ):
            raise ValueError("默认搜索和监控资料库不能指向未启用的资料库。")

        if self.default_read_scope == DEFAULT_READ_SCOPE_ALL_REMOTE and not enabled_repositories:
            raise ValueError("默认搜索和监控资料库为 all_remote 时，至少要启用一个远端资料库。")

    def to_payload(self) -> dict[str, Any]:
        payload = dict(self.extra)
        payload.update(
            {
                "schema_version": self.schema_version,
                "config_version": self.config_version,
                "mode": self.mode,
                "lan": self.lan.to_payload(),
                "wecom": self.wecom.to_payload(),
                "default_upload_targets": list(self.default_upload_targets),
                "default_read_scope": self.default_read_scope,
                "sync_policy": self.sync_policy.to_payload(),
            }
        )
        return payload
