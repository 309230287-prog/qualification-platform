from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.ledger_excel_export_service import LedgerExportRow
from app.services.monitor_query_snapshot_service import (
    monitor_query_snapshot_metadata_path,
    persist_monitor_query_snapshot,
)
from app.services.official_ledger_query_service import (
    OfficialCertificateRecord,
    OfficialProductRecord,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _frozen_snapshot_products() -> tuple[OfficialProductRecord, ...]:
    return (
        OfficialProductRecord(
            product_id="PROD-001",
            product_name="大白菜",
            product_code="P001",
            document_version_id="DOCV-001",
            file_name="大白菜.pdf",
            file_path=r"D:\资质整理平台-0.1.21-OCR验证版\工作区\合并完成\批次A\大白菜.pdf",
            sha256="a" * 64,
            processing_run_id="RUN-001",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "广州示例食品有限公司"},
            certificates=(
                OfficialCertificateRecord(
                    certificate_id="CERT-001",
                    slot_type="food_production_license",
                    certificate_type="food_production_license",
                    validity_status="normal",
                    usage_status="usable",
                    fields={
                        "company_name": "广州示例食品有限公司",
                        "expiry_date": "2027-07-20",
                        "license_number": "SC001",
                        "production_category": "调味品",
                        "licensed_scope": "调味品生产",
                    },
                ),
            ),
        ),
    )


def _paged_snapshot_products() -> tuple[OfficialProductRecord, ...]:
    return (
        OfficialProductRecord(
            product_id="PROD-101",
            product_name="白芷",
            product_code="P101",
            document_version_id="DOCV-101",
            file_name="白芷.pdf",
            file_path=r"D:\工作区\合并完成\批次A\白芷.pdf",
            sha256="1" * 64,
            processing_run_id="RUN-101",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "白芷公司"},
            certificates=(),
        ),
        OfficialProductRecord(
            product_id="PROD-102",
            product_name="陈皮",
            product_code="P102",
            document_version_id="DOCV-102",
            file_name="陈皮.pdf",
            file_path=r"D:\工作区\合并完成\批次A\陈皮.pdf",
            sha256="2" * 64,
            processing_run_id="RUN-102",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "陈皮公司"},
            certificates=(),
        ),
        OfficialProductRecord(
            product_id="PROD-103",
            product_name="当归",
            product_code="P103",
            document_version_id="DOCV-103",
            file_name="当归.pdf",
            file_path=r"D:\工作区\合并完成\批次A\当归.pdf",
            sha256="3" * 64,
            processing_run_id="RUN-103",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={"company_name": "当归公司"},
            certificates=(),
        ),
    )


def _anomaly_snapshot_products() -> tuple[OfficialProductRecord, ...]:
    return (
        OfficialProductRecord(
            product_id="PROD-201",
            product_name="零证件样本",
            product_code="P201",
            document_version_id="DOCV-201",
            file_name="零证件样本.pdf",
            file_path=r"D:\工作区\合并完成\批次C\零证件样本.pdf",
            sha256="9" * 64,
            processing_run_id="RUN-201",
            rule_version_id="RULE-OFFICIAL",
            pending_new_version=False,
            fields={},
            certificates=(),
            pending_reasons=("未形成可用证件", "许可证附页待确认"),
            open_issues=("OCR运行失败",),
            pending_pages=("第 2 页待重新归页",),
            updated_at="2026-07-30T09:30:00+08:00",
        ),
    )


def _detail_snapshot_products() -> tuple[OfficialProductRecord, ...]:
    return (
        OfficialProductRecord(
            product_id="PROD-301",
            product_name="黄豆酱",
            product_code="P301",
            document_version_id="DOCV-301",
            file_name="黄豆酱.pdf",
            file_path=r"D:\工作区\合并完成\批次D\黄豆酱.pdf",
            sha256="d" * 64,
            processing_run_id="RUN-301",
            rule_version_id="RULE-OFFICIAL-V2",
            pending_new_version=False,
            fields={"company_name": "黄豆酱厂"},
            certificates=(
                OfficialCertificateRecord(
                    certificate_id="CERT-301-A",
                    slot_type="business_license",
                    certificate_type="business_license",
                    validity_status="normal",
                    usage_status="usable",
                    review_status="confirmed",
                    page_numbers=(1,),
                    fields={
                        "company_name": "黄豆酱厂",
                        "certificate_number": "BL-301",
                        "issue_date": "2025-07-01",
                        "expiry_date": "2035-07-01",
                    },
                ),
                OfficialCertificateRecord(
                    certificate_id="CERT-301-B",
                    slot_type="food_production_license",
                    certificate_type="food_production_license",
                    validity_status="warning",
                    usage_status="usable",
                    review_status="needs_review",
                    page_numbers=(2, 3),
                    pending_reasons=("许可证附页待确认",),
                    fields={
                        "company_name": "黄豆酱厂",
                        "license_number": "SC301",
                        "issue_date": "2026-01-01",
                        "expiry_date": "2026-08-15",
                    },
                ),
            ),
            pending_reasons=("产品待复核",),
            open_issues=("检测页识别异常",),
            pending_pages=("第 4 页：待人工归页",),
            updated_at="2026-07-30T10:30:00+08:00",
        ),
    )


@pytest.mark.anyio
async def test_monitor_ledger_export_returns_xlsx_and_records_operation_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    captured_filters = []

    def collect_rows(paths, scope, filters, **kwargs):
        captured_filters.append(filters)
        return [
            LedgerExportRow(
                name="大白菜",
                business_company_name="广州示例食品有限公司",
                report_party_names="广州示例食品有限公司",
                company_match_status="一致",
                company_match_detail="营业执照公司名称与委托单位匹配",
                number="SC001",
                archive_batch="20260720_120000",
                archive_date="2026-07-20",
                food_license_expiry_date="2027-07-20",
                food_license_days=365,
                report_date="2026-07-20",
                report_expiry_days=365,
                food_category="调味品",
                repository_source="本地资料库",
                file_type="合并完成",
                stamp_name="广供检测章",
                validity_status="正常",
                isolation_status="正常",
                file_name="大白菜.pdf",
                sha256="b" * 64,
                archive_path=str(paths.completed_archives / "合并完成" / "批次" / "大白菜.pdf"),
                master_document_id="DOC-1",
                terminal_id="TERM-1",
                last_updated_at="2026-07-20 12:00:00",
                evidence_source="人工确认",
                note="",
            )
        ]

    monkeypatch.setattr(monitor_api, "collect_ledger_export_rows", collect_rows)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/export-ledger",
            # 页面当前可能停留在“过期”筛选，但“导出资料台账”应始终导出完整台账。
            json={"repository_scope": "local", "status": ["expired"]},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    workbook = load_workbook(BytesIO(response.content), read_only=True)
    assert workbook.active["A2"].value == "大白菜"
    # 导出跟随页面筛选：请求携带的状态筛选应传给过滤器
    assert captured_filters == [monitor_api.LedgerExportFilters(status=("expired",))], (
        "导出应继承页面状态筛选"
    )
    operation_log = (project_root / "系统数据" / "logs" / "operation.log").read_text(
        encoding="utf-8"
    )
    assert "导出资料台账" in operation_log
    assert "record_count=1" in operation_log
    assert "repository_scope=local" in operation_log


@pytest.mark.anyio
async def test_monitor_page_exposes_ledger_export_button() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="exportLedgerButton"' in response.text
    assert "/api/monitor/export-ledger" in response.text
    assert "window.pywebview" in response.text
    assert "save_file" in response.text


@pytest.mark.anyio
async def test_monitor_page_uses_server_snapshot_query_and_product_detail_key() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="reviewStatusSelect"' in response.text
    assert 'id="certificateTypeSelect"' in response.text
    assert 'id="sortSelect"' in response.text
    assert 'id="prevPageButton"' in response.text
    assert 'id="nextPageButton"' in response.text
    assert "params.set('query_snapshot_id'" in response.text
    assert "params.set('page'" in response.text
    assert "params.set('sort_field'" in response.text
    assert "params.set('sort_direction'" in response.text
    assert "record.detailKey" in response.text


@pytest.mark.anyio
async def test_shadow_official_export_rejects_snapshot_query_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_frozen_snapshot_products(),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
                "status": ["expired"],
            },
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "snapshot_query_conflict"


@pytest.mark.anyio
async def test_shadow_official_export_rejects_expired_snapshot_without_cached_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_frozen_snapshot_products(),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    metadata_path = monitor_query_snapshot_metadata_path(paths, snapshot.snapshot_id)
    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    payload["expires_at"] = "2026-07-01T00:00:00+08:00"
    metadata_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
            },
        )

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "snapshot_expired"


@pytest.mark.anyio
async def test_shadow_official_export_reuses_frozen_snapshot_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_frozen_snapshot_products(),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
            },
        )
        second = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
            },
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert hashlib.sha256(first.content).hexdigest() == hashlib.sha256(second.content).hexdigest()
    workbook = load_workbook(BytesIO(second.content), read_only=True)
    assert workbook["产品台账"]["B2"].value == "大白菜"


@pytest.mark.anyio
async def test_shadow_official_export_escapes_formula_like_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=(
            OfficialProductRecord(
                product_id="PROD-002",
                product_name="=危险名称",
                product_code="P002",
                document_version_id="DOCV-002",
                file_name="+危险文件名.pdf",
                file_path=r"D:\工作区\合并完成\批次B\危险文件.pdf",
                sha256="b" * 64,
                processing_run_id="RUN-002",
                rule_version_id="RULE-OFFICIAL",
                pending_new_version=False,
                fields={"company_name": "@危险主体"},
                certificates=(
                    OfficialCertificateRecord(
                        certificate_id="CERT-002",
                        slot_type="food_production_license",
                        certificate_type="food_production_license",
                        validity_status="normal",
                        usage_status="usable",
                        fields={
                            "company_name": "-危险主体",
                            "license_number": "=000123",
                            "expiry_date": "2027-07-20",
                        },
                    ),
                ),
            ),
        ),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
            },
        )

    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content), read_only=True)
    assert str(workbook["产品台账"]["B2"].value).startswith("'=")
    assert str(workbook["产品台账"]["D2"].value).startswith("'+")
    assert str(workbook["证件明细"]["H2"].value).startswith("'-")
    assert str(workbook["证件明细"]["K2"].value).startswith("'=")


@pytest.mark.anyio
async def test_shadow_official_records_continue_paging_with_same_query_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_paged_snapshot_products(),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/monitor/records",
            params={
                "query_snapshot_id": snapshot.snapshot_id,
                "page": 2,
                "page_size": 1,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["query_snapshot_id"] == snapshot.snapshot_id
    assert payload["page"] == 2
    assert payload["page_size"] == 1
    assert payload["total_products"] == 3
    assert payload["total_pages"] == 3
    assert [item["display_name"] for item in payload["items"]] == ["陈皮"]


@pytest.mark.anyio
async def test_shadow_official_export_returns_snapshot_headers_and_anomaly_sheet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_anomaly_snapshot_products(),
        result_version_set=("RULE-OFFICIAL",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": snapshot.snapshot_id,
            },
        )

    assert response.status_code == 200
    assert response.headers["X-Query-Snapshot-Id"] == snapshot.snapshot_id
    assert response.headers["X-Record-Count"] == "1"
    assert response.headers["X-Certificate-Count"] == "0"
    assert response.headers["X-Field-Mapping-Version"]
    assert response.headers["X-File-Sha256"] == hashlib.sha256(response.content).hexdigest()
    workbook = load_workbook(BytesIO(response.content), read_only=True)
    assert "异常与待确认" in workbook.sheetnames
    anomaly_rows = list(workbook["异常与待确认"].iter_rows(values_only=True))
    joined = "\n".join(
        " | ".join("" if value is None else str(value) for value in row) for row in anomaly_rows
    )
    assert "未形成可用证件" in joined
    assert "OCR运行失败" in joined


@pytest.mark.anyio
async def test_shadow_official_detail_supports_product_id_and_returns_minimum_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        monitor_api,
        "resolve_formal_data_source_mode",
        lambda _paths: "shadow_official",
    )
    snapshot = persist_monitor_query_snapshot(
        paths,
        products=_detail_snapshot_products(),
        result_version_set=("RULE-OFFICIAL-V2",),
        status_as_of_date="2026-07-30",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        records_response = await client.get(
            "/api/monitor/records",
            params={"query_snapshot_id": snapshot.snapshot_id},
        )
        detail_response = await client.get(
            "/api/monitor/records/PROD-301",
            params={"query_snapshot_id": snapshot.snapshot_id},
        )

    assert records_response.status_code == 200
    record = records_response.json()["items"][0]
    assert record["product_id"] == "PROD-301"
    assert record["document_version_id"] == "DOCV-301"
    assert record["certificate_count"] == 2
    assert record["normal_count"] == 1
    assert record["warning_count"] == 1
    assert record["processing_status"] == "存在待确认"
    assert record["review_status"] == "partially_confirmed"
    assert "产品待复核" in record["pending_reasons"]
    assert record["result_version"] == "RULE-OFFICIAL-V2"
    assert record["status_date"] == "2026-07-30"
    assert record["updated_at"] == "2026-07-30T10:30:00+08:00"

    assert detail_response.status_code == 200
    payload = detail_response.json()
    assert payload["query_snapshot_id"] == snapshot.snapshot_id
    assert payload["latest"] is False
    assert payload["record"]["product_id"] == "PROD-301"
    assert payload["record"]["certificate_count"] == 2
    assert payload["record"]["review_status"] == "partially_confirmed"
    assert len(payload["certificates"]) == 2
    assert payload["certificates"][0]["certificate_name"] == "营业执照"
    assert payload["certificates"][0]["certificate_number"] == "BL-301"
    assert payload["certificates"][0]["company_name"] == "黄豆酱厂"
    assert payload["certificates"][0]["issue_date"] == "2025-07-01"
    assert payload["certificates"][0]["source_pages"] == [1]
    assert payload["certificates"][0]["review_status"] == "confirmed"
    assert payload["certificates"][1]["certificate_name"] == "食品生产许可证"
    assert payload["certificates"][1]["usage_status"] == "usable"
    assert payload["certificates"][1]["source_pages"] == [2, 3]
    assert "许可证附页待确认" in payload["certificates"][1]["pending_reasons"]
    actions = {item["action"] for item in payload["events"]}
    assert {"product_issue", "pending_page"} <= actions
