from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.core.paths import ProjectPaths
from app.services.monitor_date_rule_service import MonitorPageText
from app.services.monitor_incremental_processing_service import (
    _formal_field_value_is_acceptable,
    activate_incremental_result,
    incremental_candidate_auto_approvable,
    prepare_incremental_document,
    process_incremental_archive_changes,
)
from app.services.official_ledger_query_service import OfficialLedgerCatalogRepository
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


@pytest.mark.parametrize(
    ("certificate_type", "field_type", "value", "expected"),
    [
        ("food_production_license", "license_number", "SC12345678901234", True),
        ("food_production_license", "license_number", "序号", False),
        ("food_business_license", "license_number", "JY14400001234567", True),
        ("food_business_license", "license_number", "2021年11月19日", False),
        ("food_production_license", "production_category", "调味品；糕点", True),
        ("food_production_license", "food_category", "上海市市场监督管理局", False),
        ("food_production_license", "licensed_scope", "食醋、酱油", True),
        ("food_production_license", "licensed_scope", "序号", False),
        ("business_license", "production_category", "调味品；糕点", False),
        ("inspection_report", "food_category", "食品", False),
    ],
)
def test_formal_fields_reject_obvious_ocr_noise(
    certificate_type: str,
    field_type: str,
    value: str,
    expected: bool,
) -> None:
    assert (
        _formal_field_value_is_acceptable(
            certificate_type=certificate_type,
            field_type=field_type,
            value=value,
        )
        is expected
    )


def _seed(paths: ProjectPaths, *, name: str = "产品A") -> tuple[UnifiedLedger, str, str]:
    paths.initialize()
    ledger = UnifiedLedger(unified_ledger_path(paths))
    archive = paths.completed_archives / "合并完成" / "批次A" / f"{name}.pdf"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"version-one")
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name=archive.name,
        display_name=name,
        normalized_name=name,
        product_code=None,
        file_path=str(archive),
        relative_path=f"合并完成/批次A/{archive.name}",
        sha256="1" * 64,
        file_size=archive.stat().st_size,
        page_count=2,
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at, lifecycle_status, published_at
            ) VALUES ('RULE-119', 'monitor', '0.1.19', ?, 1,
                      CURRENT_TIMESTAMP, 'published', CURRENT_TIMESTAMP)
            ON CONFLICT(rule_version_id) DO NOTHING""",
            ("a" * 64,),
        )
    return ledger, registration.document_id, registration.product_bag.product_id


def _pages(company: str = "广州示例食品有限公司") -> list[MonitorPageText]:
    return [
        MonitorPageText(
            page_number=1,
            text=f"营业执照\n名称 {company}\n营业期限 长期",
        ),
        MonitorPageText(
            page_number=2,
            text=f"检测报告\n委托单位 {company}\n检测日期 2026-07-20",
        ),
    ]


def test_same_hash_and_rule_reuses_candidate_without_extracting_twice(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)
    calls = 0

    def provide_pages() -> list[MonitorPageText]:
        nonlocal calls
        calls += 1
        return _pages()

    first = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=provide_pages,
    )
    second = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=provide_pages,
    )

    assert first.processing_run_id == second.processing_run_id
    assert second.reused is True
    assert calls == 1
    with ledger.connect() as connection:
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM processing_run_certificates
            WHERE processing_run_id=?""",
                (first.processing_run_id,),
            ).fetchone()[0]
            == 2
        )
        assert (
            connection.execute(
                """SELECT COUNT(*) FROM processing_run_fields
            WHERE processing_run_id=? AND decision_status='selected'""",
                (first.processing_run_id,),
            ).fetchone()[0]
            >= 4
        )
    assert (
        incremental_candidate_auto_approvable(ledger, processing_run_id=first.processing_run_id)
        is True
    )


def test_explicit_reprocess_creates_new_candidate_for_same_hash_and_rule(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)
    first = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )

    second = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
        force_reprocess=True,
    )

    assert second.processing_run_id != first.processing_run_id
    assert second.reused is False
    assert second.run_status == "candidate"


def test_candidate_does_not_replace_binding_until_explicit_activation(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, product_id = _seed(paths)

    prepared = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    with ledger.connect() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM product_current_result_bindings WHERE product_id=?",
                (product_id,),
            ).fetchone()
            is None
        )

    activated = activate_incremental_result(
        ledger,
        processing_run_id=prepared.processing_run_id,
        operator="测试员",
        reason="候选结果验收通过",
    )

    assert activated.product_id == product_id
    with ledger.connect() as connection:
        binding = connection.execute(
            "SELECT processing_run_id FROM product_current_result_bindings WHERE product_id=?",
            (product_id,),
        ).fetchone()
        formal_count = connection.execute(
            "SELECT COUNT(*) FROM official_formal_fields WHERE product_id=?",
            (product_id,),
        ).fetchone()[0]
    assert binding[0] == prepared.processing_run_id
    assert formal_count > 0


def test_changed_file_keeps_old_binding_and_closes_reconfirmation_only_after_activation(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, product_id = _seed(paths)
    first = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    activate_incremental_result(
        ledger,
        processing_run_id=first.processing_run_id,
        operator="测试员",
        reason="首版通过",
    )

    changed = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="2" * 64,
        file_size=12,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=lambda: _pages("广州新版食品有限公司"),
    )
    with ledger.connect() as connection:
        binding_before = connection.execute(
            "SELECT processing_run_id FROM product_current_result_bindings WHERE product_id=?",
            (product_id,),
        ).fetchone()[0]
        open_before = connection.execute(
            """SELECT COUNT(*) FROM product_issue_records
            WHERE product_id=? AND issue_type='new_document_version_requires_reconfirmation'
                  AND issue_status='open'""",
            (product_id,),
        ).fetchone()[0]
    assert binding_before == first.processing_run_id
    assert open_before == 1
    pending_product = OfficialLedgerCatalogRepository(paths).resolver.snapshot().products[0]
    assert pending_product.pending_new_version is True
    assert pending_product.fields == {}
    repository = OfficialLedgerCatalogRepository(paths)
    pending_document = repository.list_documents("merged")[0]
    assert repository.access_decisions([pending_document])[0].selectable is False

    activate_incremental_result(
        ledger,
        processing_run_id=changed.processing_run_id,
        operator="测试员",
        reason="新版复核通过",
    )
    with ledger.connect() as connection:
        binding_after = connection.execute(
            "SELECT processing_run_id FROM product_current_result_bindings WHERE product_id=?",
            (product_id,),
        ).fetchone()[0]
        open_after = connection.execute(
            """SELECT COUNT(*) FROM product_issue_records
            WHERE product_id=? AND issue_type='new_document_version_requires_reconfirmation'
                  AND issue_status='open'""",
            (product_id,),
        ).fetchone()[0]
    assert binding_after == changed.processing_run_id
    assert open_after == 0


def test_activation_rejects_stale_row_version_after_newer_result_is_published(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, product_id = _seed(paths)
    first = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    activate_incremental_result(
        ledger,
        processing_run_id=first.processing_run_id,
        operator="测试员",
        reason="首版通过",
    )

    older_candidate = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="2" * 64,
        file_size=12,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=lambda: _pages("广州旧候选有限公司"),
    )
    newer_candidate = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="3" * 64,
        file_size=13,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=lambda: _pages("广州新候选有限公司"),
    )

    with ledger.connect() as connection:
        expected_row_version = connection.execute(
            "SELECT row_version FROM product_current_result_bindings WHERE product_id=?",
            (product_id,),
        ).fetchone()[0]

    activate_incremental_result(
        ledger,
        processing_run_id=newer_candidate.processing_run_id,
        operator="测试员",
        reason="更新到最新结果",
        expected_row_version=expected_row_version,
    )

    with pytest.raises(ValueError, match="result_version_conflict"):
        activate_incremental_result(
            ledger,
            processing_run_id=older_candidate.processing_run_id,
            operator="测试员",
            reason="旧任务尝试覆盖新结果",
            expected_row_version=expected_row_version,
        )

    with ledger.connect() as connection:
        current = connection.execute(
            "SELECT processing_run_id, row_version FROM product_current_result_bindings "
            "WHERE product_id=?",
            (product_id,),
        ).fetchone()
    assert tuple(current) == (newer_candidate.processing_run_id, 2)


def test_extraction_failure_is_recorded_and_can_be_retried(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)

    with pytest.raises(RuntimeError, match="OCR 暂时失败"):
        prepare_incremental_document(
            ledger,
            document_id=document_id,
            sha256="1" * 64,
            file_size=11,
            page_count=2,
            rule_version_id="RULE-119",
            page_text_provider=lambda: (_ for _ in ()).throw(RuntimeError("OCR 暂时失败")),
        )

    with ledger.connect() as connection:
        failed = connection.execute(
            "SELECT run_status, error_message FROM processing_runs"
        ).fetchone()
    assert tuple(failed) == ("failed", "OCR 暂时失败")

    retried = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256="1" * 64,
        file_size=11,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    assert retried.reused is False
    assert retried.run_status == "candidate"


def test_archive_change_scan_skips_current_same_hash_instead_of_rescanning_all(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)
    archive = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    digest = __import__("hashlib").sha256(archive.read_bytes()).hexdigest()
    prepared = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256=digest,
        file_size=archive.stat().st_size,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    activate_incremental_result(
        ledger,
        processing_run_id=prepared.processing_run_id,
        operator="测试员",
        reason="首版通过",
    )
    calls = 0

    def provider(_path: Path) -> list[MonitorPageText]:
        nonlocal calls
        calls += 1
        return _pages()

    result = process_incremental_archive_changes(
        paths,
        page_text_provider=provider,
    )

    assert result.discovered_count == 1
    assert result.reused_count == 1
    assert result.processed_count == 0
    assert calls == 0


def test_archive_processing_recognizes_same_document_after_path_changes(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)
    original = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    with ledger.connect() as connection:
        connection.execute(
            "UPDATE documents SET sha256=? WHERE document_id=?",
            (digest, document_id),
        )
        connection.execute(
            "UPDATE document_versions SET sha256=? WHERE document_id=?",
            (digest, document_id),
        )
    moved = paths.expired_archives / "合并完成" / "批次A" / original.name
    moved.parent.mkdir(parents=True, exist_ok=True)
    original.replace(moved)

    result = process_incremental_archive_changes(
        paths,
        page_text_provider=lambda _path: _pages(),
        auto_activate=False,
        archive_paths=[moved],
    )

    assert result.processed_count == 1
    assert result.failure_count == 0
    with ledger.connect() as connection:
        documents = connection.execute(
            "SELECT document_id, file_path FROM documents WHERE source_type='merged'"
        ).fetchall()
    assert [tuple(row) for row in documents] == [(document_id, str(moved.resolve()))]


def test_selected_archive_reprocesses_only_requested_pdf_even_when_hash_is_current(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, _product_id = _seed(paths)
    selected = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    other = paths.completed_archives / "合并完成" / "批次A" / "产品B.pdf"
    other.write_bytes(b"other-product")
    digest = __import__("hashlib").sha256(selected.read_bytes()).hexdigest()
    first = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256=digest,
        file_size=selected.stat().st_size,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    activate_incremental_result(
        ledger,
        processing_run_id=first.processing_run_id,
        operator="测试员",
        reason="首版通过",
    )
    calls: list[str] = []

    result = process_incremental_archive_changes(
        paths,
        page_text_provider=lambda path: calls.append(path.name) or _pages(),
        archive_paths=[selected],
        force_reprocess=True,
        auto_activate=False,
    )

    assert calls == ["产品A.pdf"]
    assert result.discovered_count == 1
    assert result.processed_count == 1
    assert result.reused_count == 0
    assert result.candidate_count == 1


def test_archive_change_scan_activates_only_new_product_and_keeps_existing_binding(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    ledger, document_id, existing_product_id = _seed(paths)
    existing_archive = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    digest = __import__("hashlib").sha256(existing_archive.read_bytes()).hexdigest()
    existing = prepare_incremental_document(
        ledger,
        document_id=document_id,
        sha256=digest,
        file_size=existing_archive.stat().st_size,
        page_count=2,
        rule_version_id="RULE-119",
        page_text_provider=_pages,
    )
    activate_incremental_result(
        ledger,
        processing_run_id=existing.processing_run_id,
        operator="测试员",
        reason="已有产品首版通过",
    )
    new_archive = paths.completed_archives / "合并完成" / "批次A" / "产品B.pdf"
    new_archive.write_bytes(b"new-product")

    result = process_incremental_archive_changes(
        paths,
        page_text_provider=lambda _path: _pages(),
    )

    assert result.discovered_count == 2
    assert result.reused_count == 1
    assert result.processed_count == 1
    assert result.activated_count == 1
    with ledger.connect() as connection:
        bindings = connection.execute(
            "SELECT product_id, processing_run_id FROM product_current_result_bindings"
        ).fetchall()
    assert len(bindings) == 2
    assert (
        next(
            row["processing_run_id"] for row in bindings if row["product_id"] == existing_product_id
        )
        == existing.processing_run_id
    )


def test_archive_processing_bootstraps_packaged_rule_when_database_has_none(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    archive = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(b"new-product")

    result = process_incremental_archive_changes(
        paths,
        page_text_provider=lambda _path: _pages(),
        auto_activate=False,
    )

    assert result.failure_count == 0
    assert result.processed_count == 1
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        published = connection.execute(
            """SELECT version FROM rule_versions
            WHERE lifecycle_status='published' AND enabled=1"""
        ).fetchall()
    assert [row["version"] for row in published] == ["0.1.19-rules-20260728-1"]
