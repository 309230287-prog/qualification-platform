from __future__ import annotations

import sqlite3
from pathlib import Path

from app.services.data_scope_service import ResolvedDataScope, ResolvedRepositoryView
from app.services.remote_ledger_query_service import RemoteLedgerCatalogRepository
from app.services.unified_ledger_service import UnifiedLedger


def _view(root: Path, repository_id: str) -> ResolvedRepositoryView:
    database = root / f"{repository_id}.sqlite3"
    UnifiedLedger(database).ensure_schema()
    return ResolvedRepositoryView(
        repository_id,
        repository_id,
        root / repository_id,
        database,
        None,
        None,
        "2026-07-20T10:00:00",
        False,
    )


def _insert(
    view: ResolvedRepositoryView,
    *,
    document_id: str,
    sha256: str,
    batch: str = "批次A",
    stamp: str | None = None,
    status: str = "normal",
    isolation: str = "active",
) -> None:
    view.archive_root.mkdir(parents=True, exist_ok=True)
    relative = f"已盖章的/{stamp}/{batch}/白菜.pdf" if stamp else f"合并完成/{batch}/白菜.pdf"
    file_path = view.archive_root / relative
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(sha256.encode())
    with sqlite3.connect(view.ledger_database) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO repositories VALUES (?, ?, 'remote', ?, ?)",
            (view.repository_id, view.display_name, "2026-07-20", "2026-07-20"),
        )
        batch_id = f"{view.repository_id}-{batch}-{stamp or 'merged'}"
        connection.execute(
            "INSERT OR IGNORE INTO archive_batches VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
            (
                batch_id,
                view.repository_id,
                batch,
                "stamped" if stamp else "merged",
                stamp,
                "2026-07-20",
                "2026-07-20",
            ),
        )
        connection.execute(
            "INSERT INTO documents VALUES (?, ?, ?, ?, ?, '白菜', '白菜', NULL, ?, ?, ?, 1, ?, ?)",
            (
                document_id,
                batch_id,
                "stamped" if stamp else "merged",
                stamp,
                file_path.name,
                relative,
                file_path.stat().st_size,
                sha256,
                "2026-07-20",
                "2026-07-20",
            ),
        )
        connection.execute(
            """INSERT INTO certificate_dates VALUES (
                ?, ?, 0, '检测报告', '2026-07-01', '2027-07-01', ?, 346,
                'REPORT_ONE_YEAR', 1, '检测日期', '2026-07-01', 'ocr', 1, ?
            )""",
            (f"cert-{document_id}", document_id, status, "2026-07-20"),
        )
        if isolation != "active":
            connection.execute(
                "INSERT INTO isolation_records VALUES (?, ?, ?, ?, NULL, NULL, NULL, NULL, 1, ?)",
                (f"iso-{document_id}", document_id, isolation, "2026-07-20", "2026-07-20"),
            )


def _scope(*views: ResolvedRepositoryView) -> ResolvedDataScope:
    return ResolvedDataScope(
        "all_remote", "all_remote", "connected", tuple(views), False, "2026-07-20T10:00:00"
    )


def test_combined_remote_view_deduplicates_same_document_and_sha(tmp_path: Path) -> None:
    lan = _view(tmp_path, "lan")
    wecom = _view(tmp_path, "wecom")
    _insert(lan, document_id="DOC-1", sha256="same")
    _insert(wecom, document_id="DOC-1", sha256="same")
    documents = RemoteLedgerCatalogRepository(_scope(lan, wecom)).list_documents("merged")
    assert len(documents) == 1
    assert documents[0].repository_ids == ("lan", "wecom")


def test_combined_remote_view_keeps_same_name_with_different_content(tmp_path: Path) -> None:
    lan = _view(tmp_path, "lan")
    wecom = _view(tmp_path, "wecom")
    _insert(lan, document_id="DOC-1", sha256="one")
    _insert(wecom, document_id="DOC-1", sha256="two")
    documents = RemoteLedgerCatalogRepository(_scope(lan, wecom)).list_documents("merged")
    assert len(documents) == 2


def test_remote_view_keeps_different_stamp_and_batch(tmp_path: Path) -> None:
    lan = _view(tmp_path, "lan")
    _insert(lan, document_id="DOC-1", sha256="one", batch="批次A", stamp="章A")
    _insert(lan, document_id="DOC-2", sha256="two", batch="批次B", stamp="章B")
    documents = RemoteLedgerCatalogRepository(_scope(lan)).list_documents("stamped")
    assert {(item.stamp_name, item.batch_name) for item in documents} == {
        ("章A", "批次A"),
        ("章B", "批次B"),
    }


def test_remote_expired_or_isolated_document_is_not_selectable(tmp_path: Path) -> None:
    lan = _view(tmp_path, "lan")
    _insert(lan, document_id="DOC-1", sha256="one", status="expired")
    _insert(lan, document_id="DOC-2", sha256="two", isolation="isolated")
    repository = RemoteLedgerCatalogRepository(_scope(lan))
    decisions = repository.access_decisions(repository.list_documents("merged"))
    assert all(not item.selectable for item in decisions)
