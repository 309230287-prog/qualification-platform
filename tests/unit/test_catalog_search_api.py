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


async def _build_catalog(client: httpx.AsyncClient) -> None:
    start = await client.post("/api/catalog/rebuild")
    assert start.status_code == 202
    task_id = start.json()["task_id"]

    for _ in range(120):
        task_response = await client.get(f"/api/catalog/tasks/{task_id}")
        assert task_response.status_code == 200
        payload = task_response.json()
        if not payload["running"]:
            assert payload["state"] == "ready"
            return
        await anyio.sleep(0.02)

    pytest.fail("资质库索引任务未在预期时间内完成。")


@pytest.mark.anyio
async def test_catalog_status_lists_available_stamp_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(
        paths.completed_archives / "已盖章的" / "广供检测章" / "20260717_批次A" / "842白芷.pdf",
        "白芷盖章",
    )
    _write_pdf(
        paths.completed_archives / "已盖章的" / "测试章" / "20260717_批次B" / "893山西双楼陈醋.pdf",
        "陈醋盖章",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_catalog(client)
        response = await client.get("/api/catalog/status")

    assert response.status_code == 200
    assert response.json()["stamp_names"] == ["广供检测章", "测试章"]


@pytest.mark.anyio
async def test_catalog_search_groups_candidates_and_reports_missing_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷.pdf", "白芷母版")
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
    _write_pdf(
        paths.completed_archives / "已盖章的" / "测试章" / "20260717_批次B" / "900金奕兴牛肉丸.pdf",
        "牛肉丸盖章",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_catalog(client)
        response = await client.post(
            "/api/catalog/search",
            json={
                "source_type": "stamped",
                "stamp_name": "广供检测章",
                "queries": ["白芷", "陈醋", "牛肉丸"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_type"] == "stamped"
    assert payload["stamp_name"] == "广供检测章"
    assert payload["query_count"] == 3
    assert payload["matched_query_count"] == 2
    assert payload["missing_queries"] == ["牛肉丸"]

    grouped = {item["query"]: item for item in payload["results"]}
    assert grouped["白芷"]["candidate_count"] == 1
    assert grouped["白芷"]["candidates"][0]["display_name"] == "842白芷"
    assert grouped["白芷"]["candidates"][0]["stamp_name"] == "广供检测章"
    assert grouped["陈醋"]["candidate_count"] == 1
    assert grouped["陈醋"]["candidates"][0]["display_name"] == "893山西双楼陈醋"


@pytest.mark.anyio
async def test_catalog_search_in_merged_mode_ignores_stamp_filter_and_matches_multiple_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    _write_pdf(
        paths.completed_archives / "合并完成" / "20260717_批次A" / "842白芷（2）.pdf", "白芷母版"
    )
    _write_pdf(
        paths.completed_archives / "合并完成" / "20260717_批次A" / "900金奕兴牛肉丸.pdf",
        "牛肉丸母版",
    )
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_catalog(client)
        response = await client.post(
            "/api/catalog/search",
            json={
                "source_type": "merged",
                "stamp_name": "广供检测章",
                "queries": ["白芷", "牛肉丸"],
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_type"] == "merged"
    assert payload["stamp_name"] is None
    assert payload["missing_queries"] == []
    grouped = {item["query"]: item for item in payload["results"]}
    assert grouped["白芷"]["candidates"][0]["display_name"] == "842白芷（2）"
    assert grouped["牛肉丸"]["candidates"][0]["display_name"] == "900金奕兴牛肉丸"


@pytest.mark.anyio
async def test_catalog_search_uses_contiguous_keyword_contains_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import catalog as catalog_api

    project_root = tmp_path / "project"
    paths = ProjectPaths(project_root)
    paths.initialize()
    names = ["100白菜.pdf", "101大白菜.pdf", "102白酒.pdf", "103白香干.pdf", "104青菜.pdf"]
    for name in names:
        _write_pdf(paths.completed_archives / "合并完成" / "20260718_批次" / name, name)

    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(catalog_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _build_catalog(client)
        broad = await client.post(
            "/api/catalog/search",
            json={"source_type": "merged", "queries": ["白"]},
        )
        narrow = await client.post(
            "/api/catalog/search",
            json={"source_type": "merged", "queries": ["白菜"]},
        )

    broad_names = {item["display_name"] for item in broad.json()["results"][0]["candidates"]}
    narrow_names = {item["display_name"] for item in narrow.json()["results"][0]["candidates"]}
    assert broad_names == {"100白菜", "101大白菜", "102白酒", "103白香干"}
    assert narrow_names == {"100白菜", "101大白菜"}
