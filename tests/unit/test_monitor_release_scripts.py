from __future__ import annotations

import json
from pathlib import Path

from scripts.verify_monitor_release_candidate import build_monitor_release_candidate_report
from scripts.write_monitor_release_record import write_monitor_release_record


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_release_candidate_report_requires_gate_and_migration_to_pass(tmp_path: Path) -> None:
    manifest_path = _write_json(
        tmp_path / "manifest.json",
        {
            "application": "资质整理平台",
            "version": "0.1.21",
            "installer": {"file_name": "setup.exe", "size": 1, "sha256": "a" * 64},
            "bundle": {
                "directory_name": "QualificationPlatform",
                "file_count": 10,
                "total_size": 1024,
            },
            "verification": "passed",
        },
    )
    gate_path = _write_json(
        tmp_path / "gate.json",
        {"decision": "pass", "failed_checks": [], "measured": {"sample_pass_rate": 1.0}},
    )
    migration_path = _write_json(
        tmp_path / "migration.json",
        {"status": "completed", "destination": {"database_schema_version": 13}},
    )

    result = build_monitor_release_candidate_report(
        release_manifest_path=manifest_path,
        acceptance_gate_path=gate_path,
        migration_report_path=migration_path,
        output_path=tmp_path / "candidate-report.json",
    )

    assert result["ready_for_user_confirmation"] is True
    assert result["failed_checks"] == []
    assert result["candidate_sha256"] == "a" * 64


def test_write_monitor_release_record_captures_engine_switch_and_hashes(tmp_path: Path) -> None:
    candidate_report_path = _write_json(
        tmp_path / "candidate-report.json",
        {
            "ready_for_user_confirmation": True,
            "candidate_sha256": "b" * 64,
            "release_manifest": {"version": "0.1.21"},
        },
    )
    legacy_db = tmp_path / "legacy.sqlite3"
    legacy_db.write_bytes(b"legacy")
    v2_db = tmp_path / "v2.sqlite3"
    v2_db.write_bytes(b"v2")
    model_manifest = tmp_path / "model-manifest.json"
    model_manifest.write_text('{"engine":"RapidOCR"}', encoding="utf-8")

    result = write_monitor_release_record(
        release_candidate_report_path=candidate_report_path,
        output_path=tmp_path / "release-record.json",
        previous_mode="legacy",
        current_mode="v2",
        rollback_verified=True,
        legacy_database_path=legacy_db,
        v2_database_path=v2_db,
        model_manifest_path=model_manifest,
        operator="codex",
    )

    assert result["monitor_engine"]["previous"] == "legacy"
    assert result["monitor_engine"]["current"] == "v2"
    assert result["rollback_verified"] is True
    assert result["candidate_sha256"] == "b" * 64
    assert result["artifacts"]["legacy_database"]["sha256"]
    assert result["artifacts"]["v2_database"]["sha256"]
    assert result["artifacts"]["model_manifest"]["sha256"]
