from __future__ import annotations

from pathlib import Path

import pytest

import app.services.monitor_product_bag_ingestion_service as ingestion_service
from app.core.paths import ProjectPaths
from app.services.monitor_product_bag_ingestion_service import (
    ingest_completed_archives_as_product_bags,
)
from app.services.unified_ledger_service import UnifiedLedger


def _write_pdf(path: Path, payload: bytes = b"%PDF-1.4\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_ingests_each_completed_pdf_as_one_product_bag_with_four_slots(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    first = paths.completed_archives / "合并完成" / "批次A" / "001白菜.pdf"
    second = paths.completed_archives / "合并完成" / "批次A" / "002萝卜.pdf"
    _write_pdf(first, b"first")
    _write_pdf(second, b"second")
    _write_pdf(paths.completed_archives / "已盖章的" / "测试章" / "批次A" / "001白菜.pdf")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    result = ingest_completed_archives_as_product_bags(paths, ledger)
    repeated = ingest_completed_archives_as_product_bags(paths, ledger)

    assert repeated == result
    assert result.product_count == 2
    assert result.document_version_count == 2
    assert result.slot_count == 12
    assert result.unresolved_count == 0
    with ledger.connect() as connection:
        products = connection.execute(
            "SELECT display_name, normalized_name FROM products ORDER BY display_name"
        ).fetchall()
        documents = connection.execute(
            "SELECT file_name, source_type, sha256 FROM documents ORDER BY file_name"
        ).fetchall()
        slot_rows = connection.execute(
            """SELECT p.display_name, s.slot_type, s.slot_order
            FROM product_certificate_slots s
            JOIN products p ON p.product_id=s.product_id
            ORDER BY p.display_name, s.slot_order"""
        ).fetchall()

    assert [tuple(row) for row in products] == [("001白菜", "001白菜"), ("002萝卜", "002萝卜")]
    assert [tuple(row[:2]) for row in documents] == [
        ("001白菜.pdf", "merged"),
        ("002萝卜.pdf", "merged"),
    ]
    assert all(len(str(row["sha256"])) == 64 for row in documents)
    assert [tuple(row) for row in slot_rows] == [
        ("001白菜", "business_license", 1),
        ("001白菜", "food_production_license", 2),
        ("001白菜", "food_operation_license", 3),
        ("001白菜", "food_related", 4),
        ("001白菜", "inspection_report", 5),
        ("001白菜", "other_materials", 6),
        ("002萝卜", "business_license", 1),
        ("002萝卜", "food_production_license", 2),
        ("002萝卜", "food_operation_license", 3),
        ("002萝卜", "food_related", 4),
        ("002萝卜", "inspection_report", 5),
        ("002萝卜", "other_materials", 6),
    ]


def test_ingestion_keeps_same_product_and_adds_new_version_when_file_changes(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "001白菜.pdf"
    _write_pdf(pdf, b"first")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    first = ingest_completed_archives_as_product_bags(paths, ledger)
    _write_pdf(pdf, b"changed")
    second = ingest_completed_archives_as_product_bags(paths, ledger)

    assert first.product_count == 1
    assert second.product_count == 1
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM document_versions").fetchone()[0] == 2
        assert (
            connection.execute("SELECT COUNT(*) FROM product_certificate_slots").fetchone()[0]
            == 6
        )


def test_same_batch_duplicate_normalized_names_are_reported_not_overwritten(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf", b"first")
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "白菜 .PDF", b"second")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")

    result = ingest_completed_archives_as_product_bags(paths, ledger)

    assert result.product_count == 1
    assert result.unresolved_count == 1
    assert result.unresolved_reasons == ("DUPLICATE_PRODUCT_NAME_IN_BATCH",)


def test_unreadable_archive_is_reported_without_blocking_other_products(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "workspace")
    paths.initialize()
    readable = paths.completed_archives / "合并完成" / "批次A" / "001白菜.pdf"
    unreadable = paths.completed_archives / "合并完成" / "批次A" / "002萝卜.pdf"
    _write_pdf(readable, b"readable")
    _write_pdf(unreadable, b"unreadable")
    ledger = UnifiedLedger(tmp_path / "ledger.sqlite3")
    original_sha256 = ingestion_service._sha256

    def deny_one_file(path: Path) -> str:
        if path == unreadable:
            raise PermissionError("simulated archive permission failure")
        return original_sha256(path)

    monkeypatch.setattr(ingestion_service, "_sha256", deny_one_file)

    result = ingest_completed_archives_as_product_bags(paths, ledger)

    assert result.product_count == 1
    assert result.document_version_count == 1
    assert result.unresolved_count == 1
    assert result.unresolved_reasons == ("FILE_UNREADABLE",)
