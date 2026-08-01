from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.services.monitor_date_rule_service import (
    MonitorPageText,
    MonitorTextEvidence,
    classify_page_text,
    extract_certificate_company_candidates,
    extract_certificate_date_candidates,
    extract_certificate_special_field_candidates,
    segment_document_certificates,
)
from app.services.ocr_evidence_replay_service import (
    OcrEvidence,
    ReadOnlyOcrEvidenceRepository,
)

_CERTIFICATE_TYPE_NAMES = {
    "business_license": "营业执照",
    "food_production_license": "食品生产许可证",
    "small_workshop_registration": "食品生产加工小作坊登记证",
    "food_business_license": "食品经营许可证",
    "animal_epidemic_prevention_certificate": "动物防疫条件合格证",
    "halal_food_certificate": "清真食品生产经营证明",
    "salt_designated_production_certificate": "食盐定点生产企业证书",
    "inspection_report": "检测报告",
    "authorization": "授权书",
    "unknown_document": "待确认",
    "unsupported_document": "其他资料",
}

_CERTIFICATE_SLOT_FAMILIES = {
    "营业执照": "business_license",
    "检测报告": "inspection_report",
    "食品生产许可证": "qualification",
    "食品生产加工小作坊登记证": "qualification",
    "食品经营许可证": "qualification",
    "动物防疫条件合格证": "qualification",
    "清真食品生产经营证明": "qualification",
    "食盐定点生产企业证书": "qualification",
    "HACCP体系认证证书": "qualification",
    "产品检验报告说明": "other_materials",
    "入境货物检验检疫证明": "other_materials",
    "授权书": "other_materials",
    "其他资料": "other_materials",
}

_DOCUMENT_PART_CERTIFICATE_TYPES = {
    "food_business_license": "食品经营许可证",
    "animal_epidemic_prevention_certificate": "动物防疫条件合格证",
    "halal_food_production_operation_license": "清真食品生产经营证明",
    "food_workshop_registration": "食品生产加工小作坊登记证",
    "haccp_certificate": "HACCP体系认证证书",
    "product_statement": "产品检验报告说明",
    "inspection_report_statement": "产品检验报告说明",
    "import_inspection_and_quarantine": "入境货物检验检疫证明",
    "import_inspection_and_quarantine_certificate": "入境货物检验检疫证明",
}


@dataclass(frozen=True)
class MonitorRuleReplayResult:
    run_directory: Path
    manifest_path: Path
    candidate_results_path: Path
    comparison_report_path: Path


def run_monitor_rule_replay(
    *,
    source_database: Path,
    output_root: Path,
    rule_version: str,
    run_id: str,
    created_at: str | None = None,
    truth_path: Path | None = None,
) -> MonitorRuleReplayResult:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        raise ValueError(f"回放运行编号不合法：{run_id!r}")
    started_at = time.perf_counter()
    source = Path(source_database).resolve()
    output = Path(output_root).resolve()
    run_directory = output / run_id
    if run_directory.exists():
        raise FileExistsError(f"回放运行目录已存在：{run_directory}")
    if not source.is_file():
        raise FileNotFoundError(f"回放源数据库不存在：{source}")

    source_sha256_before = _sha256(source)
    dataset = ReadOnlyOcrEvidenceRepository(source).load_dataset()
    old_assignments = _load_old_assignments(source)
    replay_created_at = created_at or datetime.now().astimezone().isoformat(timespec="seconds")
    effective_today = datetime.fromisoformat(replay_created_at).date()
    documents, page_records = _replay_documents(
        dataset.pages,
        old_assignments,
        effective_today=effective_today,
    )
    truth_metrics: dict[str, Any] | None = None
    truth_errors: list[dict[str, Any]] = []
    subtype_disagreements: list[dict[str, Any]] = []
    if truth_path is not None:
        truth_metrics, truth_errors, subtype_disagreements = _evaluate_page_truth(
            source,
            Path(truth_path).resolve(),
            page_records,
        )
    source_sha256_after = _sha256(source)
    if source_sha256_after != source_sha256_before:
        raise RuntimeError("回放期间源数据库发生变化，候选结果已拒绝生成。")
    comparison_report = _build_comparison_report(
        page_records,
        documents,
        elapsed_ms=(time.perf_counter() - started_at) * 1000,
        truth_metrics=truth_metrics,
        truth_errors=truth_errors,
        subtype_disagreements=subtype_disagreements,
    )

    output.mkdir(parents=True, exist_ok=True)
    staging_directory = output / f".{run_id}.{uuid4().hex}.tmp"
    staging_directory.mkdir()
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "rule_version": rule_version,
        "created_at": replay_created_at,
        "source_database": str(source),
        "source_sha256_before": source_sha256_before,
        "source_sha256_after": source_sha256_after,
        "ocr_invocations": 0,
        "evidence_row_count": dataset.evidence_row_count,
        "unique_page_count": dataset.unique_page_count,
        "source_counts": dataset.source_counts,
        "truth_path": None if truth_path is None else str(Path(truth_path).resolve()),
        "truth_sha256": (
            None if truth_path is None else _sha256(Path(truth_path).resolve())
        ),
    }
    candidate_results = {
        "schema_version": 1,
        "run_id": run_id,
        "rule_version": rule_version,
        "documents": documents,
    }
    staging_manifest = staging_directory / "manifest.json"
    staging_candidates = staging_directory / "candidate-results.json"
    staging_report = staging_directory / "comparison-report.json"
    try:
        _write_json(staging_manifest, manifest)
        _write_json(staging_candidates, candidate_results)
        _write_json(staging_report, comparison_report)
        staging_directory.replace(run_directory)
    except Exception:
        shutil.rmtree(staging_directory, ignore_errors=True)
        raise
    manifest_path = run_directory / staging_manifest.name
    candidate_results_path = run_directory / staging_candidates.name
    comparison_report_path = run_directory / staging_report.name
    return MonitorRuleReplayResult(
        run_directory=run_directory,
        manifest_path=manifest_path,
        candidate_results_path=candidate_results_path,
        comparison_report_path=comparison_report_path,
    )


def _replay_documents(
    pages: tuple[Any, ...],
    old_assignments: dict[tuple[str, int], str],
    *,
    effective_today: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_document: dict[str, list[Any]] = {}
    for page in pages:
        by_document.setdefault(page.document_version_id, []).append(page)

    documents: list[dict[str, Any]] = []
    page_records: list[dict[str, Any]] = []
    for document_version_id in sorted(by_document):
        source_pages = sorted(by_document[document_version_id], key=lambda item: item.page_number)
        monitor_pages: list[MonitorPageText] = []
        for page in source_pages:
            monitor_page, page_record = _build_monitor_page(
                page,
                old_assignments,
                effective_today=effective_today,
            )
            monitor_pages.append(monitor_page)
            page_records.append(page_record)

        sections = segment_document_certificates(monitor_pages)
        certificate_results: list[dict[str, Any]] = []
        for section in sections:
            page_numbers = [page.page_number for page in section.pages]
            section_conflict = any(
                item["page_number"] in page_numbers and item["status"] == "source_conflict"
                for item in page_records
                if item["document_version_id"] == document_version_id
            )
            certificate_type = (
                "待确认" if section_conflict else section.certificate_type
            )
            fields = []
            if certificate_type != "待确认":
                fields.extend(
                    _field_to_dict(item)
                    for item in extract_certificate_company_candidates(
                        list(section.pages), certificate_type=certificate_type
                    )
                )
                fields.extend(
                    _field_to_dict(item)
                    for item in extract_certificate_special_field_candidates(
                        list(section.pages), certificate_type=certificate_type
                    )
                )
                fields.extend(
                    _field_to_dict(item)
                    for item in extract_certificate_date_candidates(
                        list(section.pages),
                        certificate_type=certificate_type,
                        today=effective_today,
                    )
                )
            certificate_results.append(
                {
                    "sequence": section.sequence,
                    "certificate_type": certificate_type,
                    "page_numbers": page_numbers,
                    "recognition_status": section.recognition_status,
                    "fields": fields,
                }
            )

        documents.append(
            {
                "document_version_id": document_version_id,
                "certificates": certificate_results,
                "pages": [
                    item
                    for item in page_records
                    if item["document_version_id"] == document_version_id
                ],
            }
        )
    return documents, page_records


def _build_monitor_page(
    page: Any,
    old_assignments: dict[tuple[str, int], str],
    *,
    effective_today: date,
) -> tuple[MonitorPageText, dict[str, Any]]:
    nonempty = [evidence for evidence in page.evidences if evidence.raw_text.strip()]
    source_types = {
        _display_certificate_type(classify_page_text(evidence.raw_text).certificate_type)
        for evidence in nonempty
    }
    source_types.discard("待确认")
    source_conflict = len(source_types) > 1
    if not source_conflict and len(source_types) == 1:
        source_conflict = _has_key_field_source_conflict(
            page,
            certificate_type=next(iter(source_types)),
            effective_today=effective_today,
        )
    best = _best_evidence(nonempty)
    text = "" if best is None else best.raw_text
    classification = classify_page_text(text)
    new_type = "待确认" if source_conflict else classification.certificate_type
    status = (
        "source_conflict"
        if source_conflict
        else "no_text"
        if not text.strip()
        else "automatic"
        if new_type != "待确认"
        else "pending"
    )
    old_type = old_assignments.get((page.document_version_id, page.page_number))
    record = {
        "document_version_id": page.document_version_id,
        "page_number": page.page_number,
        "status": status,
        "certificate_type": new_type,
        "confidence": classification.confidence,
        "score": classification.score,
        "old_certificate_type": old_type,
        "source_types": sorted(source_types),
    }
    return (
        MonitorPageText(
            page_number=page.page_number,
            text=text,
            source="replay",
            evidences=tuple(_to_monitor_evidence(item) for item in page.evidences),
        ),
        record,
    )


def _best_evidence(evidences: list[OcrEvidence]) -> OcrEvidence | None:
    if not evidences:
        return None
    return max(
        evidences,
        key=lambda item: (
            item.has_layout,
            item.confidence if item.confidence is not None else -1.0,
            len(item.raw_text),
        ),
    )


def _to_monitor_evidence(evidence: OcrEvidence) -> MonitorTextEvidence:
    return MonitorTextEvidence(
        source_type=evidence.source_type,
        raw_text=evidence.raw_text,
        source_version=evidence.source_version,
        preprocessing_profile=evidence.preprocessing_profile,
        confidence=evidence.confidence,
        layout_json=evidence.layout_json,
    )


def _has_key_field_source_conflict(
    page: Any,
    *,
    certificate_type: str,
    effective_today: date,
) -> bool:
    values_by_field: dict[tuple[str, str], dict[str, set[str]]] = {}
    nonempty = [evidence for evidence in page.evidences if evidence.raw_text.strip()]
    for evidence in nonempty:
        source_page = MonitorPageText(
            page_number=page.page_number,
            text=evidence.raw_text,
            source=evidence.source_type,
            evidences=(_to_monitor_evidence(evidence),),
        )
        candidates = (
            *extract_certificate_company_candidates(
                [source_page], certificate_type=certificate_type
            ),
            *extract_certificate_special_field_candidates(
                [source_page], certificate_type=certificate_type
            ),
            *extract_certificate_date_candidates(
                [source_page],
                certificate_type=certificate_type,
                today=effective_today,
            ),
        )
        for candidate in candidates:
            role = candidate.label if candidate.field_type == "company_name" else ""
            key = (candidate.field_type, role)
            values_by_field.setdefault(key, {}).setdefault(
                evidence.extraction_id,
                set(),
            ).add(candidate.normalized_value)

    for values_by_source in values_by_field.values():
        if len(values_by_source) < 2:
            continue
        values = {
            value
            for source_values in values_by_source.values()
            for value in source_values
        }
        if len(values) > 1:
            return True
    return False


def _load_old_assignments(source: Path) -> dict[tuple[str, int], str]:
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        required = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {
            "certificate_instances",
            "certificate_page_segments",
        } <= required:
            return {}
        rows = connection.execute(
            """SELECT c.document_version_id, s.page_number, c.certificate_type
               FROM certificate_instances c
               JOIN certificate_page_segments s ON s.certificate_id=c.certificate_id"""
        ).fetchall()
    return {
        (str(row["document_version_id"]), int(row["page_number"])):
        _display_certificate_type(str(row["certificate_type"]))
        for row in rows
    }


def _display_certificate_type(value: str) -> str:
    return _CERTIFICATE_TYPE_NAMES.get(value, value)


def _field_to_dict(candidate: Any) -> dict[str, Any]:
    return {
        "field_type": candidate.field_type,
        "label": candidate.label,
        "raw_value": candidate.raw_value,
        "normalized_value": candidate.normalized_value,
        "page_number": candidate.page_number,
        "evidence_text": candidate.evidence_text,
        "source_type": candidate.source_type,
        "decision_status": candidate.decision_status,
        "rejection_reason": candidate.rejection_reason,
    }


def _build_comparison_report(
    page_records: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    *,
    elapsed_ms: float,
    truth_metrics: dict[str, Any] | None,
    truth_errors: list[dict[str, Any]],
    subtype_disagreements: list[dict[str, Any]],
) -> dict[str, Any]:
    automatic = [item for item in page_records if item["status"] == "automatic"]
    pending = [
        item
        for item in page_records
        if item["status"] in {"pending", "no_text", "source_conflict"}
    ]
    source_conflict = [item for item in page_records if item["status"] == "source_conflict"]
    no_text = [item for item in page_records if item["status"] == "no_text"]
    unchanged = [
        item
        for item in automatic
        if item["old_certificate_type"]
        and item["old_certificate_type"] == item["certificate_type"]
    ]
    newly_classified = [
        item
        for item in automatic
        if not item["old_certificate_type"]
        or item["old_certificate_type"] in {"待确认", "其他资料"}
    ]
    changed = [
        item
        for item in automatic
        if item["old_certificate_type"]
        and item["old_certificate_type"] not in {"待确认", "其他资料"}
        and item["old_certificate_type"] != item["certificate_type"]
    ]
    estimated_rescan_pages = [
        {
            "document_version_id": item["document_version_id"],
            "page_number": item["page_number"],
            "reason": "no_text",
        }
        for item in no_text
    ]
    total_pages = len(page_records)
    automatic_coverage_rate = len(automatic) / total_pages if total_pages else 0.0
    pending_rate = len(pending) / total_pages if total_pages else 0.0
    truth_error_breakdown = dict(
        sorted(
            Counter(
                f"{item['expected_type']} -> {item['predicted_type']}"
                for item in truth_errors
            ).items()
        )
    )
    subtype_disagreement_breakdown = dict(
        sorted(
            Counter(
                f"{item['expected_type']} -> {item['predicted_type']}"
                for item in subtype_disagreements
            ).items()
        )
    )
    return {
        "schema_version": 1,
        "page_counts": {
            "total": len(page_records),
            "automatic": len(automatic),
            "pending": len(pending),
            "source_conflict": len(source_conflict),
            "no_text": len(no_text),
        },
        "comparison_counts": {
            "unchanged": len(unchanged),
            "changed": len(changed),
            "newly_classified": len(newly_classified),
            "unresolved": len(pending),
        },
        "quality_metrics": truth_metrics
        or {
            "classification_accuracy": None,
            "subtype_exact_accuracy": None,
            "automatic_coverage_rate": round(automatic_coverage_rate, 6),
            "pending_rate": round(pending_rate, 6),
            "false_auto_release_count": None,
            "subtype_disagreement_count": None,
            "evaluation_status": "truth_required",
        },
        "truth_error_breakdown": truth_error_breakdown,
        "truth_errors": truth_errors,
        "subtype_disagreement_breakdown": subtype_disagreement_breakdown,
        "subtype_disagreements": subtype_disagreements,
        "estimated_rescan_pages": estimated_rescan_pages,
        "estimated_rescan_page_count": len(estimated_rescan_pages),
        "performance": {"elapsed_ms": round(elapsed_ms, 3)},
        "documents": len(documents),
    }


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _evaluate_page_truth(
    source: Path,
    truth_path: Path,
    page_records: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    if not truth_path.is_file():
        raise FileNotFoundError(f"人工真值文件不存在：{truth_path}")
    truth = json.loads(truth_path.read_text(encoding="utf-8"))
    groups = truth.get("groups")
    if not isinstance(groups, dict):
        raise ValueError("人工真值文件缺少 groups。")

    document_paths = _load_document_paths(source)
    truth_by_page: dict[tuple[str, int], set[str]] = {}
    unmatched_truth_samples = 0
    for group in groups.values():
        if not isinstance(group, dict) or not isinstance(group.get("samples"), list):
            continue
        for sample in group["samples"]:
            if not isinstance(sample, dict):
                continue
            relative_path = _normalized_path(str(sample.get("relative_path") or ""))
            matching_versions = [
                version_id
                for version_id, file_path in document_paths.items()
                if relative_path and file_path.endswith(relative_path)
            ]
            if len(matching_versions) != 1:
                unmatched_truth_samples += 1
                continue
            document_version_id = matching_versions[0]
            assignments = sample.get("page_or_region_assignments")
            if not isinstance(assignments, list):
                continue
            for assignment in assignments:
                if not isinstance(assignment, dict):
                    continue
                certificate_type = _refine_truth_certificate_type(
                    str(assignment.get("certificate_type") or "待确认"),
                    str(assignment.get("document_part") or ""),
                )
                try:
                    page_start = int(assignment["page_start"])
                    page_end = int(assignment["page_end"])
                except (KeyError, TypeError, ValueError):
                    continue
                for page_number in range(page_start, page_end + 1):
                    truth_by_page.setdefault(
                        (document_version_id, page_number),
                        set(),
                    ).add(certificate_type)

    region_excluded_pages = sum(len(types) > 1 for types in truth_by_page.values())
    evaluable_truth = {
        key: next(iter(types))
        for key, types in truth_by_page.items()
        if len(types) == 1
    }
    records_by_page = {
        (str(item["document_version_id"]), int(item["page_number"])): item
        for item in page_records
    }
    automatic_truth_pages = 0
    correct_automatic_pages = 0
    exact_subtype_pages = 0
    pending_truth_pages = 0
    truth_errors: list[dict[str, Any]] = []
    subtype_disagreements: list[dict[str, Any]] = []
    for key, expected_type in evaluable_truth.items():
        record = records_by_page.get(key)
        if record is None or record["status"] != "automatic":
            pending_truth_pages += 1
            continue
        automatic_truth_pages += 1
        predicted_type = str(record["certificate_type"])
        expected_family = _certificate_slot_family(expected_type)
        predicted_family = _certificate_slot_family(predicted_type)
        if predicted_family == expected_family:
            correct_automatic_pages += 1
            if predicted_type == expected_type:
                exact_subtype_pages += 1
            else:
                subtype_disagreements.append(
                    {
                        "document_version_id": key[0],
                        "page_number": key[1],
                        "expected_type": expected_type,
                        "predicted_type": predicted_type,
                        "slot_family": expected_family,
                        "score": record["score"],
                    }
                )
        else:
            truth_errors.append(
                {
                    "document_version_id": key[0],
                    "page_number": key[1],
                    "expected_type": expected_type,
                    "predicted_type": predicted_type,
                    "expected_slot_family": expected_family,
                    "predicted_slot_family": predicted_family,
                    "score": record["score"],
                }
            )

    truth_page_count = len(evaluable_truth)
    classification_accuracy = (
        round(correct_automatic_pages / automatic_truth_pages, 6)
        if automatic_truth_pages
        else None
    )
    subtype_exact_accuracy = (
        round(exact_subtype_pages / automatic_truth_pages, 6)
        if automatic_truth_pages
        else None
    )
    return (
        {
            "classification_accuracy": classification_accuracy,
            "subtype_exact_accuracy": subtype_exact_accuracy,
            "automatic_coverage_rate": round(
                automatic_truth_pages / truth_page_count if truth_page_count else 0.0,
                6,
            ),
            "pending_rate": round(
                pending_truth_pages / truth_page_count if truth_page_count else 0.0,
                6,
            ),
            "false_auto_release_count": len(truth_errors),
            "subtype_disagreement_count": len(subtype_disagreements),
            "evaluation_status": "evaluated",
            "truth_page_count": truth_page_count,
            "automatic_truth_pages": automatic_truth_pages,
            "correct_automatic_pages": correct_automatic_pages,
            "pending_truth_pages": pending_truth_pages,
            "region_excluded_pages": region_excluded_pages,
            "unmatched_truth_samples": unmatched_truth_samples,
        },
        truth_errors,
        subtype_disagreements,
    )


def _refine_truth_certificate_type(coarse_type: str, document_part: str) -> str:
    normalized_part = document_part.strip().casefold()
    normalized_part = re.sub(r"_\d+$", "", normalized_part)
    refined_type = _DOCUMENT_PART_CERTIFICATE_TYPES.get(normalized_part)
    if refined_type is not None:
        return refined_type
    return _display_certificate_type(coarse_type)


def _certificate_slot_family(certificate_type: str) -> str:
    return _CERTIFICATE_SLOT_FAMILIES.get(certificate_type, certificate_type)


def _load_document_paths(source: Path) -> dict[str, str]:
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {"documents", "document_versions"} <= tables:
            return {}
        rows = connection.execute(
            """SELECT v.document_version_id, d.file_path
               FROM document_versions v
               JOIN documents d ON d.document_id=v.document_id"""
        ).fetchall()
    return {
        str(document_version_id): _normalized_path(str(file_path))
        for document_version_id, file_path in rows
    }


def _normalized_path(value: str) -> str:
    return value.replace("\\", "/").strip().casefold()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
