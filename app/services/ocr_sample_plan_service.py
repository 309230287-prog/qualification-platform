from __future__ import annotations

import hashlib
import json
import random
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_SC_PATTERN = re.compile(r"(?<![A-Z0-9])SC\s*[0-9A-Z]{8,}", re.IGNORECASE)


@dataclass(frozen=True)
class SampleCandidate:
    sample_id: str
    product_id: str
    document_version_id: str
    display_name: str
    relative_path: str
    sha256: str
    page_numbers: tuple[int, ...]
    source_types: tuple[str, ...]
    legacy_certificate_types: tuple[str, ...]
    selection_flags: tuple[str, ...]


@dataclass(frozen=True)
class OcrSamplePlanResult:
    output_directory: Path
    plan_path: Path
    labeling_template_path: Path
    holdout_seal_path: Path
    metrics_path: Path


def create_sample_plan(
    *,
    ledger_snapshot: Path,
    project_root: Path,
    output_directory: Path,
    baseline_id: str,
    problem_size: int,
    regression_size: int,
    holdout_size: int,
    seed: int = 119,
    created_at: str | None = None,
    baseline_manifest_path: Path | None = None,
) -> OcrSamplePlanResult:
    output = Path(output_directory).resolve()
    if output.exists():
        raise FileExistsError(f"样本目录已存在：{output}")
    requested = problem_size + regression_size + holdout_size
    if min(problem_size, regression_size, holdout_size) < 0:
        raise ValueError("样本数量不能为负数。")
    if baseline_manifest_path is not None:
        _verify_baseline_reference(Path(baseline_manifest_path), baseline_id)

    candidates = _load_candidates(Path(ledger_snapshot), Path(project_root))
    if len(candidates) < requested:
        raise ValueError(
            f"候选文档不足：需要 {requested} 份，实际只有 {len(candidates)} 份。"
        )

    selected = _allocate_priority_samples(
        candidates,
        capacities={
            "problem_analysis": problem_size,
            "regression": regression_size,
            "holdout": holdout_size,
        },
        seed=seed,
    )
    selected_ids = {
        item.sample_id for values in selected.values() for item in values
    }
    remaining = [item for item in candidates if item.sample_id not in selected_ids]

    holdout = selected["holdout"]
    holdout.extend(
        _stratified_select(
            remaining,
            holdout_size - len(holdout),
            seed=seed + 1,
        )
    )
    remaining = _without_selected(remaining, holdout)

    problem = selected["problem_analysis"]
    problem.extend(
        sorted(
            remaining,
            key=lambda item: (-_problem_score(item), _seeded_key(item.sample_id, seed + 2)),
        )[: problem_size - len(problem)]
    )
    remaining = _without_selected(remaining, problem)

    regression = selected["regression"]
    regression.extend(
        _stratified_select(
            remaining,
            regression_size - len(regression),
            seed=seed + 3,
        )
    )

    timestamp = created_at or datetime.now().astimezone().isoformat(timespec="seconds")
    groups = {
        "problem_analysis": {
            "purpose": "root_cause_analysis_only",
            "sealed": False,
            "samples": [_candidate_payload(item) for item in problem],
        },
        "regression": {
            "purpose": "repeatable_development_regression",
            "sealed": False,
            "samples": [_candidate_payload(item) for item in regression],
        },
        "holdout": {
            "purpose": "final_acceptance_only",
            "sealed": True,
            "samples": [_candidate_payload(item) for item in holdout],
        },
    }
    plan = {
        "schema_version": 1,
        "baseline_id": baseline_id,
        "created_at": timestamp,
        "seed": seed,
        "candidate_count": len(candidates),
        "groups": groups,
        "privacy": {
            "contains_ocr_raw_text": False,
            "contains_pdf_content": False,
            "storage_scope": "local_only",
        },
    }

    output.mkdir(parents=True, exist_ok=False)
    plan_path = output / "sample-plan.json"
    labeling_template_path = output / "manual-labeling-template.json"
    holdout_seal_path = output / "holdout-seal.json"
    metrics_path = output / "metrics-definition.json"
    _write_json(plan_path, plan)
    _write_json(
        labeling_template_path,
        {
            "problem_analysis": _label_group(problem, purpose="problem_analysis"),
            "regression": _label_group(regression, purpose="regression"),
        },
    )
    _write_json(
        holdout_seal_path,
        {
            "schema_version": 1,
            "baseline_id": baseline_id,
            "sealed_at": timestamp,
            "seed": seed,
            "sample_count": len(holdout),
            "samples": [_candidate_payload(item) for item in holdout],
            "rule": "Do not inspect labels or tune rules with this group before final acceptance.",
        },
    )
    _write_json(metrics_path, _metrics_definition())
    return OcrSamplePlanResult(
        output_directory=output,
        plan_path=plan_path,
        labeling_template_path=labeling_template_path,
        holdout_seal_path=holdout_seal_path,
        metrics_path=metrics_path,
    )


def _load_candidates(database: Path, project_root: Path) -> list[SampleCandidate]:
    with _read_only_connection(database) as connection:
        _verify_tables(connection)
        base_rows = connection.execute(
            """SELECT DISTINCT p.product_id, p.display_name,
                              dv.document_version_id, dv.sha256,
                              d.file_path, d.file_name
               FROM products p
               JOIN product_document_relations relation
                 ON relation.product_id=p.product_id
                AND relation.relation_type='merged_archive'
                AND relation.is_active=1
               JOIN document_versions dv
                 ON dv.document_version_id=relation.document_version_id
               JOIN documents d ON d.document_id=dv.document_id
               ORDER BY dv.document_version_id"""
        ).fetchall()
        certificate_types = _group_values(
            connection.execute(
                """SELECT document_version_id, certificate_type
                   FROM certificate_instances
                   ORDER BY document_version_id, certificate_type"""
            ).fetchall()
        )
        evidence_rows = connection.execute(
            """SELECT document_version_id, page_number, source_type, raw_text, layout_json
               FROM page_extractions
               ORDER BY document_version_id, page_number, source_type"""
        ).fetchall()
        segment_rows = connection.execute(
            """SELECT instance.document_version_id, segment.certificate_id,
                      segment.page_number
               FROM certificate_page_segments segment
               JOIN certificate_instances instance
                 ON instance.certificate_id=segment.certificate_id
               ORDER BY instance.document_version_id, segment.page_number"""
        ).fetchall()

    evidence_by_document: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in evidence_rows:
        evidence_by_document[str(row["document_version_id"])].append(row)
    segments_by_document: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in segment_rows:
        segments_by_document[str(row["document_version_id"])].append(row)

    candidates = []
    for row in base_rows:
        version_id = str(row["document_version_id"])
        evidences = evidence_by_document[version_id]
        if not evidences:
            continue
        types = tuple(certificate_types.get(version_id, ()))
        pages = tuple(sorted({int(item["page_number"]) for item in evidences}))
        sources = tuple(sorted({str(item["source_type"]) for item in evidences}))
        flags = _selection_flags(types, evidences, segments_by_document[version_id])
        file_path = Path(str(row["file_path"]))
        relative_path = _relative_path(file_path, project_root, fallback=str(row["file_name"]))
        candidates.append(
            SampleCandidate(
                sample_id="SAMPLE-" + hashlib.sha256(version_id.encode()).hexdigest()[:16],
                product_id=str(row["product_id"]),
                document_version_id=version_id,
                display_name=str(row["display_name"]),
                relative_path=relative_path,
                sha256=str(row["sha256"]),
                page_numbers=pages,
                source_types=sources,
                legacy_certificate_types=types,
                selection_flags=flags,
            )
        )
    return candidates


def _selection_flags(
    certificate_types: tuple[str, ...],
    evidences: list[sqlite3.Row],
    segments: list[sqlite3.Row],
) -> tuple[str, ...]:
    flags = {f"legacy_{value}" for value in certificate_types}
    pages = {int(item["page_number"]) for item in evidences}
    if len(pages) <= 5:
        flags.add("page_count_small")
    elif len(pages) <= 10:
        flags.add("page_count_medium")
    else:
        flags.add("page_count_large")
    if "unknown_document" in certificate_types and any(
        _SC_PATTERN.search(str(item["raw_text"])) for item in evidences
    ):
        flags.add("sc_signal_on_legacy_unknown")
    evidence_count_by_page: dict[int, int] = defaultdict(int)
    for item in evidences:
        evidence_count_by_page[int(item["page_number"])] += 1
    if any(count == 1 for count in evidence_count_by_page.values()):
        flags.add("single_source_page")
    if not any(item["layout_json"] for item in evidences):
        flags.add("no_layout_evidence")
    pages_by_certificate: dict[str, set[int]] = defaultdict(set)
    certificates_by_page: dict[int, set[str]] = defaultdict(set)
    for item in segments:
        certificate_id = str(item["certificate_id"])
        page_number = int(item["page_number"])
        pages_by_certificate[certificate_id].add(page_number)
        certificates_by_page[page_number].add(certificate_id)
    if any(len(value) > 1 for value in pages_by_certificate.values()):
        flags.add("multi_page_certificate")
    if any(len(value) > 1 for value in certificates_by_page.values()):
        flags.add("same_page_multiple_certificates")
    flags.add("visual_stamp_and_orientation_review_required")
    return tuple(sorted(flags))


def _stratified_select(
    candidates: list[SampleCandidate],
    size: int,
    *,
    seed: int,
) -> list[SampleCandidate]:
    if size == 0:
        return []
    groups: dict[str, list[SampleCandidate]] = defaultdict(list)
    for candidate in candidates:
        groups[_primary_stratum(candidate)].append(candidate)
    randomizer = random.Random(seed)
    for values in groups.values():
        randomizer.shuffle(values)
    keys = sorted(groups)
    randomizer.shuffle(keys)
    selected: list[SampleCandidate] = []
    while len(selected) < size:
        progressed = False
        for key in keys:
            if groups[key] and len(selected) < size:
                selected.append(groups[key].pop())
                progressed = True
        if not progressed:
            break
    return selected


def _allocate_priority_samples(
    candidates: list[SampleCandidate],
    *,
    capacities: dict[str, int],
    seed: int,
) -> dict[str, list[SampleCandidate]]:
    groups = {name: [] for name in capacities}
    assigned: set[str] = set()

    business = [
        item
        for item in candidates
        if "legacy_business_license" in item.selection_flags
    ]
    for item in sorted(business, key=lambda value: _seeded_key(value.sample_id, seed)):
        if len(groups["problem_analysis"]) < capacities["problem_analysis"]:
            groups["problem_analysis"].append(item)
            assigned.add(item.sample_id)

    priority_rules = (
        (
            "legacy_food_production_license",
            ("problem_analysis", "regression", "holdout"),
            seed + 10,
        ),
        (
            "sc_signal_on_legacy_unknown",
            ("holdout", "problem_analysis", "regression"),
            seed + 20,
        ),
    )
    for flag, rotation, rule_seed in priority_rules:
        values = [
            item
            for item in candidates
            if item.sample_id not in assigned and flag in item.selection_flags
        ]
        values.sort(key=lambda value: _seeded_key(value.sample_id, rule_seed))
        rotation_index = 0
        for item in values:
            for offset in range(len(rotation)):
                group_name = rotation[(rotation_index + offset) % len(rotation)]
                if len(groups[group_name]) < capacities[group_name]:
                    groups[group_name].append(item)
                    assigned.add(item.sample_id)
                    rotation_index = (rotation.index(group_name) + 1) % len(rotation)
                    break
    return groups


def _without_selected(
    candidates: list[SampleCandidate],
    selected: list[SampleCandidate],
) -> list[SampleCandidate]:
    selected_ids = {item.sample_id for item in selected}
    return [item for item in candidates if item.sample_id not in selected_ids]


def _primary_stratum(candidate: SampleCandidate) -> str:
    types = "+".join(candidate.legacy_certificate_types) or "no_legacy_type"
    page_bucket = next(
        flag for flag in candidate.selection_flags if flag.startswith("page_count_")
    )
    return f"{types}|{page_bucket}|{'+'.join(candidate.source_types)}"


def _problem_score(candidate: SampleCandidate) -> int:
    flags = set(candidate.selection_flags)
    score = 0
    score += 120 if "legacy_business_license" in flags else 0
    score += 100 if "legacy_food_production_license" in flags else 0
    score += 90 if "sc_signal_on_legacy_unknown" in flags else 0
    score += 80 if "same_page_multiple_certificates" in flags else 0
    score += 60 if "multi_page_certificate" in flags else 0
    score += 20 if "legacy_unknown_document" in flags else 0
    score += 10 if "page_count_large" in flags else 0
    score += 5 if "single_source_page" in flags else 0
    return score


def _candidate_payload(candidate: SampleCandidate) -> dict[str, Any]:
    return {
        "sample_id": candidate.sample_id,
        "product_id": candidate.product_id,
        "document_version_id": candidate.document_version_id,
        "display_name": candidate.display_name,
        "relative_path": candidate.relative_path,
        "sha256": candidate.sha256,
        "page_numbers": list(candidate.page_numbers),
        "source_types": list(candidate.source_types),
        "legacy_selection_hints": list(candidate.legacy_certificate_types),
        "selection_flags": list(candidate.selection_flags),
    }


def _label_group(candidates: list[SampleCandidate], *, purpose: str) -> dict[str, Any]:
    return {
        "purpose": purpose,
        "instructions": (
            "Review the source PDF visually. Legacy hints are selection aids, not ground truth."
        ),
        "samples": [
            {
                "sample_id": item.sample_id,
                "relative_path": item.relative_path,
                "sha256": item.sha256,
                "ground_truth_status": "pending_manual_review",
                "page_or_region_assignments": [],
                "expected_certificate_types": [],
                "expected_fields": {},
                "expected_company_roles": {},
                "should_remain_unclassified": False,
                "review_notes": None,
                "reviewed_by": None,
                "reviewed_at": None,
            }
            for item in candidates
        ],
    }


def _metrics_definition() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "unit": "page_or_region",
        "metrics": {
            "automatic_precision": {
                "formula": "correct_automatic_decisions / all_automatic_decisions",
                "report_overall_and_per_certificate_type": True,
            },
            "automatic_coverage": {
                "formula": "all_automatic_decisions / all_eligible_items",
                "report_overall_and_per_certificate_type": True,
            },
            "pending_review_rate": {
                "formula": "pending_review_items / all_eligible_items",
                "report_overall_and_per_certificate_type": True,
            },
            "page_assignment_recall": {
                "formula": "correctly_accounted_pages_or_regions / all_truth_pages_or_regions",
                "report_overall_and_per_certificate_type": True,
            },
        },
        "hard_gate": {"wrong_automatic_release_count": 0},
        "anti_gaming": (
            "Coverage and pending-review rate must be reported with precision; moving most items "
            "to pending cannot satisfy acceptance."
        ),
    }


def _read_only_connection(path: Path) -> sqlite3.Connection:
    source = path.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"台账快照不存在：{source}")
    connection = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _verify_tables(connection: sqlite3.Connection) -> None:
    required = {
        "products",
        "documents",
        "document_versions",
        "product_document_relations",
        "certificate_instances",
        "certificate_page_segments",
        "page_extractions",
    }
    actual = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    missing = sorted(required - actual)
    if missing:
        raise RuntimeError("台账快照缺少采样所需表：" + "、".join(missing))


def _group_values(rows: list[sqlite3.Row]) -> dict[str, tuple[str, ...]]:
    values: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        values[str(row[0])].add(str(row[1]))
    return {key: tuple(sorted(items)) for key, items in values.items()}


def _relative_path(path: Path, project_root: Path, *, fallback: str) -> str:
    candidate = path.resolve()
    try:
        return candidate.relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return Path(fallback).as_posix()


def _seeded_key(sample_id: str, seed: int) -> str:
    return hashlib.sha256(f"{seed}:{sample_id}".encode()).hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _verify_baseline_reference(path: Path, expected_id: str) -> None:
    source = path.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"基线清单不存在：{source}")
    payload = json.loads(source.read_text(encoding="utf-8"))
    actual_id = str(payload.get("baseline_id") or "")
    if actual_id != expected_id:
        raise ValueError(f"基线编号不一致：期望 {expected_id}，实际 {actual_id}。")
