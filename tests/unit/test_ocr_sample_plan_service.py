from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.services.ocr_sample_plan_service import create_sample_plan


def _seed_database(path: Path, project_root: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE products (
                product_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                normalized_name TEXT NOT NULL
            );
            CREATE TABLE documents (
                document_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_name TEXT NOT NULL
            );
            CREATE TABLE document_versions (
                document_version_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                sha256 TEXT NOT NULL
            );
            CREATE TABLE product_document_relations (
                product_id TEXT NOT NULL,
                document_version_id TEXT NOT NULL,
                relation_type TEXT NOT NULL,
                is_active INTEGER NOT NULL
            );
            CREATE TABLE certificate_instances (
                certificate_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                certificate_type TEXT NOT NULL
            );
            CREATE TABLE certificate_page_segments (
                certificate_id TEXT NOT NULL,
                page_number INTEGER NOT NULL
            );
            CREATE TABLE page_extractions (
                extraction_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                layout_json TEXT
            );
            """
        )
        for index in range(12):
            product_id = f"P-{index:02d}"
            document_id = f"D-{index:02d}"
            version_id = f"V-{index:02d}"
            file_path = project_root / "归档" / "已完成文件" / "合并完成" / f"产品{index}.pdf"
            certificate_type = (
                "food_production_license"
                if index in {0, 1}
                else "inspection_report"
                if index in {2, 3, 4, 5}
                else "unknown_document"
            )
            raw_text = "SC12345678 生产许可" if index in {0, 6, 7} else f"普通文本{index}"
            connection.execute(
                "INSERT INTO products VALUES (?,?,?)",
                (product_id, f"产品{index}", f"产品{index}"),
            )
            connection.execute(
                "INSERT INTO documents VALUES (?,?,?)",
                (document_id, str(file_path), file_path.name),
            )
            connection.execute(
                "INSERT INTO document_versions VALUES (?,?,?)",
                (version_id, document_id, f"{index:064x}"),
            )
            connection.execute(
                "INSERT INTO product_document_relations VALUES (?,?,?,1)",
                (product_id, version_id, "merged_archive"),
            )
            connection.execute(
                "INSERT INTO certificate_instances VALUES (?,?,?)",
                (f"C-{index:02d}", version_id, certificate_type),
            )
            connection.execute(
                "INSERT INTO certificate_page_segments VALUES (?,1)",
                (f"C-{index:02d}",),
            )
            if index == 0:
                connection.execute(
                    "INSERT INTO certificate_page_segments VALUES (?,2)",
                    (f"C-{index:02d}",),
                )
            connection.execute(
                "INSERT INTO page_extractions VALUES (?,?,?,?,?,NULL)",
                (f"E-{index:02d}", version_id, 1, "ocr", raw_text),
            )


def test_create_sample_plan_is_deterministic_disjoint_and_privacy_safe(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "工作区"
    database = tmp_path / "ledger.sqlite3"
    _seed_database(database, project_root)

    result = create_sample_plan(
        ledger_snapshot=database,
        project_root=project_root,
        output_directory=tmp_path / "samples",
        baseline_id="BASELINE-1",
        seed=119,
        problem_size=3,
        regression_size=3,
        holdout_size=3,
        created_at="2026-07-25T21:00:00+08:00",
    )

    plan = json.loads(result.plan_path.read_text(encoding="utf-8"))
    groups = {name: value["samples"] for name, value in plan["groups"].items()}
    assert {name: len(samples) for name, samples in groups.items()} == {
        "holdout": 3,
        "problem_analysis": 3,
        "regression": 3,
    }
    ids = [{sample["sample_id"] for sample in samples} for samples in groups.values()]
    assert not (ids[0] & ids[1] or ids[0] & ids[2] or ids[1] & ids[2])
    serialized = result.plan_path.read_text(encoding="utf-8")
    assert "SC12345678" not in serialized
    assert "普通文本" not in serialized
    assert all("raw_text" not in sample for samples in groups.values() for sample in samples)
    assert plan["groups"]["holdout"]["sealed"] is True
    assert plan["groups"]["problem_analysis"]["sealed"] is False
    assert "sc_signal_on_legacy_unknown" in {
        flag
        for sample in groups["problem_analysis"]
        for flag in sample["selection_flags"]
    }

    labels = json.loads(result.labeling_template_path.read_text(encoding="utf-8"))
    assert set(labels) == {"problem_analysis", "regression"}
    assert all(
        sample["ground_truth_status"] == "pending_manual_review"
        for group in labels.values()
        for sample in group["samples"]
    )
    assert not result.holdout_seal_path.read_text(encoding="utf-8").count(
        "expected_certificate_types"
    )

    metrics = json.loads(result.metrics_path.read_text(encoding="utf-8"))
    assert metrics["metrics"]["automatic_precision"]["formula"] == (
        "correct_automatic_decisions / all_automatic_decisions"
    )
    assert metrics["hard_gate"]["wrong_automatic_release_count"] == 0


def test_create_sample_plan_refuses_overwrite_and_insufficient_candidates(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "工作区"
    database = tmp_path / "ledger.sqlite3"
    _seed_database(database, project_root)
    output = tmp_path / "samples"
    output.mkdir()

    with pytest.raises(FileExistsError, match="样本目录已存在"):
        create_sample_plan(
            ledger_snapshot=database,
            project_root=project_root,
            output_directory=output,
            baseline_id="BASELINE-1",
            problem_size=3,
            regression_size=3,
            holdout_size=3,
        )

    with pytest.raises(ValueError, match="候选文档不足"):
        create_sample_plan(
            ledger_snapshot=database,
            project_root=project_root,
            output_directory=tmp_path / "too-many",
            baseline_id="BASELINE-1",
            problem_size=6,
            regression_size=6,
            holdout_size=6,
        )


def test_create_sample_plan_rejects_wrong_baseline_reference(tmp_path: Path) -> None:
    project_root = tmp_path / "工作区"
    database = tmp_path / "ledger.sqlite3"
    _seed_database(database, project_root)
    baseline_manifest = tmp_path / "baseline.json"
    baseline_manifest.write_text(
        json.dumps({"schema_version": 1, "baseline_id": "BASELINE-REAL"}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="基线编号不一致"):
        create_sample_plan(
            ledger_snapshot=database,
            project_root=project_root,
            output_directory=tmp_path / "samples",
            baseline_id="BASELINE-WRONG",
            baseline_manifest_path=baseline_manifest,
            problem_size=3,
            regression_size=3,
            holdout_size=3,
        )
