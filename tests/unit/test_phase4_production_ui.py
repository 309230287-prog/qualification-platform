import httpx
import pytest

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_production_pages_load_phase4_additive_assets() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        home = await client.get("/")
        search = await client.get("/phase2")
        monitor = await client.get("/phase3")
        script = await client.get("/phase4-production.js")
        styles = await client.get("/phase4-production.css")

    for response in (home, search, monitor):
        assert response.status_code == 200
        assert "/phase4-production.css" in response.text
        assert "/phase4-production.js" in response.text
    assert script.status_code == 200
    assert styles.status_code == 200


@pytest.mark.anyio
async def test_phase4_assets_preserve_workflow_and_add_confirmed_sections() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        home = await client.get("/")
        script = await client.get("/phase4-production.js")

    assert 'id="pendingUploadButton"' in home.text
    assert 'id="mergedUploadButton"' in home.text
    assert 'id="archiveMergedDirect"' in home.text
    assert 'id="prepareNext"' in home.text
    for marker in (
        "phase4AdminPanel",
        "phase4WecomSourceButton",
        "phase4WecomMergedButton",
        "phase4LanMergedButton",
        "phase4SyncPanel",
        "phase4SealRepository",
        "/api/collaboration/status",
        "/api/collaboration/config/publish",
        "/api/collaboration/config/pull",
        "/api/collaboration/import/merged-folder",
        "phase4PullConfig",
        "phase4FirstAdminConfirm",
        "confirm_first_terminal",
        "已有资料库请先读取配置",
        "/api/collaboration/heartbeat",
        "item.is_current",
        "item.online",
        "setInterval(sendHeartbeat",
        "/api/sync/tasks",
    ):
        assert marker in script.text


@pytest.mark.anyio
async def test_workbench_sources_match_the_approved_compact_grouped_layout() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        script = await client.get("/phase4-production.js")
        styles = await client.get("/phase4-production.css")

    assert "本地待合并资料" in script.text
    assert "本地已合并文件" in script.text
    assert "phase4-shared-status" in script.text
    assert "phase4PendingSource" in script.text
    assert ".phase4-grouped-sources{display:flex;flex-direction:column" in styles.text


@pytest.mark.anyio
async def test_search_and_monitor_keep_original_pages_and_add_repository_scope() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        search = await client.get("/phase2")
        monitor = await client.get("/phase3")
        script = await client.get("/phase4-production.js")

    assert "资质搜索" in search.text
    assert "有效期监控" in monitor.text
    assert "installRepositoryScope" in script.text
    assert "资质库范围" in script.text
    assert "监控数据库范围" in script.text


@pytest.mark.anyio
async def test_admin_password_uses_a_modal_instead_of_an_inline_password_field() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        script = await client.get("/phase4-production.js")
        styles = await client.get("/phase4-production.css")

    assert 'id="phase4AdminPasswordModal"' in script.text
    assert 'role="dialog"' in script.text
    assert 'aria-modal="true"' in script.text
    assert "openAdminPasswordModal" in script.text
    assert "closeAdminPasswordModal" in script.text
    assert "phase4AdminPasswordConfirm" in script.text
    assert "phase4AdminPasswordCancel" in script.text
    assert ".phase4-password-modal" in styles.text
    assert ".phase4-password-dialog" in styles.text
    assert ".phase4-password-field[hidden]" in styles.text
