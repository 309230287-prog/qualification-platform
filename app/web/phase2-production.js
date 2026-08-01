(() => {
  'use strict';

  const ui = {
    rebuildButton: document.getElementById('rebuildButton'),
    refreshButton: document.getElementById('refreshButton'),
    documentCount: document.getElementById('documentCount'),
    mergedCount: document.getElementById('mergedCount'),
    stampedCount: document.getElementById('stampedCount'),
    productCount: document.getElementById('productCount'),
    statusText: document.getElementById('statusText'),
    taskStage: document.getElementById('taskStage'),
    taskPercent: document.getElementById('taskPercent'),
    taskMessage: document.getElementById('taskMessage'),
    lastIndexedAt: document.getElementById('lastIndexedAt'),
    progressFill: document.getElementById('progressFill'),
    sourceButtons: Array.from(document.querySelectorAll('.segment')),
    stampFilterWrap: document.getElementById('stampFilterWrap'),
    stampFilter: document.getElementById('stampFilter'),
    queryInput: document.getElementById('queryInput'),
    queryCountHint: document.getElementById('queryCountHint'),
    searchButton: document.getElementById('searchButton'),
    excelInput: document.getElementById('excelInput'),
    excelImportButton: document.getElementById('excelImportButton'),
    deliveryBatchLabel: document.getElementById('deliveryBatchLabel'),
    resultEmpty: document.getElementById('resultEmpty'),
    resultList: document.getElementById('resultList'),
    resultSummary: document.getElementById('resultSummary'),
    selectAllButton: document.getElementById('selectAllButton'),
    confirmButton: document.getElementById('confirmButton'),
    currentSourceLabel: document.getElementById('currentSourceLabel'),
    matchedCount: document.getElementById('matchedCount'),
    missingCount: document.getElementById('missingCount'),
    pendingCount: document.getElementById('pendingCount'),
    selectedTitle: document.getElementById('selectedTitle'),
    selectedCopy: document.getElementById('selectedCopy'),
    selectedList: document.getElementById('selectedList'),
    selectedCountBadge: document.getElementById('selectedCountBadge'),
    missingList: document.getElementById('missingList'),
    missingCountBadge: document.getElementById('missingCountBadge'),
    clearButton: document.getElementById('clearButton'),
    nextButton: document.getElementById('nextButton'),
    notice: document.getElementById('notice'),
    searchWorkspace: document.getElementById('searchWorkspace'),
    deliveryReview: document.getElementById('deliveryReview'),
    reviewBatchName: document.getElementById('reviewBatchName'),
    reviewRowCount: document.getElementById('reviewRowCount'),
    reviewMissingCount: document.getElementById('reviewMissingCount'),
    reviewUndeliveredCount: document.getElementById('reviewUndeliveredCount'),
    reviewFailedCount: document.getElementById('reviewFailedCount'),
    reviewTableHead: document.getElementById('reviewTableHead'),
    reviewTableBody: document.getElementById('reviewTableBody'),
    reviewBackButton: document.getElementById('reviewBackButton'),
    reviewSaveButton: document.getElementById('reviewSaveButton'),
    reviewGenerateButton: document.getElementById('reviewGenerateButton'),
    reviewFormalButton: document.getElementById('reviewFormalButton'),
    reviewRetryButton: document.getElementById('reviewRetryButton'),
    newBatchButton: document.getElementById('newBatchButton'),
    batchHistoryButton: document.getElementById('batchHistoryButton'),
    batchManager: document.getElementById('batchManager'),
    batchList: document.getElementById('batchList'),
    closeBatchManagerButton: document.getElementById('closeBatchManagerButton'),
  };

  const state = {
    batchId: null,
    batchName: '',
    sourceType: 'stamped',
    stampNames: [],
    activeTaskId: null,
    requestItems: [],
    pending: new Map(),
    selected: new Map(),
    missing: [],
    groups: [],
    preview: null,
    activeReviewInput: null,
  };

  function setNotice(message) {
    ui.notice.textContent = message;
  }

  function sourceLabel() {
    return state.sourceType === 'merged' ? '已合并的' : '已盖章的';
  }

  function parseQueries() {
    return ui.queryInput.value
      .split(/[\r\n,，、;；]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function updateQueryHint() {
    ui.queryCountHint.textContent = String(parseQueries().length) + ' 项待检索';
  }

  async function apiJson(url, options = {}) {
    const response = await fetch(url, options);
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error((payload.error && payload.error.message) || '操作未完成。');
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  function candidateKey(candidate) {
    const documentKey = candidate.catalog_document_id || candidate.document_id || candidate.selection_id;
    return [candidate.request_item_id, candidate.source_type, documentKey].join('||');
  }

  function renderTask(task) {
    const percent = task ? Number(task.percent || 0) : 0;
    ui.taskStage.textContent = task ? task.stage : '等待开始';
    ui.taskPercent.textContent = String(percent) + '%';
    ui.taskMessage.textContent = task ? task.message : '当前没有运行中的索引任务。';
    ui.progressFill.style.width = String(percent) + '%';
    ui.rebuildButton.disabled = Boolean(task && task.running);
  }

  function renderStampOptions() {
    const currentValue = ui.stampFilter.value;
    ui.stampFilter.innerHTML = '<option value="">全部印章</option>';
    state.stampNames.forEach((name) => {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      ui.stampFilter.appendChild(option);
    });
    if (state.stampNames.includes(currentValue)) ui.stampFilter.value = currentValue;
  }

  function renderStatus(payload) {
    ui.documentCount.textContent = payload.document_count;
    ui.mergedCount.textContent = payload.merged_count;
    ui.stampedCount.textContent = payload.stamped_count;
    ui.productCount.textContent = payload.product_count;
    ui.lastIndexedAt.textContent = payload.last_indexed_at || '-';
    ui.statusText.textContent = payload.available
      ? '索引可用，可直接开始关键字搜索。'
      : '索引尚未建立，请先点击“更新索引”。';
    state.stampNames = Array.isArray(payload.stamp_names) ? payload.stamp_names : [];
    renderStampOptions();
    renderTask(payload.task);
    if (payload.task && payload.task.running) {
      state.activeTaskId = payload.task.task_id;
      window.setTimeout(pollTask, 400);
    }
  }

  async function loadStatus() {
    try {
      renderStatus(await apiJson('/api/catalog/status', { cache: 'no-store' }));
    } catch (error) {
      renderTask({ stage: '未初始化', percent: 0, message: '请先完成工作区初始化。' });
      ui.statusText.textContent = '当前还没有可用的项目工作区。';
      setNotice(error.message);
    }
  }

  async function pollTask() {
    if (!state.activeTaskId) return;
    try {
      const payload = await apiJson('/api/catalog/tasks/' + state.activeTaskId, {
        cache: 'no-store',
      });
      renderTask(payload);
      if (payload.running) {
        window.setTimeout(pollTask, 400);
        return;
      }
      state.activeTaskId = null;
      await loadStatus();
      setNotice(payload.message || '资质库索引更新完成。');
    } catch (error) {
      setNotice(error.message);
    }
  }

  function renderBatchLabel() {
    ui.deliveryBatchLabel.textContent = state.batchId
      ? '当前批次：' + state.batchName
      : '交付批次尚未建立';
  }

  function restoredCandidate(selection, requestItems) {
    const requestItem = requestItems.find(
      (item) => item.request_item_id === selection.request_item_id
    );
    const fileName = String(selection.archive_file_path || '').split(/[\\/]/).pop();
    return {
      ...selection,
      original_name: requestItem ? requestItem.original_name : selection.archive_name,
      display_name: selection.archive_name,
      file_name: fileName,
      batch_name: selection.archive_batch_name,
      selectable: true,
    };
  }

  function restoreBatch(batch) {
    state.batchId = batch.batch_id;
    state.batchName = batch.display_name;
    state.requestItems = Array.isArray(batch.request_items) ? batch.request_items : [];
    state.selected.clear();
    (batch.selections || []).forEach((selection) => {
      const candidate = restoredCandidate(selection, state.requestItems);
      state.selected.set(candidateKey(candidate), candidate);
    });
    state.missing = (batch.not_delivered_items || [])
      .filter((item) => item.category === 'not_found')
      .map((item) => ({ name: item.original_name, reason: item.reason }));
    renderBatchLabel();
    renderSelected();
    renderMissing();
    renderSummary();
  }

  async function loadLatestBatch() {
    try {
      const batches = await apiJson('/api/delivery/batches', { cache: 'no-store' });
      const active = batches.find(
        (batch) => !['completed', 'partial_completed'].includes(batch.status)
      );
      if (active) {
        restoreBatch(active);
        if (active.status === 'awaiting_confirmation') await openDeliveryPreview();
      }
    } catch (error) {
      setNotice(error.message);
    }
  }

  async function ensureBatch() {
    if (state.batchId) return state.batchId;
    const batch = await apiJson('/api/delivery/batches', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    restoreBatch(batch);
    return state.batchId;
  }

  async function createNewBatch() {
    if (state.batchId && state.selected.size) {
      const confirmed = window.confirm('当前交付批次尚有已选资质，确认另建一个独立批次吗？');
      if (!confirmed) return;
    }
    const name = window.prompt('请输入新交付批次名称；留空则按时间自动生成。', '');
    if (name === null) return;
    const batch = await apiJson('/api/delivery/batches', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: name.trim() || null }),
    });
    state.pending.clear();
    state.groups = [];
    state.missing = [];
    ui.queryInput.value = '';
    restoreBatch(batch);
    updateQueryHint();
    renderResults();
    setNotice('已新建独立交付批次：' + batch.display_name);
  }

  async function patchBatch(batchId, payload) {
    return apiJson('/api/delivery/batches/' + batchId, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  }

  function batchAction(label, handler, primary = false) {
    const button = document.createElement('button');
    button.className = 'btn' + (primary ? ' primary' : '');
    button.type = 'button';
    button.textContent = label;
    button.addEventListener('click', async () => {
      try {
        await handler();
      } catch (error) {
        setNotice(error.message);
      }
    });
    return button;
  }

  async function showBatchSnapshots(batch) {
    const snapshots = await apiJson(
      '/api/delivery/batches/' + batch.batch_id + '/snapshots',
      { cache: 'no-store' }
    );
    const lines = snapshots.map((item) =>
      '版本 ' + item.snapshot_version + '　' + item.created_at + '　' +
      ((item.payload && item.payload.regenerated_artifact) || '完整交付')
    );
    window.alert(lines.length ? lines.join('\n') : '该批次尚无交付快照。');
  }

  async function regenerateBatchArtifact(batch, artifact) {
    const payload = await apiJson(
      '/api/delivery/batches/' + batch.batch_id + '/package/regenerate',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ artifact }),
      }
    );
    if (artifact !== 'all') {
      const names = {
        excel: '资质清单.xlsx',
        txt: '未交付清单.txt',
        zip: '客户交付包.zip',
      };
      const downloadPath = '/api/delivery/batches/' + batch.batch_id +
        '/package/artifacts/' + artifact + '/download';
      const nativeApi = window.pywebview && window.pywebview.api;
      if (nativeApi && nativeApi.save_file) {
        const result = await nativeApi.save_file(
          downloadPath, 'GET', '', names[artifact]
        );
        if (result.status === 'error') {
          throw new Error(result.message || '保存交付文件失败。');
        }
        if (result.status === 'cancelled') {
          setNotice('文件已重新生成，已取消另存。');
          return;
        }
      } else {
        const link = document.createElement('a');
        link.href = downloadPath;
        link.download = names[artifact];
        document.body.appendChild(link);
        link.click();
        link.remove();
      }
      setNotice('已从最近交付快照重新生成并保存：' + names[artifact]);
    } else {
      setNotice('已从最近交付快照重新生成完整交付目录：' + payload.path);
    }
    await loadBatchHistory();
  }

  async function chooseBatchOutput(batch) {
    const picked = await apiJson('/api/system/select-directory', { method: 'POST' });
    if (!picked.selected) return;
    const updated = await patchBatch(batch.batch_id, { output_directory: picked.selected });
    if (state.batchId === updated.batch_id) restoreBatch(updated);
    setNotice('交付输出目录已设置为：' + picked.selected);
    await loadBatchHistory();
  }

  async function openBatchOutput(batch) {
    if (!batch.output_directory) throw new Error('该交付批次还没有输出目录。');
    await apiJson('/api/system/open-path', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: batch.output_directory }),
    });
  }

  function renderBatchHistory(batches) {
    ui.batchList.innerHTML = '';
    if (!batches.length) {
      ui.batchList.innerHTML = '<div class="empty">尚无交付批次。</div>';
      return;
    }
    batches.forEach((batch) => {
      const row = document.createElement('div');
      row.className = 'batch-row';
      const name = document.createElement('div');
      const strong = document.createElement('strong');
      strong.textContent = batch.display_name;
      const path = document.createElement('small');
      path.textContent = batch.output_directory || '尚未设置输出目录';
      name.append(strong, path);
      const status = document.createElement('span');
      status.className = 'chip';
      status.textContent = batch.status;
      const created = document.createElement('small');
      created.textContent = batch.created_at;
      const actions = document.createElement('div');
      actions.className = 'batch-row-actions';
      if (!['completed', 'partial_completed', 'cancelled'].includes(batch.status)) {
        actions.append(batchAction('继续', () => {
          restoreBatch(batch);
          ui.batchManager.hidden = true;
          setNotice('已切换到交付批次：' + batch.display_name);
        }, true));
        actions.append(batchAction('改名', async () => {
          const value = window.prompt('修改交付批次名称', batch.display_name);
          if (value === null || !value.trim()) return;
          const updated = await patchBatch(batch.batch_id, { display_name: value.trim() });
          if (state.batchId === updated.batch_id) restoreBatch(updated);
          await loadBatchHistory();
        }));
        actions.append(batchAction('取消', async () => {
          if (!window.confirm('确认取消该批次吗？已有文件会保留。')) return;
          await apiJson('/api/delivery/batches/' + batch.batch_id + '/cancel', { method: 'POST' });
          if (state.batchId === batch.batch_id) state.batchId = null;
          await loadBatchHistory();
        }));
      }
      if (!['completed', 'partial_completed'].includes(batch.status)) {
        actions.append(batchAction('选目录', () => chooseBatchOutput(batch)));
      }
      if (batch.output_directory) actions.append(batchAction('打开', () => openBatchOutput(batch)));
      if (['completed', 'partial_completed'].includes(batch.status)) {
        actions.append(batchAction('快照', () => showBatchSnapshots(batch)));
        actions.append(batchAction('Excel', () => regenerateBatchArtifact(batch, 'excel')));
        actions.append(batchAction('TXT', () => regenerateBatchArtifact(batch, 'txt')));
        actions.append(batchAction('ZIP', () => regenerateBatchArtifact(batch, 'zip')));
        actions.append(batchAction('重新生成整批', () => regenerateBatchArtifact(batch, 'all')));
      }
      row.append(name, status, created, actions);
      ui.batchList.appendChild(row);
    });
  }

  async function loadBatchHistory() {
    const batches = await apiJson('/api/delivery/batches', { cache: 'no-store' });
    renderBatchHistory(batches);
    ui.batchManager.hidden = false;
  }

  async function ensureRequestItems(queries) {
    await ensureBatch();
    const wanted = new Set(queries.map((item) => item.trim()));
    const existingNames = new Set(
      state.requestItems.map((item) => item.original_name.trim())
    );
    const newNames = queries.filter((name) => !existingNames.has(name.trim()));
    if (newNames.length) {
      const created = await apiJson(
        '/api/delivery/batches/' + state.batchId + '/items',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            items: newNames.map((original_name) => ({ original_name })),
          }),
        }
      );
      state.requestItems.push(...created);
    }
    return state.requestItems.filter((item) => wanted.has(item.original_name.trim()));
  }

  function clearVisibleResults() {
    state.pending.clear();
    state.groups = [];
    state.missing = [];
    renderResults();
    renderMissing();
    renderSummary();
  }

  function renderSummary() {
    ui.currentSourceLabel.textContent = sourceLabel();
    ui.matchedCount.textContent = String(
      state.groups.filter((group) => group.candidate_count > 0).length
    );
    ui.missingCount.textContent = String(state.missing.length);
    ui.pendingCount.textContent = String(state.pending.size);
  }

  function updateResultActionState() {
    const selectableCount = state.groups.reduce(
      (total, group) =>
        total +
        group.candidates.filter((candidate) => {
          const key = candidateKey(candidate);
          return candidate.selectable !== false && !state.selected.has(key) && !state.pending.has(key);
        }).length,
      0
    );
    ui.selectAllButton.disabled = selectableCount === 0;
    ui.selectAllButton.textContent = state.pending.size
      ? '全选本次结果（已勾选 ' + state.pending.size + '）'
      : '全选本次结果';
    ui.confirmButton.disabled = state.pending.size === 0;
  }

  function selectAllCandidates() {
    state.groups.forEach((group) => {
      group.candidates.forEach((candidate) => {
        const key = candidateKey(candidate);
        if (candidate.selectable !== false && !state.selected.has(key)) {
          state.pending.set(key, candidate);
        }
      });
    });
    renderResults();
    renderSummary();
    setNotice('已全选本次检索结果，请确认加入右侧资质清单。');
  }

  function appendCandidate(groupNode, candidate) {
    const key = candidateKey(candidate);
    const row = document.createElement('label');
    row.className = 'candidate' + (candidate.selectable === false ? ' blocked' : '');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = state.pending.has(key) || state.selected.has(key);
    checkbox.disabled = candidate.selectable === false || state.selected.has(key);
    const details = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = candidate.display_name;
    const small = document.createElement('small');
    small.textContent =
      (candidate.stamp_name ? '印章：' + candidate.stamp_name + ' / ' : '') +
      '批次：' + candidate.batch_name + '\n' + candidate.file_name +
      (candidate.selectable === false
        ? '\n不可使用：' + (candidate.restriction_message || '该资质当前不可选择')
        : '');
    details.append(title, small);
    const score = document.createElement('div');
    score.className = 'score';
    score.innerHTML = '<span class="score-label">匹配分</span><span class="score-value">' +
      String(candidate.score) + '</span>';
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) state.pending.set(key, candidate);
      else state.pending.delete(key);
      renderSummary();
      updateResultActionState();
    });
    row.append(checkbox, details, score);
    groupNode.appendChild(row);
  }

  function renderResults() {
    ui.resultList.innerHTML = '';
    if (!state.groups.length) {
      ui.resultEmpty.style.display = 'block';
      ui.resultSummary.textContent = '0 组结果';
      updateResultActionState();
      return;
    }
    ui.resultEmpty.style.display = 'none';
    ui.resultSummary.textContent = String(state.groups.length) + ' 组结果';
    state.groups.forEach((group) => {
      const groupNode = document.createElement('section');
      groupNode.className = 'result-group';
      const head = document.createElement('div');
      head.className = 'result-group-head';
      const title = document.createElement('strong');
      title.textContent = group.original_name;
      const count = document.createElement('span');
      count.textContent = '找到 ' + group.candidate_count + ' 个候选';
      head.append(title, count);
      groupNode.appendChild(head);
      group.candidates.forEach((candidate) => appendCandidate(groupNode, candidate));
      ui.resultList.appendChild(groupNode);
    });
    updateResultActionState();
  }

  async function removeSelection(key, candidate) {
    if (!candidate.selection_id) return;
    try {
      const response = await fetch(
        '/api/delivery/batches/' + state.batchId + '/selections/' + candidate.selection_id,
        { method: 'DELETE' }
      );
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error((payload.error && payload.error.message) || '删除失败。');
      }
      state.selected.delete(key);
      renderResults();
      renderSelected();
      renderSummary();
      setNotice('已删除该资质对应关系。');
    } catch (error) {
      setNotice(error.message);
    }
  }

  function renderSelected() {
    ui.selectedList.innerHTML = '';
    if (!state.selected.size) {
      ui.selectedList.innerHTML = '<div class="empty">尚未选择资质文件。</div>';
    } else {
      state.selected.forEach((candidate, key) => {
        const item = document.createElement('div');
        item.className = 'selected-item';
        const row = document.createElement('div');
        row.className = 'selected-item-row';
        const details = document.createElement('div');
        const title = document.createElement('strong');
        title.textContent = candidate.original_name + ' → ' + candidate.display_name;
        const small = document.createElement('small');
        small.textContent =
          (candidate.source_type === 'merged' ? '需重新盖章 / ' : '已盖章可直接交付 / ') +
          '批次：' + candidate.batch_name + '\n' + candidate.file_name;
        const button = document.createElement('button');
        button.className = 'text-btn';
        button.type = 'button';
        button.textContent = '×';
        button.addEventListener('click', () => removeSelection(key, candidate));
        details.append(title, small);
        row.append(details, button);
        item.appendChild(row);
        ui.selectedList.appendChild(item);
      });
    }
    ui.selectedCountBadge.textContent = String(state.selected.size) + ' 份';
    updateActionState();
  }

  function renderMissing() {
    ui.missingList.innerHTML = '';
    if (!state.missing.length) {
      ui.missingList.innerHTML = '<div class="empty">完成搜索后在这里列出未找到项。</div>';
    } else {
      state.missing.forEach((entry) => {
        const item = document.createElement('div');
        item.className = 'missing-item';
        const title = document.createElement('strong');
        title.textContent = entry.name;
        const small = document.createElement('small');
        small.textContent = entry.reason || sourceLabel() + ' 资质库中未找到匹配文件。';
        item.append(title, small);
        ui.missingList.appendChild(item);
      });
    }
    ui.missingCountBadge.textContent = String(state.missing.length) + ' 项';
  }

  function updateActionState() {
    const candidates = Array.from(state.selected.values());
    const direct = candidates.some((item) => item.processing_route === 'direct');
    const restamp = candidates.some((item) => item.processing_route === 'restamp');
    ui.clearButton.disabled = candidates.length === 0;
    ui.nextButton.disabled = candidates.length === 0;
    ui.selectedTitle.textContent = restamp ? '已选交付资质' : '已选资质';
    ui.selectedCopy.textContent = restamp
      ? '已合并文件会进入选章流程，已盖章文件直接加入同一交付批次。'
      : '已盖章文件会直接复制到交付目录并生成客户交付包。';
    if (direct && restamp) ui.nextButton.textContent = '准备交付并选择印章';
    else if (restamp) ui.nextButton.textContent = '下一步：选择印章';
    else ui.nextButton.textContent = '下一步：核对交付清单';
  }

  async function handleSearch() {
    const queries = parseQueries();
    updateQueryHint();
    if (!queries.length) {
      setNotice('请至少输入一个产品关键字，或先导入 Excel 名单。');
      return;
    }
    ui.searchButton.disabled = true;
    setNotice('正在建立交付批次并检索 ' + queries.length + ' 个名称...');
    try {
      const items = await ensureRequestItems(queries);
      const payload = await apiJson(
        '/api/delivery/batches/' + state.batchId + '/search',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            request_item_ids: items.map((item) => item.request_item_id),
            source_type: state.sourceType,
            stamp_name: state.sourceType === 'stamped' ? ui.stampFilter.value || null : null,
          }),
        }
      );
      state.pending.clear();
      state.groups = (payload.results || []).map((group) => ({
        ...group,
        candidates: (group.candidates || []).map((candidate) => ({
          ...candidate,
          request_item_id: group.request_item_id,
          original_name: group.original_name,
          catalog_document_id: candidate.document_id,
          processing_route: candidate.source_type === 'merged' ? 'restamp' : 'direct',
        })),
      }));
      state.missing = state.groups
        .filter((group) => group.candidate_count === 0)
        .map((group) => ({
          name: group.original_name,
          reason: sourceLabel() + '资质库中没有找到候选资质。',
        }));
      renderResults();
      renderMissing();
      renderSummary();
      setNotice(
        '检索完成：' + state.groups.length + ' 项，未找到 ' + state.missing.length + ' 项。'
      );
    } catch (error) {
      setNotice(error.message);
    } finally {
      ui.searchButton.disabled = false;
    }
  }

  async function confirmSelections() {
    if (!state.pending.size) return;
    ui.confirmButton.disabled = true;
    const failed = [];
    for (const [key, candidate] of Array.from(state.pending.entries())) {
      try {
        const selection = await apiJson(
          '/api/delivery/batches/' + state.batchId + '/selections',
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              request_item_id: candidate.request_item_id,
              catalog_document_id: candidate.catalog_document_id || candidate.document_id,
              source_type: candidate.source_type,
              file_path: candidate.file_path,
              file_name: candidate.file_name,
              display_name: candidate.display_name,
              batch_name: candidate.batch_name,
              stamp_name: candidate.stamp_name,
            }),
          }
        );
        state.selected.set(key, {
          ...candidate,
          ...selection,
          display_name: selection.archive_name,
          batch_name: selection.archive_batch_name,
        });
        state.pending.delete(key);
      } catch (error) {
        failed.push(candidate.original_name + '：' + error.message);
      }
    }
    renderResults();
    renderSelected();
    renderSummary();
    setNotice(
      failed.length
        ? '部分对应关系未保存：' + failed.join('；')
        : '已保存客户名称与归档库名称的对应关系。'
    );
  }

  async function importExcel(file) {
    if (!file) return;
    ui.excelImportButton.disabled = true;
    setNotice('正在导入 Excel 名单...');
    try {
      await ensureBatch();
      const items = await apiJson(
        '/api/delivery/batches/' + state.batchId + '/items/import-excel',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: await file.arrayBuffer(),
        }
      );
      state.requestItems.push(...items);
      const names = parseQueries();
      items.forEach((item) => {
        if (!names.includes(item.original_name)) names.push(item.original_name);
      });
      ui.queryInput.value = names.join('\n');
      updateQueryHint();
      setNotice('已导入 ' + items.length + ' 条商品，可选择资质来源后开始检索。');
    } catch (error) {
      setNotice(error.message);
    } finally {
      ui.excelInput.value = '';
      ui.excelImportButton.disabled = false;
    }
  }

  async function prepareDirect(retryFailedOnly = false) {
    return apiJson('/api/delivery/batches/' + state.batchId + '/prepare-direct', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ retry_failed_only: retryFailedOnly }),
    });
  }

  function renderDeliveryPreview(preview) {
    state.preview = preview;
    ui.reviewBatchName.textContent = '当前批次：' + (preview.batch_name || state.batchName);
    ui.reviewRowCount.textContent = String(preview.row_count || 0) + ' 行';
    ui.reviewMissingCount.textContent = String(preview.missing_field_count || 0) + ' 个空值';
    ui.reviewUndeliveredCount.textContent = String(preview.not_delivered_count || 0) + ' 项未交付';
    ui.reviewFailedCount.textContent = String(preview.failed_selection_count || 0) + ' 项处理失败';
    ui.reviewRetryButton.hidden = Number(preview.direct_failed_selection_count || 0) === 0;
    ui.reviewTableHead.innerHTML = '';
    ui.reviewTableBody.innerHTML = '';
    (preview.headers || []).forEach((header) => {
      const cell = document.createElement('th');
      cell.textContent = header;
      ui.reviewTableHead.appendChild(cell);
    });
    (preview.rows || []).forEach((row) => {
      const tableRow = document.createElement('tr');
      (preview.headers || []).forEach((header) => {
        const field = row.fields[header];
        const cell = document.createElement('td');
        cell.className = field.status || '';
        const input = document.createElement('input');
        input.className = 'review-input';
        input.value = field.value || '';
        input.dataset.selectionId = row.selection_id;
        input.dataset.fieldName = header;
        input.dataset.original = field.value || '';
        if (header === '归档库商品名称') input.readOnly = true;
        input.addEventListener('focus', () => {
          state.activeReviewInput = input.readOnly ? null : input;
        });
        input.addEventListener('input', () => {
          input.dataset.dirty = String(input.value !== input.dataset.original);
          if (!input.readOnly && input.dataset.dirty === 'true') cell.className = 'overridden';
        });
        const source = document.createElement('span');
        source.className = 'field-source';
        source.textContent = field.source || '';
        cell.append(input, source);
        tableRow.appendChild(cell);
      });
      ui.reviewTableBody.appendChild(tableRow);
    });
  }

  async function openDeliveryPreview() {
    if (!state.batchId) return;
    setNotice('正在读取交付清单...');
    const preview = await apiJson(
      '/api/delivery/batches/' + state.batchId + '/package/preview',
      { cache: 'no-store' }
    );
    renderDeliveryPreview(preview);
    ui.searchWorkspace.hidden = true;
    ui.deliveryReview.hidden = false;
    setNotice('交付清单已加载，请核对黄色空值和本批次临时修改。');
  }

  function pendingPreviewUpdates() {
    return Array.from(ui.reviewTableBody.querySelectorAll('.review-input'))
      .filter((input) => !input.readOnly && input.dataset.dirty === 'true')
      .map((input) => ({
        selection_id: input.dataset.selectionId,
        field_name: input.dataset.fieldName,
        value: input.value,
      }));
  }

  async function savePreviewChanges() {
    const updates = pendingPreviewUpdates();
    if (!updates.length) return state.preview;
    const preview = await apiJson(
      '/api/delivery/batches/' + state.batchId + '/package/overrides',
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ updates, operator: '本机用户' }),
      }
    );
    renderDeliveryPreview(preview);
    setNotice('已保存 ' + updates.length + ' 项本批次临时修改，正式监控数据库未改变。');
    return preview;
  }

  async function generateFromPreview() {
    ui.reviewGenerateButton.disabled = true;
    ui.reviewSaveButton.disabled = true;
    try {
      const preview = await savePreviewChanges();
      const hasMissing = Number(preview.missing_field_count || 0) > 0;
      const hasUndelivered = Number(preview.not_delivered_count || 0) > 0;
      if (hasMissing && !window.confirm('清单仍有空值，确认保留空值并继续生成吗？')) return;
      if (hasUndelivered && !window.confirm('本批次存在未交付项目，确认排除并生成部分交付包吗？')) return;
      setNotice('正在生成客户交付包...');
      await createPackage(hasUndelivered, hasMissing);
      const saved = await downloadPackage();
      setNotice(saved === 'cancelled' ? '已取消保存交付包。' : '客户交付包已生成并保存。');
    } catch (error) {
      setNotice(error.message);
    } finally {
      ui.reviewGenerateButton.disabled = false;
      ui.reviewSaveButton.disabled = false;
    }
  }

  async function saveFormalReviewField() {
    const input = state.activeReviewInput;
    if (!input) throw new Error('请先点击一个需要正式修正的证件字段。');
    const fieldName = input.dataset.fieldName;
    if (fieldName === '客户输入商品名称') {
      throw new Error('客户输入名称只属于本交付批次，不能写回正式监控数据库。');
    }
    if (!input.value.trim()) throw new Error('正式修正值不能为空。');
    const reviewer = window.prompt('请输入本次正式修正的操作人。', '本机用户');
    if (reviewer === null || !reviewer.trim()) return;
    const reason = window.prompt('请输入正式修正原因。', '对照证件原件人工确认');
    if (reason === null || !reason.trim()) return;
    const confirmed = window.confirm(
      '该操作会写入正式监控数据库并锁定此文件版本的字段。确认继续吗？'
    );
    if (!confirmed) return;
    const preview = await apiJson(
      '/api/delivery/batches/' + state.batchId + '/package/formal-correction',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          selection_id: input.dataset.selectionId,
          field_name: fieldName,
          value: input.value,
          reviewer: reviewer.trim(),
          reason: reason.trim(),
        }),
      }
    );
    state.activeReviewInput = null;
    renderDeliveryPreview(preview);
    setNotice('正式字段已修正并留下人工审核记录：' + fieldName);
  }

  async function createPackage(confirmPartial = false, confirmIncomplete = false) {
    try {
      return await apiJson('/api/delivery/batches/' + state.batchId + '/package', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          confirm_partial: confirmPartial,
          confirm_incomplete_fields: confirmIncomplete,
        }),
      });
    } catch (error) {
      if (!confirmPartial && error.message.includes('未交付项目')) {
        if (!window.confirm(error.message + '\n\n确认排除这些项目并生成部分交付包吗？')) {
          throw new Error('已取消生成部分交付包。');
        }
        return createPackage(true, confirmIncomplete);
      }
      if (!confirmIncomplete && error.message.includes('字段为空')) {
        if (!window.confirm(error.message + '\n\n确认保留空值并继续生成吗？')) {
          throw new Error('已取消生成字段不完整的交付包。');
        }
        return createPackage(confirmPartial, true);
      }
      throw error;
    }
  }

  async function downloadPackage() {
    const path = '/api/delivery/batches/' + state.batchId + '/package/download';
    const nativeApi = window.pywebview && window.pywebview.api;
    if (nativeApi && nativeApi.save_file) {
      const result = await nativeApi.save_file(path, 'GET', '', '客户交付包.zip');
      if (result.status === 'error') throw new Error(result.message || '保存交付包失败。');
      return result.status;
    }
    const response = await fetch(path);
    if (!response.ok) throw new Error('下载交付包失败。');
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = '客户交付包.zip';
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    return 'saved';
  }

  async function handleNext() {
    if (!state.selected.size || !state.batchId) return;
    const selections = Array.from(state.selected.values());
    const hasDirect = selections.some((item) => item.processing_route === 'direct');
    const hasRestamp = selections.some((item) => item.processing_route === 'restamp');
    ui.nextButton.disabled = true;
    try {
      if (hasDirect) {
        setNotice('正在提取已盖章资质...');
        await prepareDirect();
      }
      if (hasRestamp) {
        setNotice('正在把已合并资质送入盖章流程...');
        const payload = await apiJson(
          '/api/delivery/batches/' + state.batchId + '/prepare-restamp',
          { method: 'POST' }
        );
        window.sessionStorage.setItem(
          'phase2MergedSelection',
          JSON.stringify({ ...payload, batch_id: state.batchId })
        );
        window.location.href = '/?handoff=phase2-merged';
        return;
      }
      await openDeliveryPreview();
    } catch (error) {
      setNotice(error.message);
    } finally {
      updateActionState();
    }
  }

  ui.queryInput.addEventListener('input', updateQueryHint);
  ui.newBatchButton.addEventListener('click', async () => {
    try { await createNewBatch(); } catch (error) { setNotice(error.message); }
  });
  ui.batchHistoryButton.addEventListener('click', async () => {
    try { await loadBatchHistory(); } catch (error) { setNotice(error.message); }
  });
  ui.closeBatchManagerButton.addEventListener('click', () => {
    ui.batchManager.hidden = true;
  });
  ui.searchButton.addEventListener('click', handleSearch);
  ui.excelImportButton.addEventListener('click', () => ui.excelInput.click());
  ui.excelInput.addEventListener('change', () => importExcel(ui.excelInput.files[0]));
  ui.selectAllButton.addEventListener('click', selectAllCandidates);
  ui.confirmButton.addEventListener('click', confirmSelections);
  ui.nextButton.addEventListener('click', handleNext);
  ui.reviewBackButton.addEventListener('click', () => {
    ui.deliveryReview.hidden = true;
    ui.searchWorkspace.hidden = false;
    setNotice('已返回资质选择，当前交付清单修改仍保留。');
  });
  ui.reviewSaveButton.addEventListener('click', async () => {
    ui.reviewSaveButton.disabled = true;
    try {
      await savePreviewChanges();
    } catch (error) {
      setNotice(error.message);
    } finally {
      ui.reviewSaveButton.disabled = false;
    }
  });
  ui.reviewGenerateButton.addEventListener('click', generateFromPreview);
  ui.reviewRetryButton.addEventListener('click', async () => {
    ui.reviewRetryButton.disabled = true;
    try {
      const result = await prepareDirect(true);
      await openDeliveryPreview();
      setNotice(
        result.failed_selection_count
          ? '失败文件重试完成，仍有 ' + result.failed_selection_count + ' 项失败。'
          : '失败文件已经全部重新提取成功。'
      );
    } catch (error) {
      setNotice(error.message);
    } finally {
      ui.reviewRetryButton.disabled = false;
    }
  });
  ui.reviewFormalButton.addEventListener('click', async () => {
    ui.reviewFormalButton.disabled = true;
    try { await saveFormalReviewField(); } catch (error) { setNotice(error.message); }
    finally { ui.reviewFormalButton.disabled = false; }
  });
  ui.clearButton.addEventListener('click', async () => {
    if (!state.selected.size) return;
    if (!window.confirm('确定清空当前交付批次的全部已选对应关系吗？')) return;
    for (const [key, candidate] of Array.from(state.selected.entries())) {
      await removeSelection(key, candidate);
    }
  });
  ui.sourceButtons.forEach((button) => {
    button.addEventListener('click', () => {
      ui.sourceButtons.forEach((item) => item.classList.remove('active'));
      button.classList.add('active');
      state.sourceType = button.dataset.source;
      ui.stampFilterWrap.style.visibility = state.sourceType === 'stamped' ? 'visible' : 'hidden';
      clearVisibleResults();
      updateActionState();
      setNotice('已切换到“' + sourceLabel() + '”，当前批次已选资质不会清空。');
    });
  });
  ui.stampFilter.addEventListener('change', () => {
    clearVisibleResults();
    setNotice('印章筛选已切换，请重新检索。');
  });
  ui.refreshButton.addEventListener('click', async () => {
    await loadStatus();
    setNotice('当前资质库状态已刷新。');
  });
  ui.rebuildButton.addEventListener('click', async () => {
    try {
      const payload = await apiJson('/api/catalog/rebuild', { method: 'POST' });
      state.activeTaskId = payload.task_id;
      renderTask({ stage: '准备中', percent: 0, message: '正在启动索引任务。', running: true });
      window.setTimeout(pollTask, 250);
    } catch (error) {
      setNotice(error.message);
    }
  });

  updateQueryHint();
  renderBatchLabel();
  renderSummary();
  renderResults();
  renderSelected();
  renderMissing();
  updateActionState();
  loadStatus();
  loadLatestBatch();
})();
