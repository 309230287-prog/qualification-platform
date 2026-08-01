from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from app.core.paths import ProjectPaths
from app.services.stamp_service import load_visible_stamp_image
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


class StampLibraryError(ValueError):
    """Raised when an electronic stamp cannot be safely added to the library."""


@dataclass(frozen=True)
class StampLibraryItem:
    seal_id: str
    seal_version_id: str
    name: str
    filename: str
    path: Path
    sha256: str
    status: str
    archive_batch_count: int
    usage_count: int
    last_used_at: str | None


def stamp_library_path(paths: ProjectPaths) -> Path:
    directory = paths.system_data / "seals"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def list_stamp_pngs(
    paths: ProjectPaths, *, include_history: bool = False
) -> tuple[StampLibraryItem, ...]:
    _register_legacy_pngs(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    status_filter = "" if include_history else "WHERE s.seal_status='active'"
    with ledger.connect() as connection:
        rows = connection.execute(
            f"""SELECT s.seal_id, s.seal_name, s.seal_status,
                       v.seal_version_id, v.file_name, v.relative_path, v.sha256
            FROM seal_identities s
            JOIN seal_versions v ON v.seal_version_id=COALESCE(
                s.current_version_id,
                (SELECT latest.seal_version_id FROM seal_versions latest
                 WHERE latest.seal_id=s.seal_id
                 ORDER BY latest.version_number DESC LIMIT 1)
            )
            {status_filter}
            ORDER BY s.seal_name, v.file_name"""
        ).fetchall()
    items = [_item_from_row(paths, row) for row in rows]
    items.sort(key=lambda item: (item.name.casefold(), item.filename.casefold()))
    return tuple(items)


def import_stamp_png(paths: ProjectPaths, source_path: Path) -> StampLibraryItem:
    source = Path(source_path).expanduser()
    if not source.is_absolute():
        raise StampLibraryError("电子章来源必须是本机绝对路径。")
    if not source.is_file():
        raise StampLibraryError("选择的电子章 PNG 文件不存在。")
    if source.suffix.lower() != ".png":
        raise StampLibraryError("电子章只支持 PNG 图片。")

    try:
        visible = load_visible_stamp_image(source)
        visible.load()
    except (OSError, ValueError) as exc:
        raise StampLibraryError("电子章 PNG 无法读取或没有可见内容。") from exc

    directory = stamp_library_path(paths)
    existing_names = {path.name.casefold() for path in directory.iterdir() if path.is_file()}
    if source.name.casefold() in existing_names:
        raise StampLibraryError("电子章图片库中已经存在同名 PNG，请先修改文件名。")

    destination = directory / source.name
    temporary = directory / f".{source.name}.importing"
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise StampLibraryError("电子章复制到图片库失败，请检查目录权限。") from exc
    try:
        return _register_stamp_file(paths, destination, seal_name=source.stem)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def resolve_stamp_png(
    paths: ProjectPaths,
    *,
    seal_id: str,
    seal_version_id: str | None = None,
) -> Path:
    _register_legacy_pngs(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT s.seal_status, v.version_status, v.relative_path, v.sha256
            FROM seal_identities s
            JOIN seal_versions v ON v.seal_id=s.seal_id
            WHERE s.seal_id=? AND v.seal_version_id=COALESCE(
                ?, s.current_version_id,
                (SELECT latest.seal_version_id FROM seal_versions latest
                 WHERE latest.seal_id=s.seal_id
                 ORDER BY latest.version_number DESC LIMIT 1)
            )""",
            (seal_id, seal_version_id),
        ).fetchone()
    if row is None:
        raise StampLibraryError("指定的电子章不存在。")
    if row["seal_status"] != "active" or row["version_status"] != "active":
        raise StampLibraryError("指定的电子章当前不可用。")
    target = _safe_library_file(paths, str(row["relative_path"]))
    if not target.is_file() or _file_sha256(target) != str(row["sha256"]):
        raise StampLibraryError("电子章文件缺失或内容校验失败。")
    return target


def delete_stamp(
    paths: ProjectPaths,
    *,
    seal_id: str,
    operator: str,
) -> StampLibraryItem:
    if not operator.strip():
        raise StampLibraryError("操作人不能为空。")
    from app.services.process_status_service import process_status_service
    from app.services.stamp_retry_service import load_pending_stamp_retry

    if process_status_service.snapshot().running:
        raise StampLibraryError("当前有盖章任务正在运行，不能删除电子章。")
    _register_legacy_pngs(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        row = connection.execute(
            """SELECT s.seal_name, s.seal_status, v.seal_version_id,
                      v.file_name, v.relative_path, v.sha256
            FROM seal_identities s
            JOIN seal_versions v ON v.seal_version_id=s.current_version_id
            WHERE s.seal_id=?""",
            (seal_id,),
        ).fetchone()
    if row is None:
        raise StampLibraryError("指定的电子章不存在。")
    if row["seal_status"] != "active":
        raise StampLibraryError("指定的电子章当前不可用。")
    pending = load_pending_stamp_retry(paths)
    if pending is not None and pending.stamp_name == str(row["seal_name"]):
        raise StampLibraryError("该电子章仍有待重试任务，不能删除。")

    source = _safe_library_file(paths, str(row["relative_path"]))
    if not source.is_file() or _file_sha256(source) != str(row["sha256"]):
        raise StampLibraryError("电子章文件缺失或内容校验失败。")
    history_dir = stamp_library_path(paths) / "history" / seal_id
    history_dir.mkdir(parents=True, exist_ok=True)
    destination = history_dir / str(row["file_name"])
    if destination.exists():
        raise StampLibraryError("电子章历史文件已存在，已拒绝覆盖。")
    os.replace(source, destination)
    relative_path = destination.relative_to(paths.system_data).as_posix()
    retired_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        with ledger.connect() as connection:
            connection.execute(
                """UPDATE seal_versions SET version_status='retired',
                    relative_path=?, retired_at=? WHERE seal_version_id=?""",
                (relative_path, retired_at, row["seal_version_id"]),
            )
            connection.execute(
                """UPDATE seal_identities SET seal_name=?, seal_status='deleted',
                    current_version_id=NULL, updated_at=? WHERE seal_id=?""",
                (
                    f"{row['seal_name']} [deleted {seal_id[-8:]}]",
                    retired_at,
                    seal_id,
                ),
            )
    except Exception:
        os.replace(destination, source)
        raise
    item = _item_from_values(
        paths,
        seal_id=seal_id,
        seal_version_id=str(row["seal_version_id"]),
        name=str(row["seal_name"]),
        filename=str(row["file_name"]),
        path=destination,
        digest=str(row["sha256"]),
        status="deleted",
    )
    return item


def _register_legacy_pngs(paths: ProjectPaths) -> None:
    directory = stamp_library_path(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.lower() != ".png":
            continue
        relative_path = path.relative_to(paths.system_data).as_posix()
        with ledger.connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM seal_versions WHERE relative_path=?", (relative_path,)
            ).fetchone()
        if exists is None:
            _register_stamp_file(paths, path, seal_name=path.stem)


def _register_stamp_file(
    paths: ProjectPaths, path: Path, *, seal_name: str
) -> StampLibraryItem:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    seal_id = f"SEAL-{uuid4().hex}"
    version_id = f"SEALVER-{uuid4().hex}"
    digest = _file_sha256(path)
    relative_path = path.relative_to(paths.system_data).as_posix()
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO seal_identities (
                seal_id, seal_name, seal_status, current_version_id,
                created_at, updated_at
            ) VALUES (?, ?, 'active', ?, ?, ?)""",
            (seal_id, seal_name, version_id, now, now),
        )
        connection.execute(
            """INSERT INTO seal_versions (
                seal_version_id, seal_id, version_number, file_name,
                relative_path, sha256, version_status, created_at
            ) VALUES (?, ?, 1, ?, ?, ?, 'active', ?)""",
            (version_id, seal_id, path.name, relative_path, digest, now),
        )
    return _item_from_values(
        paths,
        seal_id=seal_id,
        seal_version_id=version_id,
        name=seal_name,
        filename=path.name,
        path=path,
        digest=digest,
        status="active",
    )


def _item_from_row(paths: ProjectPaths, row) -> StampLibraryItem:
    path = _safe_library_file(paths, str(row["relative_path"]))
    return _item_from_values(
        paths,
        seal_id=str(row["seal_id"]),
        seal_version_id=str(row["seal_version_id"]),
        name=_display_seal_name(str(row["seal_name"])),
        filename=str(row["file_name"]),
        path=path,
        digest=str(row["sha256"]),
        status=str(row["seal_status"]),
    )


def _item_from_values(
    paths: ProjectPaths,
    *,
    seal_id: str,
    seal_version_id: str,
    name: str,
    filename: str,
    path: Path,
    digest: str,
    status: str,
) -> StampLibraryItem:
    archive_root = paths.completed_archives / "已盖章的" / name
    batch_directories = (
        [item for item in archive_root.iterdir() if item.is_dir()]
        if archive_root.is_dir()
        else []
    )
    archived_pdfs = list(archive_root.rglob("*.pdf")) if archive_root.is_dir() else []
    last_used_at = None
    if archived_pdfs:
        latest_timestamp = max(item.stat().st_mtime for item in archived_pdfs)
        last_used_at = datetime.fromtimestamp(latest_timestamp).strftime("%Y-%m-%d")
    return StampLibraryItem(
        seal_id=seal_id,
        seal_version_id=seal_version_id,
        name=name,
        filename=filename,
        path=path,
        sha256=digest,
        status=status,
        archive_batch_count=len(batch_directories),
        usage_count=len(archived_pdfs),
        last_used_at=last_used_at,
    )


def _safe_library_file(paths: ProjectPaths, relative_path: str) -> Path:
    root = stamp_library_path(paths).resolve()
    target = (paths.system_data / relative_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise StampLibraryError("电子章记录指向了图片库以外的路径。") from exc
    if target.suffix.lower() != ".png":
        raise StampLibraryError("电子章记录不是 PNG 文件。")
    return target


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _display_seal_name(value: str) -> str:
    return value.split(" [deleted ", 1)[0]
