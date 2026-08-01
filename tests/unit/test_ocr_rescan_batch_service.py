from __future__ import annotations

import hashlib
import json
import sqlite3
from concurrent.futures import Future
from pathlib import Path

import pytest
from pypdf import PdfWriter

from app.services import ocr_rescan_batch_service
from app.services.monitor_date_rule_service import MonitorPageText, MonitorTextEvidence
from app.services.ocr_rescan_batch_service import (
    OcrRescanEvidence,
    OcrRescanResult,
    OcrRescanTask,
    default_ocr_worker_count,
    finalize_key_page_first_pass,
    load_existing_page_context,
    load_ocr_rescan_plan,
    plan_key_page_followups,
    process_ocr_rescan_task,
    run_ocr_rescan_tasks,
    write_key_page_followup_outputs,
)


def _write_pdf(path: Path) -> str:
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with path.open("wb") as stream:
        writer.write(stream)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_process_rescan_task_uses_temporary_page_and_preserves_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    seen_paths: list[Path] = []

    def fake_extract(path: Path, *, ocr_engine: object) -> list[MonitorPageText]:
        seen_paths.append(path)
        assert path != source
        return [
            MonitorPageText(
                page_number=1,
                text="食品生产许可证 SC12345678901234",
                source="ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="食品生产许可证 SC12345678901234",
                        layout_json='[{"text":"食品生产许可证","box":[[1,1],[2,1],[2,2],[1,2]]}]',
                    ),
                ),
            )
        ]

    result = process_ocr_rescan_task(
        OcrRescanTask(
            task_id="TASK-1",
            source_path=source,
            page_number=1,
            expected_sha256=expected_hash,
        ),
        engine=object(),
        extractor=fake_extract,
    )

    assert result.status == "passed"
    assert result.text.startswith("食品生产许可证")
    assert result.coordinate_line_count == 1
    assert result.source_hash_unchanged is True
    assert hashlib.sha256(source.read_bytes()).hexdigest() == expected_hash
    assert seen_paths and not seen_paths[0].exists()


def test_process_rescan_task_rejects_changed_input_before_ocr(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    _write_pdf(source)
    called = False

    def fake_extract(path: Path, *, ocr_engine: object) -> list[MonitorPageText]:
        nonlocal called
        called = True
        return []

    result = process_ocr_rescan_task(
        OcrRescanTask(
            task_id="TASK-2",
            source_path=source,
            page_number=1,
            expected_sha256="0" * 64,
        ),
        engine=object(),
        extractor=fake_extract,
    )

    assert result.status == "failed"
    assert result.error_code == "source_hash_mismatch"
    assert called is False


def test_process_rescan_task_rejects_false_success_without_coordinates(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)

    def fake_extract(path: Path, *, ocr_engine: object) -> list[MonitorPageText]:
        return [MonitorPageText(page_number=1, text="有文字", source="ocr")]

    result = process_ocr_rescan_task(
        OcrRescanTask(
            task_id="TASK-3",
            source_path=source,
            page_number=1,
            expected_sha256=expected_hash,
        ),
        engine=object(),
        extractor=fake_extract,
    )

    assert result.status == "failed"
    assert result.error_code == "missing_coordinates"


def test_process_rescan_task_forwards_deferred_recovery_mode(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    received: list[bool] = []

    def fake_extract(
        path: Path, *, ocr_engine: object, defer_recovery: bool = False
    ) -> list[MonitorPageText]:
        received.append(defer_recovery)
        return [
            MonitorPageText(
                page_number=1,
                text="首次识别文字",
                source="ocr",
                evidences=(
                    MonitorTextEvidence(
                        source_type="ocr",
                        raw_text="首次识别文字",
                        layout_json='[{"text":"首次识别文字","box":[[1,1],[2,1],[2,2],[1,2]]}]',
                    ),
                ),
            )
        ]

    result = process_ocr_rescan_task(
        OcrRescanTask(
            task_id="TASK-DEFERRED",
            source_path=source,
            page_number=1,
            expected_sha256=expected_hash,
            defer_recovery=True,
        ),
        engine=object(),
        extractor=fake_extract,
    )

    assert result.status == "passed"
    assert received == [True]


def test_default_worker_count_uses_eight_workers_on_this_class_of_machine() -> None:
    assert default_ocr_worker_count(cpu_count=16, available_memory_gb=31.5) == 8
    assert default_ocr_worker_count(cpu_count=4, available_memory_gb=8) == 2
    assert default_ocr_worker_count(cpu_count=2, available_memory_gb=3) == 1


def test_ocr_worker_hides_platform_probe_before_loading_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        "app.core.native_tools.prime_windows_platform_cache_without_console",
        lambda: calls.append("platform"),
    )
    monkeypatch.setattr(
        "app.services.local_ocr_service.get_local_ocr_engine",
        lambda: calls.append("engine") or object(),
    )

    ocr_rescan_batch_service._initialize_ocr_worker()

    assert calls == ["platform", "engine"]


def test_frozen_windows_rescan_uses_thread_workers_instead_of_process_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    tasks = [OcrRescanTask("TASK-1", source, 1, expected_hash)]
    used_executors: list[str] = []

    class ImmediateExecutor:
        def __init__(self, *, max_workers: int, initializer=None) -> None:
            used_executors.append(f"thread:{max_workers}")
            self._initializer = initializer
            if initializer is not None:
                initializer()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def submit(self, fn, *args, **kwargs):
            future: Future[OcrRescanResult] = Future()
            future.set_result(fn(*args, **kwargs))
            return future

    def fail_process_pool(**_kwargs):
        raise AssertionError("冻结版 Windows 不应再启动 ProcessPoolExecutor")

    monkeypatch.setattr(
        ocr_rescan_batch_service,
        "_should_use_in_process_thread_ocr_workers",
        lambda: True,
    )
    monkeypatch.setattr(
        ocr_rescan_batch_service,
        "ThreadPoolExecutor",
        ImmediateExecutor,
    )
    monkeypatch.setattr(
        ocr_rescan_batch_service,
        "ProcessPoolExecutor",
        fail_process_pool,
    )
    monkeypatch.setattr(
        ocr_rescan_batch_service,
        "_process_with_thread_local_engine",
        lambda task: OcrRescanResult(
            task_id=task.task_id,
            source_path=task.source_path,
            page_number=task.page_number,
            status="passed",
            elapsed_seconds=0.01,
            text="文字",
            coordinate_line_count=1,
            source_hash_unchanged=True,
        ),
    )

    results = run_ocr_rescan_tasks(
        tasks,
        output_dir=tmp_path / "output",
        max_workers=3,
    )

    assert [item.task_id for item in results] == ["TASK-1"]
    assert used_executors == ["thread:3"]


def test_run_rescan_tasks_keeps_input_order_and_writes_checkpoints(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    tasks = [
        OcrRescanTask(f"TASK-{index}", source, 1, expected_hash)
        for index in range(3)
    ]

    def fake_processor(task: OcrRescanTask):
        return process_ocr_rescan_task(
            task,
            engine=object(),
            extractor=lambda path, *, ocr_engine: [
                MonitorPageText(
                    page_number=1,
                    text=f"文字-{task.task_id}",
                    source="ocr",
                    evidences=(
                        MonitorTextEvidence(
                            source_type="ocr",
                            raw_text=f"文字-{task.task_id}",
                            layout_json='[{"text":"文字","box":[[1,1],[2,1],[2,2],[1,2]]}]',
                        ),
                    ),
                )
            ],
        )

    results = run_ocr_rescan_tasks(
        tasks,
        output_dir=tmp_path / "output",
        max_workers=2,
        task_processor=fake_processor,
    )

    assert [item.task_id for item in results] == ["TASK-0", "TASK-1", "TASK-2"]
    page_files = sorted((tmp_path / "output" / "pages").glob("*.json"))
    assert [path.name for path in page_files] == [
        "000001.json",
        "000002.json",
        "000003.json",
    ]
    assert json.loads(page_files[1].read_text(encoding="utf-8"))["text"] == (
        "文字-TASK-1"
    )
    summary = json.loads(
        (tmp_path / "output" / "batch-summary.json").read_text(encoding="utf-8")
    )
    assert summary["total_count"] == 3
    assert summary["passed_count"] == 3
    assert summary["failed_count"] == 0


def test_run_rescan_tasks_rejects_duplicate_task_ids(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    tasks = [
        OcrRescanTask("DUPLICATE", source, 1, expected_hash),
        OcrRescanTask("DUPLICATE", source, 1, expected_hash),
    ]

    try:
        run_ocr_rescan_tasks(tasks, output_dir=tmp_path / "output")
    except ValueError as exc:
        assert "任务编号重复" in str(exc)
    else:
        raise AssertionError("重复任务编号必须被拒绝")


def test_run_rescan_tasks_reports_progress_and_stops_before_remaining_pages(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    tasks = [
        OcrRescanTask(f"TASK-{index}", source, 1, expected_hash)
        for index in range(3)
    ]
    completed: list[str] = []

    def fake_processor(task: OcrRescanTask) -> OcrRescanResult:
        return OcrRescanResult(
            task_id=task.task_id,
            source_path=task.source_path,
            page_number=task.page_number,
            status="passed",
            elapsed_seconds=0.01,
            text="文字",
            coordinate_line_count=1,
            source_hash_unchanged=True,
        )

    results = run_ocr_rescan_tasks(
        tasks,
        output_dir=tmp_path / "output",
        max_workers=1,
        task_processor=fake_processor,
        progress_callback=lambda result, _completed, _total: completed.append(
            result.task_id
        ),
        should_cancel=lambda: bool(completed),
    )

    assert [item.task_id for item in results] == ["TASK-0"]
    assert completed == ["TASK-0"]


def test_load_rescan_plan_resolves_only_files_under_source_root(tmp_path: Path) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    source = source_root / "nested" / "source.pdf"
    source.parent.mkdir()
    expected_hash = _write_pdf(source)
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tasks": [
                    {
                        "task_id": "TASK-1",
                        "relative_path": "nested/source.pdf",
                        "page_number": 1,
                        "expected_sha256": expected_hash,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    tasks = load_ocr_rescan_plan(plan, source_root=source_root)

    assert tasks == (OcrRescanTask("TASK-1", source.resolve(), 1, expected_hash),)

    payload = json.loads(plan.read_text(encoding="utf-8"))
    payload["tasks"][0]["relative_path"] = "../outside.pdf"
    plan.write_text(json.dumps(payload), encoding="utf-8")
    try:
        load_ocr_rescan_plan(plan, source_root=source_root)
    except ValueError as exc:
        assert "来源目录之外" in str(exc)
    else:
        raise AssertionError("来源目录之外的文件必须被拒绝")


def test_plan_key_page_followups_only_rescans_direction_anomalies(
    tmp_path: Path,
) -> None:
    source = tmp_path / "report.pdf"
    expected_hash = _write_pdf(source)
    tasks = tuple(
        OcrRescanTask(
            f"TASK-{page_number}",
            source,
            page_number,
            expected_hash,
            defer_recovery=True,
            document_version_id="DOCVER-1",
        )
        for page_number in range(2, 5)
    )
    vertical_layout = json.dumps(
        [
            {"text": f"竖排{index}", "box": [[1, 1], [2, 1], [2, 9], [1, 9]]}
            for index in range(8)
        ],
        ensure_ascii=False,
    )
    results = (
        OcrRescanResult(
            "TASK-2",
            source,
            2,
            "passed",
            1.0,
            text="检验项目 标准要求 实测值 单项判定",
            coordinate_line_count=1,
            source_hash_unchanged=True,
        ),
        OcrRescanResult(
            "TASK-3",
            source,
            3,
            "passed",
            1.0,
            text="完成日期：2026年7月20日 检验结论：合格",
            coordinate_line_count=1,
            source_hash_unchanged=True,
        ),
        OcrRescanResult(
            "TASK-4",
            source,
            4,
            "passed",
            1.0,
            text="食品生产许可证",
            coordinate_line_count=8,
            evidences=(
                OcrRescanEvidence(
                    source_type="ocr",
                    raw_text="食品生产许可证",
                    source_version="PP-OCRv5_mobile",
                    preprocessing_profile="original",
                    confidence=0.9,
                    layout_json=vertical_layout,
                    error_message=None,
                ),
            ),
            source_hash_unchanged=True,
        ),
    )

    routing, followups = plan_key_page_followups(
        tasks,
        results,
        existing_pages={
            source: (
                MonitorPageText(
                    1,
                    "检测报告 报告编号：BG2026001 委托单位：甲公司",
                ),
            )
        },
    )

    assert [item.action for item in routing] == [
        "attach_continuation",
        "full_ocr",
        "expanded_probe",
    ]
    assert followups == (
        OcrRescanTask(
            "RECOVERY-TASK-4",
            source,
            4,
            expected_hash,
            defer_recovery=False,
            document_version_id="DOCVER-1",
        ),
    )
    routing_path, followup_path = write_key_page_followup_outputs(
        output_dir=tmp_path / "routing",
        source_root=tmp_path,
        routing=routing,
        followups=followups,
    )
    routing_payload = json.loads(routing_path.read_text(encoding="utf-8"))
    followup_payload = json.loads(followup_path.read_text(encoding="utf-8"))
    assert routing_payload["action_counts"] == {
        "attach_continuation": 1,
        "expanded_probe": 1,
        "full_ocr": 1,
    }
    assert followup_payload["tasks"] == [
        {
            "task_id": "RECOVERY-TASK-4",
            "document_version_id": "DOCVER-1",
            "relative_path": "report.pdf",
            "page_number": 4,
            "expected_sha256": expected_hash,
            "defer_recovery": False,
        }
    ]


def test_plan_key_page_followups_requires_deferred_first_pass(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    expected_hash = _write_pdf(source)
    task = OcrRescanTask("TASK-1", source, 1, expected_hash)
    result = OcrRescanResult(
        "TASK-1",
        source,
        1,
        "passed",
        1.0,
        text="检测报告",
        coordinate_line_count=1,
        source_hash_unchanged=True,
    )

    try:
        plan_key_page_followups((task,), (result,))
    except ValueError as exc:
        assert "首轮纯OCR" in str(exc)
    else:
        raise AssertionError("非首轮纯OCR任务必须被拒绝")


def test_load_existing_page_context_is_readonly_and_preserves_document_order(
    tmp_path: Path,
) -> None:
    source = tmp_path / "report.pdf"
    expected_hash = _write_pdf(source)
    database = tmp_path / "frozen.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE page_extractions (
                extraction_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                source_version TEXT NOT NULL,
                preprocessing_profile TEXT NOT NULL,
                page_image_hash TEXT,
                raw_text TEXT NOT NULL,
                layout_json TEXT,
                confidence REAL,
                created_at TEXT NOT NULL
            );
            INSERT INTO page_extractions VALUES (
                'E-1', 'DOCVER-1', 1, 'pdf_text', 'legacy', 'default', NULL,
                '检测报告 报告编号：BG2026001 委托单位：甲公司',
                NULL, NULL, '2026-07-26'
            );
            """
        )
    database_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    task = OcrRescanTask(
        "TASK-2",
        source,
        2,
        expected_hash,
        defer_recovery=True,
        document_version_id="DOCVER-1",
    )
    result = OcrRescanResult(
        "TASK-2",
        source,
        2,
        "passed",
        1.0,
        text="检验项目 标准要求 实测值 单项判定",
        coordinate_line_count=1,
        source_hash_unchanged=True,
    )

    routing, followups, routing_path, followup_path = finalize_key_page_first_pass(
        database_path=database,
        tasks=(task,),
        results=(result,),
        output_dir=tmp_path / "finalized",
        source_root=tmp_path,
    )

    context = load_existing_page_context(database, (task,))
    assert [page.page_number for page in context[source.resolve()]] == [1]
    assert routing[0].action == "attach_continuation"
    assert followups == ()
    assert routing_path.is_file()
    assert followup_path.is_file()
    assert hashlib.sha256(database.read_bytes()).hexdigest() == database_hash
