from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths
from app.core.repository_adapter import (
    LanFileRepositoryAdapter,
    RepositoryAdapter,
    WeComDriveRepositoryAdapter,
)
from app.services.repository_config_store import load_repository_config
from app.services.sync_execution_service import ProgressCallback, execute_ready_sync_tasks
from app.services.sync_state_service import (
    ArchiveKind,
    ArchiveSyncRecord,
    SyncTarget,
    SyncTask,
    create_archive_sync_record,
    enqueue_sync_tasks,
    load_archive_sync_records,
    load_sync_tasks,
)


@dataclass(frozen=True)
class ArchiveSyncResult:
    records: tuple[ArchiveSyncRecord, ...]
    tasks: tuple[SyncTask, ...]


def register_and_sync_archives(
    paths: ProjectPaths,
    *,
    batch_name: str,
    merged_archive_dir: Path | None = None,
    stamped_archive_dir: Path | None = None,
    stamp_name: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> ArchiveSyncResult:
    config = load_repository_config(paths)
    selected_targets = tuple(SyncTarget(item) for item in config.default_upload_targets)
    if not selected_targets:
        return ArchiveSyncResult(records=(), tasks=())

    requested: list[tuple[ArchiveKind, Path, str | None]] = []
    if merged_archive_dir is not None:
        requested.append((ArchiveKind.MERGED, Path(merged_archive_dir), None))
    if stamped_archive_dir is not None:
        requested.append((ArchiveKind.STAMPED, Path(stamped_archive_dir), stamp_name))

    records: list[ArchiveSyncRecord] = []
    tasks: list[SyncTask] = []
    for archive_kind, archive_directory, record_stamp_name in requested:
        record = _find_existing_record(paths, archive_kind, archive_directory)
        if record is None:
            record = create_archive_sync_record(
                paths,
                archive_kind=archive_kind,
                batch_name=batch_name,
                archive_directory=archive_directory,
                stamp_name=record_stamp_name,
                selected_targets=selected_targets,
            )
        records.append(record)
        tasks.extend(enqueue_sync_tasks(paths, record))

    if config.sync_policy.mode == "auto":
        adapters = _configured_adapters(config, selected_targets)
        execute_ready_sync_tasks(
            paths,
            adapters,
            on_progress=on_progress,
            retry_failed=config.sync_policy.retry_failed,
        )
        current_tasks = load_sync_tasks(paths)
        tasks = [current_tasks[item.sync_id] for item in tasks]
        current_records = load_archive_sync_records(paths)
        records = [current_records[item.archive_id] for item in records]

    return ArchiveSyncResult(records=tuple(records), tasks=tuple(tasks))


def retry_pending_archive_sync(
    paths: ProjectPaths,
    *,
    on_progress: ProgressCallback | None = None,
) -> ArchiveSyncResult:
    config = load_repository_config(paths)
    selected_targets = tuple(SyncTarget(item) for item in config.default_upload_targets)
    adapters = _configured_adapters(config, selected_targets)
    execute_ready_sync_tasks(
        paths,
        adapters,
        on_progress=on_progress,
        retry_failed=True,
    )
    return ArchiveSyncResult(
        records=tuple(load_archive_sync_records(paths).values()),
        tasks=tuple(load_sync_tasks(paths).values()),
    )


def _configured_adapters(
    config, targets: tuple[SyncTarget, ...]
) -> dict[SyncTarget, RepositoryAdapter]:
    adapters: dict[SyncTarget, RepositoryAdapter] = {}
    for target in targets:
        if target is SyncTarget.LAN:
            adapters[target] = LanFileRepositoryAdapter(config.lan.archive_root)
        else:
            adapters[target] = WeComDriveRepositoryAdapter(config.wecom.archive_root)
    return adapters


def _find_existing_record(
    paths: ProjectPaths,
    archive_kind: ArchiveKind,
    archive_directory: Path,
) -> ArchiveSyncRecord | None:
    resolved = archive_directory.resolve()
    for record in load_archive_sync_records(paths).values():
        if record.archive_kind is archive_kind and record.archive_directory.resolve() == resolved:
            return record
    return None
