from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import fitz
import pytest

from app.services.ocr_annotation_packet_service import create_annotation_packets


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_pdf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = fitz.open()
    page = document.new_page(width=400, height=500)
    page.insert_text((40, 80), text)
    document.save(path)
    document.close()


def _seed_evidence(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE page_extractions (
                extraction_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                source_version TEXT NOT NULL,
                preprocessing_profile TEXT NOT NULL,
                page_image_hash TEXT,
                raw_text TEXT NOT NULL,
                layout_json TEXT,
                confidence REAL,
                created_at TEXT NOT NULL
            );
            INSERT INTO page_extractions VALUES
                ('E-1', 'V-PROBLEM', 1, 'ocr', 'v5', 'default', NULL,
                 '食品生产许可证 SC12345678', NULL, 0.9, '2026-07-25'),
                ('E-2', 'V-PROBLEM', 1, 'structure_ocr', 'v3', 'default', NULL,
                 '食品生产许可证', NULL, 0.8, '2026-07-25'),
                ('E-3', 'V-HOLDOUT', 1, 'ocr', 'v5', 'default', NULL,
                 '留出组内容', NULL, 0.9, '2026-07-25');
            """
        )


def test_annotation_packets_render_unsealed_groups_and_preserve_sources(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "工作区"
    problem_pdf = project_root / "归档" / "problem.pdf"
    holdout_pdf = project_root / "归档" / "holdout.pdf"
    _write_pdf(problem_pdf, "PROBLEM")
    _write_pdf(holdout_pdf, "HOLDOUT")
    ledger = tmp_path / "ledger.sqlite3"
    _seed_evidence(ledger)
    plan_path = tmp_path / "sample-plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "baseline_id": "BASELINE-1",
                "groups": {
                    "problem_analysis": {
                        "sealed": False,
                        "samples": [
                            {
                                "sample_id": "SAMPLE-PROBLEM",
                                "document_version_id": "V-PROBLEM",
                                "relative_path": "归档/problem.pdf",
                                "sha256": _sha256(problem_pdf),
                            }
                        ],
                    },
                    "holdout": {
                        "sealed": True,
                        "samples": [
                            {
                                "sample_id": "SAMPLE-HOLDOUT",
                                "document_version_id": "V-HOLDOUT",
                                "relative_path": "归档/holdout.pdf",
                                "sha256": _sha256(holdout_pdf),
                            }
                        ],
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    before = {_sha256(problem_pdf), _sha256(holdout_pdf)}

    result = create_annotation_packets(
        sample_plan_path=plan_path,
        ledger_snapshot=ledger,
        project_root=project_root,
        output_directory=tmp_path / "packets",
        groups=("problem_analysis",),
        pages_per_sheet=12,
    )

    assert result.sample_count == 1
    assert result.page_count == 1
    packet = result.output_directory / "problem_analysis" / "SAMPLE-PROBLEM"
    evidence = json.loads((packet / "evidence.json").read_text(encoding="utf-8"))
    assert [item["raw_text"] for item in evidence["pages"][0]["evidences"]] == [
        "食品生产许可证 SC12345678",
        "食品生产许可证",
    ]
    assert (packet / "contact-001.png").is_file()
    assert not (result.output_directory / "holdout").exists()
    assert {_sha256(problem_pdf), _sha256(holdout_pdf)} == before


def test_annotation_packets_reject_tampered_pdf_and_existing_output(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "工作区"
    pdf = project_root / "归档" / "problem.pdf"
    _write_pdf(pdf, "PROBLEM")
    ledger = tmp_path / "ledger.sqlite3"
    _seed_evidence(ledger)
    plan_path = tmp_path / "sample-plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "baseline_id": "BASELINE-1",
                "groups": {
                    "problem_analysis": {
                        "sealed": False,
                        "samples": [
                            {
                                "sample_id": "SAMPLE-PROBLEM",
                                "document_version_id": "V-PROBLEM",
                                "relative_path": "归档/problem.pdf",
                                "sha256": "0" * 64,
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="PDF SHA-256不一致"):
        create_annotation_packets(
            sample_plan_path=plan_path,
            ledger_snapshot=ledger,
            project_root=project_root,
            output_directory=tmp_path / "packets",
            groups=("problem_analysis",),
        )

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(FileExistsError, match="标注包目录已存在"):
        create_annotation_packets(
            sample_plan_path=plan_path,
            ledger_snapshot=ledger,
            project_root=project_root,
            output_directory=existing,
            groups=("problem_analysis",),
        )
