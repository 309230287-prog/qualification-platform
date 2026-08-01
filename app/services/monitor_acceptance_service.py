from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from app.services.monitor_acceptance_manifest import AcceptanceManifest, AcceptanceSample
from app.services.unified_ledger_service import UnifiedLedger

_CERTIFICATE_STATUS_COLUMNS = frozenset(
    {
        "processing_status",
        "recognition_status",
        "review_status",
        "validity_status",
        "usage_status",
        "company_match_status",
        "is_current",
    }
)


@dataclass(frozen=True)
class AcceptanceSampleResult:
    sample_id: str
    relative_path: str
    passed: bool
    product_id: str | None
    mismatches: tuple[str, ...]


@dataclass(frozen=True)
class AcceptanceEvaluationReport:
    group: str
    frozen_at: str
    total_samples: int
    passed_samples: int
    failed_samples: int
    results: tuple[AcceptanceSampleResult, ...]


def evaluate_acceptance_manifest(
    ledger: UnifiedLedger,
    manifest: AcceptanceManifest,
    *,
    source_root: Path | None = None,
) -> AcceptanceEvaluationReport:
    """Compare frozen human truth with a ledger without modifying either one."""
    ledger.ensure_schema()
    results: list[AcceptanceSampleResult] = []
    with ledger.connect() as connection:
        for sample in manifest.samples:
            results.append(
                _evaluate_sample(
                    connection,
                    sample,
                    source_root=None if source_root is None else Path(source_root),
                )
            )
    passed = sum(result.passed for result in results)
    return AcceptanceEvaluationReport(
        group=manifest.group,
        frozen_at=manifest.frozen_at,
        total_samples=len(results),
        passed_samples=passed,
        failed_samples=len(results) - passed,
        results=tuple(results),
    )


def _evaluate_sample(connection, sample: AcceptanceSample, *, source_root: Path | None):
    mismatches: list[str] = []
    document = connection.execute(
        """SELECT dv.document_version_id, dv.sha256, p.product_id
        FROM document_versions dv
        JOIN documents d ON d.document_id=dv.document_id
        JOIN product_document_relations r
          ON r.document_version_id=dv.document_version_id
        JOIN products p ON p.product_id=r.product_id
        LEFT JOIN document_locations dl
          ON dl.document_version_id=dv.document_version_id AND dl.is_available=1
        WHERE r.relation_type='merged_archive' AND r.is_active=1
              AND (d.file_path=? OR dl.relative_path=? OR dv.sha256=?)
        ORDER BY CASE
            WHEN d.file_path=? THEN 0
            WHEN dl.relative_path=? THEN 1
            ELSE 2
        END, r.created_at DESC
        LIMIT 1""",
        (
            sample.relative_path,
            sample.relative_path,
            sample.sha256,
            sample.relative_path,
            sample.relative_path,
        ),
    ).fetchone()
    if document is None:
        return AcceptanceSampleResult(
            sample_id=sample.sample_id,
            relative_path=sample.relative_path,
            passed=False,
            product_id=None,
            mismatches=("统一台账中未找到对应的产品档案袋。",),
        )

    product_id = str(document["product_id"])
    ledger_sha = str(document["sha256"])
    if ledger_sha != sample.sha256:
        mismatches.append(
            f"文件SHA-256不一致：期望 {sample.sha256}，实际 {ledger_sha}。"
        )
    if source_root is not None:
        source_path = (source_root / sample.relative_path).resolve()
        if not source_path.is_file():
            mismatches.append(f"验收源文件不存在：{source_path}")
        else:
            actual_sha = _sha256(source_path)
            if actual_sha != sample.sha256:
                mismatches.append(
                    f"验收源文件SHA-256不一致：期望 {sample.sha256}，实际 {actual_sha}。"
                )

    actual_types = {
        str(row["certificate_type"])
        for row in connection.execute(
            """SELECT DISTINCT c.certificate_type
            FROM product_certificate_occurrences o
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            WHERE o.product_id=?""",
            (product_id,),
        ).fetchall()
    }
    expected_types = set(sample.expected_certificate_types)
    if actual_types != expected_types:
        mismatches.append(
            "证件类型不一致：期望 "
            f"{_joined(expected_types)}，实际 {_joined(actual_types)}。"
        )

    for key, expected in sample.expected_fields.items():
        actual = _field_value(connection, product_id=product_id, key=key)
        if actual != expected:
            mismatches.append(f"{key}不一致：期望 {expected!r}，实际 {actual!r}。")
    for key, expected in sample.expected_statuses.items():
        actual = _status_value(connection, product_id=product_id, key=key)
        if actual != expected:
            mismatches.append(f"{key}不一致：期望 {expected!r}，实际 {actual!r}。")

    return AcceptanceSampleResult(
        sample_id=sample.sample_id,
        relative_path=sample.relative_path,
        passed=not mismatches,
        product_id=product_id,
        mismatches=tuple(mismatches),
    )


def _current_certificate_id(connection, *, product_id: str, certificate_type: str):
    row = connection.execute(
        """SELECT c.certificate_id
        FROM product_certificate_slots s
        JOIN product_certificate_occurrences o
          ON o.occurrence_id=s.current_occurrence_id AND o.is_current=1
        JOIN certificate_instances c ON c.certificate_id=o.certificate_id
        WHERE s.product_id=? AND c.certificate_type=?
        LIMIT 1""",
        (product_id, certificate_type),
    ).fetchone()
    return None if row is None else str(row["certificate_id"])


def _split_expectation_key(key: str) -> tuple[str, str]:
    certificate_type, separator, field_name = key.partition(".")
    if not separator or not certificate_type or not field_name:
        return "", ""
    return certificate_type, field_name


def _field_value(connection, *, product_id: str, key: str) -> str | None:
    certificate_type, field_type = _split_expectation_key(key)
    if not certificate_type:
        return None
    certificate_id = _current_certificate_id(
        connection,
        product_id=product_id,
        certificate_type=certificate_type,
    )
    if certificate_id is None:
        return None
    row = connection.execute(
        """SELECT normalized_value FROM field_candidates
        WHERE certificate_id=? AND field_type=? AND decision_status='selected'
        ORDER BY updated_at DESC, created_at DESC
        LIMIT 1""",
        (certificate_id, field_type),
    ).fetchone()
    return None if row is None or row["normalized_value"] is None else str(row[0])


def _status_value(connection, *, product_id: str, key: str) -> str | None:
    certificate_type, status_name = _split_expectation_key(key)
    if not certificate_type or status_name not in _CERTIFICATE_STATUS_COLUMNS:
        return None
    certificate_id = _current_certificate_id(
        connection,
        product_id=product_id,
        certificate_type=certificate_type,
    )
    if certificate_id is None:
        return None
    row = connection.execute(
        f"SELECT {status_name} FROM certificate_instances WHERE certificate_id=?",
        (certificate_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    if status_name == "is_current":
        return "true" if bool(row[0]) else "false"
    return str(row[0])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _joined(values: set[str]) -> str:
    return "、".join(sorted(values)) if values else "无"
