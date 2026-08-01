from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.monitor_incremental_processing_service import IncrementalBatchResult
from app.services.monitor_status_service import MonitorStatusService
from app.services.official_ledger_query_service import (
    OfficialLedgerResolver,
    create_official_ledger_excel,
    formal_data_source_config_path,
    load_formal_data_source_mode,
    official_monitor_records,
    resolve_formal_data_source_mode,
    save_formal_data_source_mode,
)
from app.services.qualification_access_service import evaluate_qualification_paths
from app.services.unified_ledger_service import UnifiedLedger, unified_ledger_path


def _seed_official_product(paths: ProjectPaths) -> tuple[str, str]:
    paths.initialize()
    archive_path = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    ledger = UnifiedLedger(unified_ledger_path(paths))
    registration = ledger.register_archived_document(
        repository_id="local",
        batch_name="批次A",
        archive_kind="merged",
        file_name="产品A.pdf",
        display_name="产品A",
        normalized_name="产品A",
        product_code="P001",
        file_path=str(archive_path),
        relative_path="合并完成/批次A/产品A.pdf",
        sha256="a" * 64,
        file_size=100,
        page_count=2,
    )
    certificate_id = ledger.add_certificate_instance(
        registration.document_version_id,
        certificate_type="business_license",
        validity_status="long_term",
        usage_status="usable",
    )
    ledger.link_certificate_to_product_slot(
        registration.product_bag.product_id,
        slot_type="business_license",
        certificate_id=certificate_id,
        is_current=True,
    )
    candidate_id = ledger.add_field_candidate(
        certificate_id,
        field_type="company_name",
        raw_value="正式公司名称",
        normalized_value="正式公司名称",
        decision_status="selected",
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO rule_versions (
                rule_version_id, rule_family, version, definition_sha256,
                enabled, created_at, lifecycle_status, published_at
            ) VALUES ('RULE-OFFICIAL', 'monitor', 'v1', ?, 1,
                      '2026-07-27', 'published', '2026-07-27')""",
            ("b" * 64,),
        )
        connection.execute(
            """INSERT INTO processing_runs (
                processing_run_id, rule_version_id, run_type, run_status,
                input_snapshot_sha256, evidence_set_sha256, created_at, started_at
            ) VALUES ('RUN-OFFICIAL', 'RULE-OFFICIAL', 'rule_replay', 'verified',
                      ?, ?, '2026-07-27', '2026-07-27')""",
            ("c" * 64, "d" * 64),
        )
        connection.execute(
            """INSERT INTO processing_run_products (
                run_product_id, processing_run_id, product_id,
                result_status, result_sha256, created_at
            ) VALUES ('RUNPROD-OFFICIAL', 'RUN-OFFICIAL', ?, 'verified', ?, '2026-07-27')""",
            (registration.product_bag.product_id, "e" * 64),
        )
        connection.execute(
            """INSERT INTO processing_run_inputs (
                run_input_id, processing_run_id, product_id, document_version_id,
                input_sha256, evidence_set_json, created_at
            ) VALUES ('RUNINPUT-OFFICIAL', 'RUN-OFFICIAL', ?, ?, ?, '[]',
                      '2026-07-27')""",
            (
                registration.product_bag.product_id,
                registration.document_version_id,
                "a" * 64,
            ),
        )
        connection.execute(
            """INSERT INTO processing_run_certificates (
                run_certificate_id, processing_run_id, run_product_id, product_id,
                document_version_id, sequence, source_certificate_id,
                certificate_type, page_numbers_json, recognition_status,
                review_status, validity_status, usage_status, created_at
            ) VALUES ('RUNCERT-OFFICIAL', 'RUN-OFFICIAL',
                      'RUNPROD-OFFICIAL', ?, ?, 0, ?, 'business_license',
                      '[1]', 'recognized', 'auto_approved', 'long_term',
                      'usable', '2026-07-27')""",
            (
                registration.product_bag.product_id,
                registration.document_version_id,
                certificate_id,
            ),
        )
        connection.execute(
            """INSERT INTO product_current_result_bindings (
                product_id, processing_run_id, run_product_id,
                rule_version_id, bound_at
            ) VALUES (?, 'RUN-OFFICIAL', 'RUNPROD-OFFICIAL',
                      'RULE-OFFICIAL', '2026-07-27')""",
            (registration.product_bag.product_id,),
        )
        connection.execute(
            """INSERT INTO formal_fields (
                formal_field_id, processing_run_id, run_product_id, product_id,
                certificate_id, field_type, normalized_value, source_candidate_id,
                field_status, rule_version_id, created_at
            ) VALUES ('FORMAL-1', 'RUN-OFFICIAL', 'RUNPROD-OFFICIAL', ?, ?,
                      'company_name', '正式公司名称', ?, 'formal',
                      'RULE-OFFICIAL', '2026-07-27')""",
            (registration.product_bag.product_id, certificate_id, candidate_id),
        )
        connection.execute(
            """INSERT INTO product_issue_records (
                issue_id, product_id, issue_type, issue_status, severity,
                message, rule_version, created_at
            ) VALUES ('ISSUE-WARNING', ?, 'noncritical_field_pending', 'open',
                      'warning', '非关键字段待确认', 'v1', '2026-07-27')""",
            (registration.product_bag.product_id,),
        )
    return registration.product_bag.product_id, certificate_id

def _add_formal_field(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    certificate_id: str,
    field_type: str,
    value: str,
) -> None:
    candidate_id = ledger.add_field_candidate(
        certificate_id,
        field_type=field_type,
        raw_value=value,
        normalized_value=value,
        decision_status="selected",
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO formal_fields (
                formal_field_id, processing_run_id, run_product_id, product_id,
                certificate_id, field_type, normalized_value, source_candidate_id,
                field_status, rule_version_id, created_at
            ) VALUES (?, 'RUN-OFFICIAL', 'RUNPROD-OFFICIAL', ?, ?, ?, ?, ?,
                      'formal', 'RULE-OFFICIAL', '2026-07-27')""",
            (
                f"FORMAL-{candidate_id}",
                product_id,
                certificate_id,
                field_type,
                value,
                candidate_id,
            ),
        )


def _add_bound_official_certificate(
    ledger: UnifiedLedger,
    *,
    product_id: str,
    certificate_type: str,
    sequence: int,
    validity_status: str = "valid",
    usage_status: str = "usable",
    fields: dict[str, str],
) -> str:
    with ledger.connect() as connection:
        document_version_id = str(
            connection.execute(
                """SELECT document_version_id
                   FROM product_document_relations
                   WHERE product_id=? AND relation_type='merged_archive' AND is_active=1""",
                (product_id,),
            ).fetchone()[0]
        )
    certificate_id = ledger.add_certificate_instance(
        document_version_id,
        certificate_type=certificate_type,
        validity_status=validity_status,
        usage_status=usage_status,
    )
    with ledger.connect() as connection:
        connection.execute(
            """INSERT INTO processing_run_certificates (
                run_certificate_id, processing_run_id, run_product_id, product_id,
                document_version_id, sequence, source_certificate_id,
                certificate_type, page_numbers_json, recognition_status,
                review_status, validity_status, usage_status, created_at
            ) VALUES (?, 'RUN-OFFICIAL', 'RUNPROD-OFFICIAL', ?, ?, ?, ?, ?,
                      '[]', 'recognized', 'auto_approved', ?, ?, '2026-07-27')""",
            (
                f"RUNCERT-{sequence}-{certificate_id}",
                product_id,
                document_version_id,
                sequence,
                certificate_id,
                certificate_type,
                validity_status,
                usage_status,
            ),
        )
    for field_type, value in fields.items():
        _add_formal_field(
            ledger,
            product_id=product_id,
            certificate_id=certificate_id,
            field_type=field_type,
            value=value,
        )
    return certificate_id


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_official_resolver_feeds_all_shadow_consumers_from_same_binding(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    product_id, certificate_id = _seed_official_product(paths)
    resolver = OfficialLedgerResolver(paths)

    snapshot = resolver.snapshot()
    monitor_rows = resolver.monitor_rows()
    search_rows = resolver.search_rows("产品A")
    excel_rows = resolver.excel_rows()

    assert snapshot.rule_version_ids == ("RULE-OFFICIAL",)
    assert snapshot.products[0].product_id == product_id
    assert snapshot.products[0].fields == {"company_name": "正式公司名称"}
    assert snapshot.products[0].certificates[0].certificate_id == certificate_id
    assert {row.product_id for row in monitor_rows} == {product_id}
    assert {row.product_id for row in search_rows} == {product_id}
    assert {row.product_id for row in excel_rows} == {product_id}
    assert resolver.blocked_product_ids() == set()


def test_official_resolver_does_not_leak_unbound_reprocessing_results(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    product_id, bound_certificate_id = _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        document_version_id = connection.execute(
            "SELECT document_version_id FROM certificate_instances WHERE certificate_id=?",
            (bound_certificate_id,),
        ).fetchone()[0]
    unbound_certificate_id = ledger.add_certificate_instance(
        document_version_id,
        certificate_type="food_production_license",
    )
    ledger.link_certificate_to_product_slot(
        product_id,
        slot_type="food_production_license",
        certificate_id=unbound_certificate_id,
        is_current=True,
    )

    snapshot = OfficialLedgerResolver(paths).snapshot()

    assert [item.certificate_id for item in snapshot.products[0].certificates] == [
        bound_certificate_id
    ]


def test_official_resolver_keeps_bound_certificate_identity_and_status_snapshot(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    _product_id, bound_certificate_id = _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        connection.execute(
            """UPDATE certificate_instances
            SET certificate_type='food_production_license',
                validity_status='expired', usage_status='blocked',
                review_status='pending_review'
            WHERE certificate_id=?""",
            (bound_certificate_id,),
        )

    certificate = OfficialLedgerResolver(paths).snapshot().products[0].certificates[0]

    assert certificate.certificate_id == bound_certificate_id
    assert certificate.certificate_type == "business_license"
    assert certificate.validity_status == "long_term"
    assert certificate.usage_status == "usable"


def test_official_excel_contains_product_and_certificate_sheets(tmp_path: Path) -> None:
    paths = ProjectPaths(tmp_path / "project")
    _seed_official_product(paths)

    export = create_official_ledger_excel(paths, OfficialLedgerResolver(paths))
    workbook = load_workbook(export.path, read_only=True)

    assert workbook.sheetnames == ["产品台账", "证件明细", "异常与待确认"]
    assert "生产类别" in [cell.value for cell in workbook["产品台账"][1]]
    assert "许可范围" in [cell.value for cell in workbook["产品台账"][1]]
    assert "生产类别" in [cell.value for cell in workbook["证件明细"][1]]
    assert "许可范围" in [cell.value for cell in workbook["证件明细"][1]]
    assert export.product_count == 1
    assert export.certificate_count == 1


def test_official_monitor_and_excel_share_certificate_specific_product_summary(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    product_id, _business_certificate_id = _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    _add_bound_official_certificate(
        ledger,
        product_id=product_id,
        certificate_type="food_production_license",
        sequence=1,
        fields={
            "company_name": "食品证上的其他主体",
            "expiry_date": "2027-12-31",
            "production_category": "糕点",
            "licensed_scope": "糕点生产",
        },
    )
    _add_bound_official_certificate(
        ledger,
        product_id=product_id,
        certificate_type="inspection_report",
        sequence=2,
        fields={
            "company_name": "检测单位甲",
            "key_date": "2026-06-30",
        },
    )

    record = official_monitor_records(paths)[0]
    export = create_official_ledger_excel(paths, OfficialLedgerResolver(paths))
    workbook = load_workbook(export.path, read_only=True)
    sheet = workbook["产品台账"]
    values = dict(zip((cell.value for cell in sheet[1]), (cell.value for cell in sheet[2])))

    assert record.certificate_type == "产品档案袋"
    assert record.business_company_name == "正式公司名称"
    assert record.business_license_status == "normal"
    assert record.food_license_expiry_date == "2027-12-31"
    assert record.food_license_status == "normal"
    assert record.production_category == "糕点"
    assert record.licensed_scope == "糕点生产"
    assert record.report_company_name == "检测单位甲"
    assert record.report_date == "2026-06-30"
    assert record.report_status == "normal"
    assert record.expiry_date == record.food_license_expiry_date
    assert record.key_date == record.report_date
    assert values["营业执照公司名称"] == record.business_company_name
    assert values["食品证到期日"] == record.food_license_expiry_date
    assert values["生产类别"] == record.production_category
    assert values["许可范围"] == record.licensed_scope
    assert values["检测报告单位名称"] == record.report_company_name
    assert values["检测报告日期"] == record.report_date


def test_formal_data_source_defaults_to_legacy_until_explicit_shadow_switch(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()

    assert load_formal_data_source_mode(paths) == "legacy_0_1_18"
    save_formal_data_source_mode(paths, "shadow_official")
    assert load_formal_data_source_mode(paths) == "shadow_official"


@pytest.mark.anyio
async def test_auto_official_mode_routes_monitor_search_isolation_and_excel_to_official_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    product_id, _certificate_id = _seed_official_product(paths)
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        monitor_response = await client.get("/api/monitor/records")
        status_response = await client.get("/api/monitor/status")
        search_response = await client.post(
            "/api/catalog/search",
            json={"source_type": "merged", "queries": ["产品A"]},
        )
        query_snapshot_id = monitor_response.json()["query_snapshot_id"]
        excel_response = await client.post(
            "/api/monitor/export-ledger",
            json={
                "repository_scope": "local",
                "query_snapshot_id": query_snapshot_id,
            },
        )

    assert monitor_response.status_code == 200
    assert query_snapshot_id
    monitor_item = monitor_response.json()["items"][0]
    assert monitor_item["product_id"] == product_id
    assert monitor_item["rule_code"] == "RULE-OFFICIAL"
    assert status_response.json()["merged_document_count"] == 1
    assert status_response.json()["normal_count"] == 1

    assert search_response.status_code == 200
    candidate = search_response.json()["results"][0]["candidates"][0]
    assert candidate["document_id"] == product_id
    assert candidate["selectable"] is True

    decisions = evaluate_qualification_paths(
        paths,
        [paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"],
    )
    assert decisions[0].selectable is True
    unknown = paths.completed_archives / "合并完成" / "批次A" / "未入账.pdf"
    unknown.write_bytes(b"%PDF-1.4\n%%EOF\n")
    assert evaluate_qualification_paths(paths, [unknown])[0].selectable is False

    assert excel_response.status_code == 200
    workbook = load_workbook(
        filename=__import__("io").BytesIO(excel_response.content),
        read_only=True,
    )
    assert workbook.sheetnames == ["产品台账", "证件明细", "异常与待确认"]


@pytest.mark.anyio
async def test_shadow_official_detail_keeps_snapshot_view_when_live_result_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    _product_id, certificate_id = _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        records_response = await client.get("/api/monitor/records")
        snapshot_id = records_response.json()["query_snapshot_id"]
        record_id = records_response.json()["items"][0]["record_id"]

        with ledger.connect() as connection:
            connection.execute(
                """UPDATE formal_fields
                SET normalized_value='变更后的正式公司名称'
                WHERE certificate_id=? AND field_type='company_name'""",
                (certificate_id,),
            )

        frozen_detail = await client.get(
            f"/api/monitor/records/{record_id}",
            params={"query_snapshot_id": snapshot_id},
        )
        latest_detail = await client.get(f"/api/monitor/records/{record_id}")

    assert frozen_detail.status_code == 200
    assert latest_detail.status_code == 200
    assert frozen_detail.json()["latest"] is False
    assert latest_detail.json()["latest"] is True
    assert frozen_detail.json()["record"]["business_company_name"] == "正式公司名称"
    assert latest_detail.json()["record"]["business_company_name"] == "变更后的正式公司名称"


def test_shadow_refresh_uses_incremental_archive_service_not_legacy_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    save_formal_data_source_mode(paths, "shadow_official")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    calls: list[Path] = []

    class ImmediateThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    probe_path = project_root / "probe.pdf"
    marker_pages = [SimpleNamespace(page_number=1, text="0.1.19新规则")]
    monkeypatch.setattr(
        monitor_api,
        "extract_product_bag_pages",
        lambda path, *, ledger, **_kwargs: marker_pages if path == probe_path else [],
    )

    def process_incremental(selected_paths, **kwargs):
        calls.append(selected_paths.root)
        assert kwargs["page_text_provider"].extractor(probe_path) == marker_pages
        return IncrementalBatchResult(0, 0, 0, 0, 0, 0, ())

    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_api, "Thread", ImmediateThread)
    monkeypatch.setattr(
        monitor_api,
        "process_incremental_archive_changes",
        process_incremental,
    )
    monkeypatch.setattr(
        monitor_api,
        "refresh_monitor_index_incremental",
        lambda *_args, **_kwargs: pytest.fail("影子模式不能调用旧增量刷新"),
    )

    response = monitor_api.monitor_refresh()

    assert calls == [project_root]
    assert status_service.get(response.task_id).state == "ready"


def test_legacy_refresh_passes_new_product_bag_extractor_to_incremental_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    probe_path = project_root / "probe.pdf"
    probe_path.write_bytes(b"pdf")
    marker_pages = [SimpleNamespace(page_number=1, text="0.1.19新规则")]
    legacy_record = SimpleNamespace(record_id=7, file_path=str(probe_path))
    formal_paths: list[Path] = []

    class ImmediateThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    def refresh(_paths, _task_id, *, extractor, **_kwargs):
        assert extractor(probe_path) == marker_pages
        return SimpleNamespace(
            changed_file_paths=(str(probe_path.resolve()),),
            changed_count=1,
            cache_hits=0,
            snapshot=SimpleNamespace(merged_documents=(legacy_record,), unresolved_paths=()),
        )

    def process(_paths, **kwargs):
        formal_paths.extend(kwargs["archive_paths"])
        assert kwargs["force_reprocess"] is True
        assert kwargs["page_text_provider"].extractor(probe_path) == marker_pages
        return IncrementalBatchResult(1, 1, 0, 1, 0, 0, ())

    class FakeRepository:
        def list_merged_documents(self):
            return [legacy_record]

        def list_records(self, record_ids):
            return [legacy_record] if 7 in record_ids else []

    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_api, "Thread", ImmediateThread)
    monkeypatch.setattr(
        monitor_api,
        "extract_product_bag_pages",
        lambda path, *, ledger, **_kwargs: marker_pages if path == probe_path else [],
    )
    monkeypatch.setattr(monitor_api, "refresh_monitor_index_incremental", refresh)
    monkeypatch.setattr(monitor_api, "_repository", lambda *_args, **_kwargs: FakeRepository())
    monkeypatch.setattr(
        monitor_api,
        "rescan_monitor_records",
        lambda *_args, **_kwargs: SimpleNamespace(
            total=1,
            auto_confirmed=1,
            still_pending=0,
            failed=0,
            skipped=0,
            remaining=0,
            cancelled=False,
        ),
    )
    monkeypatch.setattr(monitor_api, "process_incremental_archive_changes", process)
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_scan", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_finish", lambda *_args: [])

    response = monitor_api.monitor_refresh()

    assert status_service.get(response.task_id).state == "ready"
    assert formal_paths == [probe_path]


def test_legacy_selected_and_pending_rescans_both_write_new_product_bag_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    record = SimpleNamespace(
        record_id=5,
        file_path=str(pdf_path),
        file_name=pdf_path.name,
        display_name="产品A",
    )
    marker_pages = [SimpleNamespace(page_number=1, text="0.1.19新规则")]
    formal_calls: list[tuple[str, list[Path]]] = []

    class FakeRepository:
        def list_records(self, record_ids):
            return [record] if 5 in record_ids else []

        def list_pending_records(self, record_ids=None):
            return [record]

    class ImmediateThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    def rescan(_paths, _task_id, *, record_ids, **_kwargs):
        assert record_ids == [5]
        return SimpleNamespace(
            total=1,
            auto_confirmed=1,
            still_pending=0,
            failed=0,
            skipped=0,
            remaining=0,
            cancelled=False,
        )

    def process(_paths, **kwargs):
        formal_calls.append((kwargs["operator"], kwargs["archive_paths"]))
        assert kwargs["force_reprocess"] is True
        assert kwargs["page_text_provider"].extractor(pdf_path) == marker_pages
        return IncrementalBatchResult(1, 1, 0, 1, 0, 0, ())

    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_api, "_repository", lambda *_args, **_kwargs: FakeRepository())
    monkeypatch.setattr(monitor_api, "rescan_monitor_records", rescan)
    monkeypatch.setattr(monitor_api, "process_incremental_archive_changes", process)
    monkeypatch.setattr(
        monitor_api,
        "extract_product_bag_pages",
        lambda path, *, ledger, **_kwargs: marker_pages if path == pdf_path else [],
    )
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_scan", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_finish", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "Thread", ImmediateThread)

    selected = monitor_api.monitor_rescan_selected(
        monitor_api.MonitorRetryRequest(record_ids=[5])
    )
    pending = monitor_api.monitor_rescan_pending(monitor_api.MonitorRetryRequest())

    assert status_service.get(selected.task_id).state == "ready"
    assert status_service.get(pending.task_id).state == "ready"
    assert formal_calls == [
        ("按最新规则重新扫描", [pdf_path]),
        ("重新扫描待确认", [pdf_path]),
    ]


def test_legacy_refresh_stays_cancelled_and_does_not_write_product_bag_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = project_root / "probe.pdf"
    pdf_path.write_bytes(b"pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    record = SimpleNamespace(record_id=7, file_path=str(pdf_path))

    class FakeRepository:
        def list_merged_documents(self):
            return [record]

        def list_records(self, record_ids):
            return [record]

    class ImmediateThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_api, "Thread", ImmediateThread)
    monkeypatch.setattr(monitor_api, "_repository", lambda *_args, **_kwargs: FakeRepository())
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_scan", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_finish", lambda *_args: [])
    monkeypatch.setattr(
        monitor_api,
        "refresh_monitor_index_incremental",
        lambda *_args, **_kwargs: SimpleNamespace(
            changed_file_paths=(str(pdf_path.resolve()),),
            changed_count=1,
            cache_hits=0,
            snapshot=SimpleNamespace(merged_documents=(record,), unresolved_paths=()),
        ),
    )
    monkeypatch.setattr(
        monitor_api,
        "rescan_monitor_records",
        lambda *_args, **_kwargs: SimpleNamespace(
            total=1,
            auto_confirmed=0,
            still_pending=0,
            failed=0,
            skipped=0,
            remaining=1,
            cancelled=True,
        ),
    )
    monkeypatch.setattr(
        monitor_api,
        "process_incremental_archive_changes",
        lambda *_args, **_kwargs: pytest.fail("停止后不得继续写产品档案袋"),
    )

    response = monitor_api.monitor_refresh()

    task = status_service.get(response.task_id)
    assert task.state == "cancelled"
    assert task.running is False


def test_shadow_rescan_selected_maps_official_record_to_new_candidate_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import monitor as monitor_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    pdf_path = paths.completed_archives / "合并完成" / "批次A" / "产品A.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"pdf")
    save_formal_data_source_mode(paths, "shadow_official")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = MonitorStatusService()
    official = SimpleNamespace(
        record_id=99,
        file_path=str(pdf_path),
        file_name=pdf_path.name,
        display_name="产品A",
        status="pending",
    )
    legacy = SimpleNamespace(
        record_id=5,
        file_path=str(pdf_path),
        file_name=pdf_path.name,
        display_name="产品A",
    )

    class FakeRepository:
        def list_merged_documents(self):
            return [legacy]

        def list_records(self, record_ids):
            return [legacy] if 5 in record_ids else []

    class ImmediateThread:
        def __init__(self, *, target, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    rescanned_ids: list[int] = []
    formal_paths: list[Path] = []

    def rescan(_paths, _task_id, *, record_ids, **_kwargs):
        rescanned_ids.extend(record_ids)
        return SimpleNamespace(
            total=1,
            auto_confirmed=1,
            still_pending=0,
            failed=0,
            skipped=0,
            remaining=0,
            cancelled=False,
        )

    marker_pages = [SimpleNamespace(page_number=1, text="0.1.19新规则")]

    def process(_paths, **kwargs):
        formal_paths.extend(kwargs["archive_paths"])
        assert kwargs["force_reprocess"] is True
        assert kwargs["page_text_provider"].extractor(pdf_path) == marker_pages
        return IncrementalBatchResult(1, 1, 0, 1, 0, 0, ())

    monkeypatch.setattr(monitor_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(monitor_api, "monitor_status_service", status_service)
    monkeypatch.setattr(monitor_api, "official_monitor_records", lambda _paths: [official])
    monkeypatch.setattr(monitor_api, "_repository", lambda *_args, **_kwargs: FakeRepository())
    monkeypatch.setattr(monitor_api, "rescan_monitor_records", rescan)
    monkeypatch.setattr(monitor_api, "process_incremental_archive_changes", process)
    monkeypatch.setattr(
        monitor_api,
        "extract_product_bag_pages",
        lambda path, *, ledger, **_kwargs: marker_pages if path == pdf_path else [],
    )
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_scan", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "_isolate_expired_before_finish", lambda *_args: [])
    monkeypatch.setattr(monitor_api, "Thread", ImmediateThread)

    response = monitor_api.monitor_rescan_selected(
        monitor_api.MonitorRetryRequest(record_ids=[99])
    )

    assert rescanned_ids == [5]
    assert formal_paths == [pdf_path]
    assert status_service.get(response.task_id).state == "ready"

    rescanned_ids.clear()
    formal_paths.clear()
    pending_response = monitor_api.monitor_rescan_pending(
        monitor_api.MonitorRetryRequest()
    )

    assert rescanned_ids == [5]
    assert formal_paths == [pdf_path]
    assert status_service.get(pending_response.task_id).state == "ready"


def test_official_resolver_filters_mismatched_and_unbound_formal_fields(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    product_id, business_certificate_id = _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    _add_formal_field(
        ledger,
        product_id=product_id,
        certificate_id=business_certificate_id,
        field_type="production_category",
        value="糕点",
    )
    with ledger.connect() as connection:
        document_version_id = str(
            connection.execute(
                "SELECT document_version_id FROM certificate_instances WHERE certificate_id=?",
                (business_certificate_id,),
            ).fetchone()[0]
        )
    unbound_report_id = ledger.add_certificate_instance(
        document_version_id,
        certificate_type="inspection_report",
    )
    _add_formal_field(
        ledger,
        product_id=product_id,
        certificate_id=unbound_report_id,
        field_type="report_number",
        value="REPORT-ORPHAN",
    )

    product = OfficialLedgerResolver(paths).snapshot().products[0]

    assert product.certificates[0].fields == {"company_name": "正式公司名称"}
    assert product.fields == {"company_name": "正式公司名称"}


def test_formal_data_source_auto_selects_complete_official_ledger_without_config(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    _seed_official_product(paths)

    assert load_formal_data_source_mode(paths) == "legacy_0_1_18"
    assert resolve_formal_data_source_mode(paths) == "shadow_official"


def test_formal_data_source_auto_falls_back_when_official_ledger_is_incomplete(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    _seed_official_product(paths)
    ledger = UnifiedLedger(unified_ledger_path(paths))
    with ledger.connect() as connection:
        connection.execute("DELETE FROM product_current_result_bindings")

    assert resolve_formal_data_source_mode(paths) == "legacy_0_1_18"


def test_formal_data_source_respects_explicit_legacy_mode(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    _seed_official_product(paths)
    save_formal_data_source_mode(paths, "legacy_0_1_18")

    assert resolve_formal_data_source_mode(paths) == "legacy_0_1_18"


def test_formal_data_source_accepts_legacy_and_v2_engine_aliases(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()

    save_formal_data_source_mode(paths, "v2")
    config = json.loads(formal_data_source_config_path(paths).read_text(encoding="utf-8"))
    assert config["mode"] == "shadow_official"
    assert config["monitor_engine"] == "v2"
    assert load_formal_data_source_mode(paths) == "shadow_official"

    formal_data_source_config_path(paths).write_text(
        json.dumps(
            {"mode": "legacy", "updated_at": "2026-07-30T12:00:00+08:00"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert load_formal_data_source_mode(paths) == "legacy_0_1_18"
