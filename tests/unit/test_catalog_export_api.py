from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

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


async def _build_catalog(client: httpx.AsyncClient) -> None:
    start = await client.post("/api/catalog/rebuild")
    assert start.status_code == 202
    task_id = start.json()["task_id"]
    for _ in range(120):
        task_response = await client.get(f"/api/catalog/tasks/{task_id}")
        payload = task_response.json()
        if not payload["running"]:
            assert payload["state"] == "ready"
            return
        await anyio.sleep(0.02)
    pytest.fail("资质库索引任务未在预期时间内完成。")


@pytest.mark.anyio
async def test_catalog_export_downloads_selected_pdfs_as_zip_without_modifying_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    first = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / "842白芷.pdf"
    second = paths.completed_archives / "已盖章的" / "广供检测章" / "批次A" / "100大白菜.pdf"
    _write_pdf(first, "白芷")
    _write_pdf(second, "大白菜")
    source_bytes = {first: first.read_bytes(), second: second.read_bytes()}

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_catalog(client)
        search = await client.post(
            "/api/catalog/search",
            json={"source_type": "stamped", "stamp_name": "广供检测章", "queries": ["白"]},
        )
        candidates = search.json()["results"][0]["candidates"]
        response = await client.post(
            "/api/catalog/export",
            json={"document_ids": [item["document_id"] for item in candidates]},
        )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]
    with ZipFile(BytesIO(response.content)) as archive:
        assert sorted(archive.namelist()) == ["100大白菜.pdf", "842白芷.pdf"]
        assert all(archive.read(name).startswith(b"%PDF") for name in archive.namelist())
    assert first.read_bytes() == source_bytes[first]
    assert second.read_bytes() == source_bytes[second]


@pytest.mark.anyio
async def test_catalog_export_rejects_unknown_document_ids(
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
        response = await client.post("/api/catalog/export", json={"document_ids": [999]})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "CATALOG_DOCUMENT_NOT_FOUND"
