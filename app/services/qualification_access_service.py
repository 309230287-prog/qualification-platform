from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.core.paths import ProjectPaths
from app.services.input_source_state_service import (
    is_archive_rework_source,
    load_current_input_source,
)
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorRecord, MonitorRepository
from app.services.official_ledger_query_service import (
    OfficialLedgerCatalogRepository,
    resolve_formal_data_source_mode,
)
from app.services.repository_config_store import load_repository_config
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


@dataclass(frozen=True)
class QualificationAccessDecision:
    file_path: Path
    selectable: bool
    status: str
    isolation_state: str
    restriction_message: str
    expiry_date: str | None = None
    certificate_type: str | None = None


class QualificationAccessError(ValueError):
    """Raised when an expired or isolated qualification is used."""


def _path_key(path: str | Path) -> str:
    return str(Path(path).resolve()).casefold()


def _monitor_path_map(paths: ProjectPaths) -> dict[str, MonitorRecord]:
    database_path = monitor_database_path(paths)
    if not database_path.is_file():
        return {}

    from app.services.isolation_cleanup_service import repair_legacy_usable_archive_states

    repair_legacy_usable_archive_states(paths)

    repository = MonitorRepository(database_path)
    records = repository.list_merged_documents()
    by_merged_path = {_path_key(record.file_path): record for record in records}
    result = dict(by_merged_path)
    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT merged_file_path, file_path FROM monitor_stamped_links"
        ).fetchall()
    for merged_file_path, stamped_file_path in rows:
        record = by_merged_path.get(_path_key(str(merged_file_path)))
        if record is not None:
            result[_path_key(str(stamped_file_path))] = record
    return result


def _decision_for_record(file_path: Path, record: MonitorRecord) -> QualificationAccessDecision:
    blocked = record.status == "expired" or record.isolation_state in {"isolated", "cleared"}
    if record.isolation_state == "cleared":
        message = "该资质已从隔离区清除，不能继续使用。"
    elif record.status == "expired" or record.isolation_state == "isolated":
        message = "该资质已过期并进入隔离区，不能选择、导出或盖章。"
    else:
        message = ""
    return QualificationAccessDecision(
        file_path=file_path,
        selectable=not blocked,
        status=record.status,
        isolation_state=record.isolation_state,
        restriction_message=message,
        expiry_date=record.expiry_date,
        certificate_type=record.certificate_type,
    )


def _unified_ledger_decisions(paths: ProjectPaths) -> dict[str, QualificationAccessDecision]:
    database_path = unified_ledger_path(paths)
    if not database_path.is_file():
        return {}
    ledger = UnifiedLedger(database_path)
    ledger.ensure_schema()
    with ledger.connect() as connection:
        rows = connection.execute(
            """SELECT d.file_path, dl.relative_path, c.validity_status,
                      c.usage_status, c.certificate_type,
                      NULL AS restriction_message
            FROM product_document_relations r
            JOIN document_versions dv ON dv.document_version_id=r.document_version_id
            JOIN documents d ON d.document_id=dv.document_id
            JOIN product_certificate_slots s ON s.product_id=r.product_id
            JOIN product_certificate_occurrences o
              ON o.occurrence_id=s.current_occurrence_id AND o.is_current=1
            JOIN certificate_instances c ON c.certificate_id=o.certificate_id
            LEFT JOIN document_locations dl
              ON dl.document_version_id=dv.document_version_id AND dl.is_available=1
            WHERE r.relation_type='merged_archive' AND r.is_active=1
                  AND (c.usage_status='blocked' OR c.validity_status='expired')"""
        ).fetchall()
        issue_rows = connection.execute(
            """SELECT d.file_path, dl.relative_path,
                      'blocked' AS validity_status, 'blocked' AS usage_status,
                      NULL AS certificate_type, i.message AS restriction_message
            FROM product_issue_records i
            JOIN product_document_relations r ON r.product_id=i.product_id
            JOIN document_versions dv ON dv.document_version_id=r.document_version_id
            JOIN documents d ON d.document_id=dv.document_id
            LEFT JOIN document_locations dl
              ON dl.document_version_id=dv.document_version_id AND dl.is_available=1
            WHERE r.relation_type='merged_archive' AND r.is_active=1
              AND i.issue_status='open' AND i.severity='blocking'
              AND i.issue_type IN (
                  'required_certificate_missing', 'certificate_business_blocked'
              )"""
        ).fetchall()
        rows = [*rows, *issue_rows]
    decisions: dict[str, QualificationAccessDecision] = {}
    for row in rows:
        candidates = [row["file_path"]]
        if row["relative_path"]:
            candidates.append(paths.completed_archives / str(row["relative_path"]))
        for candidate in candidates:
            if not candidate:
                continue
            file_path = Path(candidate).resolve()
            decisions[_path_key(file_path)] = QualificationAccessDecision(
                file_path=file_path,
                selectable=False,
                status=(
                    "expired" if row["validity_status"] == "expired" else "blocked"
                ),
                isolation_state="isolated",
                restriction_message=(
                    str(row["restriction_message"])
                    if row["restriction_message"]
                    else "该资质在统一台账中已过期或被禁用，不能选择、导出或盖章。"
                ),
                certificate_type=(
                    None if row["certificate_type"] is None else str(row["certificate_type"])
                ),
            )
    return decisions


def evaluate_qualification_paths(
    paths: ProjectPaths,
    file_paths: list[str | Path],
) -> list[QualificationAccessDecision]:
    if resolve_formal_data_source_mode(paths) == "shadow_official":
        repository = OfficialLedgerCatalogRepository(paths)
        documents = repository.list_documents("merged")
        official_by_path = {
            _path_key(document.file_path): decision
            for document, decision in zip(
                documents,
                repository.access_decisions(documents),
                strict=True,
            )
        }
        decisions: list[QualificationAccessDecision] = []
        for raw_path in file_paths:
            file_path = Path(raw_path).resolve()
            if not file_path.is_file():
                decisions.append(
                    QualificationAccessDecision(
                        file_path=file_path,
                        selectable=False,
                        status="missing",
                        isolation_state="missing",
                        restriction_message="文件不存在，请更新正式台账后重试。",
                    )
                )
                continue
            decisions.append(
                official_by_path.get(
                    _path_key(file_path),
                    QualificationAccessDecision(
                        file_path=file_path,
                        selectable=False,
                        status="pending",
                        isolation_state="active",
                        restriction_message=(
                            "该文件不在当前正式台账中，完成增量处理和确认后才能使用。"
                        ),
                    ),
                )
            )
        return decisions
    monitor_paths = _monitor_path_map(paths)
    unified_decisions = _unified_ledger_decisions(paths)
    decisions: list[QualificationAccessDecision] = []
    for raw_path in file_paths:
        file_path = Path(raw_path).resolve()
        if not file_path.is_file():
            decisions.append(
                QualificationAccessDecision(
                    file_path=file_path,
                    selectable=False,
                    status="missing",
                    isolation_state="missing",
                    restriction_message="文件不存在，请更新资质索引后重试。",
                )
            )
            continue
        unified = unified_decisions.get(_path_key(file_path))
        if unified is not None:
            decisions.append(unified)
            continue
        record = monitor_paths.get(_path_key(file_path))
        if record is None:
            decisions.append(
                QualificationAccessDecision(
                    file_path=file_path,
                    selectable=True,
                    status="unmonitored",
                    isolation_state="active",
                    restriction_message="",
                )
            )
            continue
        decisions.append(_decision_for_record(file_path, record))
    return decisions


def assert_qualification_paths_usable(
    paths: ProjectPaths,
    file_paths: list[str | Path],
) -> None:
    config = load_repository_config(paths)
    if config.mode == "connected":
        from app.services.data_scope_service import resolve_data_scope
        from app.services.remote_ledger_query_service import assert_remote_documents_usable

        try:
            assert_remote_documents_usable(resolve_data_scope(paths), file_paths)
        except ValueError as exc:
            raise QualificationAccessError(str(exc)) from None
        return
    blocked = [
        decision
        for decision in evaluate_qualification_paths(paths, file_paths)
        if not decision.selectable
    ]
    if not blocked:
        return
    names = "、".join(decision.file_path.name for decision in blocked[:5])
    reason = blocked[0].restriction_message
    raise QualificationAccessError(f"{names}：{reason}")


def assert_process_input_usable(paths: ProjectPaths, input_dir: Path) -> None:
    input_directory = Path(input_dir).resolve()
    candidates = sorted(input_directory.glob("*.pdf")) if input_directory.is_dir() else []
    state = load_current_input_source(paths)
    if (
        state is not None
        and is_archive_rework_source(state.source_type)
        and state.workspace_directory.resolve() == input_directory
    ):
        candidates = [state.source_reference.resolve() / item.name for item in candidates]
    assert_qualification_paths_usable(paths, candidates)
