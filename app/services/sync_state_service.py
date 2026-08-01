from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.paths import ProjectPaths

_SCHEMA_VERSION = 1


class SyncStateError(ValueError):
    pass


class ArchiveKind(StrEnum):
    MERGED = "merged"
    STAMPED = "stamped"


class SyncTarget(StrEnum):
    LAN = "lan"
    WECOM = "wecom"


class SyncStatus(StrEnum):
    NOT_SELECTED = "not_selected"
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    UPLOADED = "uploaded"
    FAILED = "failed"


@dataclass(frozen=True)
class TargetSyncState:
    status: SyncStatus
    error: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class ArchiveSyncRecord:
    archive_id: str
    archive_kind: ArchiveKind
    batch_name: str
    archive_directory: Path
    stamp_name: str | None
    targets: dict[SyncTarget, TargetSyncState]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SyncFileRecord:
    local_path: Path
    relative_path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class SyncTask:
    sync_id: str
    archive_id: str
    archive_kind: ArchiveKind
    batch_name: str
    stamp_name: str | None
    target: SyncTarget
    files: tuple[SyncFileRecord, ...]
    status: SyncStatus
    bytes_completed: int
    files_completed: int
    error: str
    retry_count: int
    created_at: str
    updated_at: str


def create_archive_sync_record(
    paths: ProjectPaths,
    *,
    archive_kind: ArchiveKind,
    batch_name: str,
    archive_directory: Path,
    selected_targets: tuple[SyncTarget, ...] = (),
    stamp_name: str | None = None,
) -> ArchiveSyncRecord:
    archive_kind = ArchiveKind(archive_kind)
    archive_directory = _validate_archive_directory(paths, archive_directory)
    batch_name = _clean_component(batch_name, "批次名称")
    if archive_kind is ArchiveKind.STAMPED:
        stamp_name = _clean_component(stamp_name or "", "印章名称")
    elif stamp_name is not None:
        raise SyncStateError("合并完成归档不能设置印章名称。")
    selected = {SyncTarget(target) for target in selected_targets}
    now = _now()
    targets = {
        target: TargetSyncState(
            status=SyncStatus.PENDING if target in selected else SyncStatus.NOT_SELECTED,
            updated_at=now,
        )
        for target in SyncTarget
    }
    record = ArchiveSyncRecord(
        archive_id=uuid4().hex,
        archive_kind=archive_kind,
        batch_name=batch_name,
        archive_directory=archive_directory,
        stamp_name=stamp_name,
        targets=targets,
        created_at=now,
        updated_at=now,
    )
    records = load_archive_sync_records(paths)
    records[record.archive_id] = record
    _save_archive_records(paths, records)
    return record


def load_archive_sync_records(paths: ProjectPaths) -> dict[str, ArchiveSyncRecord]:
    payload = _read_store(_archive_state_path(paths))
    if payload is None:
        return {}
    records: dict[str, ArchiveSyncRecord] = {}
    for raw in payload.get("records", []):
        record = _archive_record_from_payload(raw)
        if record.archive_id in records:
            raise SyncStateError("归档同步状态已损坏：存在重复 archive_id。")
        records[record.archive_id] = record
    return records


def enqueue_sync_tasks(paths: ProjectPaths, record: ArchiveSyncRecord) -> tuple[SyncTask, ...]:
    tasks = load_sync_tasks(paths)
    files = _build_file_manifest(record.archive_directory)
    now = _now()
    created: list[SyncTask] = []
    for target, target_state in record.targets.items():
        if target_state.status is not SyncStatus.PENDING:
            continue
        existing = next(
            (
                task
                for task in tasks.values()
                if task.archive_id == record.archive_id and task.target is target
            ),
            None,
        )
        if existing is not None:
            created.append(existing)
            continue
        task = SyncTask(
            sync_id=f"SYNC-{uuid4().hex}",
            archive_id=record.archive_id,
            archive_kind=record.archive_kind,
            batch_name=record.batch_name,
            stamp_name=record.stamp_name,
            target=target,
            files=files,
            status=SyncStatus.PENDING,
            bytes_completed=0,
            files_completed=0,
            error="",
            retry_count=0,
            created_at=now,
            updated_at=now,
        )
        tasks[task.sync_id] = task
        created.append(task)
    _save_sync_tasks(paths, tasks)
    return tuple(created)


def load_sync_tasks(paths: ProjectPaths) -> dict[str, SyncTask]:
    payload = _read_store(_sync_tasks_path(paths))
    if payload is None:
        return {}
    tasks: dict[str, SyncTask] = {}
    for raw in payload.get("tasks", []):
        task = _sync_task_from_payload(raw)
        if task.sync_id in tasks:
            raise SyncStateError("同步队列已损坏：存在重复 sync_id。")
        tasks[task.sync_id] = task
    return tasks


def update_sync_task(
    paths: ProjectPaths,
    sync_id: str,
    *,
    status: SyncStatus,
    bytes_completed: int | None = None,
    files_completed: int | None = None,
    error: str = "",
    increment_retry: bool = False,
) -> SyncTask:
    tasks = load_sync_tasks(paths)
    if sync_id not in tasks:
        raise SyncStateError(f"同步任务不存在：{sync_id}")
    current = tasks[sync_id]
    total_bytes = sum(item.size for item in current.files)
    next_bytes = current.bytes_completed if bytes_completed is None else bytes_completed
    next_files = current.files_completed if files_completed is None else files_completed
    if not 0 <= next_bytes <= total_bytes or not 0 <= next_files <= len(current.files):
        raise SyncStateError("同步进度超出文件清单范围。")
    updated = replace(
        current,
        status=SyncStatus(status),
        bytes_completed=next_bytes,
        files_completed=next_files,
        error=str(error),
        retry_count=current.retry_count + (1 if increment_retry else 0),
        updated_at=_now(),
    )
    records = load_archive_sync_records(paths)
    record = records.get(updated.archive_id)
    if record is None:
        raise SyncStateError("同步任务引用的归档状态不存在。")
    targets = dict(record.targets)
    targets[updated.target] = TargetSyncState(
        status=updated.status,
        error=updated.error,
        updated_at=updated.updated_at,
    )
    records[record.archive_id] = replace(record, targets=targets, updated_at=updated.updated_at)
    tasks[sync_id] = updated
    _save_task_and_archive_state_transaction(paths, tasks, records)
    return updated


def _save_task_and_archive_state_transaction(
    paths: ProjectPaths,
    tasks: dict[str, SyncTask],
    records: dict[str, ArchiveSyncRecord],
) -> None:
    task_path = _sync_tasks_path(paths)
    archive_path = _archive_state_path(paths)
    task_before = task_path.read_bytes() if task_path.is_file() else None
    archive_before = archive_path.read_bytes() if archive_path.is_file() else None
    try:
        _save_sync_tasks(paths, tasks)
        _save_archive_records(paths, records)
    except Exception:
        _restore_store_bytes(task_path, task_before)
        _restore_store_bytes(archive_path, archive_before)
        raise


def _restore_store_bytes(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.rollback")
    try:
        temporary.write_bytes(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _build_file_manifest(archive_directory: Path) -> tuple[SyncFileRecord, ...]:
    archive_root = archive_directory.resolve()
    files: list[Path] = []
    entries = sorted(
        archive_directory.rglob("*"),
        key=lambda item: item.relative_to(archive_directory).as_posix().casefold(),
    )
    for path in entries:
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(archive_root)
        except (OSError, ValueError) as exc:
            raise SyncStateError("归档目录包含链接越界或不可读文件。") from exc
        if path.is_symlink():
            raise SyncStateError("归档目录不能包含符号链接。")
        if path.is_file():
            files.append(path)
    if not files:
        raise SyncStateError("归档目录中没有可同步文件。")
    return tuple(
        SyncFileRecord(
            local_path=path.resolve(),
            relative_path=path.relative_to(archive_directory).as_posix(),
            size=path.stat().st_size,
            sha256=_sha256(path),
        )
        for path in files
    )


def _validate_archive_directory(paths: ProjectPaths, directory: Path) -> Path:
    candidate = Path(directory).resolve()
    root = paths.completed_archives.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SyncStateError("同步归档目录不属于当前工作区归档。") from exc
    if not candidate.is_dir():
        raise SyncStateError("同步归档目录不存在。")
    return candidate


def _clean_component(value: str, label: str) -> str:
    clean = str(value).strip()
    if not clean or Path(clean).name != clean or clean in {".", ".."}:
        raise SyncStateError(f"{label}无效。")
    return clean


def _archive_record_from_payload(raw: dict[str, Any]) -> ArchiveSyncRecord:
    try:
        targets = {
            SyncTarget(key): TargetSyncState(
                status=SyncStatus(value["status"]),
                error=str(value.get("error") or ""),
                updated_at=str(value.get("updated_at") or ""),
            )
            for key, value in raw["targets"].items()
        }
        if set(targets) != set(SyncTarget):
            raise ValueError("目标资料库不完整")
        return ArchiveSyncRecord(
            archive_id=str(raw["archive_id"]),
            archive_kind=ArchiveKind(raw["archive_kind"]),
            batch_name=str(raw["batch_name"]),
            archive_directory=Path(raw["archive_directory"]),
            stamp_name=raw.get("stamp_name"),
            targets=targets,
            created_at=str(raw["created_at"]),
            updated_at=str(raw["updated_at"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SyncStateError("归档同步状态已损坏。") from exc


def _sync_task_from_payload(raw: dict[str, Any]) -> SyncTask:
    try:
        files = tuple(
            SyncFileRecord(
                local_path=Path(item["local_path"]),
                relative_path=str(item["relative_path"]),
                size=int(item["size"]),
                sha256=str(item["sha256"]),
            )
            for item in raw["files"]
        )
        return SyncTask(
            sync_id=str(raw["sync_id"]),
            archive_id=str(raw["archive_id"]),
            archive_kind=ArchiveKind(raw["archive_kind"]),
            batch_name=str(raw["batch_name"]),
            stamp_name=raw.get("stamp_name"),
            target=SyncTarget(raw["target"]),
            files=files,
            status=SyncStatus(raw["status"]),
            bytes_completed=int(raw["bytes_completed"]),
            files_completed=int(raw["files_completed"]),
            error=str(raw.get("error") or ""),
            retry_count=int(raw["retry_count"]),
            created_at=str(raw["created_at"]),
            updated_at=str(raw["updated_at"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SyncStateError("同步队列已损坏。") from exc


def _save_archive_records(paths: ProjectPaths, records: dict[str, ArchiveSyncRecord]) -> None:
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "records": [
            {
                "archive_id": item.archive_id,
                "archive_kind": item.archive_kind.value,
                "batch_name": item.batch_name,
                "archive_directory": str(item.archive_directory),
                "stamp_name": item.stamp_name,
                "targets": {
                    target.value: {
                        "status": state.status.value,
                        "error": state.error,
                        "updated_at": state.updated_at,
                    }
                    for target, state in item.targets.items()
                },
                "created_at": item.created_at,
                "updated_at": item.updated_at,
            }
            for item in records.values()
        ],
    }
    _atomic_write_json(_archive_state_path(paths), payload)


def _save_sync_tasks(paths: ProjectPaths, tasks: dict[str, SyncTask]) -> None:
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "tasks": [
            {
                "sync_id": item.sync_id,
                "archive_id": item.archive_id,
                "archive_kind": item.archive_kind.value,
                "batch_name": item.batch_name,
                "stamp_name": item.stamp_name,
                "target": item.target.value,
                "files": [
                    {
                        "local_path": str(file.local_path),
                        "relative_path": file.relative_path,
                        "size": file.size,
                        "sha256": file.sha256,
                    }
                    for file in item.files
                ],
                "status": item.status.value,
                "bytes_completed": item.bytes_completed,
                "files_completed": item.files_completed,
                "error": item.error,
                "retry_count": item.retry_count,
                "created_at": item.created_at,
                "updated_at": item.updated_at,
            }
            for item in tasks.values()
        ],
    }
    _atomic_write_json(_sync_tasks_path(paths), payload)


def _read_store(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncStateError(f"同步数据文件已损坏：{path.name}") from exc
    if not isinstance(payload, dict):
        raise SyncStateError(f"同步数据文件已损坏：{path.name}")
    if payload.get("schema_version") != _SCHEMA_VERSION:
        raise SyncStateError("同步数据版本不受支持。")
    return payload


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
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
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            temporary_name = handle.name
        os.replace(temporary_name, path)
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)


def _archive_state_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "sync" / "archive-sync-state.json"


def _sync_tasks_path(paths: ProjectPaths) -> Path:
    return paths.system_data / "sync" / "sync-tasks.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
