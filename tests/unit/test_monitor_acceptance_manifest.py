from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.monitor_acceptance_manifest import (
    ACCEPTANCE_GROUPS,
    load_acceptance_manifest,
)


def _write_manifest(path: Path, *, group: str = "problem_analysis") -> None:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "group": group,
                "frozen_at": "2026-07-22T10:00:00+08:00",
                "samples": [
                    {
                        "sample_id": "SAMPLE-001",
                        "relative_path": "合并完成/20260722/001白菜.pdf",
                        "sha256": "a" * 64,
                        "expected_certificate_types": [
                            "business_license",
                            "inspection_report",
                        ],
                        "expected_fields": {
                            "inspection_report.expiry_date": "2027-07-01"
                        },
                        "expected_statuses": {
                            "inspection_report.review_status": "auto_approved"
                        },
                        "notes": "仅保存验收结论，不保存证件正文。",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_manifest_loader_accepts_privacy_safe_sample_records(tmp_path: Path) -> None:
    path = tmp_path / "problem-analysis.json"
    _write_manifest(path)

    manifest = load_acceptance_manifest(path)

    assert manifest.group == "problem_analysis"
    assert manifest.samples[0].sample_id == "SAMPLE-001"
    assert manifest.samples[0].sha256 == "a" * 64
    assert "inspection_report" in manifest.samples[0].expected_certificate_types


@pytest.mark.parametrize("group", sorted(ACCEPTANCE_GROUPS))
def test_all_three_acceptance_groups_are_supported(tmp_path: Path, group: str) -> None:
    path = tmp_path / f"{group}.json"
    _write_manifest(path, group=group)

    assert load_acceptance_manifest(path).group == group


def test_manifest_rejects_absolute_paths_and_invalid_hashes(tmp_path: Path) -> None:
    path = tmp_path / "invalid.json"
    _write_manifest(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["samples"][0]["relative_path"] = r"D:\\客户资料\\白菜.pdf"
    payload["samples"][0]["sha256"] = "not-a-hash"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="relative_path"):
        load_acceptance_manifest(path)


def test_manifest_rejects_duplicate_sample_ids(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    _write_manifest(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["samples"].append(dict(payload["samples"][0]))
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="sample_id"):
        load_acceptance_manifest(path)