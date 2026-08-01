from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from app.services.ocr_evidence_replay_service import (
    FieldObservation,
    ReadOnlyOcrEvidenceRepository,
    resolve_field_observations,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_evidence_database(path: Path) -> None:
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
                ('E-1', 'V-1', 1, 'pdf_text', 'legacy', 'default', NULL,
                 '内嵌文字', NULL, NULL, '2026-07-25'),
                ('E-2', 'V-1', 1, 'ocr', 'PP-OCRv5', 'default', 'hash-1',
                 'OCR文字', NULL, 0.91, '2026-07-25'),
                ('E-3', 'V-1', 1, 'structure_ocr', 'PP-StructureV3', 'default',
                 'hash-1', '结构复核文字', '{"blocks": []}', 0.88, '2026-07-25'),
                ('E-4', 'V-1', 2, 'ocr', 'PP-OCRv5', 'rotated', 'hash-2',
                 '第二页', NULL, 0.80, '2026-07-25');
            """
        )


def test_readonly_replay_groups_pages_without_merging_source_text(tmp_path: Path) -> None:
    database = tmp_path / "ledger.sqlite3"
    _create_evidence_database(database)
    before = _sha256(database)

    dataset = ReadOnlyOcrEvidenceRepository(database).load_dataset()

    assert dataset.evidence_row_count == 4
    assert dataset.unique_page_count == 2
    assert dataset.source_counts == {
        "ocr": 2,
        "pdf_text": 1,
        "structure_ocr": 1,
    }
    assert dataset.pages[0].document_version_id == "V-1"
    assert dataset.pages[0].page_number == 1
    assert [item.raw_text for item in dataset.pages[0].evidences] == [
        "OCR文字",
        "内嵌文字",
        "结构复核文字",
    ]
    assert dataset.pages[0].combined_text is None
    assert dataset.pages[0].evidences[2].has_layout is True
    assert _sha256(database) == before


def test_readonly_connection_rejects_writes_and_does_not_create_schema(
    tmp_path: Path,
) -> None:
    database = tmp_path / "ledger.sqlite3"
    _create_evidence_database(database)
    repository = ReadOnlyOcrEvidenceRepository(database)

    with repository.connect() as connection:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute(
                "INSERT INTO page_extractions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("E-X", "V-X", 1, "ocr", "v", "d", None, "x", None, None, "now"),
            )

    missing_schema = tmp_path / "missing.sqlite3"
    with sqlite3.connect(missing_schema):
        pass
    before = _sha256(missing_schema)
    with pytest.raises(RuntimeError, match="page_extractions"):
        ReadOnlyOcrEvidenceRepository(missing_schema).load_dataset()
    assert _sha256(missing_schema) == before


def test_conflicting_nonempty_field_values_are_blocked() -> None:
    observations = (
        FieldObservation("E-1", "pdf_text", "SC123456", "SC123456"),
        FieldObservation("E-2", "ocr", "SC123458", "SC123458"),
    )

    result = resolve_field_observations("certificate_number", observations)

    assert result.status == "source_conflict"
    assert result.selected_value is None
    assert result.reason == "不同来源给出了不同的非空值，必须补扫或人工确认。"
    assert {item.decision for item in result.observations} == {"blocked_by_conflict"}


def test_matching_independent_sources_can_form_consensus() -> None:
    observations = (
        FieldObservation("E-1", "pdf_text", "SC 123456", "SC123456"),
        FieldObservation("E-2", "ocr", "SC123456", "SC123456"),
    )

    result = resolve_field_observations("certificate_number", observations)

    assert result.status == "consistent"
    assert result.selected_value == "SC123456"
    assert result.reason == "至少两个独立来源给出了相同的非空值。"
    assert {item.decision for item in result.observations} == {"supports_consensus"}


def test_single_source_value_remains_pending() -> None:
    result = resolve_field_observations(
        "expiry_date",
        (FieldObservation("E-1", "ocr", "2030-01-01", "2030-01-01"),),
    )

    assert result.status == "single_source"
    assert result.selected_value is None
    assert result.observations[0].decision == "needs_confirmation"
