from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

import app.services.monitor_rule_replay_service as replay_service
from app.services.monitor_rule_replay_service import run_monitor_rule_replay


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_replay_database(path: Path) -> None:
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
            CREATE TABLE certificate_instances (
                certificate_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                certificate_type TEXT NOT NULL
            );
            CREATE TABLE certificate_page_segments (
                segment_id TEXT PRIMARY KEY,
                certificate_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                segment_order INTEGER NOT NULL
            );
            CREATE TABLE documents (
                document_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL
            );
            CREATE TABLE document_versions (
                document_version_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL
            );

            INSERT INTO page_extractions VALUES
                ('E-1', 'V-1', 1, 'pdf_text', 'legacy', 'default', NULL,
                 '营业执照\n名称 广州测试食品有限公司', NULL, NULL, '2026-07-26'),
                ('E-2', 'V-1', 2, 'ocr', 'PP-OCRv5', 'default', 'hash-2',
                 '检测报告\n报告编号 BG-2026-001\n委托单位 广州测试食品有限公司',
                 '[{"text":"报告编号 BG-2026-001","box":[[1,2],[3,2],[3,4],[1,4]]}]',
                 0.95, '2026-07-26'),
                ('E-3', 'V-2', 1, 'ocr', 'PP-OCRv5', 'default', 'hash-3',
                 '', NULL, NULL, '2026-07-26'),
                ('E-4', 'V-3', 1, 'pdf_text', 'legacy', 'default', NULL,
                 '检测报告\n报告编号 BG-CONFLICT-2', NULL, NULL, '2026-07-26'),
                ('E-5', 'V-3', 1, 'ocr', 'PP-OCRv5', 'default', 'hash-4',
                 '检测报告\n报告编号 BG-CONFLICT-1', NULL, 0.90, '2026-07-26');

            INSERT INTO certificate_instances VALUES
                ('C-1', 'V-1', 'unknown_document'),
                ('C-2', 'V-1', 'inspection_report');
            INSERT INTO certificate_page_segments VALUES
                ('S-1', 'C-1', 1, 1),
                ('S-2', 'C-2', 2, 1);
            INSERT INTO documents VALUES
                ('D-1', 'D:/workspace/archive/product-a.pdf'),
                ('D-2', 'D:/workspace/archive/product-b.pdf'),
                ('D-3', 'D:/workspace/archive/product-c.pdf');
            INSERT INTO document_versions VALUES
                ('V-1', 'D-1'), ('V-2', 'D-2'), ('V-3', 'D-3');
            """
        )


def test_rule_replay_is_readonly_and_writes_run_isolated_candidate_reports(
    tmp_path: Path,
) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)
    before = _sha256(source)

    result = run_monitor_rule_replay(
        source_database=source,
        output_root=tmp_path / "replays",
        rule_version="monitor-rules-v19",
        run_id="REPLAY-20260726-001",
        created_at="2026-07-26T18:00:00+08:00",
    )

    assert _sha256(source) == before
    assert result.run_directory == tmp_path / "replays" / "REPLAY-20260726-001"
    assert result.manifest_path.is_file()
    assert result.candidate_results_path.is_file()
    assert result.comparison_report_path.is_file()

    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    report = json.loads(result.comparison_report_path.read_text(encoding="utf-8"))
    candidates = json.loads(result.candidate_results_path.read_text(encoding="utf-8"))

    assert manifest["run_id"] == "REPLAY-20260726-001"
    assert manifest["source_sha256_before"] == before
    assert manifest["source_sha256_after"] == before
    assert manifest["ocr_invocations"] == 0
    assert report["page_counts"] == {
        "total": 4,
        "automatic": 2,
        "pending": 2,
        "source_conflict": 1,
        "no_text": 1,
    }
    assert report["comparison_counts"] == {
        "unchanged": 1,
        "changed": 0,
        "newly_classified": 1,
        "unresolved": 2,
    }
    assert report["quality_metrics"] == {
        "classification_accuracy": None,
        "subtype_exact_accuracy": None,
        "automatic_coverage_rate": 0.5,
        "pending_rate": 0.5,
        "false_auto_release_count": None,
        "subtype_disagreement_count": None,
        "evaluation_status": "truth_required",
    }
    assert report["estimated_rescan_page_count"] == 1
    assert report["performance"]["elapsed_ms"] >= 0
    assert report["estimated_rescan_pages"] == [
        {"document_version_id": "V-2", "page_number": 1, "reason": "no_text"}
    ]
    report_fields = candidates["documents"][0]["certificates"][1]["fields"]
    assert {
        (item["field_type"], item["normalized_value"])
        for item in report_fields
    } >= {
        ("report_number", "BG-2026-001"),
        ("company_name", "广州测试食品有限公司"),
    }


def test_rule_replay_rejects_existing_run_directory(tmp_path: Path) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)
    existing = tmp_path / "replays" / "REPLAY-EXISTS"
    existing.mkdir(parents=True)

    with pytest.raises(FileExistsError, match="回放运行目录已存在"):
        run_monitor_rule_replay(
            source_database=source,
            output_root=tmp_path / "replays",
            rule_version="monitor-rules-v19",
            run_id="REPLAY-EXISTS",
        )


@pytest.mark.parametrize("run_id", ("../escape", "..\\escape", "", "a/b"))
def test_rule_replay_rejects_unsafe_run_id(tmp_path: Path, run_id: str) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)

    with pytest.raises(ValueError, match="回放运行编号不合法"):
        run_monitor_rule_replay(
            source_database=source,
            output_root=tmp_path / "replays",
            rule_version="monitor-rules-v19",
            run_id=run_id,
        )


def test_rule_replay_publish_is_atomic_when_report_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)
    original_write_json = replay_service._write_json
    calls = 0

    def fail_second_write(path: Path, payload: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("模拟磁盘写入失败")
        original_write_json(path, payload)

    monkeypatch.setattr(replay_service, "_write_json", fail_second_write)

    with pytest.raises(OSError, match="模拟磁盘写入失败"):
        run_monitor_rule_replay(
            source_database=source,
            output_root=tmp_path / "replays",
            rule_version="monitor-rules-v19",
            run_id="REPLAY-ATOMIC",
        )

    assert not (tmp_path / "replays" / "REPLAY-ATOMIC").exists()
    assert not list((tmp_path / "replays").glob(".REPLAY-ATOMIC.*.tmp"))


def test_rule_replay_scores_automatic_results_against_page_truth(tmp_path: Path) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)
    truth_path = tmp_path / "manual-labeling-work.json"
    truth_path.write_text(
        json.dumps(
            {
                "groups": {
                    "regression": {
                        "samples": [
                            {
                                "sample_id": "S-1",
                                "relative_path": "archive/product-a.pdf",
                                "page_or_region_assignments": [
                                    {
                                        "certificate_instance_id": "A-1",
                                        "certificate_type": "business_license",
                                        "page_start": 1,
                                        "page_end": 1,
                                    },
                                    {
                                        "certificate_instance_id": "A-2",
                                        "certificate_type": "inspection_report",
                                        "page_start": 2,
                                        "page_end": 2,
                                    },
                                ],
                            },
                            {
                                "sample_id": "S-2",
                                "relative_path": "archive/product-b.pdf",
                                "page_or_region_assignments": [
                                    {
                                        "certificate_instance_id": "B-1",
                                        "certificate_type": "inspection_report",
                                        "page_start": 1,
                                        "page_end": 1,
                                    }
                                ],
                            },
                            {
                                "sample_id": "S-3",
                                "relative_path": "archive/product-c.pdf",
                                "page_or_region_assignments": [
                                    {
                                        "certificate_instance_id": "C-1",
                                        "certificate_type": "inspection_report",
                                        "page_start": 1,
                                        "page_end": 1,
                                    }
                                ],
                            },
                        ]
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = run_monitor_rule_replay(
        source_database=source,
        output_root=tmp_path / "replays",
        rule_version="monitor-rules-v19",
        run_id="REPLAY-WITH-TRUTH",
        truth_path=truth_path,
    )

    report = json.loads(result.comparison_report_path.read_text(encoding="utf-8"))
    assert report["quality_metrics"] == {
        "classification_accuracy": 1.0,
        "subtype_exact_accuracy": 1.0,
        "automatic_coverage_rate": 0.5,
        "pending_rate": 0.5,
        "false_auto_release_count": 0,
        "subtype_disagreement_count": 0,
        "evaluation_status": "evaluated",
        "truth_page_count": 4,
        "automatic_truth_pages": 2,
        "correct_automatic_pages": 2,
        "pending_truth_pages": 2,
        "region_excluded_pages": 0,
        "unmatched_truth_samples": 0,
    }
    assert report["truth_error_breakdown"] == {}
    assert report["truth_errors"] == []


def test_truth_scoring_separates_slot_accuracy_from_subtype_disagreement(
    tmp_path: Path,
) -> None:
    source = tmp_path / "frozen-ledger.sqlite3"
    _create_replay_database(source)
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO documents VALUES ('D-4', 'D:/workspace/archive/product-d.pdf')"
        )
        connection.execute("INSERT INTO document_versions VALUES ('V-4', 'D-4')")
        connection.execute(
            """INSERT INTO page_extractions VALUES (
                'E-6', 'V-4', 1, 'ocr', 'PP-OCRv5', 'default', 'hash-6',
                '食品经营许可证\n许可证编号 JY14400001234567\n经营项目 预包装食品销售',
                NULL, 0.95, '2026-07-26'
            )"""
        )
    truth_path = tmp_path / "truth.json"
    truth_path.write_text(
        json.dumps(
            {
                "groups": {
                    "regression": {
                        "samples": [
                            {
                                "relative_path": "archive/product-d.pdf",
                                "page_or_region_assignments": [
                                    {
                                        "certificate_instance_id": "Q-1",
                                        "certificate_type": "food_production_license",
                                        "document_part": "main_and_details",
                                        "page_start": 1,
                                        "page_end": 1,
                                    }
                                ],
                            }
                        ]
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = run_monitor_rule_replay(
        source_database=source,
        output_root=tmp_path / "replays",
        rule_version="monitor-rules-v19",
        run_id="REPLAY-SUBTYPE",
        truth_path=truth_path,
    )

    report = json.loads(result.comparison_report_path.read_text(encoding="utf-8"))
    assert report["quality_metrics"]["classification_accuracy"] == 1.0
    assert report["quality_metrics"]["subtype_exact_accuracy"] == 0.0
    assert report["quality_metrics"]["false_auto_release_count"] == 0
    assert report["quality_metrics"]["subtype_disagreement_count"] == 1
    assert report["truth_errors"] == []
    assert report["subtype_disagreements"] == [
        {
            "document_version_id": "V-4",
            "page_number": 1,
            "expected_type": "食品生产许可证",
            "predicted_type": "食品经营许可证",
            "slot_family": "qualification",
            "score": report["subtype_disagreements"][0]["score"],
        }
    ]


@pytest.mark.parametrize(
    ("coarse_type", "document_part", "expected_type"),
    [
        ("other_materials", "food_business_license", "食品经营许可证"),
        ("other_materials", "haccp_certificate", "HACCP体系认证证书"),
        ("other_materials", "product_statement", "产品检验报告说明"),
        (
            "inspection_report",
            "import_inspection_and_quarantine_certificate",
            "入境货物检验检疫证明",
        ),
    ],
)
def test_truth_document_part_refines_legacy_coarse_type(
    coarse_type: str,
    document_part: str,
    expected_type: str,
) -> None:
    assert (
        replay_service._refine_truth_certificate_type(coarse_type, document_part)
        == expected_type
    )
