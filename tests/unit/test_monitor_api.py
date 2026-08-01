import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services import monitor_index_service
from app.services.monitor_ingestion_service import process_monitor_ingestion_events
from app.services.monitor_ocr.runtime import MonitorOcrRuntimeStatus
from app.services.monitor_status_service import MonitorStatusService
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path

pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))


@pytest.fixture(autouse=True)
def _use_test_compatible_product_bag_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api import monitor as monitor_api

    def compatibility_extract_product_bag_pages(path, *, ledger, **_kwargs):
        return monitor_index_service.extract_product_bag_pages(
            path,
            ledger=ledger,
        )

    monkeypatch.setattr(
        monitor_api,
        "extract_product_bag_pages",
        compatibility_extract_product_bag_pages,
    )


def test_monitor_database_path_uses_preview_workspace_database_name(tmp_path: Path) -> None:
    from app.services.monitor_index_service import monitor_database_path

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()

    assert monitor_database_path(paths) == (
        paths.root / "data" / "qualification_monitor_preview.sqlite3"
    )


def _seed_unified_product_bag(paths: ProjectPaths) -> tuple[str, str, str]:
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ledger.ensure_schema()
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO repositories (
                repository_id, display_name, repository_type, created_at, updated_at
            ) VALUES ('local', '本地资料库', 'local', '2026-07-24', '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO archive_batches (
                batch_id, repository_id, batch_name, archive_kind, entity_version, updated_at
            ) VALUES ('BAG-BATCH', 'local', '测试批次', 'merged', 1, '2026-07-24')"""
        )
        connection.execute(
            """INSERT INTO documents (
                document_id, batch_id, source_type, file_name, display_name,
                normalized_name, file_path, sha256, entity_version, updated_at
            ) VALUES (
                'BAG-DOC', 'BAG-BATCH', 'merged', '白菜.pdf', '白菜',
                '白菜', '合并完成/白菜.pdf', ?, 1, '2026-07-24'
            )""",
            ("c" * 64,),
        )
    version_id = ledger.register_document_version(
        "BAG-DOC", sha256="c" * 64, file_size=100, page_count=1
    )
    bag = ledger.register_product_bag_for_document_version(version_id)
    certificate_id = ledger.add_certificate_instance(
        version_id,
        certificate_type="food_production_license",
    )
    ledger.link_certificate_to_product_slot(
        bag.product_id,
        slot_type="food_production_license",
        certificate_id=certificate_id,
        is_current=True,
    )
    ledger.add_field_candidate(
        certificate_id,
        field_type="expiry_date",
        raw_value="2027-07-24",
        normalized_value="2027-07-24",
        decision_status="selected",
    )
    rule_id = ledger.register_rule_version(
        rule_family="monitor",
        version="v-test-bag",
        definition_sha256="d" * 64,
    )
    ledger.set_rule_version_status(rule_id, "validated")
    ledger.set_rule_version_status(rule_id, "published")
    run_id = ledger.create_processing_run(
        rule_version_id=rule_id,
        run_type="rule_replay",
        input_snapshot_sha256="e" * 64,
        evidence_set_sha256="f" * 64,
    )
    ledger.add_processing_run_product(
        run_id,
        product_id=bag.product_id,
        result_sha256="1" * 64,
    )
    ledger.set_processing_run_status(run_id, "candidate")
    ledger.set_processing_run_status(run_id, "verified")
    ledger.bind_processing_run_products(
        run_id,
        product_ids=[bag.product_id],
        operator_name="tester",
        reason="建立产品档案袋当前正式结果",
    )
    return bag.product_id, version_id, certificate_id


@pytest.mark.anyio
async def test_product_bag_detail_and_manual_field_confirmation_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, certificate_id = _seed_unified_product_bag(paths)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        current_result_version = before.json()["current_result_version"]
        current_result_row_version = before.json()["current_result_row_version"]
        impact = await client.get(
            f"/api/monitor/product-bags/{product_id}/certificates/{certificate_id}/shared-impact",
            params={"document_version_id": version_id},
        )
        confirmed = await client.post(
            f"/api/monitor/product-bags/{product_id}/fields/confirm",
            json={
                "document_version_id": version_id,
                "certificate_id": certificate_id,
                "field_type": "expiry_date",
                "value": "2028-07-24",
                "reviewer": "管理员",
                "reason": "核对原件",
                "rule_version": "rules-v3",
                "expected_result_version": current_result_version,
                "expected_row_version": current_result_row_version,
            },
        )
        after = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert before.status_code == 200
    assert impact.status_code == 200
    assert impact.json()["is_shared"] is False
    assert impact.json()["products"][0]["product_id"] == product_id
    assert current_result_version is not None
    assert current_result_row_version == 1
    assert confirmed.status_code == 200
    assert confirmed.json()["after_value"] == "2028-07-24"
    assert confirmed.json()["lock_status"] == "active"
    assert confirmed.json()["scope"] == "current_product"
    assert confirmed.json()["affected_product_ids"] == [product_id]
    assert confirmed.json()["current_result_version"] == current_result_version
    assert confirmed.json()["current_result_row_version"] == 2
    food_slot = next(
        item
        for item in after.json()["slots"]
        if item["slot_type"] == "food_production_license"
    )
    assert food_slot["expiry_date"] == "2028-07-24"
    assert food_slot["manual_locked_fields"] == ["expiry_date"]
    assert after.json()["current_result_version"] == current_result_version
    assert after.json()["current_result_row_version"] == 2


@pytest.mark.anyio
async def test_product_bag_api_can_revoke_manual_field_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, certificate_id = _seed_unified_product_bag(paths)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        await client.post(
            f"/api/monitor/product-bags/{product_id}/fields/confirm",
            json={
                "document_version_id": version_id,
                "certificate_id": certificate_id,
                "field_type": "expiry_date",
                "value": "2028-07-24",
                "reviewer": "管理员",
                "reason": "核对原件",
                "rule_version": "rules-v3",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        after_confirm = await client.get(f"/api/monitor/product-bags/{product_id}")
        revoked = await client.post(
            f"/api/monitor/product-bags/{product_id}/fields/revoke",
            json={
                "document_version_id": version_id,
                "certificate_id": certificate_id,
                "field_type": "expiry_date",
                "reviewer": "复核员",
                "reason": "录入错误",
                "rule_version": "rules-v4",
                "expected_result_version": after_confirm.json()["current_result_version"],
                "expected_row_version": after_confirm.json()["current_result_row_version"],
            },
        )
        detail = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert revoked.status_code == 200
    assert revoked.json()["after_value"] == "2027-07-24"
    assert revoked.json()["lock_status"] == "released"
    assert revoked.json()["current_result_version"] == before.json()["current_result_version"]
    assert revoked.json()["current_result_row_version"] == 3
    food_slot = next(
        item
        for item in detail.json()["slots"]
        if item["slot_type"] == "food_production_license"
    )
    assert food_slot["expiry_date"] == "2027-07-24"
    assert food_slot["manual_locked_fields"] == []
    assert detail.json()["current_result_row_version"] == 3


@pytest.mark.anyio
async def test_product_bag_manual_field_confirmation_rejects_stale_row_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, certificate_id = _seed_unified_product_bag(paths)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        first = await client.post(
            f"/api/monitor/product-bags/{product_id}/fields/confirm",
            json={
                "document_version_id": version_id,
                "certificate_id": certificate_id,
                "field_type": "expiry_date",
                "value": "2028-07-24",
                "reviewer": "管理员",
                "reason": "首次修改",
                "rule_version": "rules-v3",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        stale = await client.post(
            f"/api/monitor/product-bags/{product_id}/fields/confirm",
            json={
                "document_version_id": version_id,
                "certificate_id": certificate_id,
                "field_type": "expiry_date",
                "value": "2029-07-24",
                "reviewer": "管理员",
                "reason": "使用旧页面再次提交",
                "rule_version": "rules-v4",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        after = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert first.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "MANUAL_FIELD_CONFIRMATION_INVALID"
    assert "result_version_conflict" in stale.json()["error"]["message"]
    assert after.json()["current_result_row_version"] == 2


@pytest.mark.anyio
async def test_product_bag_api_can_assign_pending_page_to_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, certificate_id = _seed_unified_product_bag(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at
            ) VALUES ('RULE-PAGE', 'monitor', 'v1', ?, 1, '2026-07-26')""",
            ("a" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-PAGE', 'RULE-PAGE', 'rule_replay', 'running',
                      ?, ?, '2026-07-26', '2026-07-26')""",
            ("b" * 64, "c" * 64),
        )
    region_id = ledger.add_page_region(
        "RUN-PAGE",
        version_id,
        page_number=1,
        region_order=1,
        classification_status="pending",
    )
    ledger.add_unclassified_page(
        "RUN-PAGE",
        product_id,
        version_id,
        page_number=1,
        page_region_id=region_id,
        pending_reason="许可证附页待确认",
    )
    ledger.set_processing_run_status("RUN-PAGE", "candidate")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        assigned = await client.post(
            f"/api/monitor/product-bags/{product_id}/pending-pages/assign",
            json={
                "processing_run_id": "RUN-PAGE",
                "document_version_id": version_id,
                "page_number": 1,
                "page_region_id": region_id,
                "certificate_id": certificate_id,
                "reviewer": "管理员",
                "reason": "确认属于许可证附页",
                "rule_version": "rules-v2",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        detail = await client.get(f"/api/monitor/product-bags/{product_id}")
        revoked = await client.post(
            f"/api/monitor/product-bags/{product_id}/pending-pages/revoke",
            json={
                "assignment_review_id": assigned.json()["review_id"],
                "reviewer": "复核主管",
                "reason": "页面归属选择错误",
                "rule_version": "rules-v3",
                "expected_result_version": detail.json()["current_result_version"],
                "expected_row_version": detail.json()["current_result_row_version"],
            },
        )
        restored = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert assigned.status_code == 200
    assert assigned.json()["certificate_id"] == certificate_id
    assert assigned.json()["review_status"] == "assigned"
    assert assigned.json()["current_result_row_version"] == 2
    assert detail.json()["pending_pages"] == []
    assert len(detail.json()["assigned_pages"]) == 1
    assert detail.json()["current_result_row_version"] == 2
    assert revoked.status_code == 200
    assert revoked.json()["assignment_review_id"] == assigned.json()["review_id"]
    assert revoked.json()["review_status"] == "pending"
    assert revoked.json()["current_result_row_version"] == 3
    assert len(restored.json()["pending_pages"]) == 1
    assert restored.json()["assigned_pages"] == []
    assert restored.json()["current_result_row_version"] == 3


@pytest.mark.anyio
async def test_product_bag_api_can_lock_a_historical_certificate_as_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, original = _seed_unified_product_bag(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    replacement = ledger.add_certificate_instance(
        version_id,
        certificate_type="food_production_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="food_production_license",
        certificate_id=replacement,
        is_current=False,
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        response = await client.post(
            f"/api/monitor/product-bags/{product_id}/slots/food_production_license/current",
            json={
                "certificate_id": replacement,
                "reviewer": "管理员",
                "reason": "已核对新版许可证原件",
                "rule_version": "rules-v3",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        detail = await client.get(f"/api/monitor/product-bags/{product_id}")
        revoked = await client.post(
            f"/api/monitor/product-bags/{product_id}/slots/food_production_license/current/revoke",
            json={
                "reviewer": "复核主管",
                "reason": "当前版本选择错误",
                "rule_version": "rules-v4",
                "expected_result_version": detail.json()["current_result_version"],
                "expected_row_version": detail.json()["current_result_row_version"],
            },
        )
        restored = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert response.status_code == 200
    assert response.json()["certificate_id"] == replacement
    assert response.json()["selection_source"] == "manual_lock"
    assert response.json()["current_result_row_version"] == 2
    slot = next(
        item
        for item in detail.json()["slots"]
        if item["slot_type"] == "food_production_license"
    )
    assert slot["current_version"]["certificate_id"] == replacement
    assert [item["certificate_id"] for item in slot["historical_versions"]] == [original]
    assert detail.json()["current_result_row_version"] == 2
    assert revoked.status_code == 200
    assert revoked.json()["certificate_id"] == original
    assert revoked.json()["selection_source"] == "restored_previous"
    assert revoked.json()["current_result_row_version"] == 3
    restored_slot = next(
        item
        for item in restored.json()["slots"]
        if item["slot_type"] == "food_production_license"
    )
    assert restored_slot["current_version"]["certificate_id"] == original
    assert [item["certificate_id"] for item in restored_slot["historical_versions"]] == [
        replacement
    ]
    assert restored.json()["current_result_row_version"] == 3


@pytest.mark.anyio
async def test_product_bag_current_version_confirmation_rejects_stale_row_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, original = _seed_unified_product_bag(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    replacement = ledger.add_certificate_instance(
        version_id,
        certificate_type="food_production_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="food_production_license",
        certificate_id=replacement,
        is_current=False,
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        first = await client.post(
            f"/api/monitor/product-bags/{product_id}/slots/food_production_license/current",
            json={
                "certificate_id": replacement,
                "reviewer": "管理员",
                "reason": "第一次指定",
                "rule_version": "rules-v3",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        stale = await client.post(
            f"/api/monitor/product-bags/{product_id}/slots/food_production_license/current",
            json={
                "certificate_id": original,
                "reviewer": "管理员",
                "reason": "使用旧页面再次提交",
                "rule_version": "rules-v4",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        after = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert first.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CURRENT_CERTIFICATE_VERSION_INVALID"
    assert "result_version_conflict" in stale.json()["error"]["message"]
    assert after.json()["current_result_row_version"] == 2


@pytest.mark.anyio
async def test_product_bag_pending_page_assignment_rejects_stale_row_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, version_id, certificate_id = _seed_unified_product_bag(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at
            ) VALUES ('RULE-PAGE-ST', 'monitor', 'v1', ?, 1, '2026-07-26')""",
            ("a" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-PAGE-ST', 'RULE-PAGE-ST', 'rule_replay', 'running',
                      ?, ?, '2026-07-26', '2026-07-26')""",
            ("b" * 64, "c" * 64),
        )
    region_id = ledger.add_page_region(
        "RUN-PAGE-ST",
        version_id,
        page_number=1,
        region_order=1,
        classification_status="pending",
    )
    ledger.add_unclassified_page(
        "RUN-PAGE-ST",
        product_id,
        version_id,
        page_number=1,
        page_region_id=region_id,
        pending_reason="许可证附页待确认",
    )
    ledger.set_processing_run_status("RUN-PAGE-ST", "candidate")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = await client.get(f"/api/monitor/product-bags/{product_id}")
        first = await client.post(
            f"/api/monitor/product-bags/{product_id}/pending-pages/assign",
            json={
                "processing_run_id": "RUN-PAGE-ST",
                "document_version_id": version_id,
                "page_number": 1,
                "page_region_id": region_id,
                "certificate_id": certificate_id,
                "reviewer": "管理员",
                "reason": "第一次提交",
                "rule_version": "rules-v2",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        stale = await client.post(
            f"/api/monitor/product-bags/{product_id}/pending-pages/assign",
            json={
                "processing_run_id": "RUN-PAGE-ST",
                "document_version_id": version_id,
                "page_number": 1,
                "page_region_id": region_id,
                "certificate_id": certificate_id,
                "reviewer": "管理员",
                "reason": "使用旧页面再次提交",
                "rule_version": "rules-v3",
                "expected_result_version": before.json()["current_result_version"],
                "expected_row_version": before.json()["current_result_row_version"],
            },
        )
        after = await client.get(f"/api/monitor/product-bags/{product_id}")

    assert first.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "PENDING_PAGE_ASSIGNMENT_INVALID"
    assert "result_version_conflict" in stale.json()["error"]["message"]
    assert after.json()["current_result_row_version"] == 2


@pytest.mark.anyio
async def test_product_bag_api_returns_clear_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    UnifiedLedger(unified_ledger_path(paths)).ensure_schema()
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/product-bags/PROD-missing")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PRODUCT_BAG_NOT_FOUND"


@pytest.mark.anyio
async def test_product_bag_scan_api_can_stop_and_resume_persisted_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_scan_snapshot_service import create_product_bag_scan_snapshot

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    snapshot = create_product_bag_scan_snapshot(paths, ledger)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        stopped = await client.post(
            f"/api/monitor/product-bag-tasks/{snapshot.task_id}/stop"
        )
        queried = await client.get(
            f"/api/monitor/product-bag-tasks/{snapshot.task_id}"
        )
        monkeypatch.setattr(monitor_api, "_start_product_bag_scan_worker", lambda *a, **k: None)
        resumed = await client.post(
            f"/api/monitor/product-bag-tasks/{snapshot.task_id}/resume"
        )

    assert stopped.status_code == 200
    assert stopped.json()["task_status"] == "stopped"
    assert queried.json()["remaining_items"] == 1
    assert resumed.status_code == 202
    assert resumed.json()["task_status"] == "running"


@pytest.mark.anyio
async def test_product_bag_scan_start_creates_frozen_persisted_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    started: list[str] = []
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda _paths, _ledger, task_id: started.append(task_id),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/monitor/product-bag-tasks/start")

    assert response.status_code == 202
    payload = response.json()
    assert payload["total_items"] == 1
    assert payload["remaining_items"] == 1
    assert payload["task_status"] == "queued"
    assert started == [payload["task_id"]]
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        task_versions = connection.execute(
            "SELECT ocr_version, app_version FROM monitor_tasks WHERE task_id=?",
            (payload["task_id"],),
        ).fetchone()
    assert task_versions[0]
    assert task_versions[1]


@pytest.mark.anyio
async def test_product_bag_scan_start_reuses_existing_effective_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    started: list[str] = []
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda _paths, _ledger, task_id: started.append(task_id),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post("/api/monitor/product-bag-tasks/start")
        second = await client.post("/api/monitor/product-bag-tasks/start")

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["task_id"] == first.json()["task_id"]
    assert started == [first.json()["task_id"]]
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM monitor_tasks").fetchone()[0] == 1


@pytest.mark.anyio
async def test_monitor_refresh_request_starts_persisted_scan_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "inspect_monitor_ocr_runtime",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    started: list[str] = []
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda _paths, _ledger, task_id: started.append(task_id),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/refresh",
            json={
                "idempotency_key": "refresh-001",
                "product_ids": [],
                "mode": "full",
                "overwrite_manual_confirmations": False,
            },
        )
        queried = await client.get(f"/api/monitor/tasks/{response.json()['task_id']}")

    assert response.status_code == 202
    assert queried.status_code == 200
    assert queried.json()["state"] == "queued"
    assert started == [response.json()["task_id"]]


@pytest.mark.anyio
async def test_monitor_refresh_request_reuses_existing_persisted_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "inspect_monitor_ocr_runtime",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    started: list[str] = []
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda _paths, _ledger, task_id: started.append(task_id),
    )
    transport = httpx.ASGITransport(app=create_app())

    payload = {
        "idempotency_key": "refresh-001",
        "product_ids": [],
        "mode": "full",
        "overwrite_manual_confirmations": False,
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post("/api/monitor/refresh", json=payload)
        second = await client.post("/api/monitor/refresh", json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json()["task_id"] == first.json()["task_id"]
    assert started == [first.json()["task_id"]]


@pytest.mark.anyio
async def test_monitor_refresh_request_filters_selected_product_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_product_bag_ingestion_service import (
        ingest_completed_archives_as_product_bags,
    )

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    for name in ("白菜.pdf", "萝卜.pdf"):
        pdf = paths.completed_archives / "合并完成" / "批次A" / name
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(name.encode("utf-8"))
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "inspect_monitor_ocr_runtime",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda *_args, **_kwargs: None,
    )
    ledger = UnifiedLedger(unified_ledger_path(paths))
    ingest_completed_archives_as_product_bags(paths, ledger)
    selected_product_id = ledger.fetch_current_product_archive_versions(repository_id="local")[0][
        "product_id"
    ]
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/refresh",
            json={
                "idempotency_key": "refresh-selected",
                "product_ids": [selected_product_id],
                "mode": "full",
                "overwrite_manual_confirmations": False,
            },
        )

    assert response.status_code == 202
    with ledger.connect() as connection:
        snapshots = connection.execute(
            """SELECT product_id FROM monitor_task_snapshots
            WHERE task_id=?""",
            (response.json()["task_id"],),
        ).fetchall()
    assert [row[0] for row in snapshots] == [selected_product_id]


@pytest.mark.anyio
async def test_monitor_refresh_request_retry_failed_only_enqueues_failed_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_scan_snapshot_service import (
        complete_scan_task_item,
        create_product_bag_scan_snapshot,
        start_scan_task_item,
    )

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    for name in ("白菜.pdf", "萝卜.pdf"):
        pdf = paths.completed_archives / "合并完成" / "批次A" / name
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(name.encode("utf-8"))
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "inspect_monitor_ocr_runtime",
        lambda *_args, **_kwargs: SimpleNamespace(ready=True),
    )
    monkeypatch.setattr(
        monitor_api,
        "_start_product_bag_scan_worker",
        lambda *_args, **_kwargs: None,
    )
    ledger = UnifiedLedger(unified_ledger_path(paths))
    full = create_product_bag_scan_snapshot(paths, ledger)
    first = start_scan_task_item(ledger, task_id=full.task_id)
    second = start_scan_task_item(ledger, task_id=full.task_id)
    assert first is not None
    assert second is not None
    complete_scan_task_item(
        ledger,
        task_id=full.task_id,
        task_item_id=first.task_item_id,
        outcome="failed",
        failure_code="OCR_TIMEOUT",
        failure_message="第一页超时",
    )
    complete_scan_task_item(
        ledger,
        task_id=full.task_id,
        task_item_id=second.task_item_id,
        outcome="completed",
    )
    with ledger.connect() as connection:
        failed_version_ids = {
            row[0]
            for row in connection.execute(
                """SELECT document_version_id FROM monitor_task_items
                WHERE task_id=? AND item_status='failed'""",
                (full.task_id,),
            ).fetchall()
        }
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/refresh",
            json={
                "idempotency_key": "refresh-retry",
                "product_ids": [],
                "mode": "retry_failed",
                "overwrite_manual_confirmations": False,
            },
        )

    assert response.status_code == 202
    with ledger.connect() as connection:
        retried = {
            row[0]
            for row in connection.execute(
                """SELECT document_version_id FROM monitor_task_snapshots
                WHERE task_id=?""",
                (response.json()["task_id"],),
            ).fetchall()
        }
    assert retried == failed_version_ids


@pytest.mark.anyio
async def test_monitor_refresh_request_rejects_when_ocr_runtime_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "inspect_monitor_ocr_runtime",
        lambda *_args, **_kwargs: SimpleNamespace(ready=False),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/refresh",
            json={
                "idempotency_key": "refresh-no-ocr",
                "product_ids": [],
                "mode": "full",
                "overwrite_manual_confirmations": False,
            },
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "OCR_RUNTIME_UNAVAILABLE"
    database = unified_ledger_path(paths)
    if database.exists():
        ledger = UnifiedLedger(database)
        with ledger.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM monitor_tasks").fetchone()[0] == 0
    else:
        assert not database.exists()


@pytest.mark.anyio
async def test_monitor_generic_task_api_can_read_and_cancel_product_bag_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_scan_snapshot_service import create_product_bag_scan_snapshot

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    snapshot = create_product_bag_scan_snapshot(paths, ledger)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        queried = await client.get(f"/api/monitor/tasks/{snapshot.task_id}")
        cancelled = await client.post(f"/api/monitor/tasks/{snapshot.task_id}/cancel")
        after = await client.get(f"/api/monitor/tasks/{snapshot.task_id}")

    assert queried.status_code == 200
    assert queried.json()["task_id"] == snapshot.task_id
    assert queried.json()["state"] == "queued"
    assert queried.json()["remaining_items"] == 1
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert cancelled.json()["current_stage"] == "stopped"
    assert after.status_code == 200
    assert after.json()["state"] == "cancelled"
    assert after.json()["running"] is False


@pytest.mark.anyio
async def test_monitor_generic_task_api_exposes_interrupted_scan_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_scan_snapshot_service import (
        create_product_bag_scan_snapshot,
        start_scan_task_item,
    )

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf = paths.completed_archives / "合并完成" / "批次A" / "白菜.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"test")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    snapshot = create_product_bag_scan_snapshot(paths, ledger)
    item = start_scan_task_item(ledger, task_id=snapshot.task_id)
    assert item is not None
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE monitor_tasks
            SET lease_expires_at='2000-01-01T00:00:00',
                updated_at=CURRENT_TIMESTAMP
            WHERE task_id=?""",
            (snapshot.task_id,),
        )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        queried = await client.get(f"/api/monitor/tasks/{snapshot.task_id}")

    assert queried.status_code == 200
    assert queried.json()["state"] == "interrupted"
    assert queried.json()["running"] is False
    assert queried.json()["current_stage"] == "interrupted"


@pytest.mark.anyio
async def test_monitor_records_include_unified_product_bag_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    product_id, _version_id, _certificate_id = _seed_unified_product_bag(paths)
    merged = paths.completed_archives / "合并完成" / "测试批次" / "白菜.pdf"
    merged.parent.mkdir(parents=True, exist_ok=True)
    _write_pdf(merged, "检测报告")
    with UnifiedLedger(unified_ledger_path(paths)).connect() as connection:
        connection.execute(
            "UPDATE documents SET file_path=? WHERE document_id='BAG-DOC'",
            (str(merged.resolve()),),
        )
    from app.services.monitor_index_service import rebuild_monitor_index

    rebuild_monitor_index(paths, "test", finish_status=False)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/records")

    assert response.status_code == 200
    assert response.json()["items"][0]["product_id"] == product_id


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def disable_real_ocr_for_monitor_api_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import monitor_date_rule_service, monitor_index_service

    monkeypatch.setattr(
        monitor_date_rule_service,
        "get_local_ocr_engine",
        lambda: None,
    )
    monkeypatch.setattr(
        monitor_index_service,
        "run_ocr_rescan_tasks",
        lambda *_args, **_kwargs: (),
    )


def _write_pdf(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 780, title)
    pdf.showPage()
    pdf.save()


def _write_chinese_pdf(path: Path, pages: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.setFont("STSong-Light", 12)
    for lines in pages:
        text = pdf.beginText(72, 780)
        text.setFont("STSong-Light", 12)
        for line in lines:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()


async def _build_monitor_index(client: httpx.AsyncClient) -> str:
    start = await client.post("/api/monitor/rebuild")
    assert start.status_code == 202
    task_id = start.json()["task_id"]

    for _ in range(300):
        task_response = await client.get(f"/api/monitor/tasks/{task_id}")
        assert task_response.status_code == 200
        payload = task_response.json()
        if not payload["running"]:
            assert payload["state"] == "ready"
            return task_id
        await anyio.sleep(0.02)

    pytest.fail("监控索引任务未在预期时间内完成。")


async def _wait_monitor_task(client: httpx.AsyncClient, task_id: str) -> dict:
    for _ in range(300):
        response = await client.get(f"/api/monitor/tasks/{task_id}")
        assert response.status_code == 200
        payload = response.json()
        if not payload["running"]:
            return payload
        await anyio.sleep(0.02)
    pytest.fail("监控任务未在预期时间内完成。")


@pytest.mark.anyio
async def test_monitor_rebuild_starts_background_task_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    class CountingMonitorStatusService(MonitorStatusService):
        def __init__(self) -> None:
            super().__init__()
            self.start_count = 0

        def start(self, *args, **kwargs):
            self.start_count += 1
            return super().start(*args, **kwargs)

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = CountingMonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)

    assert status_service.start_count == 1


@pytest.mark.anyio
async def test_monitor_rebuild_compatibility_endpoint_does_not_call_legacy_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    assert not hasattr(monitor_api, "rebuild_monitor_index")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        started = await client.post("/api/monitor/rebuild")
        task = await _wait_monitor_task(client, started.json()["task_id"])

    assert started.status_code == 202
    assert task["state"] == "ready"


@pytest.mark.anyio
async def test_monitor_status_reports_scanning_and_failed_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    workspace_key = str(project_root.resolve())
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    status_service.start("scan-task", 3, workspace_root=workspace_key)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        scanning = await client.get("/api/monitor/status")
        status_service.fail("scan-task", "测试扫描失败")
        failed = await client.get("/api/monitor/status")

    assert scanning.json()["state"] == "scanning"
    assert scanning.json()["task"]["running"] is True
    assert failed.json()["state"] == "failed"
    assert failed.json()["task"]["message"] == "测试扫描失败"


@pytest.mark.anyio
async def test_monitor_task_state_does_not_leak_between_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    ProjectPaths(first_root).initialize()
    ProjectPaths(second_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(second_root)
    status_service = MonitorStatusService()
    status_service.start(
        "first-task",
        2,
        workspace_root=str(first_root.resolve()),
    )
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/status")

    payload = response.json()
    assert payload["state"] == "not_initialized"
    assert payload["task"] is None


@pytest.mark.anyio
async def test_monitor_status_requires_initialized_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/status")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "WORKSPACE_NOT_INITIALIZED"


@pytest.mark.anyio
async def test_monitor_status_initializes_schema_without_faking_an_empty_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["state"] == "not_initialized"
    assert payload["merged_document_count"] == 0
    assert payload["stamped_link_count"] == 0
    assert payload["source_link_count"] == 0
    assert payload["pending_path_count"] == 0
    assert payload["normal_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["expired_count"] == 0
    assert payload["pending_count"] == 0
    assert payload["task"] is None
    database_path = project_root / "data" / "qualification_monitor_preview.sqlite3"
    assert database_path.is_file()
    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert "monitor_merged_documents" in tables
    assert "monitor_meta" in tables


@pytest.mark.anyio
async def test_monitor_successful_zero_record_rebuild_reports_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        response = await client.get("/api/monitor/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is True
    assert payload["state"] == "empty"
    assert payload["merged_document_count"] == 0
    assert payload["last_indexed_at"]


@pytest.mark.anyio
async def test_monitor_rebuild_indexes_current_and_legacy_merged_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷")
    _write_pdf(
        paths.completed_archives / "20260716_旧批次" / "合并完成" / "900金奕兴牛肉丸.pdf",
        "牛肉丸",
    )
    _write_pdf(
        paths.completed_archives / "已盖章的" / "广供检测章" / "20260717_批次A" / "842白芷.pdf",
        "白芷盖章",
    )
    _write_pdf(
        paths.completed_archives / "已盖章的" / "测试章" / "20260717_批次A" / "999不存在.pdf",
        "孤立盖章",
    )
    _write_pdf(paths.completed_archives / "散乱目录" / "孤儿.pdf", "未知结构")

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        task_id = await _build_monitor_index(client)
        response = await client.get("/api/monitor/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is True
    assert payload["state"] == "ready"
    assert payload["merged_document_count"] == 2
    assert payload["stamped_link_count"] == 1
    assert payload["source_link_count"] == 0
    assert payload["pending_path_count"] == 2
    assert payload["normal_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["expired_count"] == 0
    assert payload["pending_count"] == 2
    assert payload["last_indexed_at"]
    assert payload["task"]["task_id"] == task_id
    assert payload["task"]["message"]


@pytest.mark.anyio
async def test_monitor_records_returns_date_analysis_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷")
    _write_pdf(
        paths.completed_archives / "已盖章的" / "广供检测章" / "20260717_批次A" / "842白芷.pdf",
        "白芷盖章",
    )

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        response = await client.get("/api/monitor/records")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["items"]) == 1
    record = payload["items"][0]
    assert record["display_name"] == "842白芷"
    assert record["batch_name"] == "20260717_批次A"
    assert record["certificate_type"] == "待确认"
    assert record["status"] == "pending"
    assert record["rule_code"] == "DATE_CONFIRMATION_REQUIRED"
    assert record["file_path"].endswith("842白芷.pdf")
    assert record["evidence_source"] == "mixed"
    assert record["stamped_count"] == 1
    assert record["primary_stamp_name"] == "广供检测章"
    assert record["primary_stamped_file_path"].endswith("842白芷.pdf")
    assert record["source_count"] == 0
    assert record["primary_source_path"] is None


@pytest.mark.anyio
async def test_monitor_record_detail_confirm_clear_and_retry_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷")

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        records_response = await client.get("/api/monitor/records")
        record_id = records_response.json()["items"][0]["record_id"]

        detail_response = await client.get(f"/api/monitor/records/{record_id}")
        confirm_response = await client.post(
            f"/api/monitor/records/{record_id}/confirm-date",
            json={
                "certificate_type": "检测报告",
                "key_date": "2024-07-18",
                "expiry_date": "2024-07-19",
                "business_company_name": "广州示例食品有限公司",
                "report_party_names": ["广州示例食品有限公司"],
                "note": "人工确认",
            },
        )
        confirmed_detail = await client.get(f"/api/monitor/records/{record_id}")
        clear_response = await client.post(
            f"/api/monitor/isolation/{record_id}/clear",
            json={"note": "已补充材料"},
        )
        retry_response = await client.post(
            "/api/monitor/retry-failures",
            json={"record_ids": [record_id]},
        )
        retry_task = await _wait_monitor_task(client, retry_response.json()["task_id"])

    assert detail_response.status_code == 200
    assert detail_response.json()["events"]
    assert confirm_response.status_code == 200
    assert confirm_response.json()["status"] == "expired"
    assert confirm_response.json()["isolation_state"] == "isolated"
    assert confirm_response.json()["business_company_name"] == "广州示例食品有限公司"
    assert confirm_response.json()["report_party_names"] == ["广州示例食品有限公司"]
    assert confirm_response.json()["company_match_status"] == "matched"
    assert confirmed_detail.status_code == 200
    assert len(confirmed_detail.json()["events"]) >= 1
    assert clear_response.status_code == 200
    assert clear_response.json()["isolation_state"] == "cleared"
    assert clear_response.json()["business_company_name"] == "广州示例食品有限公司"
    assert clear_response.json()["report_party_names"] == ["广州示例食品有限公司"]
    assert clear_response.json()["company_match_status"] == "matched"
    assert retry_response.status_code == 202
    assert retry_response.json()["task_id"]
    assert retry_task["state"] == "ready"


@pytest.mark.anyio
async def test_manual_confirmation_restores_corrected_record_to_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(
        paths.completed_archives / "合并完成" / "20260717_批次A" / "人工纠正.pdf",
        "人工纠正",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record_id = (await client.get("/api/monitor/records")).json()["items"][0][
            "record_id"
        ]
        expired = await client.post(
            f"/api/monitor/records/{record_id}/confirm-date",
            json={"certificate_type": "食品生产许可证", "expiry_date": "2025-11-03"},
        )
        corrected = await client.post(
            f"/api/monitor/records/{record_id}/confirm-date",
            json={"certificate_type": "食品生产许可证", "expiry_date": "2030-11-02"},
        )

    assert expired.status_code == 200
    assert expired.json()["isolation_state"] == "isolated"
    assert corrected.status_code == 200
    assert corrected.json()["status"] == "normal"
    assert corrected.json()["isolation_state"] == "active"
    assert corrected.json()["cleared_at"] is None


@pytest.mark.anyio
async def test_retry_compatibility_route_uses_new_background_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "重试纠正.pdf",
        [["检测报告", "签发日期 2024年01月01日"]],
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        retried = await client.post(
            "/api/monitor/retry-failures",
            json={"record_ids": [record["record_id"]]},
        )
        task = await _wait_monitor_task(client, retried.json()["task_id"])

    assert retried.status_code == 202
    assert task["state"] == "ready"


@pytest.mark.anyio
async def test_retry_failures_compatibility_endpoint_starts_new_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service
    from app.services.monitor_index_service import MonitorRescanResult

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "失败项.pdf",
        [["营业执照", "统一社会信用代码 914401010000000000"]],
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())
    calls: list[list[int]] = []

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]

        def fake_rescan(_paths, _task_id, *, record_ids, finish_status):
            calls.append(record_ids)
            return MonitorRescanResult(1, 0, 1, 0, 0, False, 0)

        monkeypatch.setattr(monitor_api, "rescan_monitor_records", fake_rescan)
        started = await client.post(
            "/api/monitor/retry-failures",
            json={"record_ids": [record["record_id"]]},
        )
        task = await _wait_monitor_task(client, started.json()["task_id"])

    assert started.status_code == 202
    assert task["state"] == "ready"
    assert calls == [[record["record_id"]]]


@pytest.mark.anyio
async def test_sync_expired_isolation_endpoint_moves_existing_expired_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_index_service import (
        MonitorMergedDocument,
        MonitorSnapshot,
        monitor_database_path,
    )
    from app.services.monitor_repository import MonitorRepository

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "过期资质.pdf"
    _write_pdf(pdf_path, "过期资质")
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        MonitorSnapshot(
            merged_documents=[
                MonitorMergedDocument(
                    batch_name="批次A",
                    file_name=pdf_path.name,
                    display_name=pdf_path.stem,
                    normalized_name=pdf_path.stem,
                    product_code=None,
                    file_path=str(pdf_path.resolve()),
                    certificate_type="检测报告",
                    key_date="2025-01-01",
                    expiry_date="2026-01-01",
                    status="expired",
                    days_until_expiry=-180,
                    rule_code="TEST_REPORT_ONE_YEAR",
                    evidence_page=1,
                    evidence_label="签发日期",
                    evidence_text="签发日期 2025-01-01",
                    evidence_source="text",
                )
            ]
        )
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/monitor/isolation/sync-expired")

    assert response.status_code == 200
    assert response.json()["isolated_count"] == 1
    assert response.json()["failure_count"] == 0
    assert not pdf_path.exists()
    assert (
        paths.expired_archives / "合并完成" / "批次A" / pdf_path.name
    ).is_file()


@pytest.mark.anyio
async def test_incremental_refresh_isolates_existing_expired_files_before_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services.monitor_index_service import (
        MonitorMergedDocument,
        MonitorSnapshot,
        monitor_database_path,
    )
    from app.services.monitor_repository import MonitorRepository

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "扫描前过期.pdf"
    _write_pdf(pdf_path, "扫描前过期")
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        MonitorSnapshot(
            merged_documents=[
                MonitorMergedDocument(
                    batch_name="批次A",
                    file_name=pdf_path.name,
                    display_name=pdf_path.stem,
                    normalized_name=pdf_path.stem,
                    product_code=None,
                    file_path=str(pdf_path.resolve()),
                    certificate_type="检测报告",
                    key_date="2025-01-01",
                    expiry_date="2026-01-01",
                    status="expired",
                    days_until_expiry=-180,
                    rule_code="TEST_REPORT_ONE_YEAR",
                    evidence_page=1,
                    evidence_label="签发日期",
                    evidence_text="签发日期 2025-01-01",
                    evidence_source="text",
                )
            ]
        )
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(
        monitor_api,
        "refresh_monitor_index_incremental",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("模拟扫描失败")),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        started = await client.post("/api/monitor/refresh")
        task = await _wait_monitor_task(client, started.json()["task_id"])

    assert task["state"] == "failed"
    assert not pdf_path.exists()
    assert (
        paths.expired_archives / "合并完成" / "批次A" / pdf_path.name
    ).is_file()


@pytest.mark.anyio
async def test_monitor_record_detail_returns_certificate_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "二锅头.pdf",
        [
            ["检测报告", "检验日期 2025年05月21日"],
            [
                "食品生产许可证",
                "发证日期 2024年07月22日",
                "有效期至 2029年07月21日",
            ],
        ],
    )

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        records_response = await client.get("/api/monitor/records")
        record_id = records_response.json()["items"][0]["record_id"]
        detail_response = await client.get(f"/api/monitor/records/{record_id}")

    assert detail_response.status_code == 200
    certificates = detail_response.json()["certificates"]
    assert [item["certificate_type"] for item in certificates] == [
        "检测报告",
        "食品生产许可证",
    ]
    assert certificates[0]["status"] == "expired"
    assert certificates[1]["status"] == "normal"


@pytest.mark.anyio
async def test_monitor_rescan_pending_only_reprocesses_pending_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pending_path = paths.completed_archives / "合并完成" / "批次A" / "待确认.pdf"
    normal_path = paths.completed_archives / "合并完成" / "批次A" / "已识别.pdf"
    _write_pdf(pending_path, "")
    _write_chinese_pdf(
        normal_path,
        [["食品生产许可证", "有效期至 2030年01月01日"]],
    )

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        indexed = (await client.get("/api/monitor/records")).json()["items"]
        pending_record = next(item for item in indexed if item["file_name"] == "待确认.pdf")
        normal_record = next(item for item in indexed if item["file_name"] == "已识别.pdf")
        confirmed = await client.post(
            f"/api/monitor/records/{normal_record['record_id']}/confirm-date",
            json={
                "certificate_type": "食品生产许可证",
                "key_date": "2026-01-01",
                "expiry_date": "2030-01-01",
                "note": "测试正常记录",
            },
        )
        assert confirmed.status_code == 200
        before = (await client.get("/api/monitor/records")).json()["items"]
        before_by_name = {item["file_name"]: item for item in before}
        calls: list[Path] = []

        def rescan_runner(tasks, **kwargs):
            from app.services.ocr_rescan_batch_service import OcrRescanResult

            result = OcrRescanResult(
                task_id=tasks[0].task_id,
                source_path=tasks[0].source_path,
                page_number=tasks[0].page_number,
                status="passed",
                elapsed_seconds=0.01,
                text="检测报告\n签发日期 2026年07月20日",
                coordinate_line_count=1,
                source_hash_unchanged=True,
            )
            calls.append(tasks[0].source_path)
            kwargs["progress_callback"](result, 1, 1)
            return (result,)

        monkeypatch.setattr(monitor_index_service, "run_ocr_rescan_tasks", rescan_runner)
        started = await client.post(
            "/api/monitor/rescan-pending",
            json={"record_ids": [pending_record["record_id"], normal_record["record_id"]]},
        )
        assert started.status_code == 202
        task = await _wait_monitor_task(client, started.json()["task_id"])
        after = (await client.get("/api/monitor/records")).json()["items"]

    after_by_name = {item["file_name"]: item for item in after}
    assert task["state"] == "ready"
    assert task["total"] == 1
    assert task["completed"] == 1
    assert "仍待确认 1" in task["message"]
    assert calls == [pending_path]
    assert after_by_name["待确认.pdf"]["status"] == "normal"
    assert after_by_name["待确认.pdf"]["company_match_status"] == "pending"
    assert after_by_name["待确认.pdf"]["key_date"] == "2026-07-20"
    assert after_by_name["已识别.pdf"] == before_by_name["已识别.pdf"]


@pytest.mark.anyio
async def test_monitor_rescan_pending_includes_normal_date_with_pending_company_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "日期正常公司待确认.pdf"
    _write_chinese_pdf(pdf_path, [["检测报告", "签发日期 2026年07月20日"]])

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        assert record["status"] == "normal"
        assert record["company_match_status"] == "pending"

        monkeypatch.setattr(
            monitor_index_service,
            "run_ocr_rescan_tasks",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("已有文字页不得再次OCR")
            ),
        )
        started = await client.post(
            "/api/monitor/rescan-pending",
            json={"record_ids": [record["record_id"]]},
        )
        assert started.status_code == 202
        task = await _wait_monitor_task(client, started.json()["task_id"])
        updated = (await client.get("/api/monitor/records")).json()["items"][0]

    assert task["total"] == 1
    assert updated["status"] == "normal"
    assert updated["business_company_name"] is None
    assert updated["company_match_status"] == "pending"


@pytest.mark.anyio
async def test_monitor_rescan_pending_does_not_touch_manually_confirmed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "人工确认.pdf"
    _write_pdf(pdf_path, "没有日期")

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        confirmed = await client.post(
            f"/api/monitor/records/{record['record_id']}/confirm-date",
            json={"certificate_type": "营业执照", "note": "长期有效"},
        )
        assert confirmed.status_code == 200
        started = await client.post(
            "/api/monitor/rescan-pending",
            json={"record_ids": [record["record_id"]]},
        )

    assert started.status_code == 400
    assert started.json()["error"]["code"] == "MONITOR_PENDING_RESCAN_EMPTY"


@pytest.mark.anyio
async def test_monitor_rescan_selected_reprocesses_non_pending_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "已过期.pdf"
    _write_chinese_pdf(
        pdf_path,
        [["检测报告", "报告编号 BG2024001", "签发日期 2024年01月01日"]],
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        assert record["status"] == "expired"
        monkeypatch.setattr(
            monitor_index_service,
            "run_ocr_rescan_tasks",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("已有文字页不得再次OCR")
            ),
        )
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [record["record_id"]]},
        )
        assert started.status_code == 202
        task = await _wait_monitor_task(client, started.json()["task_id"])
        updated = (await client.get("/api/monitor/records")).json()["items"][0]

    assert task["state"] == "ready"
    assert updated["status"] == "expired"
    assert updated["key_date"] == "2024-01-01"
    assert updated["isolation_state"] == "isolated"
    assert Path(updated["file_path"]).is_file()
    assert (
        paths.expired_archives / "合并完成" / "批次A" / pdf_path.name
    ).exists()


@pytest.mark.anyio
async def test_monitor_rescan_selected_skips_manual_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "批次A" / "人工确认.pdf", "没有日期")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        confirmed = await client.post(
            f"/api/monitor/records/{record['record_id']}/confirm-date",
            json={"certificate_type": "营业执照", "note": "人工确认长期"},
        )
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [record["record_id"]]},
        )
        task = await _wait_monitor_task(client, started.json()["task_id"])
        after = (await client.get("/api/monitor/records")).json()["items"][0]

    assert started.status_code == 202
    assert "跳过 1" in task["message"]
    assert after["confirmed_at"] == confirmed.json()["confirmed_at"]
    assert after["note"] == "人工确认长期"


@pytest.mark.anyio
async def test_monitor_rescan_does_not_persist_after_manual_confirmation_during_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service
    from app.services.monitor_index_service import monitor_database_path
    from app.services.monitor_repository import MonitorRepository
    from app.services.ocr_rescan_batch_service import OcrRescanResult

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_chinese_pdf(
        paths.completed_archives / "合并完成" / "批次A" / "扫描中人工确认.pdf",
        [[]],
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    persisted: list[str] = []
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]

        def runner(tasks, **kwargs):
            MonitorRepository(monitor_database_path(paths)).confirm_record(
                record["record_id"],
                certificate_type="营业执照",
                note="扫描中人工确认",
            )
            task = tasks[0]
            result = OcrRescanResult(
                task_id=task.task_id,
                source_path=task.source_path,
                page_number=task.page_number,
                status="passed",
                elapsed_seconds=0.01,
                text="检测报告\n签发日期 2026年07月20日",
                coordinate_line_count=1,
                source_hash_unchanged=True,
            )
            kwargs["progress_callback"](result, 1, len(tasks))
            return (result,)

        monkeypatch.setattr(monitor_index_service, "run_ocr_rescan_tasks", runner)
        monkeypatch.setattr(
            monitor_index_service,
            "persist_monitor_document_evidence",
            lambda *_args, **_kwargs: persisted.append("automatic"),
        )
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [record["record_id"]]},
        )
        await _wait_monitor_task(client, started.json()["task_id"])
        after = (await client.get("/api/monitor/records")).json()["items"][0]

    assert persisted == []
    assert after["certificate_type"] == "营业执照"
    assert after["note"] == "扫描中人工确认"


@pytest.mark.anyio
async def test_monitor_rescan_selected_stops_report_probe_after_date_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service
    from app.services.ocr_rescan_batch_service import OcrRescanResult

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "检测报告.pdf"
    _write_chinese_pdf(pdf_path, [[], [], [], []])
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    scanned_pages: list[int] = []
    texts = {
        1: "检测报告\n报告编号 BG2026001\n委托单位 广州示例公司",
        2: "检验项目\n结果 合格",
        3: "签发日期 2026年07月20日",
        4: "报告附页",
    }

    def runner(tasks, **kwargs):
        results = []
        for index, task in enumerate(tasks, start=1):
            scanned_pages.append(task.page_number)
            result = OcrRescanResult(
                task_id=task.task_id,
                source_path=task.source_path,
                page_number=task.page_number,
                status="passed",
                elapsed_seconds=0.01,
                text=texts[task.page_number],
                coordinate_line_count=1,
                source_hash_unchanged=True,
            )
            kwargs["progress_callback"](result, index, len(tasks))
            results.append(result)
        return tuple(results)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        record = (await client.get("/api/monitor/records")).json()["items"][0]
        monkeypatch.setattr(monitor_index_service, "run_ocr_rescan_tasks", runner)
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [record["record_id"]]},
        )
        task = await _wait_monitor_task(client, started.json()["task_id"])

    assert task["state"] == "ready"
    assert scanned_pages == [1, 2, 3]


@pytest.mark.anyio
async def test_monitor_rescan_selected_can_stop_after_current_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    for name in ("第一份.pdf", "第二份.pdf", "第三份.pdf"):
        _write_pdf(paths.completed_archives / "合并完成" / "批次A" / name, "")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())
    first_started = threading.Event()
    release_first = threading.Event()
    calls: list[str] = []

    def runner(tasks, **kwargs):
        from app.services.ocr_rescan_batch_service import OcrRescanResult

        task = tasks[0]
        calls.append(task.source_path.name)
        first_started.set()
        assert release_first.wait(timeout=3)
        result = OcrRescanResult(
            task_id=task.task_id,
            source_path=task.source_path,
            page_number=task.page_number,
            status="passed",
            elapsed_seconds=0.01,
            text="检测报告\n签发日期 2026年07月20日",
            coordinate_line_count=1,
            source_hash_unchanged=True,
        )
        kwargs["progress_callback"](result, 1, len(tasks))
        return (result,)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        records = (await client.get("/api/monitor/records")).json()["items"]
        monkeypatch.setattr(monitor_index_service, "run_ocr_rescan_tasks", runner)
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [item["record_id"] for item in records]},
        )
        task_id = started.json()["task_id"]
        assert await anyio.to_thread.run_sync(first_started.wait, 3)
        cancel = await client.post(f"/api/monitor/tasks/{task_id}/cancel")
        release_first.set()
        task = await _wait_monitor_task(client, task_id)

    assert cancel.status_code == 200
    assert task["state"] == "cancelled"
    assert task["completed"] == 1
    assert task["total"] == 3
    assert calls == ["第一份.pdf"]


@pytest.mark.anyio
async def test_monitor_cancel_after_ocr_writes_every_completed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api
    from app.services import monitor_index_service
    from app.services.ocr_rescan_batch_service import OcrRescanResult

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    for name in ("第一份.pdf", "第二份.pdf"):
        _write_pdf(paths.completed_archives / "合并完成" / "批次A" / name, "")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_index_service, "monitor_status_service", status_service)

    def runner(tasks, **kwargs):
        results = tuple(
            OcrRescanResult(
                task_id=task.task_id,
                source_path=task.source_path,
                page_number=task.page_number,
                status="passed",
                elapsed_seconds=0.01,
                text="检测报告\n签发日期 2026年07月20日",
                coordinate_line_count=1,
                source_hash_unchanged=True,
            )
            for task in tasks
        )
        for index, result in enumerate(results, 1):
            kwargs["progress_callback"](result, index, len(results))
        current = status_service.latest()
        assert current is not None
        status_service.request_cancel(current.task_id)
        return results

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_monitor_index(client)
        records = (await client.get("/api/monitor/records")).json()["items"]
        monkeypatch.setattr(monitor_index_service, "run_ocr_rescan_tasks", runner)
        started = await client.post(
            "/api/monitor/rescan-selected",
            json={"record_ids": [item["record_id"] for item in records]},
        )
        task = await _wait_monitor_task(client, started.json()["task_id"])

    assert task["state"] == "cancelled", task
    assert task["completed"] == 2
    assert task["total"] == 2


def test_monitor_status_service_cancel_preserves_progress() -> None:
    service = MonitorStatusService()
    service.start("task", 5, workspace_root="workspace", cancellable=True)
    service.report("task", stage="重新扫描", completed=2, total=5, message="已完成 2 份")
    requested = service.request_cancel("task")

    assert requested is not None
    assert service.is_cancel_requested("task") is True
    cancelled = service.cancel("task", "扫描已停止")
    assert cancelled is not None
    assert cancelled.running is False
    assert cancelled.state == "cancelled"
    assert cancelled.completed == 2
    assert cancelled.total == 5
    assert cancelled.percent == 40


def test_monitor_status_service_claims_only_one_task_per_workspace() -> None:
    service = MonitorStatusService()

    first = service.try_start("first", 3, workspace_root="workspace", cancellable=True)
    blocked = service.try_start("second", 2, workspace_root="workspace", cancellable=True)
    service.finish("first", "完成")
    second = service.try_start("second", 2, workspace_root="workspace", cancellable=True)

    assert first is not None
    assert blocked is None
    assert second is not None


@pytest.mark.anyio
async def test_monitor_ocr_runtime_endpoint_returns_runtime_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)

    captured = SimpleNamespace(runtime_root=None)

    def fake_inspect(runtime_root: str | Path, *, trusted_manifest_path=None, runtime_factory=None):
        captured.runtime_root = Path(runtime_root)
        return MonitorOcrRuntimeStatus(
            ready=True,
            active=True,
            profile_id="probe-profile",
            engine="RapidOCR",
            engine_package="rapidocr",
            engine_version="3.9.1",
            backend="ONNXRuntime-CPU",
            backend_version="1.27.0",
            execution_providers=("CPUExecutionProvider",),
            detection_model_hash="det-sha",
            recognition_model_hash="rec-sha",
            dictionary_hash="dict-sha",
            network_download_allowed=False,
            fallback_allowed=False,
            initialized_at="2026-07-31T10:00:00+08:00",
            error_code=None,
            error=None,
        )

    monkeypatch.setattr(monitor_api, "inspect_monitor_ocr_runtime", fake_inspect)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/monitor/ocr-runtime")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ready"] is True
    assert payload["engine"] == "RapidOCR"
    assert payload["execution_providers"] == ["CPUExecutionProvider"]
    # 回退链：测试工作区无模型，应回退到项目内置 OCR 运行时目录
    from app.core.resources import resource_path

    assert captured.runtime_root == resource_path(
        Path("runtime") / "ocr" / "rapidocr-ppocrv5"
    )


@pytest.mark.anyio
async def test_monitor_refresh_rejects_second_running_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    status_service.start(
        "already-running",
        1,
        workspace_root=str(project_root.resolve()),
        cancellable=True,
    )
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/monitor/refresh")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MONITOR_TASK_ALREADY_RUNNING"


@pytest.mark.anyio
async def test_monitor_source_register_and_ingestion_event_list_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "20260730_登记批次" / "白菜.pdf"
    _write_pdf(pdf_path, "白菜")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        registered = await client.post(
            "/api/monitor/sources/register",
            json={"pdf_path": str(pdf_path), "idempotency_key": "manual-001"},
        )
        listed = await client.get("/api/monitor/ingestion-events")
        cancelled = await client.post(
            f"/api/monitor/ingestion-events/{registered.json()['registration_event_id']}/cancel"
        )

    assert registered.status_code == 200
    assert registered.json()["registration_status"] == "pending"
    assert listed.status_code == 200
    assert listed.json()["items"][0]["file_name"] == "白菜.pdf"
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


@pytest.mark.anyio
async def test_monitor_ingestion_reconcile_archives_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(
        paths.completed_archives / "合并完成" / "20260730_补偿批次" / "萝卜.pdf",
        "萝卜",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/monitor/ingestion-events/reconcile-archives")
        listed = await client.get("/api/monitor/ingestion-events")

    assert response.status_code == 200
    assert response.json()["scanned_pdf_count"] == 1
    assert response.json()["enqueued_count"] == 1
    assert listed.status_code == 200
    assert listed.json()["items"] == []


@pytest.mark.anyio
async def test_monitor_ingestion_resolve_identity_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)

    pdf_a = paths.completed_archives / "合并完成" / "20260730_批次A" / "001白菜.pdf"
    pdf_b = paths.completed_archives / "合并完成" / "20260730_批次B" / "002白菜.pdf"
    pdf_c = paths.completed_archives / "合并完成" / "20260730_批次C" / "白菜.pdf"
    _write_pdf(pdf_a, "001白菜")
    _write_pdf(pdf_b, "002白菜")
    _write_pdf(pdf_c, "白菜")

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post(
            "/api/monitor/sources/register",
            json={"pdf_path": str(pdf_a), "idempotency_key": "resolve-a"},
        )
        second = await client.post(
            "/api/monitor/sources/register",
            json={"pdf_path": str(pdf_b), "idempotency_key": "resolve-b"},
        )
        assert first.status_code == 200
        assert second.status_code == 200

    assert process_monitor_ingestion_events(paths, worker_id="api-resolve-a") == 2
    assert process_monitor_ingestion_events(paths, worker_id="api-resolve-b") == 0

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        conflicted = await client.post(
            "/api/monitor/sources/register",
            json={"pdf_path": str(pdf_c), "idempotency_key": "resolve-c"},
        )
    assert conflicted.status_code == 200
    assert process_monitor_ingestion_events(paths, worker_id="api-resolve-c") == 0

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        listed = await client.get("/api/monitor/ingestion-events")
        assert listed.status_code == 200
        items = {item["idempotency_key"]: item for item in listed.json()["items"]}
        conflict_item = items["resolve-c"]
        resolved = await client.post(
            f"/api/monitor/ingestion-events/{conflict_item['registration_event_id']}/resolve-identity",
            json={
                "action": "bind_existing_product",
                "target_product_id": items["resolve-a"]["product_id"],
            },
        )

    assert conflict_item["status"] == "identity_conflict"
    assert set(conflict_item["candidate_product_ids"]) == {
        items["resolve-a"]["product_id"],
        items["resolve-b"]["product_id"],
    }
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "completed"
    assert resolved.json()["product_id"] == items["resolve-a"]["product_id"]
    operation_log = (project_root / "系统数据" / "logs" / "operation.log").read_text(
        encoding="utf-8"
    )
    assert "处理监控登记事件身份冲突" in operation_log
    assert "bind_existing_product" in operation_log
