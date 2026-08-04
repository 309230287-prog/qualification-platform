from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from reportlab.pdfgen import canvas

from scripts.plan_monitor_history_batches import build_history_batch_plan
from scripts.snapshot_formal_data import snapshot_formal_data


def _write_pdf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, text)
    pdf.showPage()
    pdf.save()


def test_build_history_batch_plan_creates_read_only_batch_manifest(tmp_path: Path) -> None:
    source_root = tmp_path / "归档库"
    _write_pdf(source_root / "批次A" / "001白菜.pdf", "白菜")
    _write_pdf(source_root / "批次A" / "002萝卜.pdf", "萝卜")
    _write_pdf(source_root / "批次B" / "003黄芪.pdf", "黄芪")

    result = build_history_batch_plan(
        source_root=source_root,
        output_path=tmp_path / "history-batches.json",
        batch_size=2,
    )

    assert result["total_pdf_count"] == 3
    assert len(result["batches"]) == 2
    assert result["batches"][0]["start_index"] == 1
    assert result["batches"][0]["end_index"] == 2
    assert result["batches"][0]["pdf_count"] == 2
    assert result["batches"][0]["files"][0]["relative_path"] == "批次A/001白菜.pdf"
    assert result["batches"][0]["files"][0]["page_count"] == 1
    assert result["batches"][0]["input_list_sha256"]
    assert result["batches"][0]["idempotency_key"]


def test_snapshot_formal_data_records_sha_size_and_schema_counts(tmp_path: Path) -> None:
    database_path = tmp_path / "formal.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE demo(id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO demo(name) VALUES ('白菜')")

    result = snapshot_formal_data(
        database_paths=[database_path],
        output_path=tmp_path / "formal-snapshot.json",
    )

    assert result["database_count"] == 1
    entry = result["databases"][0]
    assert entry["path"] == str(database_path.resolve())
    assert entry["sha256"]
    assert entry["size"] > 0
    assert entry["sqlite"]["table_counts"]["demo"] == 1
    assert (
        json.loads((tmp_path / "formal-snapshot.json").read_text(encoding="utf-8"))[
            "database_count"
        ]
        == 1
    )
