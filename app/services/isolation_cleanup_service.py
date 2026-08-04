from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorRecord, MonitorRepository


class IsolationCleanupError(RuntimeError):
    """Raised when isolated qualification files cannot be cleared safely."""


@dataclass(frozen=True)
class IsolationCleanupResult:
    record: MonitorRecord
    manifest_path: Path
    recycled_paths: tuple[Path, ...]


RecyclePath = Callable[[Path], None]
MovePath = Callable[[Path, Path], None]


@dataclass(frozen=True)
class ExpiredArchiveIsolationResult:
    record: MonitorRecord
    manifest_path: Path
    moved_paths: tuple[Path, ...]


@dataclass(frozen=True)
class CorrectedArchiveRestoreResult:
    record: MonitorRecord
    manifest_path: Path
    moved_paths: tuple[Path, ...]


@dataclass(frozen=True)
class ExpiredArchiveIsolationFailure:
    record_id: int
    file_name: str
    message: str


@dataclass(frozen=True)
class ExpiredArchiveIsolationBatchResult:
    isolated: tuple[ExpiredArchiveIsolationResult, ...]
    failures: tuple[ExpiredArchiveIsolationFailure, ...]


class ExpiredArchiveIsolationError(RuntimeError):
    """Raised when expired archive entities cannot be moved into quarantine safely."""


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _reject_symlinks(path: Path, root: Path) -> None:
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise IsolationCleanupError(f"隔离清除目标包含符号链接，已停止：{path}")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _path_details(path: Path) -> dict[str, object]:
    if path.is_file():
        return {
            "path": str(path),
            "kind": "file",
            "size": path.stat().st_size,
            "sha256": _file_sha256(path),
        }

    digest = hashlib.sha256()
    size = 0
    file_count = 0
    for child in sorted(path.rglob("*"), key=lambda item: str(item).casefold()):
        if child.is_symlink():
            raise IsolationCleanupError(f"隔离目录内包含符号链接，已停止：{child}")
        if not child.is_file():
            continue
        relative = child.relative_to(path).as_posix()
        child_digest = _file_sha256(child)
        digest.update(relative.encode("utf-8"))
        digest.update(child_digest.encode("ascii"))
        size += child.stat().st_size
        file_count += 1
    return {
        "path": str(path),
        "kind": "directory",
        "size": size,
        "file_count": file_count,
        "sha256": digest.hexdigest(),
    }


def _write_manifest(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            json.dump(payload, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_name = temporary.name
        os.replace(temporary_name, path)
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)


def recycle_path_windows(path: Path) -> None:
    if os.name != "nt":
        raise IsolationCleanupError("当前系统不支持 Windows 回收站操作。")

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    operation = SHFILEOPSTRUCTW()
    operation.wFunc = 3
    operation.pFrom = f"{path}\0\0"
    operation.fFlags = 0x0040 | 0x0010 | 0x0400 | 0x0004
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted:
        raise IsolationCleanupError(f"文件未能移入 Windows 回收站：{path.name}")


def _linked_targets(repository: MonitorRepository, record: MonitorRecord) -> list[Path]:
    targets = [Path(record.file_path).resolve()]
    with sqlite3.connect(repository.database_path) as connection:
        stamped = connection.execute(
            "SELECT file_path FROM monitor_stamped_links WHERE merged_file_path = ? ORDER BY id",
            (record.file_path,),
        ).fetchall()
    targets.extend(Path(row[0]).resolve() for row in stamped)
    unique: dict[str, Path] = {}
    for target in targets:
        unique.setdefault(str(target).casefold(), target)
    return list(unique.values())


def _move_path_rename(source: Path, destination: Path) -> None:
    source.replace(destination)


def _path_exists_or_symlink(path: Path) -> bool:
    return path.exists() or os.path.lexists(path)


def _linked_target_mappings(
    paths: ProjectPaths,
    repository: MonitorRepository,
    record: MonitorRecord,
) -> list[tuple[Path, Path]]:
    completed_root = paths.completed_archives.resolve()
    expired_root = paths.expired_archives.resolve()
    mappings: list[tuple[Path, Path]] = []
    seen_sources: set[str] = set()
    seen_destinations: set[str] = set()

    for source in _linked_targets(repository, record):
        source = source.resolve()
        source_key = str(source).casefold()
        if source_key in seen_sources:
            continue
        seen_sources.add(source_key)
        if not _is_within(source, completed_root):
            raise ExpiredArchiveIsolationError(f"过期隔离目标超出已完成归档，已停止：{source}")
        _reject_symlinks(source, completed_root)
        if not source.exists():
            raise ExpiredArchiveIsolationError(f"过期隔离目标不存在，已停止：{source}")

        destination = expired_root / source.relative_to(completed_root)
        destination_key = str(destination).casefold()
        if destination_key in seen_destinations:
            raise ExpiredArchiveIsolationError(f"过期隔离目标重复，已停止：{destination}")
        seen_destinations.add(destination_key)
        _reject_symlinks(destination.parent, expired_root)
        if _path_exists_or_symlink(destination):
            raise ExpiredArchiveIsolationError(f"隔离区中已存在同名目标，拒绝覆盖：{destination}")
        mappings.append((source, destination))

    if not mappings:
        raise ExpiredArchiveIsolationError("没有找到需要移入已过期文件夹的归档实体。")
    return mappings


def _update_monitor_path_references(
    database_path: Path,
    mappings: list[tuple[Path, Path]],
) -> None:
    target_paths = [str(destination) for _, destination in mappings]
    tables_and_columns = (
        ("monitor_merged_documents", "file_path"),
        ("monitor_certificate_details", "merged_file_path"),
        ("monitor_stamped_links", "merged_file_path"),
        ("monitor_stamped_links", "file_path"),
        ("monitor_source_links", "merged_file_path"),
        ("monitor_source_links", "file_path"),
        ("monitor_record_overrides", "file_path"),
        ("monitor_record_events", "file_path"),
        ("monitor_page_text_cache", "file_path"),
        ("monitor_unresolved_paths", "path"),
    )
    with sqlite3.connect(database_path) as connection:
        for table_name, column_name in tables_and_columns:
            placeholders = ", ".join("?" for _ in target_paths)
            existing = connection.execute(
                f"SELECT {column_name} FROM {table_name} WHERE {column_name} IN ({placeholders})",
                target_paths,
            ).fetchone()
            if existing is not None:
                raise ExpiredArchiveIsolationError(f"台账中已存在目标路径，拒绝覆盖：{existing[0]}")
        for source, destination in mappings:
            source_text = str(source)
            destination_text = str(destination)
            for table_name, column_name in tables_and_columns:
                connection.execute(
                    f"UPDATE {table_name} SET {column_name} = ? WHERE {column_name} = ?",
                    (destination_text, source_text),
                )


def isolate_expired_archive_record(
    paths: ProjectPaths,
    record_id: int,
    *,
    move_path: MovePath = _move_path_rename,
) -> ExpiredArchiveIsolationResult:
    repository = MonitorRepository(monitor_database_path(paths))
    detail = repository.get_record_detail(record_id)
    if detail is None:
        raise ExpiredArchiveIsolationError("没有找到对应的过期资质记录。")
    record = detail.record
    # 手动隔离语义：任何过期的记录都可以隔离（不再要求已自动标记 isolated）。
    if record.status != "expired" or record.isolation_state == "cleared":
        raise ExpiredArchiveIsolationError("该资质当前不属于需要实体隔离的过期记录。")

    completed_root = paths.completed_archives.resolve()
    expired_root = paths.expired_archives.resolve()
    current_file = Path(record.file_path).resolve()
    if _is_within(current_file, expired_root):
        raise ExpiredArchiveIsolationError("该过期资质实体已经位于已过期文件夹。")
    if not _is_within(current_file, completed_root):
        raise ExpiredArchiveIsolationError("过期资质母版不在已完成归档中，已停止实体隔离。")

    mappings = _linked_target_mappings(paths, repository, record)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest_path = paths.system_data / "isolation-expired" / f"{record_id}_{timestamp}.json"
    payload: dict[str, object] = {
        "record_id": record_id,
        "file_name": record.file_name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "state": "planned",
        "targets": [
            {
                "source_path": str(source),
                "target_path": str(destination),
                **_path_details(source),
            }
            for source, destination in mappings
        ],
    }
    _write_manifest(manifest_path, payload)

    moved: list[tuple[Path, Path]] = []
    try:
        for source, destination in mappings:
            destination.parent.mkdir(parents=True, exist_ok=True)
            _reject_symlinks(destination.parent, expired_root)
            move_path(source, destination)
            moved.append((source, destination))
        _update_monitor_path_references(repository.database_path, mappings)
    except Exception as exc:
        rollback_failures: list[str] = []
        for source, destination in reversed(moved):
            try:
                if destination.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    move_path(destination, source)
            except Exception as rollback_exc:
                rollback_failures.append(str(rollback_exc))
        payload["state"] = "failed"
        payload["error"] = str(exc) or "过期归档实体隔离失败。"
        payload["moved_paths"] = [str(destination) for _, destination in moved]
        if rollback_failures:
            payload["rollback_errors"] = rollback_failures
        _write_manifest(manifest_path, payload)
        raise ExpiredArchiveIsolationError(str(exc) or "过期归档实体隔离失败。") from exc

    updated = repository.get_record_detail(record_id)
    if updated is None:
        raise ExpiredArchiveIsolationError("过期归档实体已移动，但台账更新结果不可读取。")
    # 手动隔离：实体移动后同步标记记录为 isolated（原自动标记已关闭）
    repository.mark_isolated(
        record_id,
        isolated_at=datetime.now().isoformat(timespec="seconds"),
        clear_after=record.clear_after or repository._clear_after_date(),
    )
    repository.record_event(
        file_path=updated.record.file_path,
        action="过期归档实体隔离",
        outcome="success",
        detail=(f"已移入={expired_root}; 实体数量={len(moved)}; 清单={manifest_path.name}"),
    )
    payload["state"] = "completed"
    payload["completed_at"] = datetime.now().isoformat(timespec="seconds")
    payload["moved_paths"] = [str(destination) for _, destination in moved]
    _write_manifest(manifest_path, payload)
    return ExpiredArchiveIsolationResult(
        record=updated.record,
        manifest_path=manifest_path,
        moved_paths=tuple(destination for _, destination in moved),
    )


def isolate_expired_archives(
    paths: ProjectPaths,
    *,
    move_path: MovePath = _move_path_rename,
) -> list[ExpiredArchiveIsolationResult]:
    repository = MonitorRepository(monitor_database_path(paths))
    candidates = [
        record
        for record in repository.list_merged_documents()
        if record.status == "expired"
        and record.isolation_state != "cleared"
        and _is_within(Path(record.file_path).resolve(), paths.completed_archives.resolve())
    ]
    return [
        isolate_expired_archive_record(paths, record.record_id, move_path=move_path)
        for record in candidates
    ]


def sync_expired_archives(
    paths: ProjectPaths,
    *,
    move_path: MovePath = _move_path_rename,
) -> ExpiredArchiveIsolationBatchResult:
    repository = MonitorRepository(monitor_database_path(paths))
    # 手动"执行过期隔离"：把所有过期的文件移入隔离区并标记隔离。
    # 不再依赖自动标记的 isolated 状态（自动隔离已关闭，过期记录保持 active）。
    candidates = [
        record
        for record in repository.list_merged_documents()
        if record.status == "expired"
        and record.isolation_state != "cleared"
        and _is_within(Path(record.file_path).resolve(), paths.completed_archives.resolve())
    ]
    isolated: list[ExpiredArchiveIsolationResult] = []
    failures: list[ExpiredArchiveIsolationFailure] = []
    for record in candidates:
        try:
            isolated.append(
                isolate_expired_archive_record(paths, record.record_id, move_path=move_path)
            )
        except ExpiredArchiveIsolationError as exc:
            failures.append(
                ExpiredArchiveIsolationFailure(
                    record_id=record.record_id,
                    file_name=record.file_name,
                    message=str(exc),
                )
            )
    return ExpiredArchiveIsolationBatchResult(
        isolated=tuple(isolated),
        failures=tuple(failures),
    )


def restore_corrected_archive_record(
    paths: ProjectPaths,
    record_id: int,
    *,
    move_path: MovePath = _move_path_rename,
) -> CorrectedArchiveRestoreResult:
    repository = MonitorRepository(monitor_database_path(paths))
    detail = repository.get_record_detail(record_id)
    if detail is None:
        raise ExpiredArchiveIsolationError("没有找到需要恢复的资质记录。")
    record = detail.record
    if record.status == "expired":
        raise ExpiredArchiveIsolationError("该资质仍然过期，不能恢复到正式归档。")

    completed_root = paths.completed_archives.resolve()
    expired_root = paths.expired_archives.resolve()
    current_file = Path(record.file_path).resolve()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest_path = paths.system_data / "isolation-restore" / f"{record_id}_{timestamp}.json"
    mappings: list[tuple[Path, Path]] = []

    if _is_within(current_file, expired_root):
        for source in _linked_targets(repository, record):
            source = source.resolve()
            if not _is_within(source, expired_root):
                raise ExpiredArchiveIsolationError(f"隔离恢复目标不在隔离区，已停止：{source}")
            _reject_symlinks(source, expired_root)
            if not source.exists():
                raise ExpiredArchiveIsolationError(f"隔离恢复目标不存在，已停止：{source}")
            destination = completed_root / source.relative_to(expired_root)
            _reject_symlinks(destination.parent, completed_root)
            if _path_exists_or_symlink(destination):
                raise ExpiredArchiveIsolationError(
                    f"正式归档中已存在同名目标，拒绝覆盖：{destination}"
                )
            mappings.append((source, destination))
    elif not (_is_within(current_file, completed_root) and current_file.is_file()):
        raise ExpiredArchiveIsolationError("资质实体既不在正式归档，也不在隔离区，无法恢复。")

    payload: dict[str, object] = {
        "record_id": record_id,
        "file_name": record.file_name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "state": "planned",
        "targets": [
            {
                "source_path": str(source),
                "target_path": str(destination),
                **_path_details(source),
            }
            for source, destination in mappings
        ],
    }
    _write_manifest(manifest_path, payload)

    moved: list[tuple[Path, Path]] = []
    references_updated = False
    try:
        for source, destination in mappings:
            destination.parent.mkdir(parents=True, exist_ok=True)
            move_path(source, destination)
            moved.append((source, destination))
        if mappings:
            _update_monitor_path_references(repository.database_path, mappings)
            references_updated = True
        updated = repository.activate_record(record_id, note="误判纠正后恢复正式归档")
        if updated is None or updated.isolation_state != "active":
            raise ExpiredArchiveIsolationError("资质文件已恢复，但可用状态更新失败。")
    except Exception as exc:
        rollback_failures: list[str] = []
        if references_updated:
            try:
                _update_monitor_path_references(
                    repository.database_path,
                    [(destination, source) for source, destination in mappings],
                )
            except Exception as rollback_exc:
                rollback_failures.append(f"数据库路径回滚失败：{rollback_exc}")
        for source, destination in reversed(moved):
            try:
                if destination.exists() and not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    move_path(destination, source)
            except Exception as rollback_exc:
                rollback_failures.append(str(rollback_exc))
        payload["state"] = "failed"
        payload["error"] = str(exc) or "隔离资质恢复失败。"
        if rollback_failures:
            payload["rollback_errors"] = rollback_failures
        _write_manifest(manifest_path, payload)
        raise ExpiredArchiveIsolationError(str(exc) or "隔离资质恢复失败。") from exc

    payload["state"] = "completed"
    payload["completed_at"] = datetime.now().isoformat(timespec="seconds")
    payload["moved_paths"] = [str(destination) for _, destination in moved]
    _write_manifest(manifest_path, payload)
    return CorrectedArchiveRestoreResult(
        record=updated,
        manifest_path=manifest_path,
        moved_paths=tuple(destination for _, destination in moved),
    )


def repair_legacy_usable_archive_states(paths: ProjectPaths) -> int:
    repository = MonitorRepository(monitor_database_path(paths))
    completed_root = paths.completed_archives.resolve()
    repaired = 0
    for record in repository.list_merged_documents():
        current_file = Path(record.file_path).resolve()
        if (
            record.status in {"normal", "warning"}
            and record.isolation_state == "cleared"
            and current_file.is_file()
            and _is_within(current_file, completed_root)
        ):
            updated = repository.activate_record(
                record.record_id,
                note="修复历史人工确认遗留隔离状态",
            )
            if updated is not None and updated.isolation_state == "active":
                repaired += 1
    return repaired


def clear_isolated_record(
    paths: ProjectPaths,
    record_id: int,
    *,
    note: str | None = None,
    recycle_path: RecyclePath = recycle_path_windows,
) -> IsolationCleanupResult:
    repository = MonitorRepository(monitor_database_path(paths))
    detail = repository.get_record_detail(record_id)
    if detail is None:
        raise IsolationCleanupError("没有找到对应的隔离资质记录。")
    record = detail.record
    if record.isolation_state == "cleared":
        raise IsolationCleanupError("该隔离资质已经清除。")
    if record.isolation_state != "isolated":
        raise IsolationCleanupError("该资质当前不在隔离区。")

    archive_root = paths.expired_archives.resolve()
    existing_targets: list[Path] = []
    target_details: list[dict[str, object]] = []
    for target in _linked_targets(repository, record):
        if not _is_within(target, archive_root):
            raise IsolationCleanupError(f"隔离清除目标超出归档目录，已停止：{target}")
        _reject_symlinks(target, archive_root)
        if not target.exists():
            target_details.append(
                {"path": str(target), "kind": "missing", "size": 0, "sha256": "missing"}
            )
            continue
        existing_targets.append(target)
        target_details.append(_path_details(target))

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    manifest_path = paths.system_data / "isolation-clear" / f"{record_id}_{timestamp}.json"
    payload: dict[str, object] = {
        "record_id": record_id,
        "file_name": record.file_name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "state": "planned",
        "note": note or "",
        "targets": target_details,
    }
    _write_manifest(manifest_path, payload)

    recycled: list[Path] = []
    try:
        for target in existing_targets:
            recycle_path(target)
            recycled.append(target)
    except Exception as exc:
        payload["state"] = "failed"
        payload["error"] = str(exc)
        payload["recycled_paths"] = [str(path) for path in recycled]
        _write_manifest(manifest_path, payload)
        raise IsolationCleanupError(str(exc) or "隔离文件清除失败。") from exc

    cleared = repository.clear_isolation(record_id, note=note)
    if cleared is None or cleared.isolation_state != "cleared":
        raise IsolationCleanupError("隔离文件已移入回收站，但台账状态更新失败。")
    payload["state"] = "completed"
    payload["completed_at"] = datetime.now().isoformat(timespec="seconds")
    payload["recycled_paths"] = [str(path) for path in recycled]
    _write_manifest(manifest_path, payload)
    return IsolationCleanupResult(
        record=cleared,
        manifest_path=manifest_path,
        recycled_paths=tuple(recycled),
    )


def clear_isolations_due(
    paths: ProjectPaths,
    *,
    today: date | None = None,
    recycle_path: RecyclePath = recycle_path_windows,
) -> list[IsolationCleanupResult]:
    effective_today = today or date.today()
    repository = MonitorRepository(monitor_database_path(paths))
    due_records = [
        record
        for record in repository.list_merged_documents()
        if record.isolation_state == "isolated"
        and record.clear_after is not None
        and date.fromisoformat(record.clear_after) <= effective_today
    ]
    return [
        clear_isolated_record(paths, record.record_id, recycle_path=recycle_path)
        for record in due_records
    ]
