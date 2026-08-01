from pathlib import Path

import anyio
import httpx
import pytest
from reportlab.pdfgen import canvas

from app.core.local_settings import LocalSettingsStore
from app.core.paths import ProjectPaths
from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_pdf(path: Path, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 780, title)
    pdf.showPage()
    pdf.save()


@pytest.mark.anyio
async def test_catalog_status_requires_initialized_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/catalog/status")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "WORKSPACE_NOT_INITIALIZED"


@pytest.mark.anyio
async def test_catalog_status_reports_empty_workspace_before_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    ProjectPaths(project_root).initialize()
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/catalog/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["state"] == "empty"
    assert payload["document_count"] == 0
    assert payload["merged_count"] == 0
    assert payload["stamped_count"] == 0
    assert payload["product_count"] == 0
    assert payload["task"] is None


@pytest.mark.anyio
async def test_catalog_rebuild_indexes_archived_merged_and_stamped_pdfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷")
    _write_pdf(
        paths.completed_archives / "已盖章的" / "广供检测章" / "20260717_批次A" / "842白芷.pdf",
        "白芷盖章",
    )
    _write_pdf(
        paths.completed_archives
        / "已盖章的"
        / "广供检测章"
        / "20260717_批次A"
        / "893山西双楼陈醋.pdf",
        "陈醋盖章",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        start = await client.post("/api/catalog/rebuild")
        assert start.status_code == 202
        task_id = start.json()["task_id"]

        final_task = None
        for _ in range(120):
            task_response = await client.get(f"/api/catalog/tasks/{task_id}")
            assert task_response.status_code == 200
            final_task = task_response.json()
            if not final_task["running"]:
                break
            await anyio.sleep(0.02)

        assert final_task is not None
        assert final_task["running"] is False
        assert final_task["state"] == "ready"

        status = await client.get("/api/catalog/status")

    payload = status.json()
    assert status.status_code == 200
    assert payload["available"] is True
    assert payload["state"] == "ready"
    assert payload["document_count"] == 3
    assert payload["merged_count"] == 1
    assert payload["stamped_count"] == 2
    assert payload["product_count"] == 2
    assert payload["last_indexed_at"]
    assert payload["task"]["task_id"] == task_id
    assert payload["task"]["message"]
    assert (paths.system_data / "catalog" / "qualification_catalog.sqlite3").is_file()
