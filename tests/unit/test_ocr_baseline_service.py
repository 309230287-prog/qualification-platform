from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.services.ocr_baseline_service import create_ocr_baseline


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_ledger(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE products (
                product_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                normalized_name TEXT NOT NULL
            );
            CREATE TABLE page_extractions (
                extraction_id TEXT PRIMARY KEY,
                document_version_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                raw_text TEXT NOT NULL
            );
            CREATE TABLE monitor_task_items (item_id TEXT PRIMARY KEY);
            INSERT INTO products VALUES
                ('P-1', '产品甲', '产品甲'),
                ('P-2', '产品乙', '产品乙');
            INSERT INTO page_extractions VALUES
                ('E-1', 'V-1', 1, 'pdf_text', '文本甲'),
                ('E-2', 'V-1', 1, 'ocr', '文本乙');
            INSERT INTO monitor_task_items VALUES ('TASK-ITEM-1');
            """
        )


def _create_monitor(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE monitor_merged_documents (
                id INTEGER PRIMARY KEY,
                normalized_name TEXT NOT NULL
            );
            INSERT INTO monitor_merged_documents VALUES (1, '产品甲');
            """
        )


def test_create_ocr_baseline_freezes_both_databases_and_archive_manifest(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "工作区"
    ledger = project_root / "系统数据" / "ledger" / "qualification_ledger.sqlite3"
    monitor = project_root / "系统数据" / "monitor" / "qualification_monitor.sqlite3"
    _create_ledger(ledger)
    _create_monitor(monitor)
    archive_root = project_root / "归档" / "已完成文件" / "合并完成"
    archive_root.mkdir(parents=True)
    archived_pdf = archive_root / "产品甲.pdf"
    orphan_pdf = archive_root / "产品丙.pdf"
    archived_pdf.write_bytes(b"pdf-product-a")
    orphan_pdf.write_bytes(b"pdf-product-c")
    operation_log = project_root / "系统数据" / "logs" / "operation.log"
    operation_log.parent.mkdir(parents=True)
    operation_log.write_text("baseline event", encoding="utf-8")
    machine_settings = tmp_path / "machine-settings.json"
    machine_settings.write_text(
        json.dumps({"last_project_root": str(project_root)}, ensure_ascii=False),
        encoding="utf-8",
    )
    output = tmp_path / "baseline-output"

    source_hashes = {
        path: _sha256(path)
        for path in (ledger, monitor, archived_pdf, orphan_pdf, operation_log, machine_settings)
    }
    result = create_ocr_baseline(
        project_root=project_root,
        output_directory=output,
        machine_settings_path=machine_settings,
        app_version="0.1.18",
        rule_version="unpublished",
        created_at="2026-07-25T20:00:00+08:00",
        runtime_observation={
            "checked_at": "2026-07-25T19:59:00+08:00",
            "platform_processes": [],
            "listening_ports": [],
            "conclusion": "no_platform_writer_detected",
        },
    )

    assert result.baseline_directory == output.resolve()
    assert result.manifest_path == output.resolve() / "baseline.json"
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["app_version"] == "0.1.18"
    assert manifest["rule_version"] == "unpublished"
    assert manifest["runtime_observation"]["conclusion"] == (
        "no_platform_writer_detected"
    )
    assert manifest["baseline_counts"] == {
        "first_run_task_items": 1,
        "monitor_merged_documents": 1,
        "page_extractions": 2,
        "post_first_run_product_delta": 1,
        "products": 2,
    }
    assert manifest["databases"]["ledger"]["source"]["journal_mode"] == "delete"
    assert manifest["databases"]["ledger"]["source"]["wal"]["exists"] is False
    assert manifest["databases"]["ledger"]["source"]["shm"]["exists"] is False
    assert manifest["databases"]["ledger"]["snapshot"]["integrity_check"] == "ok"
    assert manifest["databases"]["ledger"]["snapshot"]["table_counts"] == {
        "monitor_task_items": 1,
        "page_extractions": 2,
        "products": 2,
    }
    assert manifest["databases"]["monitor"]["snapshot"]["table_counts"] == {
        "monitor_merged_documents": 1
    }
    assert manifest["archive_pdfs"]["file_count"] == 2
    assert {item["relative_path"] for item in manifest["archive_pdfs"]["files"]} == {
        "产品甲.pdf",
        "产品丙.pdf",
    }
    assert manifest["reconciliation"]["product_count"] == 2
    assert manifest["reconciliation"]["archive_pdf_count"] == 2
    assert manifest["reconciliation"]["products_without_archive_pdf"] == [
        {"display_name": "产品乙", "normalized_name": "产品乙", "product_id": "P-2"}
    ]
    assert manifest["reconciliation"]["archive_pdfs_without_product"] == [
        {"normalized_name": "产品丙", "relative_path": "产品丙.pdf"}
    ]
    assert json.loads(result.changes_path.read_text(encoding="utf-8"))["changes"] == []
    assert result.sha256_manifest_path.is_file()
    for path, digest in source_hashes.items():
        assert _sha256(path) == digest


def test_create_ocr_baseline_refuses_to_overwrite_existing_output(tmp_path: Path) -> None:
    project_root = tmp_path / "工作区"
    _create_ledger(
        project_root / "系统数据" / "ledger" / "qualification_ledger.sqlite3"
    )
    _create_monitor(
        project_root / "系统数据" / "monitor" / "qualification_monitor.sqlite3"
    )
    (project_root / "归档" / "已完成文件" / "合并完成").mkdir(parents=True)
    output = tmp_path / "existing"
    output.mkdir()

    with pytest.raises(FileExistsError, match="基线目录已存在"):
        create_ocr_baseline(
            project_root=project_root,
            output_directory=output,
            app_version="0.1.18",
            rule_version="unpublished",
        )


def test_create_ocr_baseline_rejects_output_inside_archive_tree(tmp_path: Path) -> None:
    project_root = tmp_path / "工作区"
    _create_ledger(
        project_root / "系统数据" / "ledger" / "qualification_ledger.sqlite3"
    )
    _create_monitor(
        project_root / "系统数据" / "monitor" / "qualification_monitor.sqlite3"
    )
    archive_root = project_root / "归档" / "已完成文件" / "合并完成"
    archive_root.mkdir(parents=True)

    with pytest.raises(ValueError, match="不能位于归档 PDF 目录内"):
        create_ocr_baseline(
            project_root=project_root,
            output_directory=archive_root / "baseline",
            app_version="0.1.18",
            rule_version="unpublished",
        )
