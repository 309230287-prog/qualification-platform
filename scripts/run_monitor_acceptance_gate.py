from __future__ import annotations

import argparse
import json
from pathlib import Path

DEFAULT_THRESHOLDS = {
    "sample_pass_rate_min": 1.0,
    "classification_accuracy_min": 0.95,
    "subtype_exact_accuracy_min": 0.95,
    "page_excel_consistency_rate_min": 1.0,
    "date_rule_accuracy_min": 1.0,
    "system_error_pending_rate_max": 0.10,
}


def run_monitor_acceptance_gate(
    *,
    acceptance_report_path: Path,
    replay_report_path: Path,
    output_path: Path,
    thresholds: dict[str, float] | None = None,
) -> dict[str, object]:
    acceptance_payload = json.loads(Path(acceptance_report_path).read_text(encoding="utf-8"))
    replay_payload = json.loads(Path(replay_report_path).read_text(encoding="utf-8"))
    quality = dict(replay_payload.get("quality_metrics") or {})
    locked_thresholds = {**DEFAULT_THRESHOLDS, **(thresholds or {})}

    total_samples = int(acceptance_payload.get("total_samples") or 0)
    passed_samples = int(acceptance_payload.get("passed_samples") or 0)
    false_auto_release_count = int(quality.get("false_auto_release_count") or 0)
    truth_page_count = int(quality.get("truth_page_count") or 0)
    sample_pass_rate = round(passed_samples / total_samples, 6) if total_samples else 0.0
    system_error_pending_rate = (
        round(
            false_auto_release_count / truth_page_count,
            6,
        )
        if truth_page_count
        else 0.0
    )
    measured = {
        "sample_pass_rate": sample_pass_rate,
        "classification_accuracy": _float_or_none(quality.get("classification_accuracy")),
        "subtype_exact_accuracy": _float_or_none(quality.get("subtype_exact_accuracy")),
        "automatic_coverage_rate": _float_or_none(quality.get("automatic_coverage_rate")),
        "pending_rate": _float_or_none(quality.get("pending_rate")),
        "page_excel_consistency_rate": _float_or_none(quality.get("page_excel_consistency_rate")),
        "date_rule_accuracy": _float_or_none(quality.get("date_rule_accuracy")),
        "system_error_pending_rate": system_error_pending_rate,
    }

    failed_checks: list[str] = []
    if (
        not bool(acceptance_payload.get("all_passed"))
        or sample_pass_rate < locked_thresholds["sample_pass_rate_min"]
    ):
        failed_checks.append("sample_pass_rate")
    if (measured["classification_accuracy"] or 0.0) < locked_thresholds[
        "classification_accuracy_min"
    ]:
        failed_checks.append("classification_accuracy")
    if (measured["subtype_exact_accuracy"] or 0.0) < locked_thresholds[
        "subtype_exact_accuracy_min"
    ]:
        failed_checks.append("subtype_exact_accuracy")
    if (measured["page_excel_consistency_rate"] or 0.0) < locked_thresholds[
        "page_excel_consistency_rate_min"
    ]:
        failed_checks.append("page_excel_consistency_rate")
    if (measured["date_rule_accuracy"] or 0.0) < locked_thresholds["date_rule_accuracy_min"]:
        failed_checks.append("date_rule_accuracy")
    if system_error_pending_rate > locked_thresholds["system_error_pending_rate_max"]:
        failed_checks.append("system_error_pending_rate")

    payload: dict[str, object] = {
        "group": acceptance_payload.get("group"),
        "decision": "pass" if not failed_checks else "fail",
        "failed_checks": failed_checks,
        "thresholds": locked_thresholds,
        "measured": measured,
        "source_reports": {
            "acceptance_report": str(Path(acceptance_report_path).resolve()),
            "replay_report": str(Path(replay_report_path).resolve()),
        },
    }
    output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _float_or_none(value: object) -> float | None:
    return None if value is None else float(value)


def main() -> None:
    parser = argparse.ArgumentParser(description="锁定 0.1.21 监控代表样本验收阈值")
    parser.add_argument("--acceptance-report", type=Path, required=True)
    parser.add_argument("--replay-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run_monitor_acceptance_gate(
        acceptance_report_path=args.acceptance_report,
        replay_report_path=args.replay_report,
        output_path=args.output,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
