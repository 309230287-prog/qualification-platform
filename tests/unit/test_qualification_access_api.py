from pathlib import Path

import anyio
import httpx
import pytest
from PIL import Image
from reportlab.pdfgen import canvas

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app
from app.services.monitor_index_service import (
    MonitorMergedDocument,
    MonitorSnapshot,
    MonitorStampedLink,
    monitor_database_path,
)
from app.services.monitor_repository import MonitorRepository
from app.services.stamp_library_service import import_stamp_png


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_pdf(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 780, path.stem)
    pdf.showPage()
    pdf.save()


def _prepare_expired_archive(paths: ProjectPaths) -> tuple[Path, Path]:
    merged = paths.completed_archives / "合并完成" / "批次A" / "842白芷.pdf"
    stamped = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / merged.name
    _write_pdf(merged)
    _write_pdf(stamped)
    MonitorRepository(monitor_database_path(paths)).replace_snapshot(
        MonitorSnapshot(
            merged_documents=[
                MonitorMergedDocument(
                    batch_name="批次A",
                    file_name=merged.name,
                    display_name=merged.stem,
                    normalized_name=merged.stem,
                    product_code=None,
                    file_path=str(merged.resolve()),
                    certificate_type="检测报告",
                    key_date="2025-01-01",
                    expiry_date="2026-01-01",
                    status="expired",
                    days_until_expiry=-1,
                    rule_code="TEST_REPORT_ONE_YEAR",
                    evidence_page=1,
                    evidence_label="签发日期",
                    evidence_text="签发日期 2025-01-01",
                    evidence_source="text",
                )
            ],
            stamped_links=[
                MonitorStampedLink(
                    merged_file_path=str(merged.resolve()),
                    stamp_name="广供检测章",
                    batch_name="批次A",
                    file_path=str(stamped.resolve()),
                )
            ],
        )
    )
    return merged, stamped


async def _build_catalog(client: httpx.AsyncClient) -> None:
    start = await client.post("/api/catalog/rebuild")
    task_id = start.json()["task_id"]
    for _ in range(120):
        response = await client.get(f"/api/catalog/tasks/{task_id}")
        if not response.json()["running"]:
            return
        await anyio.sleep(0.02)
    pytest.fail("资质库索引任务未完成。")


@pytest.mark.anyio
async def test_search_disables_expired_result_and_export_rejects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    _prepare_expired_archive(paths)
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _build_catalog(client)
        search = await client.post(
            "/api/catalog/search",
            json={"source_type": "merged", "queries": ["白芷"]},
        )
        candidate = search.json()["results"][0]["candidates"][0]
        export = await client.post(
            "/api/catalog/export",
            json={"document_ids": [candidate["document_id"]]},
        )

    assert candidate["selectable"] is False
    assert candidate["status"] == "expired"
    # 过期不自动隔离：isolation 保持 active（搜索仍可见）
    assert candidate["isolation_state"] == "active"
    assert export.status_code == 409
    assert export.json()["error"]["code"] == "QUALIFICATION_ISOLATED"


@pytest.mark.anyio
async def test_archive_import_rejects_expired_merged_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import workspace as workspace_api

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, _ = _prepare_expired_archive(paths)
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(workspace_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/workspace/import/merged-files",
            json={"file_paths": [str(merged)]},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUALIFICATION_ISOLATED"


@pytest.mark.anyio
async def test_process_run_rejects_direct_expired_archive_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import process as process_api

    paths = ProjectPaths(tmp_path / "project")
    paths.initialize()
    merged, _ = _prepare_expired_archive(paths)
    stamp = tmp_path / "stamp.png"
    Image.new("RGBA", (80, 80), (255, 0, 0, 128)).save(stamp)
    seal = import_stamp_png(paths, stamp)
    store = LocalSettingsStore(tmp_path / "settings.json")
    store.save_project_root(paths.root)
    monkeypatch.setattr(process_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/process/run",
            json={
                "mode": "merged",
                "input_dir": str(merged.parent),
                "seal_id": seal.seal_id,
                "stamp_width_mm": 55,
            },
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUALIFICATION_ISOLATED"
