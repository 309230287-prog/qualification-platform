from io import BytesIO

import httpx
import pytest
from PIL import Image, ImageDraw

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_health_endpoint_reports_service_ready() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["application"] == "qualification-platform"
    assert response.json()["version"] == "0.1.21"
    assert response.json()["instance_id"]


@pytest.mark.anyio
async def test_version_endpoint_reports_application_version() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/system/version")

    assert response.status_code == 200
    assert response.json() == {"version": "0.1.21"}


@pytest.mark.anyio
async def test_png_preview_returns_the_visible_stamp_without_transparent_padding(
    tmp_path,
) -> None:
    stamp_png = tmp_path / "stamp.png"
    image = Image.new("RGBA", (200, 200), (255, 255, 255, 0))
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((50, 70, 150, 130), fill=(200, 0, 0, 255))
    image.save(stamp_png)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/system/png-preview", params={"path": str(stamp_png)})

    preview = Image.open(BytesIO(response.content))
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store"
    assert preview.size == (101, 61)


@pytest.mark.anyio
async def test_png_preview_rejects_non_png_files(tmp_path) -> None:
    not_png = tmp_path / "stamp.jpg"
    not_png.write_bytes(b"not a png")
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/system/png-preview", params={"path": str(not_png)})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PNG_PREVIEW"


@pytest.mark.anyio
async def test_png_preview_reports_a_missing_file(tmp_path) -> None:
    missing_png = tmp_path / "missing.png"
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/system/png-preview", params={"path": str(missing_png)})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PNG_PREVIEW_NOT_FOUND"


@pytest.mark.anyio
async def test_operation_log_api_records_and_returns_platform_actions(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import system as system_api
    from app.core.local_settings import LocalSettingsStore

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(system_api, "local_settings_store", lambda: store)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        write_response = await client.post(
            "/api/system/operation-log",
            json={
                "action": "点击开始盖章",
                "outcome": "clicked",
                "detail": "印章=检测电子章.png; 尺寸=55mm",
            },
        )
        read_response = await client.get("/api/system/operation-log")

    assert write_response.status_code == 200
    assert read_response.status_code == 200
    payload = read_response.json()
    assert payload["path"].endswith("operation.log")
    assert "点击开始盖章" in payload["content"]
    assert "检测电子章.png" in payload["content"]
    assert (project_root / "系统数据" / "logs" / "operation.log").is_file()


@pytest.mark.anyio
async def test_operation_log_can_be_downloaded_as_an_attachment(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import system as system_api
    from app.core.local_settings import LocalSettingsStore

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(system_api, "local_settings_store", lambda: store)
    system_api.operation_log_service.append(
        project_root,
        action="刷新监控结果",
        outcome="success",
        detail="记录=449",
    )
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/system/operation-log/download")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "attachment" in response.headers["content-disposition"]
    assert "operation-log-" in response.headers["content-disposition"]
    assert "刷新监控结果" in response.text
    assert "记录=449" in response.text


@pytest.mark.anyio
async def test_open_path_endpoint_reports_success_for_existing_absolute_path(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import system as system_api

    target = tmp_path / "open-me.txt"
    target.write_text("ok", encoding="utf-8")
    opened: list[str] = []
    monkeypatch.setattr(system_api, "open_local_path", lambda path: opened.append(str(path)))
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/system/open-path", json={"path": str(target)})

    assert response.status_code == 200
    assert response.json() == {"path": str(target), "opened": True}
    assert opened == [str(target)]


@pytest.mark.anyio
async def test_stamp_library_upload_lists_real_workspace_png(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api import system as system_api
    from app.core.local_settings import LocalSettingsStore

    project_root = tmp_path / "project"
    store = LocalSettingsStore(tmp_path / "machine-settings.json")
    store.save_project_root(project_root)
    monkeypatch.setattr(system_api, "local_settings_store", lambda: store)
    stamp_png = tmp_path / "检测专用章.png"
    image = Image.new("RGBA", (100, 100), (255, 255, 255, 0))
    ImageDraw.Draw(image).ellipse((10, 10, 90, 90), fill=(220, 0, 0, 255))
    image.save(stamp_png)
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        upload = await client.post(
            "/api/system/stamps/import", json={"source_path": str(stamp_png)}
        )
        listing = await client.get("/api/system/stamps")
        preview = await client.get(
            f"/api/system/stamps/{upload.json()['seal_id']}/preview"
        )

    assert upload.status_code == 200
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["library_path"] == str(project_root / "系统数据" / "seals")
    assert payload["total"] == 1
    assert payload["items"][0]["name"] == "检测专用章"
    assert payload["items"][0]["filename"] == "检测专用章.png"
    assert payload["items"][0]["seal_id"] == upload.json()["seal_id"]
    assert payload["items"][0]["seal_version_id"] == upload.json()["seal_version_id"]
    assert payload["items"][0]["status"] == "active"
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "image/png"
    assert (project_root / "系统数据" / "seals" / "检测专用章.png").is_file()

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        deleted = await client.delete(
            f"/api/system/stamps/{upload.json()['seal_id']}",
            params={"operator": "管理员"},
        )
        after_delete = await client.get("/api/system/stamps")
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "deleted"
    assert after_delete.json()["total"] == 0
