from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from pypdf import PdfReader, PdfWriter

from app.services.local_ocr_service import get_local_ocr_engine, recognize_with_details
from app.services.monitor_date_rule_service import (
    classify_page_text,
    extract_pdf_page_texts,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class _CountingEngine:
    def __init__(self, wrapped: object) -> None:
        self.wrapped = wrapped
        self.calls = 0

    def recognize_detailed(self, image: object):
        self.calls += 1
        return recognize_with_details(self.wrapped, image)  # type: ignore[arg-type]

    def recognize(self, image: object) -> str:
        return self.recognize_detailed(image).text


def _coordinate_line_count(page: object) -> int:
    count = 0
    for evidence in page.evidences:  # type: ignore[attr-defined]
        if not evidence.layout_json:
            continue
        try:
            lines = json.loads(evidence.layout_json)
        except (TypeError, json.JSONDecodeError):
            continue
        count += sum(bool(line.get("box")) for line in lines if isinstance(line, dict))
    return count


def _run_worker(source: Path, page_number: int, output: Path) -> int:
    before_hash = _sha256(source)
    started = time.perf_counter()
    result: dict[str, Any] = {
        "status": "failed",
        "file": source.name,
        "page_number": page_number,
        "input_sha256": before_hash,
    }
    try:
        base_engine = get_local_ocr_engine()
        if base_engine is None:
            raise RuntimeError("本地OCR引擎不可用")
        engine = _CountingEngine(base_engine)
        with tempfile.TemporaryDirectory(prefix="qualification-ocr-batch-") as folder:
            one_page = Path(folder) / "page.pdf"
            reader = PdfReader(source)
            if page_number < 1 or page_number > len(reader.pages):
                raise ValueError("页码超出PDF范围")
            writer = PdfWriter()
            writer.add_page(reader.pages[page_number - 1])
            with one_page.open("wb") as stream:
                writer.write(stream)
            page = extract_pdf_page_texts(one_page, ocr_engine=engine)[0]

        classification = classify_page_text(page.text)
        after_hash = _sha256(source)
        profiles = [
            evidence.preprocessing_profile
            for evidence in page.evidences
            if evidence.source_type == "enhanced_ocr"
        ]
        coordinate_lines = _coordinate_line_count(page)
        result.update(
            {
                "status": "passed",
                "ocr_calls": engine.calls,
                "elapsed_seconds": round(time.perf_counter() - started, 2),
                "text_char_count": len(page.text.strip()),
                "ocr_text": page.text.strip(),
                "coordinate_line_count": coordinate_lines,
                "certificate_type": classification.certificate_type,
                "classification_confidence": classification.confidence,
                "classification_score": classification.score,
                "classification_reasons": list(classification.reasons),
                "preprocessing_profiles": profiles,
                "source_hash_unchanged": before_hash == after_hash,
                "output_sha256": after_hash,
                "acceptance_passed": bool(page.text.strip())
                and coordinate_lines > 0
                and engine.calls <= 4
                and before_hash == after_hash,
            }
        )
    except Exception as exc:
        result.update(
            {
                "error_type": type(exc).__name__,
                "error_message": str(exc) or type(exc).__name__,
                "elapsed_seconds": round(time.perf_counter() - started, 2),
                "acceptance_passed": False,
            }
        )
    _write_json(output, result)
    return 0 if result["acceptance_passed"] else 1


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
    else:
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _summarize(results: list[dict[str, Any]], source_dir: Path) -> dict[str, Any]:
    return {
        "source_dir": str(source_dir),
        "tested_page_count": len(results),
        "acceptance_passed_count": sum(bool(item.get("acceptance_passed")) for item in results),
        "timeout_count": sum(item.get("status") == "timeout" for item in results),
        "failed_count": sum(item.get("status") == "failed" for item in results),
        "one_pass_count": sum(item.get("ocr_calls") == 1 for item in results),
        "rotated_count": sum(
            any(
                str(profile).startswith("orientation_")
                for profile in item.get("preprocessing_profiles", [])
            )
            for item in results
        ),
        "red_seal_suppressed_count": sum(
            "red_seal_suppressed_v1" in item.get("preprocessing_profiles", [])
            for item in results
        ),
        "pending_classification_count": sum(
            item.get("certificate_type") == "待确认" for item in results
        ),
        "max_ocr_calls": max((int(item.get("ocr_calls", 0)) for item in results), default=0),
        "max_elapsed_seconds": max(
            (float(item.get("elapsed_seconds", 0)) for item in results),
            default=0,
        ),
        "all_source_hashes_unchanged": all(
            item.get("source_hash_unchanged") is True
            for item in results
            if item.get("status") == "passed"
        ),
        "results": results,
    }


def _run_controller(
    plan_path: Path,
    source_dir: Path,
    output_dir: Path,
    timeout_seconds: int,
    only_certificate_type: str | None,
) -> int:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    samples = plan.get("results", [])
    if only_certificate_type:
        samples = [
            sample
            for sample in samples
            if sample.get("certificate_type") == only_certificate_type
        ]
    if not isinstance(samples, list) or not samples:
        raise ValueError("样本计划中没有可运行页面")
    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    summary_path = output_dir / "batch-summary.json"

    for position, sample in enumerate(samples, 1):
        source = source_dir / str(sample.get("relative_path", sample["file"]))
        page_number = int(sample["page_number"])
        page_result_path = output_dir / "pages" / f"{position:02d}.json"
        command = [
            sys.executable,
            "-m",
            "scripts.run_ocr_batch_validation",
            "--worker",
            "--source",
            str(source),
            "--page",
            str(page_number),
            "--output",
            str(page_result_path),
        ]
        process = subprocess.Popen(
            command,
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(process)
            stdout, stderr = process.communicate()
            result = {
                "status": "timeout",
                "file": source.name,
                "page_number": page_number,
                "elapsed_seconds": float(timeout_seconds),
                "acceptance_passed": False,
                "error_message": f"单页超过{timeout_seconds}秒，已停止并继续下一页。",
            }
            _write_json(page_result_path, result)
        else:
            if page_result_path.is_file():
                result = json.loads(page_result_path.read_text(encoding="utf-8"))
            else:
                result = {
                    "status": "failed",
                    "file": source.name,
                    "page_number": page_number,
                    "acceptance_passed": False,
                    "error_message": "子进程没有生成页面结果。",
                }
        log_path = output_dir / "logs" / f"{position:02d}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text((stdout or "") + (stderr or ""), encoding="utf-8")
        results.append(result)
        _write_json(summary_path, _summarize(results, source_dir))
        print(
            f"[{position:02d}/{len(samples):02d}] {result['status']} "
            f"calls={result.get('ocr_calls', '-')} time={result.get('elapsed_seconds', '-')}s "
            f"{source.name} p{page_number}",
            flush=True,
        )

    summary = _summarize(results, source_dir)
    _write_json(summary_path, summary)
    print("BATCH_RESULT=" + json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if summary["acceptance_passed_count"] == len(results) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--page", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--timeout-seconds", type=int, default=120)
    parser.add_argument("--only-certificate-type")
    args = parser.parse_args()
    if args.worker:
        if args.source is None or args.page is None or args.output is None:
            parser.error("worker模式需要 --source、--page 和 --output")
        return _run_worker(args.source.resolve(), args.page, args.output.resolve())
    if args.plan is None or args.source_dir is None or args.output_dir is None:
        parser.error("批量模式需要 --plan、--source-dir 和 --output-dir")
    return _run_controller(
        args.plan.resolve(),
        args.source_dir.resolve(),
        args.output_dir.resolve(),
        args.timeout_seconds,
        args.only_certificate_type,
    )


if __name__ == "__main__":
    raise SystemExit(main())
