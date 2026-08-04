from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

import app.services.delivery_package_service as delivery_package_module
from app.core.paths import ProjectPaths
from app.services.catalog_index_service import catalog_database_path
from app.services.catalog_repository import CatalogRepository
from app.services.delivery_batch_service import DeliveryBatchService
from app.services.delivery_package_service import (
    DELIVERY_PACKAGE_HEADERS,
    DeliveryPackageError,
    generate_delivery_package,
)
from app.services.monitor_date_rule_service import MonitorPageText
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_ledger_ingestion_service import persist_monitor_document_evidence
from app.services.monitor_repository import MonitorRepository
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _prepare_direct_delivery(
    paths: ProjectPaths,
    *,
    customer_names: list[str],
) -> tuple[DeliveryBatchService, str]:
    merged = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    stamped = paths.completed_archives / "已盖章的" / "检测章" / "批次B" / "白菜.pdf"
    merged.parent.mkdir(parents=True)
    stamped.parent.mkdir(parents=True)
    merged.write_bytes(b"merged-pdf")
    stamped.write_bytes(b"stamped-pdf")
    normalized = normalize_product_name(merged.name)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name=merged.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=str(merged.resolve()),
        relative_path=merged.relative_to(paths.completed_archives).as_posix(),
        sha256=hashlib.sha256(merged.read_bytes()).hexdigest(),
        file_size=merged.stat().st_size,
        page_count=3,
        document_role="merged_archive",
    )
    persist_monitor_document_evidence(
        ledger,
        document_version_id=registration.document_version_id,
        page_texts=[
            MonitorPageText(
                page_number=1,
                text="营业执照\n名称 广州市测试食品有限公司\n营业期限 长期",
            ),
            MonitorPageText(
                page_number=2,
                text="食品生产许可证\n生产者名称 广州市测试食品有限公司\n有效期至 2028年06月30日",
            ),
            MonitorPageText(
                page_number=3,
                text="检测报告\n委托单位 广州市测试食品有限公司\n报告签发日期 2026年07月01日",
            ),
        ],
        rule_version="monitor-rules-v5",
        today=date(2026, 7, 24),
    )
    with ledger.connect() as connection:
        connection.execute(
            "UPDATE field_candidates SET decision_status='selected' "
            "WHERE decision_status='pending'"
        )
    monitor = MonitorRepository(monitor_database_path(paths))
    monitor.ensure_schema()
    with sqlite3.connect(monitor.database_path) as connection:
        connection.execute(
            "INSERT INTO monitor_stamped_links "
            "(merged_file_path,stamp_name,batch_name,file_path,indexed_at) VALUES(?,?,?,?,?)",
            (str(merged.resolve()), "检测章", "批次B", str(stamped.resolve()), "2026-07-24"),
        )
    catalog = CatalogRepository(catalog_database_path(paths))
    catalog.replace_documents(
        [
            {
                "source_type": "stamped",
                "stamp_name": "检测章",
                "batch_name": "批次B",
                "file_name": stamped.name,
                "display_name": normalized.display_name,
                "normalized_name": normalized.normalized_name,
                "product_code": normalized.product_code,
                "file_path": str(stamped.resolve()),
            }
        ]
    )
    catalog_id = catalog.list_documents("stamped", "检测章")[0].document_id
    service = DeliveryBatchService(paths)
    batch = service.create_batch("招商银行订单")
    for customer_name in customer_names:
        item = service.add_request_items(
            batch.batch_id, [{"original_name": customer_name}]
        )[0]
        service.select_catalog_document(
            batch.batch_id,
            request_item_id=item.request_item_id,
            catalog_document_id=catalog_id,
            source_type="stamped",
        )
    service.prepare_direct_delivery(batch.batch_id)
    return service, batch.batch_id


def test_generate_delivery_package_creates_eight_field_excel_txt_zip_and_snapshot(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(
        paths, customer_names=["客户名称A", "客户名称B"]
    )

    result = generate_delivery_package(paths, batch_id=batch_id)

    assert result.pdf_count == 1
    assert result.excel_row_count == 2
    assert result.not_delivered_count == 0
    assert result.status == "completed"
    assert result.txt_path.read_text(encoding="utf-8-sig").strip() == "本批次无未交付资质"
    workbook = load_workbook(result.excel_path)
    sheet = workbook["资质清单"]
    assert [cell.value for cell in sheet[1]] == list(DELIVERY_PACKAGE_HEADERS)
    assert [cell.value for cell in sheet[2]] == [
        "客户名称A",
        "白菜",
        "广州市测试食品有限公司",
        "广州市测试食品有限公司",
        "广州市测试食品有限公司",
        "长期",
        "2028-06-30",
        "2027-07-01",
    ]
    assert sheet["A3"].value == "客户名称B"
    with ZipFile(result.zip_path) as archive:
        assert sorted(archive.namelist()) == [
            "未交付清单.txt",
            "资质PDF/白菜.pdf",
            "资质清单.xlsx",
        ]
    reopened = service.get_batch(batch_id)
    assert reopened is not None
    assert reopened.status == "completed"
    with service.ledger.connect() as connection:
        snapshot_count = connection.execute(
            "SELECT COUNT(*) FROM delivery_snapshots WHERE batch_id=?", (batch_id,)
        ).fetchone()[0]
    assert snapshot_count == 1


def test_delivery_package_does_not_silently_drop_unselected_request_items(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["已选择商品"])
    service.add_request_items(
        batch_id,
        [
            {
                "original_name": "有候选但未选择商品",
                "brand": "测试品牌",
                "specification": "500g",
            }
        ],
    )

    with pytest.raises(DeliveryPackageError, match="未交付项目"):
        generate_delivery_package(paths, batch_id=batch_id)

    result = generate_delivery_package(
        paths,
        batch_id=batch_id,
        confirm_partial=True,
        confirm_incomplete_fields=True,
    )

    assert result.status == "partial_completed"
    assert result.excel_row_count == 1
    assert result.not_delivered_count == 1
    text = result.txt_path.read_text(encoding="utf-8-sig")
    assert "有候选但未选择商品" in text
    assert "尚未选择交付资质" in text
    assert "品牌=测试品牌" in text
    assert "规格=500g" in text


def test_delivery_package_does_not_export_pending_field_candidates(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE field_candidates SET decision_status='pending' "
            "WHERE field_type='company_name'"
        )

    with pytest.raises(DeliveryPackageError, match="字段为空"):
        generate_delivery_package(paths, batch_id=batch_id)

    result = generate_delivery_package(
        paths, batch_id=batch_id, confirm_incomplete_fields=True
    )
    sheet = load_workbook(result.excel_path, data_only=True)["资质清单"]
    assert sheet.cell(row=2, column=3).value is None
    assert sheet.cell(row=2, column=4).value is None
    assert sheet.cell(row=2, column=5).value is None


def test_missing_business_license_is_blank_instead_of_assumed_long_term(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE certificate_instances SET certificate_type='unknown_document' "
            "WHERE certificate_type='business_license'"
        )

    result = generate_delivery_package(
        paths, batch_id=batch_id, confirm_incomplete_fields=True
    )
    sheet = load_workbook(result.excel_path, data_only=True)["资质清单"]
    assert sheet.cell(row=2, column=6).value is None


def test_delivery_preview_marks_missing_fields_without_creating_package(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE field_candidates SET decision_status='pending' "
            "WHERE field_type='company_name'"
        )

    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )

    assert preview["row_count"] == 1
    assert preview["missing_field_count"] == 3
    assert preview["rows"][0]["fields"]["营业执照公司名称"]["status"] == "warning"
    assert preview["rows"][0]["fields"]["营业执照公司名称"]["value"] == ""
    assert not (paths.delivery_files / "招商银行订单" / "资质清单.xlsx").exists()


def test_delivery_preview_counts_request_items_that_have_not_been_selected(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["已选择商品"])
    service.add_request_items(batch_id, [{"original_name": "尚未选择商品"}])

    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )

    assert preview["not_delivered_count"] == 1
    assert preview["failed_selection_count"] == 0
    assert preview["direct_failed_selection_count"] == 0
    reopened = service.get_batch(batch_id)
    assert reopened is not None
    assert reopened.not_delivered_items[0].category == "unselected"


def test_delivery_temporary_override_changes_snapshot_only_not_formal_candidates(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )
    selection_id = preview["rows"][0]["selection_id"]
    with service.ledger.connect() as connection:
        formal_value = connection.execute(
            "SELECT normalized_value FROM field_candidates "
            "WHERE field_type='company_name' AND decision_status='selected' LIMIT 1"
        ).fetchone()[0]

    delivery_package_module.save_delivery_field_overrides(
        paths,
        batch_id=batch_id,
        updates=[
            {
                "selection_id": selection_id,
                "field_name": "营业执照公司名称",
                "value": "本批次临时公司名称",
            }
        ],
        operator="本机测试用户",
    )
    updated = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )
    result = generate_delivery_package(paths, batch_id=batch_id)
    sheet = load_workbook(result.excel_path, data_only=True)["资质清单"]

    assert updated["rows"][0]["fields"]["营业执照公司名称"] == {
        "value": "本批次临时公司名称",
        "status": "overridden",
        "source": "本批次临时修正",
    }
    assert sheet.cell(row=2, column=3).value == "本批次临时公司名称"
    with service.ledger.connect() as connection:
        current_formal_value = connection.execute(
            "SELECT normalized_value FROM field_candidates "
            "WHERE field_type='company_name' AND decision_status='selected' LIMIT 1"
        ).fetchone()[0]
        override = connection.execute(
            "SELECT previous_value,override_value,operator FROM delivery_field_overrides"
        ).fetchone()
        snapshot_payload = json.loads(
            connection.execute(
                "SELECT payload_json FROM delivery_snapshots "
                "WHERE batch_id=? ORDER BY snapshot_version DESC LIMIT 1",
                (batch_id,),
            ).fetchone()[0]
        )
    assert current_formal_value == formal_value
    assert tuple(override) == (formal_value, "本批次临时公司名称", "本机测试用户")
    assert snapshot_payload["app_version"] == "0.1.22"
    assert snapshot_payload["field_overrides"][0]["previous_value"] == formal_value
    assert snapshot_payload["field_overrides"][0]["override_value"] == "本批次临时公司名称"
    assert snapshot_payload["field_sources"][selection_id]["营业执照公司名称"] == "batch_override"


def test_delivery_artifacts_can_be_regenerated_from_latest_snapshot(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    _, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generated = generate_delivery_package(paths, batch_id=batch_id)
    generated.excel_path.unlink()
    generated.txt_path.unlink()
    generated.zip_path.unlink()

    excel = delivery_package_module.regenerate_delivery_artifact(
        paths, batch_id=batch_id, artifact="excel"
    )
    text = delivery_package_module.regenerate_delivery_artifact(
        paths, batch_id=batch_id, artifact="txt"
    )
    archive = delivery_package_module.regenerate_delivery_artifact(
        paths, batch_id=batch_id, artifact="zip"
    )

    assert excel.is_file()
    assert text.read_text(encoding="utf-8-sig").strip() == "本批次无未交付资质"
    with ZipFile(archive) as package:
        assert "资质清单.xlsx" in package.namelist()
        assert "未交付清单.txt" in package.namelist()
        assert "资质PDF/白菜.pdf" in package.namelist()


def test_delivery_snapshot_rejects_invalid_payload_format(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generate_delivery_package(paths, batch_id=batch_id)
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE delivery_snapshots SET payload_json='[]' WHERE batch_id=?",
            (batch_id,),
        )

    with pytest.raises(DeliveryPackageError, match="交付快照格式无效"):
        delivery_package_module.get_delivery_package_preview(paths, batch_id=batch_id)
    with pytest.raises(DeliveryPackageError, match="交付快照格式无效"):
        delivery_package_module.regenerate_delivery_artifact(
            paths, batch_id=batch_id, artifact="excel"
        )


def test_regenerated_zip_uses_snapshot_pdf_manifest_not_current_selections(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generated = generate_delivery_package(paths, batch_id=batch_id)
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE delivery_selections SET status='failed' WHERE batch_id=?",
            (batch_id,),
        )
    generated.zip_path.unlink()

    archive = delivery_package_module.regenerate_delivery_artifact(
        paths, batch_id=batch_id, artifact="zip"
    )

    with ZipFile(archive) as package:
        assert "资质PDF/白菜.pdf" in package.namelist()


def test_complete_delivery_folder_can_be_rebuilt_from_snapshot(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    _, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generated = generate_delivery_package(paths, batch_id=batch_id)
    delivered_pdf = generated.pdf_directory / "白菜.pdf"
    delivered_pdf.unlink()
    generated.excel_path.unlink()
    generated.txt_path.unlink()
    generated.zip_path.unlink()

    output = delivery_package_module.regenerate_delivery_artifact(
        paths, batch_id=batch_id, artifact="all"
    )

    assert output == generated.output_directory
    assert delivered_pdf.read_bytes() == b"stamped-pdf"
    assert generated.excel_path.is_file()
    assert generated.txt_path.is_file()
    with ZipFile(generated.zip_path) as package:
        assert "资质PDF/白菜.pdf" in package.namelist()


def test_formal_delivery_field_correction_uses_manual_review_and_lock(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )
    selection_id = preview["rows"][0]["selection_id"]

    corrected = delivery_package_module.save_formal_delivery_field_correction(
        paths,
        batch_id=batch_id,
        selection_id=selection_id,
        field_name="营业执照公司名称",
        value="正式修正公司名称",
        reviewer="审核员",
        reason="对照营业执照原件修正",
    )

    assert corrected["rows"][0]["fields"]["营业执照公司名称"]["value"] == "正式修正公司名称"
    assert corrected["rows"][0]["fields"]["营业执照公司名称"]["source"] == "正式数据库已确认值"
    with service.ledger.connect() as connection:
        review = connection.execute(
            "SELECT before_value,after_value,reason,reviewer FROM manual_reviews "
            "ORDER BY reviewed_at DESC LIMIT 1"
        ).fetchone()
        lock_count = connection.execute(
            "SELECT COUNT(*) FROM manual_field_locks WHERE lock_status='active'"
        ).fetchone()[0]
    assert tuple(review) == (
        "广州市测试食品有限公司",
        "正式修正公司名称",
        "对照营业执照原件修正",
        "审核员",
    )
    assert lock_count == 1


def test_delivery_package_rechecks_expired_or_isolated_files_before_final_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    monkeypatch.setattr(
        delivery_package_module,
        "evaluate_qualification_paths",
        lambda current_paths, file_paths: [
            SimpleNamespace(
                selectable=False,
                restriction_message="该资质已过期，禁止交付。",
            )
            for _ in file_paths
        ],
    )

    with pytest.raises(DeliveryPackageError, match="已过期"):
        generate_delivery_package(paths, batch_id=batch_id)

    reopened = service.get_batch(batch_id)
    assert reopened is not None
    assert reopened.selections[0].status == "failed"
    assert reopened.not_delivered_items[0].category == "expired_or_isolated"
    assert "已过期" in reopened.not_delivered_items[0].reason


def test_delivery_package_requires_confirmation_for_partial_delivery(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    service.record_not_delivered(
        batch_id,
        request_item_id=None,
        original_name="客户缺失商品",
        category="not_found",
        reason="归档库未找到候选资质。",
    )

    with pytest.raises(DeliveryPackageError, match="确认部分交付"):
        generate_delivery_package(paths, batch_id=batch_id)

    result = generate_delivery_package(
        paths, batch_id=batch_id, confirm_partial=True
    )

    assert result.status == "partial_completed"
    assert result.not_delivered_count == 1
    text = result.txt_path.read_text(encoding="utf-8-sig")
    assert "归档库未找到" in text
    assert "客户缺失商品" in text
    assert "归档库未找到候选资质" in text


def test_completed_delivery_batch_rejects_new_package_and_field_changes(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generated = generate_delivery_package(paths, batch_id=batch_id)
    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )
    selection_id = str(preview["rows"][0]["selection_id"])
    artifact_hashes = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (generated.excel_path, generated.txt_path, generated.zip_path)
    }
    with service.ledger.connect() as connection:
        snapshot_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM delivery_snapshots WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
        )
        override_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM delivery_field_overrides WHERE batch_id=?",
                (batch_id,),
            ).fetchone()[0]
        )

    rejected_operations = [
        lambda: generate_delivery_package(
            paths,
            batch_id=batch_id,
            confirm_partial=True,
            confirm_incomplete_fields=True,
        ),
        lambda: delivery_package_module.save_delivery_field_overrides(
            paths,
            batch_id=batch_id,
            updates=[
                {
                    "selection_id": selection_id,
                    "field_name": "营业执照公司名称",
                    "value": "不应写入的临时名称",
                }
            ],
            operator="测试员",
        ),
        lambda: delivery_package_module.save_formal_delivery_field_correction(
            paths,
            batch_id=batch_id,
            selection_id=selection_id,
            field_name="营业执照公司名称",
            value="不应写入的正式名称",
            reviewer="测试员",
            reason="验证历史批次封账",
        ),
    ]
    for operation in rejected_operations:
        with pytest.raises(DeliveryPackageError, match="已经结束"):
            operation()

    with service.ledger.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM delivery_snapshots WHERE batch_id=?",
            (batch_id,),
        ).fetchone()[0] == snapshot_count
        assert connection.execute(
            "SELECT COUNT(*) FROM delivery_field_overrides WHERE batch_id=?",
            (batch_id,),
        ).fetchone()[0] == override_count
        assert connection.execute(
            "SELECT COUNT(*) FROM manual_reviews"
        ).fetchone()[0] == 0
    assert {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (generated.excel_path, generated.txt_path, generated.zip_path)
    } == artifact_hashes


def test_completed_delivery_preview_reads_snapshot_without_mutating_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service, batch_id = _prepare_direct_delivery(paths, customer_names=["客户名称A"])
    generate_delivery_package(paths, batch_id=batch_id)
    with service.ledger.connect() as connection:
        connection.execute(
            "UPDATE field_candidates SET raw_value='后来修改的公司名称',"
            "normalized_value='后来修改的公司名称' "
            "WHERE field_type='company_name' AND decision_status='selected'"
        )
        before_counts = tuple(
            connection.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM delivery_request_items WHERE batch_id=?),"
                "(SELECT COUNT(*) FROM delivery_not_delivered_items WHERE batch_id=?),"
                "(SELECT COUNT(*) FROM delivery_snapshots WHERE batch_id=?)",
                (batch_id, batch_id, batch_id),
            ).fetchone()
        )

    def unexpected_write(*args: object, **kwargs: object) -> None:
        raise AssertionError("历史预览不应重新计算或补写未交付记录")

    monkeypatch.setattr(
        delivery_package_module,
        "_record_unselected_request_items",
        unexpected_write,
    )
    preview = delivery_package_module.get_delivery_package_preview(
        paths, batch_id=batch_id
    )

    assert (
        preview["rows"][0]["fields"]["营业执照公司名称"]["value"]
        == "广州市测试食品有限公司"
    )
    with service.ledger.connect() as connection:
        after_counts = tuple(
            connection.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM delivery_request_items WHERE batch_id=?),"
                "(SELECT COUNT(*) FROM delivery_not_delivered_items WHERE batch_id=?),"
                "(SELECT COUNT(*) FROM delivery_snapshots WHERE batch_id=?)",
                (batch_id, batch_id, batch_id),
            ).fetchone()
        )
    assert after_counts == before_counts
