from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.services.monitor_acceptance_manifest import load_acceptance_manifest
from app.services.monitor_acceptance_service import evaluate_acceptance_manifest
from app.services.unified_ledger_service import UnifiedLedger


def run_monitor_acceptance(
    *,
    ledger_path: Path,
    manifest_path: Path,
    output_path: Path,
    source_root: Path | None = None,
) -> dict[str, object]:
    ledger_file = Path(ledger_path).resolve()
    manifest_file = Path(manifest_path).resolve()
    if not ledger_file.is_file():
        raise FileNotFoundError(f"监控台账不存在：{ledger_file}")
    if not manifest_file.is_file():
        raise FileNotFoundError(f"验收样本清单不存在：{manifest_file}")

    manifest = load_acceptance_manifest(manifest_file)
    report = evaluate_acceptance_manifest(
        UnifiedLedger(ledger_file),
        manifest,
        source_root=None if source_root is None else Path(source_root).resolve(),
    )
    payload: dict[str, object] = {
        "group": report.group,
        "frozen_at": report.frozen_at,
        "ledger_path": str(ledger_file),
        "manifest_path": str(manifest_file),
        "source_root": None if source_root is None else str(Path(source_root).resolve()),
        "total_samples": report.total_samples,
        "passed_samples": report.passed_samples,
        "failed_samples": report.failed_samples,
        "all_passed": report.failed_samples == 0,
        "results": [
            {
                "sample_id": item.sample_id,
                "relative_path": item.relative_path,
                "passed": item.passed,
                "product_id": item.product_id,
                "mismatches": list(item.mismatches),
            }
            for item in report.results
        ],
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 0.1.21 监控代表样本验收")
    parser.add_argument("--ledger", type=Path, required=True, help="统一台账 SQLite 路径")
    parser.add_argument("--manifest", type=Path, required=True, help="验收样本清单 JSON")
    parser.add_argument("--output", type=Path, required=True, help="验收报告 JSON 输出路径")
    parser.add_argument(
        "--source-root",
        type=Path,
        default=None,
        help="可选：验收源文件根目录，用于复算样本 PDF SHA256",
    )
    args = parser.parse_args()
    payload = run_monitor_acceptance(
        ledger_path=args.ledger,
        manifest_path=args.manifest,
        output_path=args.output,
        source_root=args.source_root,
    )
    print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
