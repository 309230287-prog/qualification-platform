from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import (
    FIRST_COMPLETED,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from pypdf import PdfReader, PdfWriter

from app.services.monitor_date_rule_service import (
    MonitorPageText,
    MonitorTextEvidence,
    plan_key_ocr_pages,
)
from app.services.ocr_evidence_replay_service import ReadOnlyOcrEvidenceRepository


class OcrExtractor(Protocol):
    def __call__(
        self, path: Path, *, ocr_engine: object
    ) -> list[MonitorPageText]: ...


@dataclass(frozen=True)
class OcrRescanTask:
    task_id: str
    source_path: Path
    page_number: int
    expected_sha256: str
    defer_recovery: bool = False
    document_version_id: str | None = None


@dataclass(frozen=True)
class OcrRescanEvidence:
    source_type: str
    raw_text: str
    source_version: str
    preprocessing_profile: str
    confidence: float | None
    layout_json: str | None
    error_message: str | None


@dataclass(frozen=True)
class OcrRescanResult:
    task_id: str
    source_path: Path
    page_number: int
    status: str
    elapsed_seconds: float
    text: str = ""
    coordinate_line_count: int = 0
    evidences: tuple[OcrRescanEvidence, ...] = ()
    source_hash_unchanged: bool = False
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class OcrPageRoutingDecision:
    task_id: str
    source_path: Path
    page_number: int
    action: str
    reason: str
    first_pass_status: str
    document_version_id: str | None = None


def default_ocr_worker_count(*, cpu_count: int, available_memory_gb: float) -> int:
    cpu_limit = max(1, cpu_count // 2)
    memory_limit = max(1, int(available_memory_gb // 3.5))
    return min(8, cpu_limit, memory_limit)


def load_ocr_rescan_plan(
    plan_path: Path, *, source_root: Path
) -> tuple[OcrRescanTask, ...]:
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1 or not isinstance(payload.get("tasks"), list):
        raise ValueError("补扫计划格式无效。")
    resolved_root = source_root.expanduser().resolve()
    tasks: list[OcrRescanTask] = []
    for item in payload["tasks"]:
        if not isinstance(item, dict):
            raise ValueError("补扫计划任务格式无效。")
        source = (resolved_root / str(item.get("relative_path", ""))).resolve()
        if not source.is_relative_to(resolved_root):
            raise ValueError("补扫计划包含来源目录之外的文件。")
        tasks.append(
            OcrRescanTask(
                task_id=str(item["task_id"]),
                source_path=source,
                page_number=int(item["page_number"]),
                expected_sha256=str(item["expected_sha256"]),
                defer_recovery=bool(item.get("defer_recovery", False)),
                document_version_id=(
                    None
                    if item.get("document_version_id") is None
                    else str(item["document_version_id"])
                ),
            )
        )
    return tuple(tasks)


def load_existing_page_context(
    database_path: Path,
    tasks: Sequence[OcrRescanTask],
) -> dict[Path, tuple[MonitorPageText, ...]]:
    source_by_document: dict[str, Path] = {}
    for task in tasks:
        if not task.document_version_id:
            raise ValueError("补扫任务缺少文档版本编号，无法读取已有页面。")
        source = task.source_path.expanduser().resolve()
        existing_source = source_by_document.get(task.document_version_id)
        if existing_source is not None and existing_source != source:
            raise ValueError("同一文档版本对应了多个源文件。")
        source_by_document[task.document_version_id] = source

    dataset = ReadOnlyOcrEvidenceRepository(database_path).load_dataset()
    pages_by_source: dict[Path, list[MonitorPageText]] = {
        source: [] for source in source_by_document.values()
    }
    found_documents: set[str] = set()
    for page in dataset.pages:
        source = source_by_document.get(page.document_version_id)
        if source is None:
            continue
        found_documents.add(page.document_version_id)
        nonempty = [item for item in page.evidences if item.raw_text.strip()]
        best = (
            max(
                nonempty,
                key=lambda item: (
                    item.has_layout,
                    item.confidence if item.confidence is not None else -1.0,
                    len(item.raw_text),
                ),
            )
            if nonempty
            else None
        )
        pages_by_source[source].append(
            MonitorPageText(
                page_number=page.page_number,
                text="" if best is None else best.raw_text,
                source="replay",
                evidences=tuple(
                    MonitorTextEvidence(
                        source_type=item.source_type,
                        raw_text=item.raw_text,
                        source_version=item.source_version,
                        preprocessing_profile=item.preprocessing_profile,
                        confidence=item.confidence,
                        layout_json=item.layout_json,
                    )
                    for item in page.evidences
                ),
            )
        )

    missing_documents = sorted(source_by_document.keys() - found_documents)
    if missing_documents:
        raise ValueError(f"证据库未找到文档版本：{missing_documents[0]}。")
    return {
        source: tuple(sorted(pages, key=lambda item: item.page_number))
        for source, pages in pages_by_source.items()
    }


def plan_key_page_followups(
    tasks: Sequence[OcrRescanTask],
    results: Sequence[OcrRescanResult],
    *,
    existing_pages: Mapping[Path, Sequence[MonitorPageText]] | None = None,
) -> tuple[tuple[OcrPageRoutingDecision, ...], tuple[OcrRescanTask, ...]]:
    if any(not task.defer_recovery for task in tasks):
        raise ValueError("关键页分流只接受首轮纯OCR任务。")

    task_by_id = {task.task_id: task for task in tasks}
    result_by_id = {result.task_id: result for result in results}
    if len(task_by_id) != len(tasks) or len(result_by_id) != len(results):
        raise ValueError("首轮纯OCR任务或结果编号重复。")
    if task_by_id.keys() != result_by_id.keys():
        raise ValueError("首轮纯OCR任务与结果不完整对应。")

    normalized_existing = {
        Path(source).expanduser().resolve(): tuple(pages)
        for source, pages in (existing_pages or {}).items()
    }
    tasks_by_source: dict[Path, list[OcrRescanTask]] = {}
    for task in tasks:
        source = task.source_path.expanduser().resolve()
        result = result_by_id[task.task_id]
        if (
            result.source_path.expanduser().resolve() != source
            or result.page_number != task.page_number
        ):
            raise ValueError("首轮纯OCR结果与任务的文件或页码不一致。")
        tasks_by_source.setdefault(source, []).append(task)

    routing_by_task: dict[str, OcrPageRoutingDecision] = {}
    followup_by_task: dict[str, OcrRescanTask] = {}
    for source, source_tasks in tasks_by_source.items():
        page_by_number: dict[int, MonitorPageText] = {}
        for page in normalized_existing.get(source, ()):
            if page.page_number in page_by_number:
                raise ValueError("关键页分流上下文包含重复页码。")
            page_by_number[page.page_number] = page

        task_by_page: dict[int, OcrRescanTask] = {}
        for task in source_tasks:
            if task.page_number in task_by_page:
                raise ValueError("同一文件的首轮纯OCR页码重复。")
            task_by_page[task.page_number] = task
            result = result_by_id[task.task_id]
            page_by_number[task.page_number] = _page_text_from_rescan_result(result)

        last_required_page = max(task_by_page)
        missing_context = sorted(
            set(range(1, last_required_page + 1)) - page_by_number.keys()
        )
        if missing_context:
            raise ValueError(
                f"关键页分流缺少前序页面文字：第{missing_context[0]}页。"
            )

        page_plan = plan_key_ocr_pages(
            [page_by_number[number] for number in sorted(page_by_number)]
        )
        decision_by_page = {decision.page_number: decision for decision in page_plan}
        for page_number, task in task_by_page.items():
            result = result_by_id[task.task_id]
            first_pass_usable = (
                result.status == "passed" and result.source_hash_unchanged
            )
            if first_pass_usable:
                planned = decision_by_page[page_number]
                action = planned.action
                reason = planned.reason
            else:
                action = "expanded_probe"
                reason = result.error_message or "首轮纯OCR失败，需要纠偏补扫"
            routing_by_task[task.task_id] = OcrPageRoutingDecision(
                task_id=task.task_id,
                source_path=task.source_path,
                page_number=task.page_number,
                action=action,
                reason=reason,
                first_pass_status=result.status,
                document_version_id=task.document_version_id,
            )
            if action == "expanded_probe":
                followup_by_task[task.task_id] = OcrRescanTask(
                    task_id=f"RECOVERY-{task.task_id}",
                    source_path=task.source_path,
                    page_number=task.page_number,
                    expected_sha256=task.expected_sha256,
                    defer_recovery=False,
                    document_version_id=task.document_version_id,
                )

    return (
        tuple(routing_by_task[task.task_id] for task in tasks),
        tuple(
            followup_by_task[task.task_id]
            for task in tasks
            if task.task_id in followup_by_task
        ),
    )


def write_key_page_followup_outputs(
    *,
    output_dir: Path,
    source_root: Path,
    routing: Sequence[OcrPageRoutingDecision],
    followups: Sequence[OcrRescanTask],
) -> tuple[Path, Path]:
    resolved_output = output_dir.expanduser().resolve()
    resolved_root = source_root.expanduser().resolve()
    resolved_output.mkdir(parents=True, exist_ok=True)
    routing_path = resolved_output / "key-page-routing.json"
    followup_path = resolved_output / "followup-plan.json"

    followup_tasks: list[dict[str, object]] = []
    for task in followups:
        if not task.document_version_id:
            raise ValueError("纠偏任务缺少文档版本编号。")
        source = task.source_path.expanduser().resolve()
        try:
            relative_path = source.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise ValueError("纠偏任务包含来源目录之外的文件。") from exc
        followup_tasks.append(
            {
                "task_id": task.task_id,
                "document_version_id": task.document_version_id,
                "relative_path": relative_path,
                "page_number": task.page_number,
                "expected_sha256": task.expected_sha256,
                "defer_recovery": task.defer_recovery,
            }
        )

    _write_json_atomic(
        routing_path,
        {
            "schema_version": 1,
            "page_count": len(routing),
            "action_counts": dict(
                sorted(Counter(item.action for item in routing).items())
            ),
            "pages": [
                {
                    "task_id": item.task_id,
                    "document_version_id": item.document_version_id,
                    "source_path": str(item.source_path),
                    "page_number": item.page_number,
                    "action": item.action,
                    "reason": item.reason,
                    "first_pass_status": item.first_pass_status,
                }
                for item in routing
            ],
        },
    )
    _write_json_atomic(
        followup_path,
        {"schema_version": 1, "tasks": followup_tasks},
    )
    return routing_path, followup_path


def finalize_key_page_first_pass(
    *,
    database_path: Path,
    tasks: Sequence[OcrRescanTask],
    results: Sequence[OcrRescanResult],
    output_dir: Path,
    source_root: Path,
) -> tuple[
    tuple[OcrPageRoutingDecision, ...],
    tuple[OcrRescanTask, ...],
    Path,
    Path,
]:
    existing_pages = load_existing_page_context(database_path, tasks)
    routing, followups = plan_key_page_followups(
        tasks,
        results,
        existing_pages=existing_pages,
    )
    routing_path, followup_path = write_key_page_followup_outputs(
        output_dir=output_dir,
        source_root=source_root,
        routing=routing,
        followups=followups,
    )
    return routing, followups, routing_path, followup_path


def _page_text_from_rescan_result(result: OcrRescanResult) -> MonitorPageText:
    return MonitorPageText(
        page_number=result.page_number,
        text=result.text,
        source="ocr",
        evidences=tuple(
            MonitorTextEvidence(
                source_type=evidence.source_type,
                raw_text=evidence.raw_text,
                source_version=evidence.source_version,
                preprocessing_profile=evidence.preprocessing_profile,
                confidence=evidence.confidence,
                layout_json=evidence.layout_json,
                error_message=evidence.error_message,
            )
            for evidence in result.evidences
        ),
    )


def process_ocr_rescan_task(
    task: OcrRescanTask,
    *,
    engine: object,
    extractor: OcrExtractor | None = None,
) -> OcrRescanResult:
    from app.services.monitor_date_rule_service import extract_pdf_page_texts

    started = time.perf_counter()
    selected_extractor = extractor or extract_pdf_page_texts
    source = task.source_path.expanduser().resolve()

    try:
        before_hash = _sha256(source)
        if before_hash.lower() != task.expected_sha256.lower():
            return _failed_result(
                task,
                started,
                "source_hash_mismatch",
                "源文件哈希与补扫清单不一致，已拒绝处理。",
            )

        with tempfile.TemporaryDirectory(prefix="qualification-ocr-rescan-") as folder:
            one_page = Path(folder) / "page.pdf"
            reader = PdfReader(source)
            if task.page_number < 1 or task.page_number > len(reader.pages):
                return _failed_result(
                    task,
                    started,
                    "page_out_of_range",
                    "补扫页码超出PDF范围。",
                )
            writer = PdfWriter()
            writer.add_page(reader.pages[task.page_number - 1])
            with one_page.open("wb") as stream:
                writer.write(stream)
            if task.defer_recovery:
                pages = selected_extractor(
                    one_page,
                    ocr_engine=engine,
                    defer_recovery=True,  # type: ignore[call-arg]
                )
            else:
                pages = selected_extractor(one_page, ocr_engine=engine)

        after_hash = _sha256(source)
        source_unchanged = after_hash == before_hash
        if not source_unchanged:
            return _failed_result(
                task,
                started,
                "source_hash_changed",
                "OCR处理期间源文件发生变化，已停止采用结果。",
            )
        if len(pages) != 1:
            return _failed_result(
                task,
                started,
                "invalid_page_result",
                "OCR没有返回唯一页面结果。",
            )

        page = pages[0]
        text = page.text.strip()
        if not text:
            return _failed_result(
                task,
                started,
                "missing_text",
                "OCR没有取得有效文字。",
            )
        coordinate_count = _coordinate_line_count(page)
        if coordinate_count == 0:
            return _failed_result(
                task,
                started,
                "missing_coordinates",
                "OCR取得文字但没有取得坐标。",
            )

        return OcrRescanResult(
            task_id=task.task_id,
            source_path=source,
            page_number=task.page_number,
            status="passed",
            elapsed_seconds=round(time.perf_counter() - started, 3),
            text=text,
            coordinate_line_count=coordinate_count,
            evidences=tuple(
                OcrRescanEvidence(
                    source_type=evidence.source_type,
                    raw_text=evidence.raw_text,
                    source_version=evidence.source_version,
                    preprocessing_profile=evidence.preprocessing_profile,
                    confidence=evidence.confidence,
                    layout_json=evidence.layout_json,
                    error_message=evidence.error_message,
                )
                for evidence in page.evidences
            ),
            source_hash_unchanged=True,
        )
    except Exception as exc:
        return _failed_result(
            task,
            started,
            "ocr_error",
            str(exc) or type(exc).__name__,
        )


def _coordinate_line_count(page: MonitorPageText) -> int:
    count = 0
    for evidence in page.evidences:
        if not evidence.layout_json:
            continue
        try:
            lines = json.loads(evidence.layout_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(lines, list):
            continue
        count += sum(
            bool(line.get("box")) for line in lines if isinstance(line, dict)
        )
    return count


def _failed_result(
    task: OcrRescanTask,
    started: float,
    error_code: str,
    error_message: str,
) -> OcrRescanResult:
    return OcrRescanResult(
        task_id=task.task_id,
        source_path=task.source_path.expanduser().resolve(),
        page_number=task.page_number,
        status="failed",
        elapsed_seconds=round(time.perf_counter() - started, 3),
        error_code=error_code,
        error_message=error_message,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_WORKER_ENGINE: object | None = None
_THREAD_WORKER = threading.local()


def _should_use_in_process_thread_ocr_workers() -> bool:
    # Windows process spawning opens transient black console windows for OCR
    # workers. Keep OCR inside the current service process on Windows so both
    # source-run verification and packaged builds share the same no-console
    # behavior while preserving the local OCR engine.
    return os.name == "nt"


def _initialize_ocr_worker() -> None:
    from app.core.native_tools import prime_windows_platform_cache_without_console
    from app.services.local_ocr_service import get_local_ocr_engine

    prime_windows_platform_cache_without_console()
    global _WORKER_ENGINE
    _WORKER_ENGINE = get_local_ocr_engine()


def _get_thread_local_ocr_engine() -> object | None:
    engine = getattr(_THREAD_WORKER, "engine", None)
    if engine is not None:
        return engine

    from app.core.native_tools import prime_windows_platform_cache_without_console
    from app.services.local_ocr_service import (
        PaddleOcrV5Engine,
        find_paddle_ocr_v5_model_paths,
    )

    prime_windows_platform_cache_without_console()
    paths = find_paddle_ocr_v5_model_paths()
    engine = None if paths is None else PaddleOcrV5Engine(paths=paths)
    _THREAD_WORKER.engine = engine
    return engine


def _process_with_default_engine(task: OcrRescanTask) -> OcrRescanResult:
    if _WORKER_ENGINE is None:
        return OcrRescanResult(
            task_id=task.task_id,
            source_path=task.source_path.expanduser().resolve(),
            page_number=task.page_number,
            status="failed",
            elapsed_seconds=0.0,
            error_code="ocr_engine_unavailable",
            error_message="本地OCR引擎不可用。",
        )
    return process_ocr_rescan_task(task, engine=_WORKER_ENGINE)


def _process_with_thread_local_engine(task: OcrRescanTask) -> OcrRescanResult:
    engine = _get_thread_local_ocr_engine()
    if engine is None:
        return OcrRescanResult(
            task_id=task.task_id,
            source_path=task.source_path.expanduser().resolve(),
            page_number=task.page_number,
            status="failed",
            elapsed_seconds=0.0,
            error_code="ocr_engine_unavailable",
            error_message="本地OCR引擎不可用。",
        )
    return process_ocr_rescan_task(task, engine=engine)


def run_ocr_rescan_tasks(
    tasks: list[OcrRescanTask],
    *,
    output_dir: Path,
    max_workers: int = 8,
    task_processor: Callable[[OcrRescanTask], OcrRescanResult] | None = None,
    progress_callback: Callable[[OcrRescanResult, int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[OcrRescanResult, ...]:
    if max_workers < 1 or max_workers > 8:
        raise ValueError("OCR工作进程数必须在1到8之间。")
    task_ids = [task.task_id for task in tasks]
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("补扫任务编号重复。")

    resolved_output = output_dir.expanduser().resolve()
    pages_dir = resolved_output / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    ordered_results: list[OcrRescanResult | None] = [None] * len(tasks)

    if task_processor is None:
        if _should_use_in_process_thread_ocr_workers():
            executor = ThreadPoolExecutor(max_workers=max_workers)
            processor = _process_with_thread_local_engine
        else:
            executor = ProcessPoolExecutor(
                max_workers=max_workers,
                initializer=_initialize_ocr_worker,
            )
            processor = _process_with_default_engine
    else:
        executor = ThreadPoolExecutor(max_workers=max_workers)
        processor = task_processor

    cancel_check = should_cancel or (lambda: False)
    next_position = 0
    completed_count = 0
    with executor:
        futures: dict[object, tuple[int, OcrRescanTask]] = {}

        def submit_available() -> None:
            nonlocal next_position
            while (
                next_position < len(tasks)
                and len(futures) < max_workers
                and not cancel_check()
            ):
                task = tasks[next_position]
                futures[executor.submit(processor, task)] = (next_position, task)
                next_position += 1

        submit_available()
        while futures:
            done, _ = wait(tuple(futures), return_when=FIRST_COMPLETED)
            for future in sorted(done, key=lambda item: futures[item][0]):
                position, task = futures.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    result = OcrRescanResult(
                        task_id=task.task_id,
                        source_path=task.source_path.expanduser().resolve(),
                        page_number=task.page_number,
                        status="failed",
                        elapsed_seconds=0.0,
                        error_code="worker_crash",
                        error_message=str(exc) or type(exc).__name__,
                    )
                ordered_results[position] = result
                completed_count += 1
                _write_json_atomic(
                    pages_dir / f"{position + 1:06d}.json",
                    _result_payload(result),
                )
                if progress_callback is not None:
                    progress_callback(result, completed_count, len(tasks))
            if cancel_check():
                for future in futures:
                    future.cancel()
                break
            submit_available()

    results = tuple(result for result in ordered_results if result is not None)
    _write_json_atomic(
        resolved_output / "batch-summary.json",
        {
            "total_count": len(results),
            "passed_count": sum(result.status == "passed" for result in results),
            "failed_count": sum(result.status != "passed" for result in results),
            "worker_count": max_workers,
            "results": [_result_payload(result) for result in results],
        },
    )
    return results


def _result_payload(result: OcrRescanResult) -> dict[str, object]:
    payload = asdict(result)
    payload["source_path"] = str(result.source_path)
    return payload


def _write_json_atomic(path: Path, payload: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
