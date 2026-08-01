import httpx
import pytest

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_phase2_page_exposes_search_workbench_and_catalog_actions() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase2")
        script = await client.get("/phase2-production.js")

    assert response.status_code == 200
    assert "当前资质库" in response.text
    assert "更新索引" in response.text
    assert "输入产品关键字" in response.text
    assert "检索结果" in response.text
    assert "已选资质" in response.text
    assert "未找到的产品" in response.text
    assert "已盖章的" in response.text
    assert "已合并的" in response.text
    assert "/api/catalog/status" in response.text
    assert "/api/catalog/rebuild" in response.text
    assert script.status_code == 200
    assert "/api/delivery/batches" in script.text
    assert "/items/import-excel" in script.text
    assert "交付清单核对" in response.text
    assert "确认并生成交付包" in response.text
    assert "/package/preview" in script.text
    assert "/package/overrides" in script.text
    assert "/package/formal-correction" in script.text
    assert "当前字段写回正式库" in response.text
    assert "savePreviewChanges" in script.text
    assert "新建交付批次" in response.text
    assert "历史交付批次" in response.text
    assert "/package/regenerate" in script.text
    assert "prepareDirect(true)" in script.text
    assert "重试提取失败文件" in response.text
    assert "重新生成整批" in script.text
    assert "/snapshots" in script.text
    assert "/api/system/select-directory" in script.text
    assert "导入 Excel 名单" in response.text
    assert 'class="input-action-buttons"' in response.text
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in response.text
    assert "white-space: nowrap" in response.text
    assert "本地文件处理中心" in response.text
    assert 'href="/"' in response.text
    assert 'href="/phase2"' in response.text
    assert 'href="/?panel=init"' in response.text
    assert "处理任务" not in response.text
    assert "电子章管理" not in response.text
    assert "历史归档" not in response.text


@pytest.mark.anyio
async def test_phase2_page_wires_merged_results_into_main_stamp_workflow() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase2")
        script = await client.get("/phase2-production.js")

    assert response.status_code == 200
    assert script.status_code == 200
    assert "/prepare-direct" in script.text
    assert "/prepare-restamp" in script.text
    assert "/package" in script.text
    assert "/package/download" in script.text
    assert 'type="application/json" id="phase2LegacySource"' in response.text
    assert "window.sessionStorage.setItem(" in script.text
    assert "'phase2MergedSelection'" in script.text
    assert "window.location.href = '/?handoff=phase2-merged'" in script.text
    assert "全选本次结果" in response.text
    assert "下一步：选择印章" in response.text
    assert "request_item_id" in script.text
    assert "selection_id" in script.text
    assert (
        "catalog_document_id: candidate.catalog_document_id || candidate.document_id"
        in script.text
    )
    assert "file_path: candidate.file_path" in script.text
