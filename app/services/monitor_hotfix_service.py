from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorRepository

HOTFIX_MARKER = "monitor_empty_ocr_hotfix_0_1_17"


@dataclass(frozen=True)
class MonitorHotfixResult:
    applied: bool
    restored_count: int
    source_backup: Path | None
    safety_backup: Path | None


def repair_empty_ocr_degradation(paths: ProjectPaths) -> MonitorHotfixResult:
    database_path = monitor_database_path(paths)
    if not database_path.is_file():
        return MonitorHotfixResult(False, 0, None, None)

    repository = MonitorRepository(database_path)
    repository.ensure_schema()
    with sqlite3.connect(database_path) as connection:
        marker = connection.execute(
            "SELECT value FROM monitor_meta WHERE key = ?", (HOTFIX_MARKER,)
        ).fetchone()
    if marker is not None:
        return MonitorHotfixResult(False, 0, None, None)

    backup_directory = database_path.parent / "备份"
    candidates = [
        item
        for item in backup_directory.glob("*.sqlite3")
        if item.is_file() and item.resolve() != database_path.resolve()
    ]
    source_backup, restorable_paths = _best_recovery_source(database_path, candidates)
    if source_backup is None or not restorable_paths:
        return MonitorHotfixResult(False, 0, source_backup, None)

    safety_backup = repository.create_online_backup("before-0_1_17-empty-ocr-hotfix")
    restored_count = _restore_records(database_path, source_backup, restorable_paths)
    return MonitorHotfixResult(True, restored_count, source_backup, safety_backup)


def _best_recovery_source(
    current_database: Path, candidates: list[Path]
) -> tuple[Path | None, tuple[str, ...]]:
    for candidate in sorted(candidates, key=lambda item: item.stat().st_mtime_ns, reverse=True):
        try:
            records = _restorable_paths(current_database, candidate)
        except sqlite3.DatabaseError:
            continue
        if records:
            return candidate, records
    return None, ()


def _restorable_paths(current_database: Path, old_database: Path) -> tuple[str, ...]:
    with sqlite3.connect(current_database) as current, sqlite3.connect(old_database) as old:
        current.row_factory = sqlite3.Row
        old.row_factory = sqlite3.Row
        old_rows = {
            str(row["file_path"]): row
            for row in old.execute("SELECT * FROM monitor_merged_documents")
        }
        confirmed_paths = {
            str(row[0])
            for row in current.execute(
                "SELECT file_path FROM monitor_record_overrides WHERE confirmed_at IS NOT NULL"
            )
        }
        restorable: list[str] = []
        for row in current.execute(
            """
            SELECT * FROM monitor_merged_documents
            WHERE status = 'pending' AND rule_code = 'DATE_CONFIRMATION_REQUIRED'
            """
        ):
            file_path = str(row["file_path"])
            previous = old_rows.get(file_path)
            if previous is None or str(previous["status"]) == "pending":
                continue
            if file_path in confirmed_paths:
                continue
            current_cache = current.execute(
                "SELECT sha256, page_text_json FROM monitor_page_text_cache WHERE file_path = ?",
                (file_path,),
            ).fetchone()
            old_cache = old.execute(
                "SELECT sha256, page_text_json FROM monitor_page_text_cache WHERE file_path = ?",
                (file_path,),
            ).fetchone()
            if current_cache is None or old_cache is None:
                continue
            if str(current_cache["sha256"]) != str(old_cache["sha256"]):
                continue
            current_chars = _meaningful_character_count(str(current_cache["page_text_json"]))
            previous_chars = _meaningful_character_count(str(old_cache["page_text_json"]))
            if previous_chars > 0 and (
                current_chars == 0
                or (previous_chars >= 100 and current_chars < previous_chars * 0.2)
            ):
                restorable.append(file_path)
        return tuple(restorable)


def _restore_records(
    current_database: Path, old_database: Path, file_paths: tuple[str, ...]
) -> int:
    now_iso = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(current_database) as current, sqlite3.connect(old_database) as old:
        current.row_factory = sqlite3.Row
        old.row_factory = sqlite3.Row
        for file_path in file_paths:
            previous = old.execute(
                "SELECT * FROM monitor_merged_documents WHERE file_path = ?", (file_path,)
            ).fetchone()
            if previous is None:
                continue
            current.execute(
                """
                UPDATE monitor_merged_documents
                SET certificate_type=?, key_date=?, expiry_date=?, status=?,
                    days_until_expiry=?, rule_code=?, evidence_page=?, evidence_label=?,
                    evidence_text=?, evidence_source=?, business_company_name=?,
                    report_party_names=?, report_party_fields=?, company_match_status=?,
                    company_match_detail=?, indexed_at=?
                WHERE file_path=?
                """,
                (
                    previous["certificate_type"],
                    previous["key_date"],
                    previous["expiry_date"],
                    previous["status"],
                    previous["days_until_expiry"],
                    previous["rule_code"],
                    previous["evidence_page"],
                    previous["evidence_label"],
                    previous["evidence_text"],
                    previous["evidence_source"],
                    previous["business_company_name"],
                    previous["report_party_names"],
                    previous["report_party_fields"],
                    previous["company_match_status"],
                    previous["company_match_detail"],
                    now_iso,
                    file_path,
                ),
            )
            current.execute(
                "DELETE FROM monitor_certificate_details WHERE merged_file_path = ?", (file_path,)
            )
            details = old.execute(
                "SELECT * FROM monitor_certificate_details "
                "WHERE merged_file_path = ? ORDER BY sequence",
                (file_path,),
            ).fetchall()
            current.executemany(
                """
                INSERT INTO monitor_certificate_details (
                    merged_file_path, sequence, certificate_type, key_date, expiry_date,
                    status, days_until_expiry, rule_code, evidence_page, evidence_label,
                    evidence_text, evidence_source, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        file_path,
                        item["sequence"],
                        item["certificate_type"],
                        item["key_date"],
                        item["expiry_date"],
                        item["status"],
                        item["days_until_expiry"],
                        item["rule_code"],
                        item["evidence_page"],
                        item["evidence_label"],
                        item["evidence_text"],
                        item["evidence_source"],
                        now_iso,
                    )
                    for item in details
                ],
            )
            old_cache = old.execute(
                "SELECT * FROM monitor_page_text_cache WHERE file_path = ?", (file_path,)
            ).fetchone()
            if old_cache is not None:
                current.execute(
                    """
                    UPDATE monitor_page_text_cache
                    SET file_size=?, modified_ns=?, sha256=?, extractor_version=?,
                        page_text_json=?, updated_at=?
                    WHERE file_path=?
                    """,
                    (
                        old_cache["file_size"],
                        old_cache["modified_ns"],
                        old_cache["sha256"],
                        old_cache["extractor_version"],
                        old_cache["page_text_json"],
                        now_iso,
                        file_path,
                    ),
                )
            current.execute(
                """
                INSERT INTO monitor_record_events (file_path, action, outcome, detail, created_at)
                VALUES (?, '修复空OCR退化结果', 'success', ?, ?)
                """,
                (file_path, f"已从刷新前备份恢复可信监控结论：{previous['status']}", now_iso),
            )
        current.execute(
            """
            INSERT INTO monitor_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (HOTFIX_MARKER, f"restored={len(file_paths)}; applied_at={now_iso}"),
        )
    return len(file_paths)


def _meaningful_character_count(payload: str) -> int:
    try:
        pages = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return 0
    if not isinstance(pages, list):
        return 0
    return sum(
        len("".join(str(page.get("text", "")).split())) for page in pages if isinstance(page, dict)
    )
