from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.product_name_normalizer import normalize_product_name

BASELINE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class OcrBaselineResult:
    baseline_directory: Path
    manifest_path: Path
    sha256_manifest_path: Path
    orphan_records_path: Path
    changes_path: Path


def create_ocr_baseline(
    *,
    project_root: Path,
    output_directory: Path,
    app_version: str,
    rule_version: str,
    machine_settings_path: Path | None = None,
    created_at: str | None = None,
    runtime_observation: dict[str, Any] | None = None,
) -> OcrBaselineResult:
    root = Path(project_root).resolve()
    output = Path(output_directory).resolve()
    ledger_path = root / "系统数据" / "ledger" / "qualification_ledger.sqlite3"
    monitor_path = root / "系统数据" / "monitor" / "qualification_monitor.sqlite3"
    operation_log = root / "系统数据" / "logs" / "operation.log"
    archived_merged_root = root / "归档" / "已完成文件" / "合并完成"
    archived_stamped_root = root / "归档" / "已完成文件" / "已盖章的"
    current_merged_root = root / "合并完成"
    current_stamped_root = root / "已盖章的"

    if output.exists():
        raise FileExistsError(f"基线目录已存在：{output}")
    _require_file(ledger_path, "统一台账数据库")
    _require_file(monitor_path, "监控数据库")
    if not archived_merged_root.is_dir():
        raise FileNotFoundError(f"归档 PDF 目录不存在：{archived_merged_root}")
    if _is_relative_to(output, archived_merged_root):
        raise ValueError("基线输出目录不能位于归档 PDF 目录内。")

    timestamp = created_at or datetime.now().astimezone().isoformat(timespec="seconds")
    baseline_id = _baseline_id(timestamp)
    source_hashes_before = {
        ledger_path: _sha256(ledger_path),
        monitor_path: _sha256(monitor_path),
    }
    output.mkdir(parents=True, exist_ok=False)

    database_manifest: dict[str, Any] = {}
    snapshot_files: list[dict[str, Any]] = []
    for database_name, source_path in (
        ("ledger", ledger_path),
        ("monitor", monitor_path),
    ):
        snapshot_path = output / f"qualification_{database_name}.sqlite3"
        source_state = _database_state(source_path)
        _online_backup(source_path, snapshot_path)
        snapshot_state = _database_state(snapshot_path)
        if snapshot_state["integrity_check"] != "ok":
            raise RuntimeError(f"{database_name} 快照完整性检查失败。")
        database_manifest[database_name] = {
            "source": source_state,
            "snapshot": {
                **snapshot_state,
                "path": snapshot_path.name,
            },
        }
        snapshot_files.append(_file_record(snapshot_path, role="database_snapshot", base=output))

    pdf_sets = {
        "archived_merged": _pdf_manifest(archived_merged_root),
        "archived_stamped": _pdf_manifest(archived_stamped_root),
        "current_merged": _pdf_manifest(current_merged_root),
        "current_stamped": _pdf_manifest(current_stamped_root),
    }
    products = _load_products(ledger_path)
    reconciliation = _reconcile(products, pdf_sets["archived_merged"], pdf_sets["current_merged"])
    baseline_counts = _baseline_counts(database_manifest)
    auxiliary_files = {
        "operation_log": _optional_file_record(operation_log, role="operation_log"),
        "machine_settings": _optional_file_record(
            Path(machine_settings_path).resolve() if machine_settings_path else None,
            role="machine_settings",
        ),
    }

    manifest_path = output / "baseline.json"
    orphan_records_path = output / "orphan-records.json"
    changes_path = output / "changes.json"
    sha256_manifest_path = output / "sha256-manifest.json"
    manifest = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "baseline_id": baseline_id,
        "created_at": timestamp,
        "project_root": str(root),
        "app_version": app_version,
        "rule_version": rule_version,
        "runtime_observation": runtime_observation,
        "baseline_counts": baseline_counts,
        "databases": database_manifest,
        "archive_pdfs": pdf_sets["archived_merged"],
        "pdf_sets": pdf_sets,
        "auxiliary_files": auxiliary_files,
        "reconciliation": reconciliation,
    }
    _write_json(manifest_path, manifest)
    _write_json(
        orphan_records_path,
        {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "baseline_id": baseline_id,
            "reconciliation": reconciliation,
        },
    )
    _write_json(
        changes_path,
        {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "baseline_id": baseline_id,
            "baseline_created_at": timestamp,
            "changes": [],
        },
    )

    source_files = _source_file_records(
        ledger_path=ledger_path,
        monitor_path=monitor_path,
        pdf_sets=pdf_sets,
        auxiliary_files=auxiliary_files,
    )
    generated_files = snapshot_files + [
        _file_record(manifest_path, role="baseline_manifest", base=output),
        _file_record(orphan_records_path, role="orphan_records", base=output),
        _file_record(changes_path, role="change_tracking", base=output),
    ]
    _write_json(
        sha256_manifest_path,
        {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "baseline_id": baseline_id,
            "source_files": source_files,
            "generated_files": generated_files,
        },
    )

    for source_path, digest in source_hashes_before.items():
        if _sha256(source_path) != digest:
            raise RuntimeError(f"生成基线期间源数据库发生变化：{source_path}")

    return OcrBaselineResult(
        baseline_directory=output,
        manifest_path=manifest_path,
        sha256_manifest_path=sha256_manifest_path,
        orphan_records_path=orphan_records_path,
        changes_path=changes_path,
    )


def _online_backup(source: Path, target: Path) -> None:
    with (
        _read_only_connection(source) as source_connection,
        sqlite3.connect(target) as target_connection,
    ):
        source_connection.backup(target_connection)
        target_connection.commit()


def _read_only_connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        connection.close()
        raise RuntimeError(f"无法将 SQLite 连接设为只读：{path}")
    return connection


def _database_state(path: Path) -> dict[str, Any]:
    with _read_only_connection(path) as connection:
        integrity_check = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
        table_names = [
            str(row[0])
            for row in connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name"""
            )
        ]
        table_counts = {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])
            for table in table_names
        }
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": _sha256(path),
        "integrity_check": integrity_check,
        "journal_mode": journal_mode,
        "query_only": True,
        "wal": _sidecar_state(Path(f"{path}-wal")),
        "shm": _sidecar_state(Path(f"{path}-shm")),
        "table_counts": table_counts,
    }


def _sidecar_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "path": str(path.resolve())}
    stat = path.stat()
    return {
        "exists": True,
        "path": str(path.resolve()),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": _sha256(path),
    }


def _pdf_manifest(root: Path) -> dict[str, Any]:
    if not root.is_dir():
        return {"root": str(root.resolve()), "exists": False, "file_count": 0, "files": []}
    files = [
        _file_record(path, role="pdf", base=root, include_normalized_name=True)
        for path in sorted(root.rglob("*.pdf"), key=lambda item: str(item).casefold())
        if path.is_file()
    ]
    return {"root": str(root.resolve()), "exists": True, "file_count": len(files), "files": files}


def _load_products(ledger_path: Path) -> list[dict[str, str]]:
    with _read_only_connection(ledger_path) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='products'"
        ).fetchone()
        if exists is None:
            return []
        rows = connection.execute(
            "SELECT product_id, display_name, normalized_name FROM products ORDER BY product_id"
        ).fetchall()
    return [
        {
            "product_id": str(row[0]),
            "display_name": str(row[1]),
            "normalized_name": str(row[2]),
        }
        for row in rows
    ]


def _reconcile(
    products: list[dict[str, str]],
    archived: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    products_by_name: dict[str, list[dict[str, str]]] = {}
    for product in products:
        products_by_name.setdefault(product["normalized_name"].casefold(), []).append(product)
    archive_by_name = _files_by_normalized_name(archived["files"])
    current_by_name = _files_by_normalized_name(current["files"])

    products_without_archive = sorted(
        (
            product
            for product in products
            if product["normalized_name"].casefold() not in archive_by_name
        ),
        key=lambda item: (item["normalized_name"].casefold(), item["product_id"]),
    )
    archive_without_product = sorted(
        (
            {
                "relative_path": item["relative_path"],
                "normalized_name": item["normalized_name"],
            }
            for item in archived["files"]
            if item["normalized_name"].casefold() not in products_by_name
        ),
        key=lambda item: item["relative_path"].casefold(),
    )
    current_matches = []
    for product in products_without_archive:
        matches = current_by_name.get(product["normalized_name"].casefold(), [])
        if matches:
            current_matches.append(
                {
                    "product_id": product["product_id"],
                    "display_name": product["display_name"],
                    "normalized_name": product["normalized_name"],
                    "current_merged_pdfs": [item["relative_path"] for item in matches],
                }
            )
    return {
        "product_count": len(products),
        "archive_pdf_count": int(archived["file_count"]),
        "products_without_archive_pdf": products_without_archive,
        "archive_pdfs_without_product": archive_without_product,
        "products_without_archive_but_in_current_merged": current_matches,
        "duplicate_product_names": _duplicate_groups(products_by_name, "products"),
        "duplicate_archive_pdf_names": _duplicate_groups(archive_by_name, "files"),
    }


def _files_by_normalized_name(files: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for item in files:
        result.setdefault(str(item["normalized_name"]).casefold(), []).append(item)
    return result


def _duplicate_groups(groups: dict[str, list[Any]], item_key: str) -> list[dict[str, Any]]:
    return [
        {"normalized_name": key, item_key: value}
        for key, value in sorted(groups.items())
        if len(value) > 1
    ]


def _source_file_records(
    *,
    ledger_path: Path,
    monitor_path: Path,
    pdf_sets: dict[str, dict[str, Any]],
    auxiliary_files: dict[str, dict[str, Any] | None],
) -> list[dict[str, Any]]:
    records = [
        _file_record(ledger_path, role="ledger_source"),
        _file_record(monitor_path, role="monitor_source"),
    ]
    for set_name, pdf_set in pdf_sets.items():
        for item in pdf_set["files"]:
            records.append({**item, "role": f"{set_name}_pdf"})
    records.extend(item for item in auxiliary_files.values() if item is not None)
    return records


def _baseline_counts(database_manifest: dict[str, Any]) -> dict[str, int | None]:
    ledger_counts = database_manifest["ledger"]["snapshot"]["table_counts"]
    monitor_counts = database_manifest["monitor"]["snapshot"]["table_counts"]
    product_count = ledger_counts.get("products")
    task_item_count = ledger_counts.get("monitor_task_items")
    delta = None
    if product_count is not None and task_item_count is not None:
        delta = int(product_count) - int(task_item_count)
    return {
        "products": product_count,
        "first_run_task_items": task_item_count,
        "post_first_run_product_delta": delta,
        "page_extractions": ledger_counts.get("page_extractions"),
        "monitor_merged_documents": monitor_counts.get("monitor_merged_documents"),
    }


def _file_record(
    path: Path,
    *,
    role: str,
    base: Path | None = None,
    include_normalized_name: bool = False,
) -> dict[str, Any]:
    stat = path.stat()
    record: dict[str, Any] = {
        "role": role,
        "path": str(path.resolve()),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": _sha256(path),
    }
    if base is not None:
        record["relative_path"] = path.resolve().relative_to(base.resolve()).as_posix()
    if include_normalized_name:
        record["normalized_name"] = normalize_product_name(path.name).normalized_name
    return record


def _optional_file_record(path: Path | None, *, role: str) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    return _file_record(path, role=role)


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _baseline_id(created_at: str) -> str:
    compact = "".join(character for character in created_at if character.isdigit())[:14]
    suffix = hashlib.sha256(created_at.encode("utf-8")).hexdigest()[:8]
    return f"OCR119-{compact}-{suffix}"


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _require_file(path: Path, label: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"{label}不存在：{path}")


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent.resolve())
    except ValueError:
        return False
    return True
