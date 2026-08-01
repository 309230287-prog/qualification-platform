from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.isolation_cleanup_service import restore_corrected_archive_record
from app.services.monitor_index_service import (
    CachedMonitorPageTextProvider,
    _build_merged_document,
    _load_ledger_rescan_evidence,
    _merge_rescan_pages,
    extract_pdf_text_layer,
    monitor_database_path,
)
from app.services.monitor_ledger_ingestion_service import (
    persist_monitor_document_evidence,
)
from app.services.monitor_repository import MonitorRepository
from app.services.monitor_status_service import monitor_status_service
from app.services.ocr_rescan_batch_service import (
    OcrRescanEvidence,
    OcrRescanResult,
)
from app.services.operation_log_service import operation_log_service
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

_CANCELLED_RESCAN = re.compile(
    r"\[cancelled\]\s+按最新规则重新扫描\s+task_id=([A-Za-z0-9_-]+)"
)
_STAGE_ORDER = {"first-pass": 0, "followup": 1}
_RECOVERY_MARKER = "writeback-recovery.json"


@dataclass(frozen=True)
class OcrWritebackRecoveryResult:
    task_count: int
    result_page_count: int
    matched_record_count: int
    updated_record_count: int
    failed_record_count: int


def find_cancelled_rescan_task_ids(log_text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_CANCELLED_RESCAN.findall(log_text)))


def _stage_sort_key(path: Path) -> tuple[int, int, str]:
    name = path.name
    if name.startswith("report-date-"):
        suffix = name.removeprefix("report-date-")
        return (2, int(suffix) if suffix.isdigit() else 0, name)
    return (_STAGE_ORDER.get(name, 99), 0, name)


def _load_result(path: Path) -> OcrRescanResult:
    payload = json.loads(path.read_text(encoding="utf-8"))
    evidences = tuple(
        OcrRescanEvidence(
            source_type=str(item.get("source_type") or "ocr"),
            raw_text=str(item.get("raw_text") or ""),
            source_version=str(item.get("source_version") or "unknown"),
            preprocessing_profile=str(item.get("preprocessing_profile") or "unknown"),
            confidence=(
                float(item["confidence"])
                if item.get("confidence") is not None
                else None
            ),
            layout_json=(
                str(item["layout_json"])
                if item.get("layout_json") is not None
                else None
            ),
            error_message=(
                str(item["error_message"])
                if item.get("error_message") is not None
                else None
            ),
        )
        for item in payload.get("evidences", ())
    )
    return OcrRescanResult(
        task_id=str(payload["task_id"]),
        source_path=Path(str(payload["source_path"])),
        page_number=int(payload["page_number"]),
        status=str(payload["status"]),
        elapsed_seconds=float(payload.get("elapsed_seconds") or 0),
        text=str(payload.get("text") or ""),
        coordinate_line_count=int(payload.get("coordinate_line_count") or 0),
        evidences=evidences,
        source_hash_unchanged=bool(payload.get("source_hash_unchanged")),
        error_code=(
            str(payload["error_code"])
            if payload.get("error_code") is not None
            else None
        ),
        error_message=(
            str(payload["error_message"])
            if payload.get("error_message") is not None
            else None
        ),
    )


def load_saved_ocr_results(task_dir: Path) -> tuple[OcrRescanResult, ...]:
    selected: dict[tuple[str, int], OcrRescanResult] = {}
    stages = sorted(
        (path for path in Path(task_dir).iterdir() if path.is_dir()),
        key=_stage_sort_key,
    )
    for stage in stages:
        pages_dir = stage / "pages"
        if not pages_dir.is_dir():
            continue
        for path in sorted(pages_dir.glob("*.json")):
            result = _load_result(path)
            key = (os.path.normcase(str(result.source_path.resolve())), result.page_number)
            current = selected.get(key)
            if current is None or result.status == "passed":
                selected[key] = result
    return tuple(selected.values())


def _recover_task(
    paths: ProjectPaths,
    task_id: str,
    *,
    status_task_id: str,
) -> tuple[int, int, int, int]:
    task_dir = paths.system_data / "monitor" / "ocr-rescan" / task_id
    results = load_saved_ocr_results(task_dir)
    passed = tuple(result for result in results if result.status == "passed")
    results_by_path: dict[str, list[OcrRescanResult]] = {}
    for result in passed:
        key = os.path.normcase(str(result.source_path.resolve()))
        results_by_path.setdefault(key, []).append(result)

    repository = MonitorRepository(monitor_database_path(paths))
    records = [
        record
        for record in repository.list_merged_documents()
        if os.path.normcase(str(Path(record.file_path).resolve())) in results_by_path
        and record.confirmed_at is None
    ]
    if not records:
        return len(results), 0, 0, 0

    repository.create_online_backup(f"before-ocr-result-recovery-{task_id}")
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    cache = CachedMonitorPageTextProvider(repository)
    updated_count = 0
    failed_count = 0
    for index, record in enumerate(records, 1):
        pdf_path = Path(record.file_path)
        try:
            digest = cache._sha256(pdf_path)
            document_version_id, ledger_pages, _hints = _load_ledger_rescan_evidence(
                ledger,
                pdf_path,
                sha256=digest,
            )
            cached_payload = repository.load_latest_page_text_cache(
                file_path=str(pdf_path.resolve()),
                sha256=digest,
            )
            base_pages = (
                cache._deserialize(cached_payload)
                if cached_payload is not None
                else ledger_pages or extract_pdf_text_layer(pdf_path)
            )
            recovered_pages = _merge_rescan_pages(
                base_pages,
                results_by_path[os.path.normcase(str(pdf_path.resolve()))],
            )
            stat = pdf_path.stat()
            repository.save_page_text_cache(
                file_path=str(pdf_path.resolve()),
                file_size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
                sha256=digest,
                extractor_version=cache.extractor_version,
                page_text_json=cache._serialize(recovered_pages),
            )
            if document_version_id is not None:
                persist_monitor_document_evidence(
                    ledger,
                    document_version_id=document_version_id,
                    page_texts=recovered_pages,
                    rule_version=cache.extractor_version,
                )
            document = _build_merged_document(
                pdf_path,
                record.batch_name,
                date.today(),
                page_text_provider=lambda _path, pages=recovered_pages: pages,
            )
            updated = repository.apply_rescan_result(record.record_id, document)
            if updated is not None:
                if updated.status != "expired":
                    restore_corrected_archive_record(paths, record.record_id)
                updated_count += 1
        except Exception as exc:
            failed_count += 1
            repository.record_event(
                file_path=record.file_path,
                action="自动恢复已完成OCR结果",
                outcome="failed",
                detail=f"task_id={task_id}; 错误={exc}",
            )
        monitor_status_service.report(
            status_task_id,
            stage="自动写回已完成OCR",
            completed=index,
            total=len(records),
            message=f"已恢复 {record.file_name}",
        )
    if failed_count == 0:
        marker = {
            "task_id": task_id,
            "recovered_at": datetime.now().isoformat(timespec="seconds"),
            "result_page_count": len(results),
            "matched_record_count": len(records),
            "updated_record_count": updated_count,
        }
        (task_dir / _RECOVERY_MARKER).write_text(
            json.dumps(marker, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return len(results), len(records), updated_count, failed_count


def recover_cancelled_ocr_rescans(paths: ProjectPaths) -> OcrWritebackRecoveryResult:
    _log_path, log_text = operation_log_service.read(paths.root)
    task_ids = tuple(
        task_id
        for task_id in find_cancelled_rescan_task_ids(log_text)
        if not (
            paths.system_data
            / "monitor"
            / "ocr-rescan"
            / task_id
            / _RECOVERY_MARKER
        ).is_file()
    )
    if not task_ids:
        return OcrWritebackRecoveryResult(0, 0, 0, 0, 0)

    task_status_id = f"ocr-recovery-{task_ids[-1]}"
    claimed = monitor_status_service.try_start(
        task_status_id,
        1,
        workspace_root=str(paths.root.resolve()),
        cancellable=False,
    )
    if claimed is None:
        return OcrWritebackRecoveryResult(0, 0, 0, 0, 0)

    page_count = matched = updated = failed = 0
    try:
        for task_id in task_ids:
            task_pages, task_matched, task_updated, task_failed = _recover_task(
                paths,
                task_id,
                status_task_id=task_status_id,
            )
            page_count += task_pages
            matched += task_matched
            updated += task_updated
            failed += task_failed
        result = OcrWritebackRecoveryResult(
            len(task_ids), page_count, matched, updated, failed
        )
        operation_log_service.append(
            paths.root,
            action="自动恢复已完成OCR结果",
            outcome="success" if failed == 0 else "failed",
            detail=(
                f"tasks={len(task_ids)}; pages={page_count}; matched={matched}; "
                f"updated={updated}; failed={failed}"
            ),
        )
        if failed:
            monitor_status_service.fail(task_status_id, "OCR结果自动写回存在失败记录。")
        else:
            monitor_status_service.finish(
                task_status_id,
                f"已自动恢复 {updated} 份记录，无需重新OCR。",
            )
        return result
    except Exception as exc:
        monitor_status_service.fail(task_status_id, str(exc))
        raise
