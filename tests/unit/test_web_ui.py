import re

import httpx
import pytest

from app.main import create_app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_root_serves_the_local_workflow_interface() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "资质整理平台" in response.text
    assert "文件准备" in response.text
    assert "上传待合并资料" in response.text
    assert "上传已合并 PDF" in response.text
    assert 'id="stageStamp" data-status="locked"' in response.text
    assert 'id="stageMerge"' not in response.text
    assert 'id="stageSeal"' not in response.text
    assert 'id="prepareNext"' in response.text
    assert 'id="archiveMergedDirect"' in response.text
    assert ">直接归档</button>" in response.text
    assert ">继续盖章</button>" in response.text
    assert 'id="clearWorkspace"' in response.text
    assert ".btn.danger:disabled" in response.text
    assert 'id="clearModal"' in response.text
    assert 'href="/phase2"' in response.text
    assert 'href="/?panel=init"' in response.text
    assert "处理任务" not in response.text
    assert ">历史归档</" not in response.text
    assert "一期" not in response.text
    assert "二期" not in response.text
    assert "consumeRequestedPanel" in response.text


@pytest.mark.anyio
async def test_favicon_request_is_handled_without_a_browser_error() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/favicon.ico")

    assert response.status_code == 204


@pytest.mark.anyio
async def test_demo_seal_preview_image_is_served() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/检测电子章.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")


@pytest.mark.anyio
async def test_root_wires_folder_selection_to_workspace_import_endpoints() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "'/api/workspace/import/source'" in response.text
    assert "'/api/workspace/import/merged'" in response.text
    assert "async function selectSource" in response.text
    assert 'id="mergedReady"' in response.text
    assert "prepareNext.disabled=false" in response.text


@pytest.mark.anyio
async def test_root_keeps_both_local_import_entries_in_processing_panel() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert '<section class="panel active" id="uploadPanel">' in response.text
    assert (
        '<button class="btn primary" id="pendingUploadButton">选择资料文件夹</button>'
        in response.text
    )
    assert '<button class="btn" id="mergedUploadButton">选择已合并文件夹</button>' in response.text
    assert "系统复制到工作区，不修改原始文件" in response.text
    assert "外部文件会检查可读性、空白页和 A4 页面尺寸" in response.text
    assert "recordAction('点击选择待合并资料文件夹')" in response.text
    assert "recordAction('点击选择已合并文件夹')" in response.text
    assert "request('/api/workspace/import/source'" in response.text
    assert "request('/api/workspace/import/merged'" in response.text


@pytest.mark.anyio
async def test_file_preparation_waits_for_explicit_next_step() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    select_source_start = response.text.index("async function selectSource")
    select_merged_start = response.text.index("async function selectMerged")
    seal_start = response.text.index("function setSealControlsEnabled")
    merge_start = response.text.index("async function runPendingMerge")
    workflow_start = response.text.index("async function runWorkflow")
    next_start = response.text.index("prepareNext.onclick")
    select_source_code = response.text[select_source_start:select_merged_start]
    select_merged_code = response.text[select_merged_start:seal_start]
    merge_code = response.text[merge_start:workflow_start]
    assert "showPanel('stampPanel')" not in select_source_code
    assert "showPanel('stampPanel')" not in select_merged_code
    assert "showPanel('stampPanel')" not in merge_code
    assert "showPanel('stampPanel')" in response.text[next_start:]


@pytest.mark.anyio
async def test_root_disables_browser_caching_for_the_local_interface() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, max-age=0"


@pytest.mark.anyio
async def test_root_wires_the_merge_button_to_a_real_merge_endpoint() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "'/api/process/merge'" in response.text
    assert "async function runPendingMerge" in response.text
    assert "const inputDir=state.mergedPath" in response.text
    assert "mode:'merged'" in response.text
    assert "'/api/process/status'" in response.text
    assert "percent>=88" not in response.text
    assert "'/api/process/archive-merged'" in response.text
    assert "async function archiveMergedDirectly" in response.text
    assert "'/api/process/merge-result'" in response.text
    assert "async function restoreMergeResult" in response.text


@pytest.mark.anyio
async def test_stamp_size_control_is_editable_and_sent_to_the_backend() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="sealSize" type="number" value="55"' in response.text
    assert 'id="sealSize" type="number" value="55" readonly' not in response.text
    assert "stamp_width_mm:state.stampWidthMm" in response.text
    assert "自动裁去 PNG 透明边，章体保持原始宽高比" in response.text


@pytest.mark.anyio
async def test_stamp_is_selected_before_size_adjustment_and_confirmation() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    picker_button = response.text.index('id="sealSelect"')
    size_control = response.text.index('id="sealSize"')
    assert picker_button < size_control
    assert 'id="sealPreviewPage"' in response.text
    assert 'id="startStamp"' in response.text
    assert "/api/system/stamps/" in response.text
    assert "/preview" in response.text
    assert "sealImage.src=previewUrl" in response.text
    assert "state.stampWidthMm=stampWidth" in response.text
    assert "stampSizeDisplay.textContent=width+'mm'" in response.text
    assert "stamp_width_mm:state.stampWidthMm" in response.text
    assert "seal_id:state.sealId" in response.text
    assert "stamp_png:state.stampPath" not in response.text
    assert 'id="sealPickerButton"' not in response.text


@pytest.mark.anyio
async def test_stamp_size_reference_includes_common_diameters() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    for width_mm in (38, 40, 44):
        assert f'data-seal-size="{width_mm}"' in response.text
    assert 'data-seal-size="42"' not in response.text
    assert 'data-seal-size="45"' not in response.text
    assert "data-seal-custom" in response.text
    assert "sealSize.focus()" in response.text
    assert "不同印章类型和地区要求可能不同，仅用于尺寸对照" in response.text


@pytest.mark.anyio
async def test_cleanup_is_available_for_initialized_workspace_without_archive() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "clearWorkspace.disabled=!state.rootPath" in response.text
    assert "if(!state.archiveDir){note('请先完成本次归档');return}" not in response.text
    assert "archive_dir:state.archiveDir||null" in response.text
    assert "尚未归档，清空后这些文件无法从归档恢复" in response.text
    assert "result.using_workspace_files" in response.text


@pytest.mark.anyio
async def test_root_exports_platform_operation_log_and_records_button_actions() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="exportOperationLog"' in response.text
    assert 'id="operationLogModal"' not in response.text
    assert "/api/system/operation-log/download" in response.text
    assert "function recordAction" in response.text
    assert "点击开始文件合并" in response.text
    assert "点击开始盖章" in response.text
    assert "点击清空工作区" in response.text


@pytest.mark.anyio
async def test_archive_panel_explains_stamp_specific_directory_level() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "盖章成品按印章名称和批次分别归档" in response.text


@pytest.mark.anyio
async def test_archive_batch_name_is_generated_by_backend() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="batchName" value="处理开始时自动生成" readonly' in response.text
    assert "function todayBatchName" not in response.text
    assert "batchName.value=todayBatchName()" not in response.text
    assert "batch_name:name" not in response.text
    assert "未填写归档批次名称" not in response.text
    assert "batchName.value=result.batch_name" in response.text


@pytest.mark.anyio
async def test_native_picker_buttons_are_locked_while_dialog_is_open() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "async function pickOnce(button,picker,onSelected,onFailure)" in response.text
    assert "button.disabled=true" in response.text
    assert "button.disabled=false" in response.text


@pytest.mark.anyio
async def test_windows_shell_uses_webview_native_picker_before_backend_fallback() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "window.pywebview?.api" in response.text
    assert "select_directory" in response.text
    assert "select_png_file" in response.text
    assert "'/api/system/select-directory'" in response.text
    assert "'/api/system/select-png'" in response.text


@pytest.mark.anyio
async def test_network_failure_message_explains_that_the_backend_stopped() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "平台后台服务连接已中断，请重新启动资质整理平台" in response.text
    assert 'id="exportOperationLog"' in response.text
    assert "/api/system/operation-log/download" in response.text


@pytest.mark.anyio
async def test_root_exposes_retry_failed_files_workflow() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="retryFailedStamp"' in response.text
    assert "container.id='retryFailureList'" in response.text
    assert "'/api/process/retry-failed/status'" in response.text
    assert "'/api/process/retry-failed'" in response.text
    assert "async function loadRetryStatus()" in response.text
    assert "async function retryFailedFiles()" in response.text
    assert "function renderRetryFailures(" in response.text
    assert "item.error" in response.text
    assert "item.retry_count" in response.text
    assert "部分完成" in response.text


@pytest.mark.anyio
async def test_root_exposes_partial_merge_issue_list_and_retry_action() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="mergeIssuePanel"' in response.text
    assert 'id="retryFailedMerge"' in response.text
    assert "function renderMergeIssues(" in response.text
    assert "'/api/process/merge/retry-failed'" in response.text
    assert "async function retryFailedMerges()" in response.text


@pytest.mark.anyio
async def test_root_distinguishes_total_stamp_failure_from_partial_completion() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "result.completion_status==='failed'" in response.text
    assert "盖章失败" in response.text


@pytest.mark.anyio
async def test_reset_or_cleanup_restores_persisted_retry_status() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    reset_start = response.text.index("const resetSelection=")
    reset_end = response.text.index("document.getElementById('resetWorkflow')", reset_start)
    reset_code = response.text[reset_start:reset_end]
    assert "loadRetryStatus()" in reset_code


@pytest.mark.anyio
async def test_root_consumes_phase2_handoff_and_opens_stamp_panel() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "function consumePhase2Handoff()" in response.text
    assert "phase2MergedSelection" in response.text
    assert "payload.batch_id" in response.text
    assert "deliveryBatchId" in response.text
    assert "showPanel('stampPanel')" in response.text
    assert "资质搜索 → 选择印章" in response.text
    assert "已从资质搜索带入选中文件，请继续选择电子章。" in response.text


@pytest.mark.anyio
async def test_stamp_result_uses_explicit_next_step_to_open_archive() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="nextArchive"' in response.text
    assert "showPanel('archivePanel')" in response.text
    assert ".next-step" in response.text
    assert "text-align:center" in response.text


@pytest.mark.anyio
async def test_delivery_restamp_generates_and_downloads_customer_package() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert "result.delivery_batch_id" in response.text
    assert "generateDeliveryPackage" in response.text
    assert "'/api/delivery/batches/'+state.deliveryBatchId+'/package'" in response.text
    assert "'/api/delivery/batches/'+state.deliveryBatchId+'/package/download'" in response.text
    assert "window.confirm" in response.text


@pytest.mark.anyio
async def test_current_task_summary_is_a_sibling_of_stage_area() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    normalized = response.text.replace("\r\n", "\n")
    assert '</section>\n    </div>\n    <aside class="summary">' in normalized


@pytest.mark.anyio
async def test_management_pages_are_available_from_sidebar() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/")

    assert response.status_code == 200
    assert 'id="navStampManage"' in response.text
    assert 'id="navArchiveManage"' in response.text
    assert 'id="stampManagePanel"' in response.text
    assert 'id="archiveManagePanel"' in response.text
    assert "查看系统中已经保存的全部电子章" in response.text
    assert 'class="work-panel seal-work"' in response.text
    assert 'class="preview-canvas"' in response.text
    assert 'id="detailArchive"' in response.text
    assert 'class="work-panel archive-work"' in response.text
    assert 'class="archive-tree"' in response.text
    assert 'class="batch-panel"' in response.text
    assert 'class="file-toolbar"' in response.text
    assert 'class="danger-zone"' in response.text
    assert "function initManagementDemo()" in response.text
    assert "method:'DELETE'" in response.text
    assert "activeManagedSeal.seal_id" in response.text
    assert ".workflow.management-mode .stages{display:none}" in response.text
    assert ".workflow.management-mode .summary{display:none}" in response.text
    assert ".workflow:has(#stampManagePanel.active)" in response.text
    assert ".workflow:has(#archiveManagePanel.active)" in response.text
    assert "workflow.classList.toggle('management-mode',[" in response.text
    assert "'stamp-manage':'stampManagePanel'" in response.text
    assert "'archive-manage':'archiveManagePanel'" in response.text


@pytest.mark.anyio
async def test_phase3_page_uses_real_monitor_endpoints() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="scanLabel">等待刷新监控结果' in response.text
    assert "/api/monitor/status" in response.text
    assert "/api/monitor/records" in response.text
    assert "/api/monitor/refresh" in response.text
    assert "/api/monitor/tasks/" in response.text
    assert "function loadData()" in response.text
    assert "function refreshMonitor()" in response.text
    assert "function pollTask(taskId)" in response.text


@pytest.mark.anyio
async def test_phase3_retries_result_loading_after_monitor_task_finishes() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert "function fetchMonitorResultsWithRetry" in response.text
    assert "await fetchMonitorResultsWithRetry()" in response.text
    assert "监控已完成，但结果读取暂时失败，请稍后重试" in response.text


@pytest.mark.anyio
async def test_phase3_page_exposes_pending_rescan_actions() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="rescanAllPending"' in response.text
    assert 'id="rescanSelectedPending"' in response.text
    assert 'id="stopScan"' in response.text
    assert 'id="syncExpiredIsolation"' in response.text
    assert "/api/monitor/isolation/sync-expired" in response.text
    assert "重新扫描全部待确认" in response.text
    assert "按最新规则重新扫描选中项" in response.text
    assert "/api/monitor/rescan-selected" in response.text
    assert "/api/monitor/retry-failures" not in response.text
    assert "await rescanSelectedRecords(ids)" in response.text
    assert "/cancel" in response.text
    assert "全选当前列表" in response.text


@pytest.mark.anyio
async def test_phase3_page_exposes_monitor_actions_and_log_export() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="operationLogText"' not in response.text
    assert 'id="openLogPath"' not in response.text
    assert 'id="exportOperationLog"' in response.text
    assert 'id="retryFailedStamp"' in response.text
    assert "/api/system/operation-log/download" in response.text


@pytest.mark.anyio
async def test_phase3_page_distinguishes_monitor_states_and_opens_source_path() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert "not_initialized" in response.text
    assert "scanning" in response.text
    assert "扫描成功，当前没有可监控的合并归档" in response.text
    assert "监控扫描失败" in response.text
    assert "record?.primary_source_path" in response.text
    assert "源文件路径目前还没有回传到监控台账" not in response.text


@pytest.mark.anyio
async def test_phase3_page_lists_certificate_details_for_selected_pdf() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="certificateList"' in response.text
    assert "function renderCertificates(detail)" in response.text
    assert "detail?.certificates || []" in response.text
    assert "具体证件" in response.text


@pytest.mark.anyio
async def test_phase3_page_adds_product_bag_detail_and_keeps_edit_window() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="productBagPanel"' in response.text
    assert 'id="productBagSlots"' in response.text
    assert "产品档案袋" in response.text
    assert 'class="monitor-quick"' in response.text
    assert "当前版本" in response.text
    assert "历史版本" in response.text
    assert "许可证编号" in response.text
    assert "许可范围" in response.text
    assert "报告编号" in response.text
    assert "/api/monitor/product-bags/" in response.text
    assert 'id="scanProductBags"' in response.text
    assert "/api/monitor/product-bag-tasks/start" in response.text
    assert "function pollProductBagTask" in response.text
    assert "/slots/${encodeURIComponent(slotType)}/current" in response.text
    assert "设为当前版本" in response.text
    assert "/current/revoke" in response.text
    assert "data-revoke-current-slot" in response.text
    assert "撤销当前版本选择" in response.text
    assert "/fields/confirm" in response.text
    assert "人工确认字段" in response.text
    assert "/fields/revoke" in response.text
    assert "data-revoke-field" in response.text
    assert "撤销人工确认" in response.text
    assert "/shared-impact" in response.text
    assert "只修改当前产品" in response.text
    assert "同步修改共享证件" in response.text
    assert "受影响产品" in response.text
    assert "需要重新确认" in response.text
    assert "bag.open_issues" in response.text
    assert 'class="bag-issue-list"' in response.text
    assert "/pending-pages/assign" in response.text
    assert "data-assign-pending" in response.text
    assert "确认页面归属" in response.text
    assert "/pending-pages/revoke" in response.text
    assert "data-revoke-page-assignment" in response.text
    assert "撤销页面归属" in response.text
    assert "补录字段" in response.text
    assert "修改窗口" in response.text
    assert '<details class="detail-card edit-panel">' in response.text
    assert "事件记录" in response.text


@pytest.mark.anyio
async def test_phase3_page_shows_product_level_official_summary_columns() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    for header in (
        "产品 / 文件",
        "营业执照公司",
        "食品证到期日",
        "生产类别",
        "检测报告日期",
        "总体状态",
        "详情",
    ):
        assert header in response.text
    for field_id in (
        "detailBusinessStatus",
        "detailFoodExpiry",
        "detailFoodStatus",
        "detailProductionCategory",
        "detailLicensedScope",
        "detailReportCompany",
        "detailReportDate",
        "detailReportStatus",
        "detailMissingReasons",
    ):
        assert f'id="{field_id}"' in response.text
    assert "record.food_license_expiry_date" in response.text
    assert "record.production_category" in response.text
    assert "record.report_date" in response.text


@pytest.mark.anyio
async def test_phase3_page_shows_company_name_match_details() -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/phase3")

    assert response.status_code == 200
    assert 'id="detailBusinessCompany"' in response.text
    assert 'id="detailReportParties"' in response.text
    assert 'id="detailCompanyMatch"' in response.text
    assert 'id="detailCompanyMatchDetail"' in response.text
    assert "营业执照公司名称" in response.text
    assert "检测报告单位" in response.text
    assert "修改窗口" in response.text
    assert 'id="confirmBusinessCompany"' in response.text
    assert 'id="confirmReportParties"' in response.text
    assert "(record.report_party_names || []).join('；')" in response.text
    assert "record.report_party_fields || record.report_party_names" not in response.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("route", "active_label"),
    (("/", "处理工作台"), ("/phase2", "资质搜索"), ("/phase3", "有效期监控")),
)
async def test_all_production_pages_keep_the_same_six_navigation_items(
    route: str,
    active_label: str,
) -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(route)

    assert response.status_code == 200
    labels = ("处理工作台", "资质搜索", "有效期监控", "印章管理", "归档文件", "初始化设置")
    for label in labels:
        assert response.text.count(f">{label}</a>") == 1
    active_anchor = re.search(r'<a class="[^"]*active[^"]*"[^>]*>.*?</a>', response.text)
    assert active_anchor is not None
    assert active_label in active_anchor.group(0)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["/", "/phase2"])
async def test_download_pages_support_windows_native_save_dialog(route: str) -> None:
    transport = httpx.ASGITransport(app=create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(route)

    assert response.status_code == 200
    assert "window.pywebview" in response.text
    assert "save_file" in response.text
