from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

import app.api.process as process_api
from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.monitor_ingestion_service import (
    list_monitor_ingestion_events,
    monitor_archive_outbox_path,
)
from app.services.stamp_library_service import import_stamp_png


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _resolve_test_seal_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = process_api.resolve_stamp_png

    def resolve(
        paths: ProjectPaths, *, seal_id: str, seal_version_id: str | None = None
    ) -> Path:
        if seal_id in {"SEAL-TEST", "SEAL-NEW"}:
            name = "新检测章.png" if seal_id == "SEAL-NEW" else "测试章.png"
            target = tmp_path / name
            if not target.exists():
                _write_stamp(target)
            return target
        return original(paths, seal_id=seal_id, seal_version_id=seal_version_id)

    monkeypatch.setattr(process_api, "resolve_stamp_png", resolve)


def _write_pdf(path: Path) -> None:
    document = canvas.Canvas(str(path), pagesize=(595.28, 841.89))
    document.setFont("Helvetica", 12)
    for y in range(640, 180, -28):
        document.drawString(72, y, "Qualification document body text " * 3)
    document.showPage()
    document.save()


def _write_stamp(path: Path) -> None:
    image = Image.new("RGBA", (80, 80), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((6, 6, 74, 74), fill=(200, 0, 0, 255))
    image.save(path)


@pytest.mark.anyio
async def test_process_api_runs_source_workflow_in_the_current_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    incoming = tmp_path / "incoming"
    product = incoming / "产品A"
    product.mkdir(parents=True)
    _write_pdf(product / "检测报告.pdf")
    stamp_png = tmp_path / "stamp.png"
    _write_stamp(stamp_png)
    seal = import_stamp_png(ProjectPaths(project_root), stamp_png)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "source",
                "input_dir": str(incoming),
                "seal_id": seal.seal_id,
            },
        )

    assert response.status_code == 200
    assert response.json()["merged_count"] == 1
    assert response.json()["stamped_count"] == 1
    assert response.json()["archive_counts"]["normal"] == 1
    batch_name = response.json()["batch_name"]
    assert batch_name.endswith("_资质整理")
    assert response.json()["merged_archive_dir"].endswith("合并完成\\" + batch_name)
    assert (project_root / "已盖章的" / "产品A.pdf").is_file()


@pytest.mark.anyio
async def test_process_api_rejects_arbitrary_stamp_png_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "stamp_png": str(tmp_path / "outside.png"),
            },
        )

    assert response.status_code == 422


@pytest.mark.anyio
async def test_process_api_requires_initialized_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                    "mode": "merged",
                    "input_dir": str(tmp_path),
                    "seal_id": "SEAL-TEST",
                },
        )

    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "WORKSPACE_NOT_INITIALIZED",
        "message": "尚未完成项目初始化，请先选择项目根目录。",
    }


@pytest.mark.anyio
async def test_process_merge_api_merges_current_workspace_without_stamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    source_pdf = paths.original_documents / "产品A" / "检测报告.pdf"
    source_pdf.parent.mkdir(parents=True)
    _write_pdf(source_pdf)
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/merge")

    assert response.status_code == 200
    payload = response.json()
    assert payload["merged_count"] == 1
    assert payload["failed_count"] == 0
    assert payload["batch_name"].endswith("_资质整理")
    assert payload["next_actions"] == ["archive_merged", "continue_stamping"]
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert not list(paths.stamped_documents.glob("*.pdf"))

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        current_response = await client.get("/api/process/merge-result")

    assert current_response.status_code == 200
    current = current_response.json()
    assert current["available"] is True
    assert current["batch_name"] == payload["batch_name"]
    assert current["merged_count"] == 1
    assert current["archived"] is False


@pytest.mark.anyio
async def test_archive_merged_api_archives_only_current_merged_pdfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    (paths.merged_documents / "产品A.pdf").write_bytes(b"merged A")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    payload = response.json()
    archive_dir = Path(payload["merged_archive_dir"])
    assert payload["merged_count"] == 1
    assert payload["already_archived"] is False
    assert (archive_dir / "产品A.pdf").read_bytes() == b"merged A"
    assert not list((paths.completed_archives / "已盖章的").rglob("*.pdf"))
    assert not list((paths.completed_archives / "报告清单").rglob("*"))


@pytest.mark.anyio
async def test_archive_merged_api_enqueues_monitor_registration_after_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.merged_documents / "产品A.pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    assert response.json()["warnings"] == []
    assert monitor_archive_outbox_path(paths).is_file()
    assert list_monitor_ingestion_events(paths) == []


@pytest.mark.anyio
async def test_archive_merged_api_preserves_archive_when_monitor_enqueue_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.merged_documents / "产品A.pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        process_api,
        "_update_monitor_with_warning",
        lambda *args, **kwargs: ["归档已完成，但监控登记待补偿：队列文件暂时不可写"],
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    payload = response.json()
    assert payload["warnings"] == ["归档已完成，但监控登记待补偿：队列文件暂时不可写"]
    archive_dir = Path(payload["merged_archive_dir"])
    assert (archive_dir / "产品A.pdf").is_file()


@pytest.mark.anyio
async def test_archive_merged_releases_processing_lock_before_monitor_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths
    from app.services.process_status_service import ProcessStatusService

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.merged_documents / "产品A.pdf")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = ProcessStatusService()
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "process_status_service", status_service)

    def assert_lock_released(*args: object, **kwargs: object) -> list[str]:
        assert status_service.snapshot().running is False
        return []

    monkeypatch.setattr(process_api, "_update_monitor_with_warning", assert_lock_released)
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    assert status_service.snapshot().stage == "完成"


@pytest.mark.anyio
async def test_archive_merged_unexpected_exception_releases_processing_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.process_status_service import ProcessStatusService

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = ProcessStatusService()
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "process_status_service", status_service)
    monkeypatch.setattr(
        process_api,
        "archive_current_merged_outputs",
        lambda paths: (_ for _ in ()).throw(TypeError("unexpected archive failure")),
    )
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")
        status_response = await client.get("/api/process/status")

    assert response.status_code == 500
    assert status_response.status_code == 200
    assert status_response.json()["running"] is False
    assert status_response.json()["stage"] == "失败"
    assert "unexpected archive failure" in status_response.json()["message"]


@pytest.mark.anyio
async def test_process_status_api_returns_current_runtime_state() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/process/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["running"] is False
    assert payload["operation"] in {"idle", "merge", "archive_merged", "run"}


@pytest.mark.anyio
async def test_process_merge_api_reports_failed_product_and_keeps_merge_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    good_product = paths.original_documents / "产品A"
    bad_product = paths.original_documents / "产品B"
    good_product.mkdir(parents=True)
    bad_product.mkdir()
    _write_pdf(good_product / "检测报告.pdf")
    (bad_product / "损坏.pdf").write_bytes(b"not a PDF")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/merge")
        status_response = await client.get("/api/process/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["merged_count"] == 1
    assert payload["failed_count"] == 1
    assert payload["issues"][0]["product"] == "产品B"
    assert "损坏.pdf" in payload["issues"][0]["path"]
    assert payload["next_actions"] == ["archive_merged", "continue_stamping", "retry_failed_merge"]
    assert status_response.json()["running"] is False
    assert status_response.json()["stage"] == "完成"
    assert "部分完成" in status_response.json()["message"]
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert not (paths.merged_documents / "产品B.pdf").exists()
    assert not list(paths.stamped_documents.glob("*.pdf"))


@pytest.mark.anyio
async def test_retry_failed_merge_api_reprocesses_only_failed_products(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    good_product = paths.original_documents / "产品A"
    bad_product = paths.original_documents / "产品B"
    good_product.mkdir(parents=True)
    bad_product.mkdir()
    _write_pdf(good_product / "检测报告.pdf")
    damaged = bad_product / "损坏.pdf"
    damaged.write_bytes(b"not a PDF")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        first = await client.post("/api/process/merge")
        damaged.unlink()
        _write_pdf(bad_product / "修复后.pdf")
        retried = await client.post("/api/process/merge/retry-failed")

    assert first.status_code == 200
    assert retried.status_code == 200
    payload = retried.json()
    assert payload["merged_count"] == 2
    assert payload["failed_count"] == 0
    assert payload["issues"] == []
    assert (paths.merged_documents / "产品A.pdf").is_file()
    assert (paths.merged_documents / "产品B.pdf").is_file()


@pytest.mark.anyio
async def test_process_api_passes_adjustable_stamp_width_to_processing_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    captured: dict[str, float] = {}

    def fake_process(
        paths: object,
        input_dir: Path,
        stamp_png: Path,
        *,
        mode: object,
        stamp_width_mm: float,
        on_progress: object,
    ) -> SimpleNamespace:
        captured["stamp_width_mm"] = stamp_width_mm
        return SimpleNamespace(
            mode=mode,
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260714_203045_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        )

    monkeypatch.setattr(process_api, "process_qualifications", fake_process)
    monkeypatch.setattr(process_api, "_update_monitor_with_warning", lambda *a, **k: [])
    monkeypatch.setattr(process_api, "_sync_archives_with_warning", lambda *a, **k: [])
    monkeypatch.setattr(
        process_api, "_create_delivery_excel_with_warning", lambda *a, **k: []
    )
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-TEST",
                "stamp_width_mm": 68.5,
            },
        )

    assert response.status_code == 200
    assert captured["stamp_width_mm"] == 68.5


@pytest.mark.anyio
async def test_process_run_updates_ledger_then_syncs_before_creating_delivery_excel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    calls: list[str] = []
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "assert_process_input_usable", lambda *args: None)

    def fake_process(*args: object, **kwargs: object) -> SimpleNamespace:
        calls.append("process")
        return SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260724_120000_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        )

    def fake_update_monitor(*args: object, **kwargs: object) -> list[str]:
        calls.append("update-ledger")
        return []

    def fake_create_excel(*args: object, **kwargs: object) -> list[str]:
        calls.append("create-excel")
        return []

    def fake_sync(*args: object, **kwargs: object) -> list[str]:
        calls.append("sync")
        return []

    monkeypatch.setattr(process_api, "process_qualifications", fake_process)
    monkeypatch.setattr(process_api, "_update_monitor_with_warning", fake_update_monitor)
    monkeypatch.setattr(
        process_api, "_create_delivery_excel_with_warning", fake_create_excel
    )
    monkeypatch.setattr(process_api, "_sync_archives_with_warning", fake_sync)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-TEST",
            },
        )

    assert response.status_code == 200
    assert calls == ["process", "update-ledger", "sync", "create-excel"]


@pytest.mark.anyio
async def test_delivery_restamp_run_writes_back_batch_without_old_excel_or_monitor_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    calls: list[str] = []
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "assert_process_input_usable", lambda *args: None)
    monkeypatch.setattr(
        process_api,
        "process_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=2,
            stamped_count=1,
            failed_count=1,
            batch_name="20260724_订单换章",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-root",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1, "manual": 1},
            delivery_batch_id="DELIVERY-1",
            failed_files={"产品B.pdf": "盖章失败"},
        ),
    )

    def complete(*args: object, **kwargs: object) -> list[str]:
        calls.append("complete-delivery")
        assert kwargs["delivery_batch_id"] == "DELIVERY-1"
        assert kwargs["failed_files"] == {"产品B.pdf": "盖章失败"}
        return []

    monkeypatch.setattr(process_api, "_complete_delivery_restamp_with_warning", complete)
    monkeypatch.setattr(
        process_api,
        "_update_monitor_with_warning",
        lambda *a, **k: pytest.fail("交付换章不应运行旧监控批次更新"),
    )
    monkeypatch.setattr(
        process_api,
        "_create_delivery_excel_with_warning",
        lambda *a, **k: pytest.fail("交付换章不应生成旧版批次Excel"),
    )
    monkeypatch.setattr(
        process_api,
        "_sync_archives_with_warning",
        lambda *a, **k: calls.append("sync-stamped") or [],
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-TEST",
            },
        )

    assert response.status_code == 200
    assert response.json()["delivery_batch_id"] == "DELIVERY-1"
    assert calls == ["complete-delivery", "sync-stamped"]


@pytest.mark.anyio
async def test_process_run_still_creates_local_delivery_excel_when_remote_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    calls: list[str] = []
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "assert_process_input_usable", lambda *args: None)
    monkeypatch.setattr(
        process_api,
        "process_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260724_120000_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        ),
    )
    monkeypatch.setattr(process_api, "_update_monitor_with_warning", lambda *a, **k: [])

    def fake_sync(*args: object, **kwargs: object) -> list[str]:
        calls.append("sync")
        return ["资料库暂时离线，已进入待重试队列。"]

    def fake_create_excel(*args: object, **kwargs: object) -> list[str]:
        calls.append("create-excel")
        return []

    monkeypatch.setattr(process_api, "_sync_archives_with_warning", fake_sync)
    monkeypatch.setattr(
        process_api, "_create_delivery_excel_with_warning", fake_create_excel
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-TEST",
            },
        )

    assert response.status_code == 200
    assert calls == ["sync", "create-excel"]
    assert response.json()["warnings"] == ["资料库暂时离线，已进入待重试队列。"]


@pytest.mark.anyio
async def test_retry_failed_status_reports_pending_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(
        process_api,
        "load_pending_stamp_retry",
        lambda paths: SimpleNamespace(
            stamp_name="广供检测章",
            stamp_width_mm=65,
            failures=(
                SimpleNamespace(
                    file_name="产品B.pdf",
                    error="未识别到可安全盖章的正文区域。",
                    retry_count=1,
                    first_failed_at="2026-07-18T20:10:00",
                    last_failed_at="2026-07-18T20:20:00",
                ),
            ),
        ),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/process/retry-failed/status")

    assert response.status_code == 200
    assert response.json() == {
        "pending": True,
        "failure_count": 1,
        "stamp_name": "广供检测章",
        "stamp_width_mm": 65.0,
        "files": ["产品B.pdf"],
        "failures": [
            {
                "file_name": "产品B.pdf",
                "error": "未识别到可安全盖章的正文区域。",
                "product_name": "产品B",
                "status": "failed",
                "retry_count": 1,
                "first_failed_at": "2026-07-18T20:10:00",
                "last_failed_at": "2026-07-18T20:20:00",
            }
        ],
    }


@pytest.mark.anyio
async def test_retry_failed_api_runs_only_pending_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)

    def fake_retry(paths: object, *, on_progress: object) -> SimpleNamespace:
        return SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260714_220000_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        )

    monkeypatch.setattr(process_api, "retry_failed_qualifications", fake_retry)
    monkeypatch.setattr(process_api, "_update_monitor_with_warning", lambda *a, **k: [])
    monkeypatch.setattr(process_api, "_sync_archives_with_warning", lambda *a, **k: [])
    monkeypatch.setattr(
        process_api, "_create_delivery_excel_with_warning", lambda *a, **k: []
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/retry-failed")
        status_response = await client.get("/api/process/status")

    assert response.status_code == 200
    assert response.json()["stamped_count"] == 1
    assert response.json()["failed_count"] == 0
    assert status_response.json()["operation"] == "retry_failed"
    assert status_response.json()["percent"] == 100


@pytest.mark.anyio
async def test_process_run_releases_lock_before_monitor_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.process_status_service import ProcessStatusService

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = ProcessStatusService()
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "process_status_service", status_service)
    monkeypatch.setattr(process_api, "assert_process_input_usable", lambda *args: None)
    monkeypatch.setattr(
        process_api,
        "process_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260721_120000_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        ),
    )

    def assert_lock_released(*args: object, **kwargs: object) -> list[str]:
        assert status_service.snapshot().running is False
        return []

    monkeypatch.setattr(process_api, "_update_monitor_with_warning", assert_lock_released)
    monkeypatch.setattr(process_api, "_sync_archives_with_warning", assert_lock_released)
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-TEST",
            },
        )

    assert response.status_code == 200
    assert status_service.snapshot().stage == "完成"


@pytest.mark.anyio
async def test_retry_failed_releases_lock_before_monitor_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.process_status_service import ProcessStatusService

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    status_service = ProcessStatusService()
    pending = SimpleNamespace(stamp_name="广供检测章", failures=())
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "process_status_service", status_service)
    monkeypatch.setattr(process_api, "load_pending_stamp_retry", lambda paths: pending)
    monkeypatch.setattr(
        process_api,
        "retry_failed_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name="20260721_130000_资质整理",
            report_path=tmp_path / "report.csv",
            archive_dir=tmp_path / "stamped-archive",
            merged_archive_dir=tmp_path / "merged-archive",
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        ),
    )

    def assert_lock_released(*args: object, **kwargs: object) -> list[str]:
        assert status_service.snapshot().running is False
        return []

    monkeypatch.setattr(process_api, "_update_monitor_with_warning", assert_lock_released)
    monkeypatch.setattr(process_api, "_sync_archives_with_warning", assert_lock_released)
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/retry-failed")

    assert response.status_code == 200
    assert status_service.snapshot().stage == "完成"


def _connected_lan_repository_payload(lan_root: Path) -> dict:
    return {
        "schema_version": 1,
        "config_version": 1,
        "mode": "connected",
        "lan": {
            "enabled": True,
            "display_name": "局域网资料库",
            "archive_root": str(lan_root),
        },
        "wecom": {"enabled": False, "display_name": "企业微信微盘"},
        "default_upload_targets": ["lan"],
        "default_read_scope": "lan",
        "sync_policy": {"mode": "auto", "retry_failed": True},
    }


@pytest.mark.anyio
async def test_archive_merged_api_syncs_new_archive_to_connected_lan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths
    from app.services.repository_config_store import save_repository_config
    from app.services.sync_state_service import SyncStatus, load_sync_tasks

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.merged_documents / "产品A.pdf")
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    save_repository_config(paths, _connected_lan_repository_payload(lan_root))
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    payload = response.json()
    assert payload["warnings"] == []
    remote_pdf = lan_root / "合并完成" / payload["batch_name"] / "产品A.pdf"
    assert remote_pdf.is_file()
    assert {task.status for task in load_sync_tasks(paths).values()} == {SyncStatus.UPLOADED}


@pytest.mark.anyio
async def test_archive_merged_api_keeps_local_archive_when_lan_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths
    from app.services.repository_config_store import save_repository_config
    from app.services.sync_state_service import SyncStatus, load_sync_tasks

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.merged_documents / "产品A.pdf")
    lan_root = tmp_path / "offline-lan"
    save_repository_config(paths, _connected_lan_repository_payload(lan_root))
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/archive-merged")

    assert response.status_code == 200
    payload = response.json()
    assert "本地归档已完成" in payload["warnings"][-1]
    assert "待重试队列" in payload["warnings"][-1]
    assert (Path(payload["merged_archive_dir"]) / "产品A.pdf").is_file()
    assert {task.status for task in load_sync_tasks(paths).values()} == {SyncStatus.FAILED}


@pytest.mark.anyio
async def test_process_run_from_historical_merged_archive_syncs_only_new_stamp_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths
    from app.services.repository_config_store import save_repository_config
    from app.services.sync_state_service import ArchiveKind, load_sync_tasks

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    save_repository_config(paths, _connected_lan_repository_payload(lan_root))
    historical = paths.completed_archives / "合并完成" / "20260701_历史批次"
    historical.mkdir(parents=True)
    (historical / "产品A.pdf").write_bytes(b"historical merged")
    batch_name = "20260720_120000_资质整理"
    stamped = paths.completed_archives / "已盖章的" / "新检测章" / batch_name
    stamped.mkdir(parents=True)
    (stamped / "产品A.pdf").write_bytes(b"new stamped")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    monkeypatch.setattr(process_api, "assert_process_input_usable", lambda *args: None)
    monkeypatch.setattr(
        process_api,
        "process_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name=batch_name,
            report_path=tmp_path / "report.csv",
            archive_dir=stamped,
            merged_archive_dir=historical,
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        ),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(tmp_path),
                "seal_id": "SEAL-NEW",
            },
        )

    assert response.status_code == 200
    tasks = tuple(load_sync_tasks(paths).values())
    assert len(tasks) == 1
    assert tasks[0].archive_kind is ArchiveKind.STAMPED
    assert (lan_root / "已盖章的" / "新检测章" / batch_name / "产品A.pdf").is_file()
    assert not (lan_root / "合并完成" / "20260701_历史批次").exists()


@pytest.mark.anyio
async def test_retry_failed_api_syncs_only_new_stamp_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.paths import ProjectPaths
    from app.services.repository_config_store import save_repository_config
    from app.services.sync_state_service import ArchiveKind, load_sync_tasks

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    lan_root = tmp_path / "lan"
    lan_root.mkdir()
    save_repository_config(paths, _connected_lan_repository_payload(lan_root))
    historical = paths.completed_archives / "合并完成" / "20260701_历史批次"
    historical.mkdir(parents=True)
    (historical / "产品A.pdf").write_bytes(b"historical merged")
    batch_name = "20260720_130000_资质整理"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / batch_name
    stamped.mkdir(parents=True)
    (stamped / "产品A.pdf").write_bytes(b"retried stamped")
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    pending = SimpleNamespace(stamp_name="广供检测章", failures=())
    monkeypatch.setattr(process_api, "load_pending_stamp_retry", lambda paths: pending)
    monkeypatch.setattr(
        process_api,
        "retry_failed_qualifications",
        lambda *args, **kwargs: SimpleNamespace(
            mode="merged",
            merged_count=1,
            stamped_count=1,
            failed_count=0,
            batch_name=batch_name,
            report_path=tmp_path / "report.csv",
            archive_dir=stamped,
            merged_archive_dir=historical,
            report_archive_dir=tmp_path / "report-archive",
            archive_counts={"normal": 1},
        ),
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/process/retry-failed")

    assert response.status_code == 200
    tasks = tuple(load_sync_tasks(paths).values())
    assert len(tasks) == 1
    assert tasks[0].archive_kind is ArchiveKind.STAMPED
    assert (lan_root / "已盖章的" / "广供检测章" / batch_name / "产品A.pdf").is_file()
    assert not (lan_root / "合并完成" / "20260701_历史批次").exists()
