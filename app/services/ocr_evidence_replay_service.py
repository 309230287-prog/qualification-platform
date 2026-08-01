from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

_REQUIRED_EXTRACTION_COLUMNS = frozenset(
    {
        "extraction_id",
        "document_version_id",
        "page_number",
        "source_type",
        "source_version",
        "preprocessing_profile",
        "page_image_hash",
        "raw_text",
        "layout_json",
        "confidence",
        "created_at",
    }
)


@dataclass(frozen=True)
class OcrEvidence:
    extraction_id: str
    document_version_id: str
    page_number: int
    source_type: str
    source_version: str
    preprocessing_profile: str
    page_image_hash: str | None
    raw_text: str
    layout_json: str | None
    confidence: float | None
    created_at: str

    @property
    def has_layout(self) -> bool:
        return bool(self.layout_json and self.layout_json.strip())


@dataclass(frozen=True)
class OcrReplayPage:
    document_version_id: str
    page_number: int
    evidences: tuple[OcrEvidence, ...]

    @property
    def combined_text(self) -> None:
        """Sources intentionally remain separate; replay never invents merged text."""
        return None


@dataclass(frozen=True)
class OcrReplayDataset:
    evidence_row_count: int
    unique_page_count: int
    source_counts: dict[str, int]
    pages: tuple[OcrReplayPage, ...]


@dataclass(frozen=True)
class FieldObservation:
    extraction_id: str
    source_type: str
    raw_value: str | None
    normalized_value: str | None
    decision: str = "unresolved"


@dataclass(frozen=True)
class FieldResolution:
    field_type: str
    status: str
    selected_value: str | None
    reason: str
    observations: tuple[FieldObservation, ...]


class ReadOnlyOcrEvidenceRepository:
    """Read frozen OCR evidence without schema creation, migration, or writes."""

    def __init__(self, database_path: Path):
        self.database_path = Path(database_path).resolve()

    def connect(self) -> sqlite3.Connection:
        if not self.database_path.is_file():
            raise FileNotFoundError(f"OCR 证据数据库不存在：{self.database_path}")
        connection = sqlite3.connect(
            self.database_path.as_uri() + "?mode=ro",
            uri=True,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
            connection.close()
            raise RuntimeError("无法将 OCR 证据连接设为只读。")
        return connection

    def load_dataset(self) -> OcrReplayDataset:
        with self.connect() as connection:
            self._verify_schema(connection)
            rows = connection.execute(
                """SELECT extraction_id, document_version_id, page_number,
                          source_type, source_version, preprocessing_profile,
                          page_image_hash, raw_text, layout_json, confidence, created_at
                   FROM page_extractions
                   ORDER BY document_version_id, page_number, source_type,
                            source_version, extraction_id"""
            ).fetchall()

        evidences = tuple(_evidence_from_row(row) for row in rows)
        pages: list[OcrReplayPage] = []
        current_key: tuple[str, int] | None = None
        current_evidences: list[OcrEvidence] = []
        for evidence in evidences:
            key = (evidence.document_version_id, evidence.page_number)
            if current_key is not None and key != current_key:
                pages.append(
                    OcrReplayPage(
                        document_version_id=current_key[0],
                        page_number=current_key[1],
                        evidences=tuple(current_evidences),
                    )
                )
                current_evidences = []
            current_key = key
            current_evidences.append(evidence)
        if current_key is not None:
            pages.append(
                OcrReplayPage(
                    document_version_id=current_key[0],
                    page_number=current_key[1],
                    evidences=tuple(current_evidences),
                )
            )
        source_counts = dict(sorted(Counter(item.source_type for item in evidences).items()))
        return OcrReplayDataset(
            evidence_row_count=len(evidences),
            unique_page_count=len(pages),
            source_counts=source_counts,
            pages=tuple(pages),
        )

    @staticmethod
    def _verify_schema(connection: sqlite3.Connection) -> None:
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(page_extractions)")
        }
        if not columns:
            raise RuntimeError("OCR 证据库缺少 page_extractions 表。")
        missing = sorted(_REQUIRED_EXTRACTION_COLUMNS - columns)
        if missing:
            raise RuntimeError(
                "page_extractions 缺少必需字段：" + "、".join(missing)
            )


def resolve_field_observations(
    field_type: str,
    observations: tuple[FieldObservation, ...],
) -> FieldResolution:
    nonempty = tuple(
        observation
        for observation in observations
        if observation.normalized_value is not None
        and observation.normalized_value.strip()
    )
    values = {str(item.normalized_value).strip() for item in nonempty}
    if len(values) > 1:
        return FieldResolution(
            field_type=field_type,
            status="source_conflict",
            selected_value=None,
            reason="不同来源给出了不同的非空值，必须补扫或人工确认。",
            observations=tuple(
                replace(item, decision="blocked_by_conflict") for item in observations
            ),
        )
    if not nonempty:
        return FieldResolution(
            field_type=field_type,
            status="missing",
            selected_value=None,
            reason="所有来源都没有给出可用值。",
            observations=tuple(
                replace(item, decision="empty_or_invalid") for item in observations
            ),
        )

    source_types = {item.source_type for item in nonempty}
    selected_value = str(nonempty[0].normalized_value).strip()
    if len(source_types) >= 2:
        return FieldResolution(
            field_type=field_type,
            status="consistent",
            selected_value=selected_value,
            reason="至少两个独立来源给出了相同的非空值。",
            observations=tuple(
                replace(item, decision="supports_consensus") for item in observations
            ),
        )
    return FieldResolution(
        field_type=field_type,
        status="single_source",
        selected_value=None,
        reason="只有一种来源给出非空值，保留为候选但不自动采用。",
        observations=tuple(
            replace(item, decision="needs_confirmation") for item in observations
        ),
    )


def _evidence_from_row(row: sqlite3.Row) -> OcrEvidence:
    return OcrEvidence(
        extraction_id=str(row["extraction_id"]),
        document_version_id=str(row["document_version_id"]),
        page_number=int(row["page_number"]),
        source_type=str(row["source_type"]),
        source_version=str(row["source_version"]),
        preprocessing_profile=str(row["preprocessing_profile"]),
        page_image_hash=None if row["page_image_hash"] is None else str(row["page_image_hash"]),
        raw_text=str(row["raw_text"]),
        layout_json=None if row["layout_json"] is None else str(row["layout_json"]),
        confidence=None if row["confidence"] is None else float(row["confidence"]),
        created_at=str(row["created_at"]),
    )
