from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.ocr_manual_label_service import validate_manual_labels


def _write_labels(
    path: Path,
    assignments: list[dict[str, object]],
    *,
    certificate_instances: list[dict[str, object]] | None = None,
) -> None:
    assignments = [dict(assignment) for assignment in assignments]
    for assignment in assignments:
        assignment.setdefault(
            "certificate_instance_id",
            f"{assignment['certificate_type']}-1",
        )
    if certificate_instances is None:
        certificate_instances = [
            {
                "certificate_instance_id": "business_license-1",
                "certificate_type": "business_license",
                "expected_fields": {
                    "company_name": "测试公司",
                    "unified_social_credit_code": "91440000TEST000001",
                    "issue_date": None,
                    "expiry_date": "长期",
                },
                "expected_company_roles": {"holder": "测试公司"},
                "should_remain_pending": False,
            },
            {
                "certificate_instance_id": "inspection_report-1",
                "certificate_type": "inspection_report",
                "expected_fields": {
                    "report_number": "REPORT-001",
                    "sample_name": "测试样品",
                    "issue_date": "2026-07-26",
                    "expiry_date": None,
                },
                "expected_company_roles": {"entrusting_unit": "测试公司"},
                "should_remain_pending": False,
            },
        ]
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "groups": {
                    "problem_analysis": {
                        "samples": [
                            {
                                "sample_id": "SAMPLE-1",
                                "sha256": "a" * 64,
                                "pdf_page_count": 3,
                                "ground_truth_status": "reviewed",
                                "page_or_region_assignments": assignments,
                                "certificate_instances": certificate_instances,
                                "expected_certificate_types": [
                                    "business_license",
                                    "inspection_report",
                                ],
                                "expected_fields": {},
                                "expected_company_roles": {},
                                "should_remain_unclassified": False,
                                "review_notes": "逐页目视确认",
                                "reviewed_by": "Codex",
                                "reviewed_at": "2026-07-26T09:00:00+08:00",
                            }
                        ]
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_validate_manual_labels_counts_page_ranges_reviewed_without_calling_them_complete(
    tmp_path: Path,
) -> None:
    labels = tmp_path / "labels.json"
    _write_labels(
        labels,
        [
            {
                "page_start": 1,
                "page_end": 1,
                "certificate_type": "business_license",
                "document_part": "complete",
            },
            {
                "page_start": 2,
                "page_end": 3,
                "certificate_type": "inspection_report",
                "document_part": "complete",
            },
        ],
    )
    payload = json.loads(labels.read_text(encoding="utf-8"))
    payload["groups"]["problem_analysis"]["samples"][0]["ground_truth_status"] = (
        "page_ranges_reviewed"
    )
    labels.write_text(json.dumps(payload), encoding="utf-8")

    summary = validate_manual_labels(labels)

    assert summary.assigned_samples == 1
    assert summary.assigned_pages == 3
    assert summary.reviewed_samples == 0


def test_validate_manual_labels_accepts_complete_non_overlapping_page_ranges(
    tmp_path: Path,
) -> None:
    labels = tmp_path / "labels.json"
    _write_labels(
        labels,
        [
            {
                "page_start": 1,
                "page_end": 1,
                "certificate_type": "business_license",
                "document_part": "complete",
                "certificate_instance_id": "business_license-1",
            },
            {
                "page_start": 2,
                "page_end": 3,
                "certificate_type": "inspection_report",
                "document_part": "complete",
                "certificate_instance_id": "inspection_report-1",
            },
        ],
    )

    summary = validate_manual_labels(labels)

    assert summary.reviewed_samples == 1
    assert summary.reviewed_pages == 3
    assert summary.certificate_types == ("business_license", "inspection_report")


def test_reviewed_labels_require_separate_truth_for_each_certificate_instance(
    tmp_path: Path,
) -> None:
    labels = tmp_path / "labels.json"
    _write_labels(
        labels,
        [
            {
                "page_start": 1,
                "page_end": 1,
                "certificate_type": "business_license",
                "document_part": "complete_1",
                "certificate_instance_id": "business_license-1",
            },
            {
                "page_start": 2,
                "page_end": 2,
                "certificate_type": "business_license",
                "document_part": "complete_2",
                "certificate_instance_id": "business_license-2",
            },
            {
                "page_start": 3,
                "page_end": 3,
                "certificate_type": "inspection_report",
                "document_part": "complete",
                "certificate_instance_id": "inspection_report-1",
            },
        ],
        certificate_instances=[
            {
                "certificate_instance_id": "business_license-1",
                "certificate_type": "business_license",
                "expected_fields": {},
                "expected_company_roles": {},
                "should_remain_pending": False,
            },
            {
                "certificate_instance_id": "inspection_report-1",
                "certificate_type": "inspection_report",
                "expected_fields": {},
                "expected_company_roles": {},
                "should_remain_pending": False,
            },
        ],
    )

    with pytest.raises(ValueError, match="business_license-2.*缺少证件真值"):
        validate_manual_labels(labels)


@pytest.mark.parametrize(
    ("assignments", "message"),
    [
        (
            [
                {
                    "page_start": 1,
                    "page_end": 2,
                    "certificate_type": "business_license",
                    "document_part": "complete",
                },
                {
                    "page_start": 2,
                    "page_end": 3,
                    "certificate_type": "inspection_report",
                    "document_part": "complete",
                },
            ],
            "页码重复",
        ),
        (
            [
                {
                    "page_start": 1,
                    "page_end": 1,
                    "certificate_type": "business_license",
                    "document_part": "complete",
                }
            ],
            "未覆盖页码",
        ),
    ],
)
def test_validate_manual_labels_rejects_invalid_reviewed_page_coverage(
    tmp_path: Path, assignments: list[dict[str, object]], message: str
) -> None:
    labels = tmp_path / "labels.json"
    _write_labels(labels, assignments)

    with pytest.raises(ValueError, match=message):
        validate_manual_labels(labels)
