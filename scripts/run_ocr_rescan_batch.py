from __future__ import annotations

import argparse
import multiprocessing
import time
from pathlib import Path

from app.services.ocr_rescan_batch_service import (
    finalize_key_page_first_pass,
    load_ocr_rescan_plan,
    run_ocr_rescan_tasks,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="0.1.19 无文字页批量 OCR")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--evidence-db",
        type=Path,
        help="首轮纯OCR结束后，用冻结证据库生成关键页分流和二次纠偏清单。",
    )
    args = parser.parse_args()

    tasks = load_ocr_rescan_plan(args.plan.resolve(), source_root=args.source_root)
    started = time.perf_counter()
    results = run_ocr_rescan_tasks(
        list(tasks),
        output_dir=args.output_dir,
        max_workers=args.workers,
    )
    passed = sum(result.status == "passed" for result in results)
    if args.evidence_db is not None:
        routing, followups, routing_path, followup_path = (
            finalize_key_page_first_pass(
                database_path=args.evidence_db.resolve(),
                tasks=tasks,
                results=results,
                output_dir=args.output_dir.resolve(),
                source_root=args.source_root.resolve(),
            )
        )
        print(
            f"routed_pages={len(routing)} followup_pages={len(followups)} "
            f"routing={routing_path} followup_plan={followup_path}"
        )
    elapsed = time.perf_counter() - started
    print(
        f"pages={len(results)} passed={passed} failed={len(results) - passed} "
        f"elapsed_seconds={elapsed:.2f}"
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
