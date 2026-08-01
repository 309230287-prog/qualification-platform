import hashlib
import sqlite3
from pathlib import Path

import pytest

import app.services.delivery_batch_service as delivery_batch_module
from app.core.paths import ProjectPaths
from app.services.catalog_index_service import catalog_database_path
from app.services.catalog_repository import CatalogRepository
from app.services.delivery_batch_service import DeliveryBatchError, DeliveryBatchService
from app.services.input_source_state_service import MergedSourceType, load_current_input_source
from app.services.monitor_index_service import monitor_database_path
from app.services.monitor_repository import MonitorRepository
from app.services.product_name_normalizer import normalize_product_name
from app.services.qualification_access_service import QualificationAccessDecision
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _register_merged(paths: ProjectPaths, pdf_path: Path) -> tuple[str, str]:
    normalized = normalize_product_name(pdf_path.name)
    registration = UnifiedLedger(unified_ledger_path(paths)).register_archived_document(
        repository_id="local",
        batch_name=pdf_path.parent.name,
        archive_kind="merged",
        file_name=pdf_path.name,
        display_name=normalized.display_name,
        normalized_name=normalized.normalized_name,
        product_code=normalized.product_code,
        file_path=str(pdf_path.resolve()),
        relative_path=pdf_path.relative_to(paths.completed_archives).as_posix(),
        sha256=hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        file_size=pdf_path.stat().st_size,
        page_count=1,
        document_role="merged_archive",
    )
    return registration.product_bag.product_id, registration.document_version_id


def _catalog_document(
    paths: ProjectPaths,
    pdf_path: Path,
    *,
    source_type: str,
    stamp_name: str | None = None,
) -> int:
    repository = CatalogRepository(catalog_database_path(paths))
    normalized = normalize_product_name(pdf_path.name)
    repository.replace_documents(
        [
            {
                "source_type": source_type,
                "stamp_name": stamp_name,
                "batch_name": pdf_path.parent.name,
                "file_name": pdf_path.name,
                "display_name": normalized.display_name,
                "normalized_name": normalized.normalized_name,
                "product_code": normalized.product_code,
                "file_path": str(pdf_path.resolve()),
            }
        ]
    )
    return repository.list_documents(source_type, stamp_name)[0].document_id


def _select_stamped_document(
    paths: ProjectPaths,
    service: DeliveryBatchService,
    batch_id: str,
    *,
    original_name: str,
    file_name: str,
    content: bytes,
) -> tuple[Path, str]:
    merged = paths.completed_archives / "合并完成" / "批次A" / file_name
    stamped = paths.completed_archives / "已盖章的" / "检测章" / "批次B" / file_name
    merged.parent.mkdir(parents=True, exist_ok=True)
    stamped.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"merged-" + content)
    stamped.write_bytes(content)
    _register_merged(paths, merged)
    monitor = MonitorRepository(monitor_database_path(paths))
    monitor.ensure_schema()
    with sqlite3.connect(monitor.database_path) as connection:
        connection.execute(
            "INSERT INTO monitor_stamped_links "
            "(merged_file_path,stamp_name,batch_name,file_path,indexed_at) VALUES(?,?,?,?,?)",
            (str(merged.resolve()), "检测章", "批次B", str(stamped.resolve()), "2026-07-24"),
        )
    catalog_id = _catalog_document(
        paths, stamped, source_type="stamped", stamp_name="检测章"
    )
    item = service.add_request_items(
        batch_id, [{"original_name": original_name}]
    )[0]
    selection = service.select_catalog_document(
        batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="stamped",
    )
    return stamped, selection.selection_id


def _select_merged_document(
    paths: ProjectPaths,
    service: DeliveryBatchService,
    batch_id: str,
    *,
    original_name: str,
    archive_batch: str,
    file_name: str,
    content: bytes,
) -> tuple[Path, str]:
    merged = paths.completed_archives / "合并完成" / archive_batch / file_name
    merged.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(content)
    _register_merged(paths, merged)
    catalog_id = _catalog_document(paths, merged, source_type="merged")
    item = service.add_request_items(
        batch_id, [{"original_name": original_name}]
    )[0]
    selection = service.select_catalog_document(
        batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="merged",
    )
    return merged, selection.selection_id


def test_delivery_batch_persists_original_names_and_resumes(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)

    batch = service.create_batch("招商银行7月订单")
    items = service.add_request_items(
        batch.batch_id,
        [
            {"original_name": "  大白菜  ", "brand": "绿源", "specification": "500g"},
            {"original_name": "白 酒"},
        ],
    )
    reopened = DeliveryBatchService(paths).get_batch(batch.batch_id)

    assert reopened is not None
    assert reopened.display_name == "招商银行7月订单"
    assert [item.original_name for item in items] == ["  大白菜  ", "白 酒"]
    assert items[0].normalized_search_text == "大白菜"
    assert items[0].brand == "绿源"
    assert len(reopened.request_items) == 2


def test_delivery_batch_can_be_renamed_relocated_and_cancelled_without_deleting_files(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("原批次名")
    output_directory = tmp_path / "客户交付" / "订单A"
    output_directory.mkdir(parents=True)
    marker = output_directory / "保留文件.txt"
    marker.write_text("keep", encoding="utf-8")

    updated = service.update_batch(
        batch.batch_id,
        display_name="新批次名",
        output_directory=output_directory,
    )
    cancelled = service.cancel_batch(batch.batch_id)

    assert updated.display_name == "新批次名"
    assert updated.output_directory == str(output_directory.resolve())
    assert cancelled.status == "cancelled"
    assert marker.read_text(encoding="utf-8") == "keep"


def test_delivery_output_directory_cannot_be_inside_formal_archive(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("危险输出目录")

    with pytest.raises(DeliveryBatchError, match="正式归档"):
        service.update_batch(
            batch.batch_id,
            output_directory=paths.completed_archives / "合并完成" / "批次A",
        )


def test_delivery_output_directory_cannot_be_application_directory(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("程序目录保护")

    with pytest.raises(DeliveryBatchError, match="程序安装目录"):
        service.update_batch(
            batch.batch_id,
            output_directory=delivery_batch_module._application_directory(),
        )


def test_delivery_search_uses_brand_and_specification_to_rank_name_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("品牌规格排序")
    item = service.add_request_items(
        batch.batch_id,
        [{"original_name": "白菜", "brand": "清泉", "specification": "250g"}],
    )[0]

    def fake_search(*args, **kwargs):
        return {
            "results": [
                {
                    "candidate_count": 2,
                    "candidates": [
                        {
                            "document_id": 1,
                            "display_name": "白菜 绿源 500g",
                            "file_name": "白菜 绿源 500g.pdf",
                            "score": 950,
                        },
                        {
                            "document_id": 2,
                            "display_name": "白菜 清泉 250g",
                            "file_name": "白菜 清泉 250g.pdf",
                            "score": 930,
                        },
                    ],
                }
            ]
        }

    monkeypatch.setattr(delivery_batch_module, "search_catalog_documents", fake_search)

    result = service.search_request_items(
        batch.batch_id,
        request_item_ids=[item.request_item_id],
        source_type="merged",
    )[0]

    assert result["candidates"][0]["document_id"] == 2


def test_delivery_search_keeps_name_match_when_brand_and_specification_are_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("名称优先")
    item = service.add_request_items(
        batch.batch_id,
        [{"original_name": "大白菜", "brand": "清泉", "specification": "250g"}],
    )[0]

    def fake_search(*args, **kwargs):
        return {
            "results": [
                {
                    "candidate_count": 1,
                    "candidates": [
                        {
                            "document_id": 3,
                            "display_name": "大白菜",
                            "file_name": "大白菜.pdf",
                            "score": 1000,
                        }
                    ],
                }
            ]
        }

    monkeypatch.setattr(delivery_batch_module, "search_catalog_documents", fake_search)

    result = service.search_request_items(
        batch.batch_id,
        request_item_ids=[item.request_item_id],
        source_type="merged",
    )[0]

    assert result["candidate_count"] == 1
    assert result["candidates"][0]["document_id"] == 3


def test_delete_selection_removes_database_relation_and_resets_item_status(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("删除已选测试")
    _, selection_id = _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="大白菜",
        archive_batch="批次A",
        file_name="大白菜.pdf",
        content=b"merged",
    )

    service.delete_selection(batch.batch_id, selection_id)

    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    assert reopened.selections == ()
    assert reopened.request_items[0].match_status == "pending"
    assert reopened.status == "matching"


def test_delete_selection_rejects_selection_from_another_batch(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    first = service.create_batch("批次一")
    second = service.create_batch("批次二")
    _, selection_id = _select_merged_document(
        paths,
        service,
        first.batch_id,
        original_name="大白菜",
        archive_batch="批次A",
        file_name="大白菜.pdf",
        content=b"merged",
    )

    with pytest.raises(DeliveryBatchError, match="不属于当前交付批次"):
        service.delete_selection(second.batch_id, selection_id)


def test_delivery_selection_binds_catalog_id_to_stable_ledger_version(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    merged = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    merged.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"merged")
    product_id, version_id = _register_merged(paths, merged)
    catalog_id = _catalog_document(paths, merged, source_type="merged")
    service = DeliveryBatchService(paths)
    batch = service.create_batch()
    item = service.add_request_items(batch.batch_id, [{"original_name": "大白菜"}])[0]

    selection = service.select_catalog_document(
        batch.batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="merged",
    )

    assert selection.product_id == product_id
    assert selection.document_version_id == version_id
    assert selection.source_type == "merged"
    assert selection.processing_route == "restamp"
    assert selection.archive_name == "白菜"


def test_delivery_selection_can_rebind_stale_catalog_id_by_file_path(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    target = paths.completed_archives / "合并完成" / "批次A" / "大白菜.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"target")
    _register_merged(paths, target)
    stale_catalog_id = _catalog_document(paths, target, source_type="merged")

    other = paths.completed_archives / "合并完成" / "批次B" / "胡萝卜.pdf"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"other")
    repository = CatalogRepository(catalog_database_path(paths))
    target_name = normalize_product_name(target.name)
    other_name = normalize_product_name(other.name)
    repository.replace_documents(
        [
            {
                "source_type": "merged",
                "stamp_name": None,
                "batch_name": other.parent.name,
                "file_name": other.name,
                "display_name": other_name.display_name,
                "normalized_name": other_name.normalized_name,
                "product_code": other_name.product_code,
                "file_path": str(other.resolve()),
            },
            {
                "source_type": "merged",
                "stamp_name": None,
                "batch_name": target.parent.name,
                "file_name": target.name,
                "display_name": target_name.display_name,
                "normalized_name": target_name.normalized_name,
                "product_code": target_name.product_code,
                "file_path": str(target.resolve()),
            },
        ]
    )

    service = DeliveryBatchService(paths)
    batch = service.create_batch("索引刷新订单")
    item = service.add_request_items(batch.batch_id, [{"original_name": "大白菜"}])[0]

    selection = service.select_catalog_document(
        batch.batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=stale_catalog_id,
        source_type="merged",
        file_path=str(target.resolve()),
        file_name=target.name,
        display_name=target_name.display_name,
        batch_name=target.parent.name,
    )

    assert selection.archive_file_path == str(target.resolve())
    assert selection.archive_name == target_name.display_name


def test_selecting_document_clears_previous_unselected_record(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    merged = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    merged.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"merged")
    _register_merged(paths, merged)
    catalog_id = _catalog_document(paths, merged, source_type="merged")
    service = DeliveryBatchService(paths)
    batch = service.create_batch()
    item = service.add_request_items(batch.batch_id, [{"original_name": "白菜"}])[0]
    service.record_not_delivered(
        batch.batch_id,
        request_item_id=item.request_item_id,
        original_name=item.original_name,
        category="unselected",
        reason="尚未选择交付资质",
    )

    service.select_catalog_document(
        batch.batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="merged",
    )

    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    assert reopened.not_delivered_items == ()


def test_stamped_selection_uses_linked_merged_product_bag(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    merged = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    stamped = paths.completed_archives / "已盖章的" / "检测章" / "批次B" / "白菜.pdf"
    merged.parent.mkdir(parents=True, exist_ok=True)
    stamped.parent.mkdir(parents=True, exist_ok=True)
    merged.write_bytes(b"merged")
    stamped.write_bytes(b"stamped")
    product_id, merged_version_id = _register_merged(paths, merged)
    monitor = MonitorRepository(monitor_database_path(paths))
    monitor.ensure_schema()
    with monitor.database_path.open("ab"):
        pass
    import sqlite3

    with sqlite3.connect(monitor.database_path) as connection:
        connection.execute(
            "INSERT INTO monitor_stamped_links "
            "(merged_file_path,stamp_name,batch_name,file_path,indexed_at) VALUES(?,?,?,?,?)",
            (str(merged.resolve()), "检测章", "批次B", str(stamped.resolve()), "2026-07-24"),
        )
    catalog_id = _catalog_document(paths, stamped, source_type="stamped", stamp_name="检测章")
    service = DeliveryBatchService(paths)
    batch = service.create_batch()
    item = service.add_request_items(batch.batch_id, [{"original_name": "白菜"}])[0]

    selection = service.select_catalog_document(
        batch.batch_id,
        request_item_id=item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="stamped",
    )

    assert selection.product_id == product_id
    assert selection.merged_document_version_id == merged_version_id
    assert selection.document_version_id != merged_version_id
    assert selection.processing_route == "direct"
    assert selection.stamp_name == "检测章"


def test_stamped_selection_without_unique_merged_link_is_rejected(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    stamped = paths.completed_archives / "已盖章的" / "检测章" / "批次B" / "白菜.pdf"
    stamped.parent.mkdir(parents=True, exist_ok=True)
    stamped.write_bytes(b"stamped")
    catalog_id = _catalog_document(paths, stamped, source_type="stamped", stamp_name="检测章")
    service = DeliveryBatchService(paths)
    batch = service.create_batch()
    item = service.add_request_items(batch.batch_id, [{"original_name": "白菜"}])[0]

    with pytest.raises(DeliveryBatchError, match="无法唯一关联"):
        service.select_catalog_document(
            batch.batch_id,
            request_item_id=item.request_item_id,
            catalog_document_id=catalog_id,
            source_type="stamped",
        )


def test_direct_delivery_copies_one_pdf_for_duplicate_customer_names(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("招商银行订单")
    source, first_selection_id = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户名称A",
        file_name="白菜.pdf",
        content=b"stamped-pdf",
    )
    catalog_id = CatalogRepository(catalog_database_path(paths)).list_documents(
        "stamped", "检测章"
    )[0].document_id
    second_item = service.add_request_items(
        batch.batch_id, [{"original_name": "客户名称B"}]
    )[0]
    second_selection = service.select_catalog_document(
        batch.batch_id,
        request_item_id=second_item.request_item_id,
        catalog_document_id=catalog_id,
        source_type="stamped",
    )
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()

    result = service.prepare_direct_delivery(batch.batch_id)

    assert result.delivered_selection_count == 2
    assert result.copied_file_count == 1
    assert result.failed_selection_count == 0
    assert result.output_directory == paths.delivery_files / "招商银行订单"
    output = result.pdf_directory / "白菜.pdf"
    assert hashlib.sha256(output.read_bytes()).hexdigest() == source_hash
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    statuses = {
        selection.selection_id: selection.status for selection in reopened.selections
    }
    assert statuses[first_selection_id] == "delivered"
    assert statuses[second_selection.selection_id] == "delivered"


def test_direct_delivery_does_not_reuse_existing_unowned_batch_directory(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    existing = paths.delivery_files / "招商银行订单"
    existing.mkdir(parents=True)
    marker = existing / "历史交付.txt"
    marker.write_text("keep", encoding="utf-8")
    service = DeliveryBatchService(paths)
    batch = service.create_batch("招商银行订单")
    _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="白菜",
        file_name="白菜.pdf",
        content=b"stamped-pdf",
    )

    result = service.prepare_direct_delivery(batch.batch_id)

    assert result.output_directory != existing
    assert result.output_directory.name.endswith(batch.batch_id[-8:])
    assert marker.read_text(encoding="utf-8") == "keep"


def test_direct_delivery_rejects_source_changed_after_selection(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("哈希变化订单")
    source, selection_id = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="白菜",
        file_name="白菜.pdf",
        content=b"selected-version",
    )
    source.write_bytes(b"changed-after-selection")

    result = service.prepare_direct_delivery(batch.batch_id)

    assert result.copied_file_count == 0
    assert result.failed_selection_count == 1
    assert not (result.pdf_directory / "白菜.pdf").exists()
    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    failed = next(item for item in reopened.selections if item.selection_id == selection_id)
    assert failed.status == "failed"
    assert failed.failure_reason is not None
    assert "文件内容已变化" in failed.failure_reason


def test_direct_delivery_keeps_success_and_retry_only_processes_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("部分失败订单")
    first_source, _ = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="白菜",
        file_name="白菜.pdf",
        content=b"first-pdf",
    )
    second_source, _ = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="萝卜",
        file_name="萝卜.pdf",
        content=b"second-pdf",
    )
    original_copy = delivery_batch_module.shutil.copy2
    attempted: list[str] = []

    def fail_second(source: Path, target: Path) -> None:
        attempted.append(Path(source).name)
        if Path(source).name == "萝卜.pdf":
            raise OSError("模拟磁盘写入失败")
        original_copy(source, target)

    monkeypatch.setattr(delivery_batch_module.shutil, "copy2", fail_second)
    first_result = service.prepare_direct_delivery(batch.batch_id)

    assert first_result.copied_file_count == 1
    assert first_result.failed_selection_count == 1
    assert (first_result.pdf_directory / "白菜.pdf").is_file()
    assert not (first_result.pdf_directory / "萝卜.pdf").exists()
    assert first_source.is_file()
    assert second_source.is_file()

    attempted.clear()
    monkeypatch.setattr(delivery_batch_module.shutil, "copy2", original_copy)
    retry_result = service.prepare_direct_delivery(
        batch.batch_id, retry_failed_only=True
    )

    assert retry_result.copied_file_count == 1
    assert retry_result.failed_selection_count == 0
    assert (retry_result.pdf_directory / "白菜.pdf").is_file()
    assert (retry_result.pdf_directory / "萝卜.pdf").is_file()


def test_direct_delivery_rechecks_qualification_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("过期拦截订单")
    source, selection_id = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="白菜",
        file_name="白菜.pdf",
        content=b"stamped-pdf",
    )

    def blocked(_paths: ProjectPaths, file_paths: list[str | Path]):
        return [
            QualificationAccessDecision(
                file_path=Path(file_paths[0]),
                selectable=False,
                status="expired",
                isolation_state="isolated",
                restriction_message="该资质已过期并进入隔离区，不能交付。",
            )
        ]

    monkeypatch.setattr(delivery_batch_module, "evaluate_qualification_paths", blocked)
    result = service.prepare_direct_delivery(batch.batch_id)

    assert result.failed_selection_count == 1
    assert not (result.pdf_directory / source.name).exists()
    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    selection = next(
        item for item in reopened.selections if item.selection_id == selection_id
    )
    assert selection.status == "failed"
    assert selection.failure_reason is not None
    assert "已过期" in selection.failure_reason


def test_restamp_handoff_accepts_selected_merged_files_from_multiple_batches(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("跨批次换章订单")
    first_source, first_selection_id = _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户白菜",
        archive_batch="批次A",
        file_name="白菜.pdf",
        content=b"merged-a",
    )
    second_source, second_selection_id = _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户萝卜",
        archive_batch="批次B",
        file_name="萝卜.pdf",
        content=b"merged-b",
    )

    result = service.prepare_restamp_handoff(batch.batch_id)

    assert result.file_count == 2
    assert (result.destination_directory / "白菜.pdf").read_bytes() == b"merged-a"
    assert (result.destination_directory / "萝卜.pdf").read_bytes() == b"merged-b"
    assert first_source.read_bytes() == b"merged-a"
    assert second_source.read_bytes() == b"merged-b"
    state = load_current_input_source(paths)
    assert state is not None
    assert state.source_type is MergedSourceType.DELIVERY
    assert state.delivery_batch_id == batch.batch_id
    assert state.source_files == {
        "白菜.pdf": str(first_source.resolve()),
        "萝卜.pdf": str(second_source.resolve()),
    }
    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    statuses = {
        selection.selection_id: selection.status for selection in reopened.selections
    }
    assert statuses[first_selection_id] == "awaiting_stamp"
    assert statuses[second_selection_id] == "awaiting_stamp"


def test_restamp_handoff_rejects_same_name_with_different_content(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("同名冲突订单")
    _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户商品A",
        archive_batch="批次A",
        file_name="商品.pdf",
        content=b"version-a",
    )
    _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户商品B",
        archive_batch="批次B",
        file_name="商品.pdf",
        content=b"version-b",
    )

    with pytest.raises(DeliveryBatchError, match="同名但内容不同"):
        service.prepare_restamp_handoff(batch.batch_id)


def test_complete_restamp_delivery_links_success_and_preserves_failure(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("换章交付订单")
    first_source, first_selection_id = _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户白菜",
        archive_batch="批次A",
        file_name="白菜.pdf",
        content=b"merged-a",
    )
    second_source, second_selection_id = _select_merged_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户萝卜",
        archive_batch="批次B",
        file_name="萝卜.pdf",
        content=b"merged-b",
    )
    service.prepare_restamp_handoff(batch.batch_id)
    stamped_archive = (
        paths.completed_archives / "已盖章的" / "新检测章" / "20260724_换章"
    )
    stamped_archive.mkdir(parents=True)
    stamped_pdf = stamped_archive / "白菜.pdf"
    stamped_pdf.write_bytes(b"stamped-a")

    result = service.complete_restamp_delivery(
        batch.batch_id,
        stamped_archive_directory=stamped_archive,
        failed_files={"萝卜.pdf": "没有找到可用盖章位置"},
    )

    assert result.delivered_selection_count == 1
    assert result.copied_file_count == 1
    assert result.failed_selection_count == 1
    assert (result.pdf_directory / "白菜.pdf").read_bytes() == b"stamped-a"
    assert not (result.pdf_directory / "萝卜.pdf").exists()
    assert first_source.read_bytes() == b"merged-a"
    assert second_source.read_bytes() == b"merged-b"
    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    first = next(
        item for item in reopened.selections if item.selection_id == first_selection_id
    )
    second = next(
        item for item in reopened.selections if item.selection_id == second_selection_id
    )
    assert first.status == "delivered"
    assert first.document_version_id != first.merged_document_version_id
    assert first.stamp_name == "新检测章"
    assert first.archive_file_path == str(stamped_pdf.resolve())
    assert second.status == "failed"
    assert second.failure_reason == "没有找到可用盖章位置"
    with sqlite3.connect(monitor_database_path(paths)) as connection:
        links = connection.execute(
            "SELECT merged_file_path,stamp_name,batch_name,file_path "
            "FROM monitor_stamped_links"
        ).fetchall()
    assert links == [
        (
            str(first_source.resolve()),
            "新检测章",
            "20260724_换章",
            str(stamped_pdf.resolve()),
        )
    ]


@pytest.mark.parametrize("terminal_status", ["completed", "partial_completed", "cancelled"])
def test_terminal_delivery_batch_rejects_business_changes(
    tmp_path: Path,
    terminal_status: str,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    service = DeliveryBatchService(paths)
    batch = service.create_batch("已经封账的交付批次")
    _, selection_id = _select_stamped_document(
        paths,
        service,
        batch.batch_id,
        original_name="客户白菜",
        file_name="白菜.pdf",
        content=b"stamped-pdf",
    )
    output_directory = tmp_path / "客户交付" / "订单A"
    output_directory.mkdir(parents=True)
    marker = output_directory / "资质PDF" / "已交付文件.pdf"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"delivered")
    with sqlite3.connect(unified_ledger_path(paths)) as connection:
        connection.execute(
            "UPDATE delivery_batches SET status=?,output_directory=?,completed_at=? "
            "WHERE batch_id=?",
            (
                terminal_status,
                str(output_directory.resolve()),
                "2026-07-25T10:00:00",
                batch.batch_id,
            ),
        )

    reopened = service.get_batch(batch.batch_id)
    assert reopened is not None
    request_item = reopened.request_items[0]
    catalog_document_id = service.catalog.list_documents(
        "stamped", "检测章"
    )[0].document_id

    rejected_operations = [
        lambda: service.add_request_items(
            batch.batch_id, [{"original_name": "新增商品"}]
        ),
        lambda: service.search_request_items(
            batch.batch_id,
            request_item_ids=[request_item.request_item_id],
            source_type="stamped",
        ),
        lambda: service.select_catalog_document(
            batch.batch_id,
            request_item_id=request_item.request_item_id,
            catalog_document_id=catalog_document_id,
            source_type="stamped",
        ),
        lambda: service.delete_selection(batch.batch_id, selection_id),
        lambda: service.record_not_delivered(
            batch.batch_id,
            request_item_id=request_item.request_item_id,
            original_name=request_item.original_name,
            category="not_found",
            reason="测试封账保护",
        ),
        lambda: service.prepare_direct_delivery(batch.batch_id),
        lambda: service.prepare_restamp_handoff(batch.batch_id),
        lambda: service.complete_restamp_delivery(
            batch.batch_id,
            stamped_archive_directory=paths.completed_archives / "已盖章的" / "检测章" / "批次B",
        ),
        lambda: service.update_batch(batch.batch_id, display_name="不应改名"),
        lambda: service.cancel_batch(batch.batch_id),
    ]
    for operation in rejected_operations:
        with pytest.raises(DeliveryBatchError, match="已经结束"):
            operation()

    unchanged = service.get_batch(batch.batch_id)
    assert unchanged is not None
    assert unchanged.display_name == "已经封账的交付批次"
    assert unchanged.status == terminal_status
    assert len(unchanged.request_items) == 1
    assert len(unchanged.selections) == 1
    assert unchanged.selections[0].selection_id == selection_id
    assert unchanged.not_delivered_items == ()
    assert marker.read_bytes() == b"delivered"
