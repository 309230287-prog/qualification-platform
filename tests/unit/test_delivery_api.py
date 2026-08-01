import hashlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import Workbook

from app.api import delivery as delivery_api
from app.api.workspace import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.catalog_index_service import catalog_database_path
from app.services.catalog_repository import CatalogRepository
from app.services.delivery_batch_service import DirectDeliveryResult, RestampHandoffResult
from app.services.product_name_normalizer import normalize_product_name
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


@pytest.mark.anyio
async def test_delivery_api_creates_resumable_batch_and_records_missing_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    CatalogRepository(catalog_database_path(paths)).replace_documents([])
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post(
            "/api/delivery/batches", json={"display_name": "招商银行订单"}
        )
        batch_id = created.json()["batch_id"]
        added = await client.post(
            f"/api/delivery/batches/{batch_id}/items",
            json={"items": [{"original_name": "客户叫法大白菜"}]},
        )
        item_id = added.json()[0]["request_item_id"]
        searched = await client.post(
            f"/api/delivery/batches/{batch_id}/search",
            json={"request_item_ids": [item_id], "source_type": "stamped"},
        )
        reopened = await client.get(f"/api/delivery/batches/{batch_id}")

    assert created.status_code == 201
    assert searched.status_code == 200
    assert searched.json()["results"][0]["candidate_count"] == 0
    assert reopened.json()["request_items"][0]["original_name"] == "客户叫法大白菜"
    assert reopened.json()["request_items"][0]["match_status"] == "not_found"
    assert reopened.json()["not_delivered_items"][0]["category"] == "not_found"


@pytest.mark.anyio
async def test_delivery_api_rejects_unknown_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/delivery/batches/not-found")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DELIVERY_BATCH_NOT_FOUND"


@pytest.mark.anyio
async def test_delivery_api_imports_customer_items_from_excel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["商品名称", "品牌", "规格型号"])
    worksheet.append(["大白菜", "绿源", "500g"])
    worksheet.append(["白酒", None, "500ml"])
    stream = BytesIO()
    workbook.save(stream)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post("/api/delivery/batches", json={})
        batch_id = created.json()["batch_id"]
        imported = await client.post(
            f"/api/delivery/batches/{batch_id}/items/import-excel",
            content=stream.getvalue(),
            headers={
                "Content-Type": "application/octet-stream",
            },
        )

    assert imported.status_code == 200
    assert [item["original_name"] for item in imported.json()] == ["大白菜", "白酒"]
    assert imported.json()[0]["brand"] == "绿源"
    assert imported.json()[0]["specification"] == "500g"
    assert imported.json()[0]["source_row_number"] == 2


@pytest.mark.anyio
async def test_delivery_api_selection_can_rebind_stale_catalog_id_by_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)

    target = paths.completed_archives / "合并完成" / "批次A" / "大白菜.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"target")
    normalized_target = normalize_product_name(target.name)
    UnifiedLedger(unified_ledger_path(paths)).register_archived_document(
        repository_id="local",
        batch_name=target.parent.name,
        archive_kind="merged",
        file_name=target.name,
        display_name=normalized_target.display_name,
        normalized_name=normalized_target.normalized_name,
        product_code=normalized_target.product_code,
        file_path=str(target.resolve()),
        relative_path=target.relative_to(paths.completed_archives).as_posix(),
        sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
        file_size=target.stat().st_size,
        page_count=1,
        document_role="merged_archive",
    )
    repository = CatalogRepository(catalog_database_path(paths))
    repository.replace_documents(
        [
            {
                "source_type": "merged",
                "stamp_name": None,
                "batch_name": target.parent.name,
                "file_name": target.name,
                "display_name": normalized_target.display_name,
                "normalized_name": normalized_target.normalized_name,
                "product_code": normalized_target.product_code,
                "file_path": str(target.resolve()),
            }
        ]
    )
    stale_catalog_id = repository.list_documents("merged")[0].document_id

    other = paths.completed_archives / "合并完成" / "批次B" / "胡萝卜.pdf"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"other")
    normalized_other = normalize_product_name(other.name)
    repository.replace_documents(
        [
            {
                "source_type": "merged",
                "stamp_name": None,
                "batch_name": other.parent.name,
                "file_name": other.name,
                "display_name": normalized_other.display_name,
                "normalized_name": normalized_other.normalized_name,
                "product_code": normalized_other.product_code,
                "file_path": str(other.resolve()),
            },
            {
                "source_type": "merged",
                "stamp_name": None,
                "batch_name": target.parent.name,
                "file_name": target.name,
                "display_name": normalized_target.display_name,
                "normalized_name": normalized_target.normalized_name,
                "product_code": normalized_target.product_code,
                "file_path": str(target.resolve()),
            },
        ]
    )

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post(
            "/api/delivery/batches", json={"display_name": "索引刷新订单"}
        )
        batch_id = created.json()["batch_id"]
        added = await client.post(
            f"/api/delivery/batches/{batch_id}/items",
            json={"items": [{"original_name": "大白菜"}]},
        )
        request_item_id = added.json()[0]["request_item_id"]
        selected = await client.post(
            f"/api/delivery/batches/{batch_id}/selections",
            json={
                "request_item_id": request_item_id,
                "catalog_document_id": stale_catalog_id,
                "source_type": "merged",
                "file_path": str(target.resolve()),
                "file_name": target.name,
                "display_name": normalized_target.display_name,
                "batch_name": target.parent.name,
            },
        )

    assert selected.status_code == 200
    assert selected.json()["archive_file_path"] == str(target.resolve())


@pytest.mark.anyio
async def test_delivery_api_deletes_confirmed_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()

    class FakeService:
        def delete_selection(self, batch_id: str, selection_id: str) -> None:
            assert batch_id == "DELIVERY-DELETE"
            assert selection_id == "DSEL-1"

    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, FakeService()))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete(
            "/api/delivery/batches/DELIVERY-DELETE/selections/DSEL-1"
        )

    assert response.status_code == 204
    assert response.content == b""


@pytest.mark.anyio
async def test_delivery_api_previews_and_saves_temporary_field_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    preview = {
        "batch_id": "DELIVERY-PREVIEW",
        "headers": ["客户输入商品名称"],
        "rows": [],
        "row_count": 0,
        "missing_field_count": 0,
        "not_delivered_count": 0,
    }
    captured = {}
    formal_captured = {}

    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, SimpleNamespace()))
    monkeypatch.setattr(
        delivery_api,
        "get_delivery_package_preview",
        lambda current_paths, *, batch_id: preview,
    )

    def fake_save(current_paths, *, batch_id, updates, operator):
        captured.update(batch_id=batch_id, updates=updates, operator=operator)
        return {**preview, "row_count": 1}

    monkeypatch.setattr(delivery_api, "save_delivery_field_overrides", fake_save)

    def fake_formal(current_paths, **kwargs):
        formal_captured.update(kwargs)
        return {**preview, "row_count": 1}

    monkeypatch.setattr(
        delivery_api, "save_formal_delivery_field_correction", fake_formal
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        loaded = await client.get(
            "/api/delivery/batches/DELIVERY-PREVIEW/package/preview"
        )
        saved = await client.put(
            "/api/delivery/batches/DELIVERY-PREVIEW/package/overrides",
            json={
                "operator": "测试员",
                "updates": [
                    {
                        "selection_id": "DSEL-1",
                        "field_name": "营业执照公司名称",
                        "value": "临时公司",
                    }
                ],
            },
        )
        formal = await client.post(
            "/api/delivery/batches/DELIVERY-PREVIEW/package/formal-correction",
            json={
                "selection_id": "DSEL-1",
                "field_name": "营业执照公司名称",
                "value": "正式公司",
                "reviewer": "审核员",
                "reason": "对照原件",
            },
        )

    assert loaded.status_code == 200
    assert loaded.json()["missing_field_count"] == 0
    assert saved.status_code == 200
    assert formal.status_code == 200
    assert saved.json()["row_count"] == 1
    assert captured == {
        "batch_id": "DELIVERY-PREVIEW",
        "updates": [
            {
                "selection_id": "DSEL-1",
                "field_name": "营业执照公司名称",
                "value": "临时公司",
            }
        ],
        "operator": "测试员",
    }
    assert formal_captured == {
        "batch_id": "DELIVERY-PREVIEW",
        "selection_id": "DSEL-1",
        "field_name": "营业执照公司名称",
        "value": "正式公司",
        "reviewer": "审核员",
        "reason": "对照原件",
    }


@pytest.mark.anyio
async def test_delivery_api_updates_cancels_and_lists_batch_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)
    output_directory = tmp_path / "交付输出"
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post(
            "/api/delivery/batches", json={"display_name": "原名称"}
        )
        batch_id = created.json()["batch_id"]
        updated = await client.patch(
            f"/api/delivery/batches/{batch_id}",
            json={
                "display_name": "新名称",
                "output_directory": str(output_directory),
            },
        )
        snapshots = await client.get(f"/api/delivery/batches/{batch_id}/snapshots")
        cancelled = await client.post(f"/api/delivery/batches/{batch_id}/cancel")

    assert updated.status_code == 200
    assert updated.json()["display_name"] == "新名称"
    assert updated.json()["output_directory"] == str(output_directory.resolve())
    assert snapshots.status_code == 200
    assert snapshots.json() == []
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.anyio
async def test_delivery_api_rejects_changes_after_batch_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(delivery_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        created = await client.post(
            "/api/delivery/batches", json={"display_name": "已取消批次"}
        )
        batch_id = created.json()["batch_id"]
        cancelled = await client.post(f"/api/delivery/batches/{batch_id}/cancel")
        renamed = await client.patch(
            f"/api/delivery/batches/{batch_id}",
            json={"display_name": "不应保存的新名称"},
        )
        added = await client.post(
            f"/api/delivery/batches/{batch_id}/items",
            json={"items": [{"original_name": "不应新增的商品"}]},
        )

    assert cancelled.status_code == 200
    assert renamed.status_code == 409
    assert renamed.json()["error"]["code"] == "DELIVERY_BATCH_ERROR"
    assert added.status_code == 409
    assert added.json()["error"]["code"] == "DELIVERY_BATCH_ERROR"


@pytest.mark.anyio
async def test_delivery_api_prepares_direct_delivery_and_returns_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    output_directory = paths.delivery_files / "订单A"
    pdf_directory = output_directory / "资质PDF"

    class FakeService:
        def prepare_direct_delivery(
            self, batch_id: str, *, retry_failed_only: bool = False
        ) -> DirectDeliveryResult:
            assert batch_id == "DELIVERY-1"
            assert retry_failed_only is True
            return DirectDeliveryResult(
                batch_id=batch_id,
                output_directory=output_directory,
                pdf_directory=pdf_directory,
                delivered_selection_count=2,
                copied_file_count=1,
                failed_selection_count=0,
            )

    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, FakeService()))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/delivery/batches/DELIVERY-1/prepare-direct",
            json={"retry_failed_only": True},
        )

    assert response.status_code == 200
    assert response.json() == {
        "batch_id": "DELIVERY-1",
        "output_directory": str(output_directory),
        "pdf_directory": str(pdf_directory),
        "delivered_selection_count": 2,
        "copied_file_count": 1,
        "failed_selection_count": 0,
    }


@pytest.mark.anyio
async def test_delivery_api_prepares_restamp_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    destination = paths.system_data / "phase2-handoff" / "merged"

    class FakeService:
        def prepare_restamp_handoff(self, batch_id: str) -> RestampHandoffResult:
            assert batch_id == "DELIVERY-2"
            return RestampHandoffResult(
                batch_id=batch_id,
                destination_directory=destination,
                file_count=3,
                failed_selection_count=1,
            )

    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, FakeService()))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/delivery/batches/DELIVERY-2/prepare-restamp"
        )

    assert response.status_code == 200
    assert response.json() == {
        "batch_id": "DELIVERY-2",
        "destination_directory": str(destination),
        "file_count": 3,
        "failed_selection_count": 1,
    }


@pytest.mark.anyio
async def test_delivery_api_generates_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    output = paths.delivery_files / "订单A"
    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, object()))
    monkeypatch.setattr(
        delivery_api,
        "generate_delivery_package",
        lambda *args, **kwargs: SimpleNamespace(
            batch_id="DELIVERY-3",
            output_directory=output,
            pdf_directory=output / "资质PDF",
            excel_path=output / "资质清单.xlsx",
            txt_path=output / "未交付清单.txt",
            zip_path=output / "交付包_订单A.zip",
            pdf_count=4,
            excel_row_count=5,
            not_delivered_count=1,
            snapshot_version=1,
            status="partial_completed",
        ),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/delivery/batches/DELIVERY-3/package",
            json={"confirm_partial": True, "confirm_incomplete_fields": True},
        )

    assert response.status_code == 200
    assert response.json()["pdf_count"] == 4
    assert response.json()["excel_row_count"] == 5
    assert response.json()["status"] == "partial_completed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("artifact", "file_name", "media_type"),
    [
        (
            "excel",
            "资质清单.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        ("zip", "交付包_订单A.zip", "application/zip"),
    ],
)
async def test_delivery_api_downloads_individual_package_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    artifact: str,
    file_name: str,
    media_type: str,
) -> None:
    paths = ProjectPaths(tmp_path / "工作区")
    paths.initialize()
    output = paths.delivery_files / "订单A"
    output.mkdir(parents=True)
    expected = output / file_name
    expected.write_bytes(f"{artifact}-content".encode())

    class FakeService:
        def get_batch(self, batch_id: str):
            assert batch_id == "DELIVERY-3"
            return SimpleNamespace(output_directory=str(output))

    monkeypatch.setattr(delivery_api, "_service", lambda: (paths, FakeService()))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            f"/api/delivery/batches/DELIVERY-3/package/artifacts/{artifact}/download"
        )

    assert response.status_code == 200
    assert response.content == expected.read_bytes()
    assert response.headers["content-type"].startswith(media_type)
