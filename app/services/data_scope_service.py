from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths
from app.core.repository_config import MODE_CONNECTED, REMOTE_REPOSITORY_IDS
from app.services.catalog_index_service import catalog_database_path
from app.services.monitor_index_service import monitor_database_path
from app.services.repository_config_store import load_repository_config
from app.services.unified_ledger_service import refresh_local_mirror


class DataScopeError(RuntimeError):
    """Raised when the selected formal repository cannot be read."""


@dataclass(frozen=True)
class ResolvedRepositoryView:
    repository_id: str
    display_name: str
    archive_root: Path
    ledger_database: Path | None
    catalog_database: Path | None
    monitor_database: Path | None
    synced_at: str | None
    offline: bool


@dataclass(frozen=True)
class ResolvedDataScope:
    requested_scope: str
    effective_scope: str
    mode: str
    repositories: tuple[ResolvedRepositoryView, ...]
    offline: bool
    synced_at: str | None


def resolve_data_scope(
    paths: ProjectPaths, requested_scope: str | None = None
) -> ResolvedDataScope:
    config = load_repository_config(paths)
    if config.mode != MODE_CONNECTED:
        return ResolvedDataScope(
            requested_scope="local",
            effective_scope="local",
            mode="standalone",
            repositories=(
                ResolvedRepositoryView(
                    repository_id="local",
                    display_name="本地资料库",
                    archive_root=paths.completed_archives.resolve(),
                    ledger_database=None,
                    catalog_database=catalog_database_path(paths),
                    monitor_database=monitor_database_path(paths),
                    synced_at=None,
                    offline=False,
                ),
            ),
            offline=False,
            synced_at=None,
        )

    selected = str(requested_scope or config.default_read_scope)
    if selected == "offline_snapshot":
        selected = config.default_read_scope
    if selected == "all_remote":
        repository_ids = [item for item in REMOTE_REPOSITORY_IDS if getattr(config, item).enabled]
    elif selected in REMOTE_REPOSITORY_IDS and getattr(config, selected).enabled:
        repository_ids = [selected]
    else:
        raise DataScopeError("所选资料库范围未启用或不可用。")

    views: list[ResolvedRepositoryView] = []
    failures: list[str] = []
    for repository_id in repository_ids:
        endpoint = getattr(config, repository_id)
        if endpoint.archive_root is None or endpoint.database_root is None:
            failures.append(f"{endpoint.display_name}未配置归档总目录")
            continue
        mirror = (
            paths.system_data
            / "ledger"
            / "mirrors"
            / repository_id
            / "qualification-ledger.sqlite3"
        )
        try:
            refreshed = refresh_local_mirror(endpoint.database_root, mirror, allow_offline=True)
        except Exception as exc:
            failures.append(f"{endpoint.display_name}不可用：{exc}")
            continue
        views.append(
            ResolvedRepositoryView(
                repository_id=repository_id,
                display_name=endpoint.display_name,
                archive_root=endpoint.archive_root.resolve(),
                ledger_database=refreshed.mirror_path,
                catalog_database=None,
                monitor_database=None,
                synced_at=refreshed.synced_at,
                offline=refreshed.offline,
            )
        )

    if failures:
        raise DataScopeError("；".join(failures))
    if not views:
        raise DataScopeError("所选资料库不可用，且本机没有可用的离线镜像。")
    offline = any(item.offline for item in views)
    synced_values = [item.synced_at for item in views if item.synced_at]
    return ResolvedDataScope(
        requested_scope=str(requested_scope or config.default_read_scope),
        effective_scope="offline_snapshot" if offline else selected,
        mode="connected",
        repositories=tuple(views),
        offline=offline,
        synced_at=min(synced_values) if synced_values else None,
    )
