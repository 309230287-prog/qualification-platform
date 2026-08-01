from __future__ import annotations

import json
from pathlib import Path

from scripts.run_monitor_acceptance_gate import run_monitor_acceptance_gate


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_acceptance_gate_locks_default_thresholds_when_reports_pass(tmp_path: Path) -> None:
    acceptance_path = _write_json(
        tmp_path / "acceptance.json",
        {
            "group": "regression",
            "all_passed": True,
            "total_samples": 20,
            "passed_samples": 20,
            "failed_samples": 0,
        },
    )
    replay_path = _write_json(
        tmp_path / "replay.json",
        {
            "quality_metrics": {
                "classification_accuracy": 0.98,
                "subtype_exact_accuracy": 0.96,
                "automatic_coverage_rate": 0.97,
                "pending_rate": 0.03,
                "page_excel_consistency_rate": 1.0,
                "date_rule_accuracy": 1.0,
                "false_auto_release_count": 2,
                "truth_page_count": 80,
            }
        },
    )

    result = run_monitor_acceptance_gate(
        acceptance_report_path=acceptance_path,
        replay_report_path=replay_path,
        output_path=tmp_path / "gate.json",
    )

    assert result["decision"] == "pass"
    assert result["failed_checks"] == []
    assert result["measured"]["sample_pass_rate"] == 1.0
    assert result["measured"]["system_error_pending_rate"] == 0.025
    assert result["measured"]["page_excel_consistency_rate"] == 1.0
    assert result["measured"]["date_rule_accuracy"] == 1.0
    assert result["thresholds"]["classification_accuracy_min"] == 0.95
    assert result["thresholds"]["system_error_pending_rate_max"] == 0.1
    assert result["thresholds"]["page_excel_consistency_rate_min"] == 1.0
    assert result["thresholds"]["date_rule_accuracy_min"] == 1.0


def test_acceptance_gate_reports_failed_checks_when_thresholds_not_met(tmp_path: Path) -> None:
    acceptance_path = _write_json(
        tmp_path / "acceptance.json",
        {
            "group": "regression",
            "all_passed": False,
            "total_samples": 20,
            "passed_samples": 18,
            "failed_samples": 2,
        },
    )
    replay_path = _write_json(
        tmp_path / "replay.json",
        {
            "quality_metrics": {
                "classification_accuracy": 0.92,
                "subtype_exact_accuracy": 0.91,
                "automatic_coverage_rate": 0.90,
                "pending_rate": 0.10,
                "page_excel_consistency_rate": 0.95,
                "date_rule_accuracy": 0.97,
                "false_auto_release_count": 12,
                "truth_page_count": 80,
            }
        },
    )

    result = run_monitor_acceptance_gate(
        acceptance_report_path=acceptance_path,
        replay_report_path=replay_path,
        output_path=tmp_path / "gate.json",
    )

    assert result["decision"] == "fail"
    assert "sample_pass_rate" in result["failed_checks"]
    assert "classification_accuracy" in result["failed_checks"]
    assert "page_excel_consistency_rate" in result["failed_checks"]
    assert "date_rule_accuracy" in result["failed_checks"]
    assert "system_error_pending_rate" in result["failed_checks"]
