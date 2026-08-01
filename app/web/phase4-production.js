(() => {
  'use strict';

  const api = async (url, options = {}) => {
    const response = await fetch(url, {
      ...options,
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error?.message || '操作未完成，请稍后重试。');
    return payload;
  };

  const showMessage = (message) => {
    let toast = document.getElementById('phase4ProductionToast');
    if (!toast) {
      toast = document.createElement('div');
      toast.id = 'phase4ProductionToast';
      toast.className = 'phase4-toast';
      document.body.appendChild(toast);
    }
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(window.phase4ProductionToastTimer);
    window.phase4ProductionToastTimer = window.setTimeout(() => { toast.hidden = true; }, 3200);
  };

  const pickDirectory = async () => (await api('/api/system/select-directory', { method: 'POST' })).selected;
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"]/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[character]));
  let collaborationStatus = null;

  const pathField = (label, id) => '<div class="field"><label>' + label + '</label><div class="phase4-path-control"><input id="' + id + '" placeholder="可手动输入，也可选择路径"><button class="btn" type="button" data-phase4-pick="' + id + '">选择路径</button></div></div>';

  function repositoryEndpoint(repositoryId) {
    return collaborationStatus?.config?.[repositoryId] || {};
  }

  function renderTerminalRows(terminals) {
    const target = document.getElementById('phase4TerminalRows');
    if (!target) return;
    if (!terminals.length) {
      target.innerHTML = '<div class="phase4-terminal-row"><span>暂无已连接终端</span><span>-</span><span>-</span><span>-</span></div>';
      return;
    }
    target.innerHTML = terminals.map((item) => {
      const repository = { local: '本地单机', lan: '局域网 / NAS', wecom: '企业微信微盘' }[item.repository_id] || item.repository_id;
      const terminalName = item.terminal_name + (item.is_current ? '（本机）' : '');
      const statusText = (item.online ? '在线' : '离线') + ' · ' + item.timestamp.replace('T', ' ').slice(0, 19);
      return '<div class="phase4-terminal-row' + (item.is_current ? ' current' : '') + '"><strong>' + escapeHtml(terminalName) + '</strong><span>' + escapeHtml(repository) + '</span><span>' + escapeHtml(item.project_root) + '</span><span class="' + (item.online ? 'online' : 'offline') + '">' + escapeHtml(statusText) + '</span></div>';
    }).join('');
  }

  async function loadTerminals() {
    try {
      const result = await api('/api/collaboration/terminals');
      renderTerminalRows(result.terminals || []);
    } catch (error) {
      renderTerminalRows([]);
    }
  }

  function fillAdminConfig() {
    const config = collaborationStatus?.config || {};
    const lan = config.lan || {};
    const wecom = config.wecom || {};
    const values = {
      phase4LanRoot: lan.archive_root || '',
      phase4WecomSource: wecom.source_root || '',
      phase4WecomRoot: wecom.archive_root || '',
    };
    Object.entries(values).forEach(([id, value]) => { const input = document.getElementById(id); if (input) input.value = value; });
    const lanEnabled = document.getElementById('phase4LanEnabled');
    const wecomEnabled = document.getElementById('phase4WecomEnabled');
    if (lanEnabled) lanEnabled.checked = Boolean(lan.enabled);
    if (wecomEnabled) wecomEnabled.checked = Boolean(wecom.enabled);
    const targets = new Set(config.default_upload_targets || []);
    const lanTarget = document.getElementById('phase4TargetLan');
    const wecomTarget = document.getElementById('phase4TargetWecom');
    if (lanTarget) lanTarget.checked = targets.has('lan');
    if (wecomTarget) wecomTarget.checked = targets.has('wecom');
    const readScope = document.getElementById('phase4DefaultScope');
    if (readScope) readScope.value = config.default_read_scope || 'local';
    const autoSync = document.getElementById('phase4AutoSync');
    if (autoSync) autoSync.checked = (config.sync_policy?.mode || 'auto') === 'auto';
  }

  function setAdminUnlocked(unlocked) {
    const body = document.getElementById('phase4AdminBody');
    const lockText = document.getElementById('phase4LockText');
    const unlockButton = document.getElementById('phase4Unlock');
    const initialized = Boolean(collaborationStatus?.admin_initialized);
    if (body) body.classList.toggle('open', unlocked);
    if (lockText) lockText.textContent = unlocked ? '管理员配置已解锁' : (initialized ? '管理员配置已锁定' : '尚未建立管理员配置');
    if (unlockButton) {
      unlockButton.textContent = unlocked ? '锁定配置' : (initialized ? '解锁配置' : '创建管理员密码');
      unlockButton.disabled = false;
    }
  }

  function closeAdminPasswordModal() {
    const modal = document.getElementById('phase4AdminPasswordModal');
    if (!modal) return;
    modal.classList.remove('open');
    modal.hidden = true;
    ['phase4AdminPassword', 'phase4AdminPasswordRepeat'].forEach((id) => {
      const input = document.getElementById(id);
      if (input) input.value = '';
    });
  }

  function openAdminPasswordModal() {
    const modal = document.getElementById('phase4AdminPasswordModal');
    if (!modal) return;
    const initialized = Boolean(collaborationStatus?.admin_initialized);
    const title = document.getElementById('phase4AdminPasswordTitle');
    const copy = document.getElementById('phase4AdminPasswordCopy');
    const repeatField = document.getElementById('phase4AdminPasswordRepeatField');
    const firstGate = document.getElementById('phase4FirstAdminGate');
    const firstConfirm = document.getElementById('phase4FirstAdminConfirm');
    const confirmButton = document.getElementById('phase4AdminPasswordConfirm');
    const password = document.getElementById('phase4AdminPassword');
    title.textContent = initialized ? '解锁管理员配置' : '创建管理员密码';
    copy.textContent = initialized ? '请输入统一管理员密码，验证通过后才能修改资料库配置。' : '这是首台配置电脑。管理员密码建立后，其他终端使用同一密码加入资料库。';
    repeatField.hidden = initialized;
    firstGate.hidden = initialized;
    firstConfirm.checked = false;
    confirmButton.textContent = initialized ? '确认解锁' : '确认创建';
    password.autocomplete = initialized ? 'current-password' : 'new-password';
    modal.hidden = false;
    modal.classList.add('open');
    window.setTimeout(() => password.focus(), 0);
  }

  async function submitAdminPassword() {
    const initialized = Boolean(collaborationStatus?.admin_initialized);
    const password = document.getElementById('phase4AdminPassword').value;
    const repeated = document.getElementById('phase4AdminPasswordRepeat').value;
    const firstConfirm = document.getElementById('phase4FirstAdminConfirm');
    if (!password) throw new Error('请输入管理员密码。');
    if (!initialized && password !== repeated) throw new Error('两次输入的管理员密码不一致。');
    if (!initialized && !firstConfirm.checked) throw new Error('请确认这是首台配置电脑；已有资料库请先读取配置。');
    const endpoint = initialized ? '/api/collaboration/admin/unlock' : '/api/collaboration/admin/bootstrap';
    const payload = initialized ? { password } : { password, confirm_first_terminal: true };
    const result = await api(endpoint, { method: 'POST', body: JSON.stringify(payload) });
    closeAdminPasswordModal();
    if (result.recovery_key) showMessage('管理员已建立。恢复密钥：' + result.recovery_key);
    await refreshCollaborationStatus();
    await loadTerminals();
  }

  async function refreshCollaborationStatus() {
    collaborationStatus = await api('/api/collaboration/status');
    fillAdminConfig();
    setAdminUnlocked(Boolean(collaborationStatus.admin_unlocked));
    document.querySelectorAll('[data-phase4-terminal-name]').forEach((node) => { node.textContent = collaborationStatus.terminal_name || '本机终端'; });
    updateRepositoryBars();
    return collaborationStatus;
  }

  async function saveAdminConfig() {
    const lanEnabled = document.getElementById('phase4LanEnabled').checked;
    const wecomEnabled = document.getElementById('phase4WecomEnabled').checked;
    let scope = document.getElementById('phase4DefaultScope').value;
    if (!lanEnabled && !wecomEnabled) scope = 'local';
    if (scope === 'local' && (lanEnabled || wecomEnabled)) scope = lanEnabled && wecomEnabled ? 'all_remote' : (lanEnabled ? 'lan' : 'wecom');
    const targets = [];
    if (lanEnabled && document.getElementById('phase4TargetLan').checked) targets.push('lan');
    if (wecomEnabled && document.getElementById('phase4TargetWecom').checked) targets.push('wecom');
    const payload = {
      lan: { enabled: lanEnabled, display_name: '局域网 / NAS', archive_root: document.getElementById('phase4LanRoot').value.trim() || null, source_root: null },
      wecom: { enabled: wecomEnabled, display_name: '企业微信微盘', archive_root: document.getElementById('phase4WecomRoot').value.trim() || null, source_root: document.getElementById('phase4WecomSource').value.trim() || null },
      default_upload_targets: targets,
      default_read_scope: scope,
      sync_policy: { mode: document.getElementById('phase4AutoSync').checked ? 'auto' : 'manual', retry_failed: true },
    };
    await api('/api/collaboration/config', { method: 'PUT', body: JSON.stringify(payload) });
    await refreshCollaborationStatus();
    showMessage('资料库配置已保存。');
  }

  async function pullSharedConfiguration(repositoryId, archiveRoot) {
    if (!archiveRoot) throw new Error('请先填写已有资料库的归档总文件夹路径。');
    const result = await api('/api/collaboration/config/pull', {
      method: 'POST',
      body: JSON.stringify({ repository_id: repositoryId, archive_root: archiveRoot }),
    });
    await refreshCollaborationStatus();
    showMessage(result.message);
    return result;
  }

  async function pullConfiguredRepositories() {
    const config = collaborationStatus?.config || {};
    for (const repositoryId of ['lan', 'wecom']) {
      const endpoint = config[repositoryId] || {};
      if (!endpoint.enabled || !endpoint.archive_root) continue;
      try {
        const result = await api('/api/collaboration/config/pull', {
          method: 'POST',
          body: JSON.stringify({ repository_id: repositoryId, archive_root: endpoint.archive_root }),
        });
        if (result.configuration_updated || result.administrator_imported) {
          await refreshCollaborationStatus();
        }
      } catch (error) {
        // 保留最后一次有效配置，资料库暂时不可用时不打断原有本地流程。
      }
    }
  }

  async function testRepository(repositoryId) {
    const inputId = repositoryId === 'lan' ? 'phase4LanRoot' : 'phase4WecomRoot';
    const archiveRoot = document.getElementById(inputId).value.trim();
    if (!archiveRoot) throw new Error('请先填写归档总文件夹路径。');
    const result = await api('/api/collaboration/repositories/test', { method: 'POST', body: JSON.stringify({ repository_id: repositoryId, archive_root: archiveRoot }) });
    showMessage(result.message || (result.status === 'normal' ? '资料库连接正常。' : '资料库连接异常。'));
  }

  function installAdminPanel() {
    const panel = document.getElementById('initPanel');
    if (!panel || document.getElementById('phase4AdminPanel')) return;
    const section = document.createElement('section');
    section.id = 'phase4AdminPanel';
    section.className = 'phase4-admin-panel';
    section.innerHTML = '<div class="phase4-admin-head"><div><h3>管理员资料库配置</h3><p>未配置远程资料库时，平台继续按当前单机版运行。</p></div><span class="phase4-badge">管理员设置</span></div>' +
      '<div class="phase4-lock"><div class="phase4-lock-copy"><strong id="phase4LockText">管理员配置已锁定</strong><span>已有资料库请先读取配置，再用统一密码解锁。</span></div><button class="btn" id="phase4Unlock" type="button">解锁配置</button></div>' +
      '<div class="phase4-join"><div><strong>并入已有资料库</strong><span>新电脑先读取资料库配置，再使用统一管理员密码解锁。</span></div><select id="phase4JoinRepository" class="select"><option value="lan">局域网 / NAS</option><option value="wecom">企业微信微盘</option></select><div class="phase4-path-control"><input id="phase4JoinRoot" placeholder="可手动输入归档总文件夹，也可选择路径"><button class="btn" type="button" data-phase4-pick="phase4JoinRoot">选择路径</button></div><button class="btn" id="phase4PullConfig" type="button">读取已有配置</button></div>' +
      '<div class="phase4-admin-body" id="phase4AdminBody"><div class="phase4-path-grid">' + pathField('局域网 / NAS 归档总文件夹', 'phase4LanRoot') + pathField('企业微信微盘源文件路径', 'phase4WecomSource') + pathField('企业微信微盘归档总文件夹', 'phase4WecomRoot') + '</div>' +
      '<div class="phase4-config-row"><div class="phase4-checks"><label><input id="phase4LanEnabled" type="checkbox"> 启用局域网 / NAS</label><label><input id="phase4WecomEnabled" type="checkbox"> 启用企业微信微盘</label><label><input id="phase4TargetLan" type="checkbox"> 归档后上传局域网</label><label><input id="phase4TargetWecom" type="checkbox"> 归档后上传微盘</label><label><input id="phase4AutoSync" type="checkbox" checked> 自动上传</label></div><div class="phase4-actions"><select id="phase4DefaultScope" class="select"><option value="local">本地单机</option><option value="lan">局域网 / NAS</option><option value="wecom">企业微信微盘</option><option value="all_remote">全部正式资料库</option></select></div></div>' +
      '<div class="phase4-config-row"><div><strong>统一归档结构</strong><small>归档总文件夹下自动使用：合并完成 / 已盖章的 / 数据库；已盖章的再按印章名称和日期批次分类。</small></div><div class="phase4-actions"><button class="btn" id="phase4TestLan" type="button">测试局域网</button><button class="btn" id="phase4TestWecom" type="button">测试微盘</button><button class="btn" id="phase4SaveConfig" type="button">保存配置</button><button class="btn primary" id="phase4PublishConfig" type="button">发布到资料库</button></div></div>' +
      '<div class="phase4-terminals"><div class="phase4-terminal-row"><span>已并入终端平台</span><span>连接资料库</span><span>本地缓存工作区</span><span>最后在线</span></div><div id="phase4TerminalRows"></div></div></div>' +
      '<div class="phase4-password-modal" id="phase4AdminPasswordModal" hidden><div class="phase4-password-dialog" role="dialog" aria-modal="true" aria-labelledby="phase4AdminPasswordTitle"><div class="phase4-password-dialog-head"><div><h3 id="phase4AdminPasswordTitle">解锁管理员配置</h3><p id="phase4AdminPasswordCopy">请输入管理员密码。</p></div><button class="phase4-dialog-close" id="phase4AdminPasswordCancelIcon" type="button" aria-label="关闭">×</button></div><div class="phase4-password-dialog-body"><label class="phase4-password-field"><span>管理员密码</span><div><input id="phase4AdminPassword" type="password" autocomplete="current-password" placeholder="请输入管理员密码"><button class="btn phase4-password-toggle" id="phase4TogglePassword" type="button">显示</button></div></label><label class="phase4-password-field" id="phase4AdminPasswordRepeatField"><span>再次输入密码</span><input id="phase4AdminPasswordRepeat" type="password" autocomplete="new-password" placeholder="请再次输入管理员密码"></label><label id="phase4FirstAdminGate" class="phase4-first-admin"><input id="phase4FirstAdminConfirm" type="checkbox"> 确认这是首台配置电脑，需要新建管理员密码</label></div><div class="phase4-password-dialog-actions"><button class="btn" id="phase4AdminPasswordCancel" type="button">取消</button><button class="btn primary" id="phase4AdminPasswordConfirm" type="button">确认解锁</button></div></div></div>';
    panel.appendChild(section);
    section.querySelectorAll('[data-phase4-pick]').forEach((button) => button.addEventListener('click', async () => {
      try { const selected = await pickDirectory(); if (selected) document.getElementById(button.dataset.phase4Pick).value = selected; } catch (error) { showMessage(error.message); }
    }));
    document.getElementById('phase4TogglePassword').addEventListener('click', () => {
      const inputs = [
        document.getElementById('phase4AdminPassword'),
        document.getElementById('phase4AdminPasswordRepeat'),
      ];
      const show = inputs[0].type === 'password';
      inputs.forEach((input) => { input.type = show ? 'text' : 'password'; });
      document.getElementById('phase4TogglePassword').textContent = show ? '隐藏' : '显示';
    });
    document.getElementById('phase4Unlock').addEventListener('click', async () => {
      try {
        if (collaborationStatus?.admin_unlocked) {
          await api('/api/collaboration/admin/lock', { method: 'POST' });
          await refreshCollaborationStatus();
          await loadTerminals();
        } else {
          openAdminPasswordModal();
        }
      } catch (error) { showMessage(error.message); }
    });
    ['phase4AdminPasswordCancel', 'phase4AdminPasswordCancelIcon'].forEach((id) => {
      document.getElementById(id).addEventListener('click', closeAdminPasswordModal);
    });
    document.getElementById('phase4AdminPasswordConfirm').addEventListener('click', () => {
      submitAdminPassword().catch((error) => showMessage(error.message));
    });
    const passwordModal = document.getElementById('phase4AdminPasswordModal');
    passwordModal.addEventListener('click', (event) => {
      if (event.target === passwordModal) closeAdminPasswordModal();
    });
    passwordModal.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeAdminPasswordModal();
      if (event.key === 'Enter' && event.target.tagName === 'INPUT' && event.target.type !== 'checkbox') {
        event.preventDefault();
        submitAdminPassword().catch((error) => showMessage(error.message));
      }
    });
    document.getElementById('phase4PullConfig').addEventListener('click', async () => {
      try {
        const repositoryId = document.getElementById('phase4JoinRepository').value;
        const archiveRoot = document.getElementById('phase4JoinRoot').value.trim();
        await pullSharedConfiguration(repositoryId, archiveRoot);
      } catch (error) { showMessage(error.message); }
    });
    document.getElementById('phase4SaveConfig').addEventListener('click', () => saveAdminConfig().catch((error) => showMessage(error.message)));
    document.getElementById('phase4PublishConfig').addEventListener('click', async () => {
      try { await saveAdminConfig(); const result = await api('/api/collaboration/config/publish', { method: 'POST' }); showMessage('配置已发布到：' + (result.published_targets.join('、') || '无')); await loadTerminals(); } catch (error) { showMessage(error.message); }
    });
    document.getElementById('phase4TestLan').addEventListener('click', () => testRepository('lan').catch((error) => showMessage(error.message)));
    document.getElementById('phase4TestWecom').addEventListener('click', () => testRepository('wecom').catch((error) => showMessage(error.message)));
  }

  function sourceCard(id, title, copy, buttonText, kind) {
    const card = document.createElement('div');
    card.className = 'phase4-source-card ' + (kind === 'source' ? 'pending' : 'merged');
    card.innerHTML = '<h3>' + title + '</h3><p>' + copy + '</p><div class="direct-upload"><div class="drop-icon">' + (kind === 'source' ? '盘' : 'PDF') + '</div><strong>只复制到本地工作区</strong><button class="btn" id="' + id + '" type="button">' + buttonText + '</button></div>';
    return card;
  }

  async function applyRemoteMergedResult(result, selected) {
    state.mode = 'merged';
    state.mergedPath = result.destination_directory;
    state.sourcePath = '';
    mergedName.textContent = typeof fileName === 'function' ? fileName(selected) : selected;
    mergedCount.textContent = result.file_count + ' 个 PDF 已导入';
    mergedReady.classList.add('show');
    pendingReady.classList.remove('show');
    prepareNext.disabled = false;
    setStage(stageUpload, 'active');
    setStage(stageStamp, 'locked');
    summaryRoute.textContent = '历史合并归档返工';
    summaryProducts.textContent = '跳过原始合并';
    summaryMerged.textContent = result.file_count + ' 个 PDF';
    stampFiles.textContent = result.file_count;
    summaryNote.textContent = '历史合并归档已复制到当前工作区，可直接归档或继续选择印章。';
    showPanel('uploadPanel');
    await recordAction(
      '选择远端合并归档',
      'success',
      '来源=' + selected + '; 处理目录=' + result.destination_directory + '; PDF=' + result.file_count,
    );
    note('历史合并归档已导入工作区');
  }

  async function importMountedFolder(kind, button, repositoryId = null) {
    const original = button.textContent;
    button.disabled = true;
    button.textContent = '正在选择...';
    try {
      const selected = await pickDirectory();
      if (!selected) return;
      button.textContent = '正在导入...';
      if (kind === 'source') {
        if (typeof selectSource === 'function') await selectSource(selected);
        else await api('/api/workspace/import/source', { method: 'POST', body: JSON.stringify({ source_path: selected }) });
      } else if (repositoryId) {
        const archiveRoot = repositoryEndpoint(repositoryId).archive_root;
        if (!archiveRoot) throw new Error('请先在初始化设置中配置对应资料库的归档总文件夹。');
        const result = await api('/api/collaboration/import/merged-folder', {
          method: 'POST',
          body: JSON.stringify({
            repository_id: repositoryId,
            archive_root: archiveRoot,
            selected_directory: selected,
          }),
        });
        await applyRemoteMergedResult(result, selected);
      } else {
        if (typeof selectMerged === 'function') await selectMerged(selected);
        else await api('/api/workspace/import/merged', { method: 'POST', body: JSON.stringify({ source_path: selected }) });
      }
      showMessage('资料已复制到当前本地工作区。');
    } catch (error) { showMessage(error.message); }
    finally { button.disabled = false; button.textContent = original; }
  }

  function installWorkbenchSources() {
    const panel = document.getElementById('uploadPanel');
    const grid = panel?.querySelector('.merge-actions');
    if (!grid || grid.classList.contains('phase4-grouped-sources')) return;
    const options = Array.from(grid.children).filter((node) => node.classList.contains('merge-option'));
    if (options.length < 2) return;
    const [localPending, localMerged] = options;
    const pendingReady = document.getElementById('pendingReady');
    const mergedReady = document.getElementById('mergedReady');

    grid.classList.add('phase4-grouped-sources');
    localPending.classList.add('phase4-source-card', 'pending');
    localPending.querySelector('h3').textContent = '本地待合并资料';
    localPending.querySelector(':scope > p').textContent = '选择本机中的产品资料文件夹，复制到工作区后合并。';
    localMerged.classList.add('phase4-source-card', 'merged');
    localMerged.querySelector('h3').textContent = '本地已合并文件';
    localMerged.querySelector(':scope > p').textContent = '选择本机已有的合并 PDF，导入后可直接归档或继续盖章。';

    const pendingGroup = document.createElement('section');
    pendingGroup.className = 'phase4-source-group needs-merge';
    pendingGroup.innerHTML = '<div class="phase4-group-head"><div><strong>待合并资料</strong><span>这两种来源会执行原有合并流程并显示真实进度。</span></div><span>需要合并</span></div><div class="phase4-source-cards pending"></div>';
    const pendingStatus = document.createElement('div');
    pendingStatus.className = 'phase4-shared-status';
    const pendingSource = document.createElement('div');
    pendingSource.className = 'phase4-current-source';
    pendingSource.id = 'phase4PendingSource';
    pendingSource.textContent = '当前来源：尚未选择';
    pendingGroup.querySelector('.phase4-source-cards').append(localPending, sourceCard('phase4WecomSourceButton', '企业微信微盘源文件', '选择微盘中的产品文件夹资料，复制到本地后执行合并。', '选择微盘源文件', 'source'));
    pendingStatus.append(pendingSource);
    if (pendingReady) pendingStatus.append(pendingReady);
    pendingGroup.append(pendingStatus);

    const mergedGroup = document.createElement('section');
    mergedGroup.className = 'phase4-source-group already-merged';
    mergedGroup.innerHTML = '<div class="phase4-group-head"><div><strong>已合并 PDF</strong><span>这三种来源导入后仍保留“直接归档”和“继续盖章”。</span></div><span>无需源文件合并</span></div><div class="phase4-source-cards merged"></div>';
    const mergedStatus = document.createElement('div');
    mergedStatus.className = 'phase4-shared-status';
    mergedGroup.querySelector('.phase4-source-cards').append(localMerged, sourceCard('phase4WecomMergedButton', '企业微信微盘合并归档', '选择微盘“合并完成”归档中的批次，复制到本地返工。', '选择微盘归档', 'merged'), sourceCard('phase4LanMergedButton', '局域网 / NAS 合并归档', '选择服务器“合并完成”归档中的批次，复制到本地返工。', '选择服务器归档', 'merged'));
    if (mergedReady) mergedStatus.append(mergedReady);
    mergedGroup.append(mergedStatus);

    grid.replaceChildren(pendingGroup, mergedGroup);
    document.getElementById('pendingUploadButton')?.addEventListener('click', () => { pendingSource.textContent = '当前来源：本地文件夹'; });
    document.getElementById('phase4WecomSourceButton').addEventListener('click', (event) => {
      pendingSource.textContent = '当前来源：企业微信微盘';
      importMountedFolder('source', event.currentTarget);
    });
    document.getElementById('phase4WecomMergedButton').addEventListener('click', (event) => importMountedFolder('merged', event.currentTarget, 'wecom'));
    document.getElementById('phase4LanMergedButton').addEventListener('click', (event) => importMountedFolder('merged', event.currentTarget, 'lan'));
    const hint = panel.querySelector('.hint');
    if (hint) hint.textContent = '五个入口都只把资料复制到当前本地工作区；本地、微盘和服务器中的原文件保持不变。';
    const bar = document.createElement('div');
    bar.className = 'phase4-repository-bar';
    bar.innerHTML = '<span id="phase4WorkbenchRepository">当前模式：本地单机</span><div class="phase4-targets"><label><input type="checkbox" id="phase4WorkbenchLanTarget" disabled> 归档后上传局域网</label><label><input type="checkbox" id="phase4WorkbenchWecomTarget" disabled> 归档后上传微盘</label></div>';
    panel.querySelector('.prepare-footer')?.before(bar);
  }

  function updateRepositoryBars() {
    const config = collaborationStatus?.config || {};
    const modeText = config.mode === 'connected' ? '联网资料库模式' : '本地单机模式';
    const bar = document.getElementById('phase4WorkbenchRepository');
    if (bar) bar.textContent = '当前模式：' + modeText + '；本机终端：' + (collaborationStatus?.terminal_name || '-');
    const targets = new Set(config.default_upload_targets || []);
    const lan = document.getElementById('phase4WorkbenchLanTarget');
    const wecom = document.getElementById('phase4WorkbenchWecomTarget');
    if (lan) lan.checked = targets.has('lan');
    if (wecom) wecom.checked = targets.has('wecom');
    const sealText = document.getElementById('phase4SealRepositoryText');
    if (sealText) sealText.textContent = config.mode === 'connected' ? '使用次数与归档入口来自当前正式资料库。' : '当前使用本地归档统计。';
  }

  function summarizeSyncTasks(tasks) {
    const totals = { local: 0, lan: 0, wecom: 0, failed: 0, pending: 0, uploaded: 0 };
    tasks.forEach((task) => {
      totals[task.target] = (totals[task.target] || 0) + 1;
      if (task.status === 'failed') totals.failed += 1;
      else if (task.status === 'uploaded') totals.uploaded += 1;
      else totals.pending += 1;
    });
    return totals;
  }

  async function refreshSyncPanel() {
    const tasks = (await api('/api/sync/tasks')).tasks || [];
    const totals = summarizeSyncTasks(tasks);
    const set = (id, value, className) => { const node = document.getElementById(id); if (node) { node.textContent = value; node.className = className; } };
    set('phase4SyncLocal', tasks.length ? '已建立 ' + tasks.length + ' 个上传任务' : '本地缓存已就绪', 'ok');
    set('phase4SyncLan', totals.lan ? ('已上传 ' + tasks.filter((item) => item.target === 'lan' && item.status === 'uploaded').length + ' / ' + totals.lan) : '未配置任务', totals.failed ? 'bad' : 'ok');
    set('phase4SyncWecom', totals.wecom ? ('已上传 ' + tasks.filter((item) => item.target === 'wecom' && item.status === 'uploaded').length + ' / ' + totals.wecom) : '未配置任务', totals.pending ? 'wait' : 'ok');
    const detail = document.getElementById('phase4SyncDetail');
    if (detail) detail.textContent = totals.failed ? ('失败 ' + totals.failed + '，可单独重试') : (totals.pending ? ('等待上传 ' + totals.pending) : '当前没有失败上传');
  }

  function installArchiveSync() {
    const panel = document.getElementById('archiveManagePanel');
    if (!panel || document.getElementById('phase4SyncPanel')) return;
    const sync = document.createElement('section');
    sync.id = 'phase4SyncPanel';
    sync.className = 'phase4-sync-panel';
    sync.innerHTML = '<div class="phase4-sync-head"><div><h3>本地缓存与正式资料库</h3><p id="phase4SyncDetail">正在读取上传状态...</p></div><div class="phase4-actions"><button class="btn" id="phase4RefreshSync" type="button">刷新状态</button><button class="btn primary" id="phase4RetrySync" type="button">上传 / 重试</button></div></div><div class="phase4-sync-body"><div class="phase4-sync-grid"><div class="phase4-sync-item"><span>本地缓存</span><strong class="ok" id="phase4SyncLocal">读取中</strong><small>原有归档查看、返工、导出和删除不变</small></div><div class="phase4-sync-item"><span>局域网 / NAS</span><strong id="phase4SyncLan">读取中</strong><small>正式资料库独立记录上传状态</small></div><div class="phase4-sync-item"><span>企业微信微盘</span><strong id="phase4SyncWecom">读取中</strong><small>上传失败时本地文件继续保留</small></div></div></div>';
    panel.querySelector('.panel-copy')?.insertAdjacentElement('afterend', sync);
    document.getElementById('phase4RefreshSync').addEventListener('click', () => refreshSyncPanel().catch((error) => showMessage(error.message)));
    document.getElementById('phase4RetrySync').addEventListener('click', async () => {
      try { const result = await api('/api/sync/retry', { method: 'POST' }); showMessage('上传任务：成功 ' + result.uploaded + '，失败 ' + result.failed + '，等待 ' + result.pending + '。'); await refreshSyncPanel(); } catch (error) { showMessage(error.message); }
    });
  }

  function installSealRepository() {
    const panel = document.getElementById('stampManagePanel');
    if (!panel || document.getElementById('phase4SealRepository')) return;
    const repository = document.createElement('section');
    repository.id = 'phase4SealRepository';
    repository.className = 'phase4-seal-repository';
    repository.innerHTML = '<div><strong>印章归档统计来源</strong><span id="phase4SealRepositoryText">正在读取资料库状态...</span></div><button class="btn" id="phase4OpenSealRepository" type="button">打开当前归档总目录</button>';
    panel.querySelector('.panel-copy')?.insertAdjacentElement('afterend', repository);
    document.getElementById('phase4OpenSealRepository').addEventListener('click', async () => {
      try {
        const scope = collaborationStatus?.active_repository || collaborationStatus?.config?.default_read_scope || 'local';
        const endpoint = scope === 'lan' || scope === 'wecom' ? repositoryEndpoint(scope) : null;
        const target = endpoint?.archive_root;
        if (!target) throw new Error('当前没有可打开的远端归档总目录。');
        await api('/api/system/open-path', { method: 'POST', body: JSON.stringify({ path: target }) });
      } catch (error) { showMessage(error.message); }
    });
  }

  function scopeLabel(scope) {
    return { local: '本地单机', lan: '局域网 / NAS', wecom: '企业微信微盘', all_remote: '全部正式资料库' }[scope] || scope;
  }

  function installRepositoryScope(label) {
    const top = document.querySelector('.page .wrap .topbar');
    if (!top || document.querySelector('.phase4-scope')) return;
    const section = document.createElement('section');
    section.className = 'phase4-scope';
    section.innerHTML = '<div class="phase4-scope-head"><div><strong>' + label + '</strong><span>联网时读取选定的正式资料库；未配置远端时继续读取本地。</span></div><span id="phase4ScopeStatus">正在读取...</span></div><div class="phase4-scope-options" id="phase4ScopeOptions"></div>';
    top.insertAdjacentElement('afterend', section);
    refreshCollaborationStatus().then((status) => {
      const config = status.config || {};
      const scopes = config.mode === 'connected' ? [
        ...(config.lan?.enabled ? ['lan'] : []),
        ...(config.wecom?.enabled ? ['wecom'] : []),
        ...(config.lan?.enabled && config.wecom?.enabled ? ['all_remote'] : []),
      ] : ['local'];
      const active = status.active_repository === 'local' && config.mode === 'connected' ? config.default_read_scope : status.active_repository;
      const options = document.getElementById('phase4ScopeOptions');
      options.innerHTML = '';
      scopes.forEach((scope) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'phase4-scope-btn' + (scope === active ? ' active' : '');
        button.textContent = scopeLabel(scope);
        button.addEventListener('click', async () => {
          if (button.classList.contains('active')) return;
          try { await api('/api/collaboration/scope', { method: 'PUT', body: JSON.stringify({ repository_scope: scope }) }); window.location.reload(); } catch (error) { showMessage(error.message); }
        });
        options.appendChild(button);
      });
      const statusNode = document.getElementById('phase4ScopeStatus');
      if (statusNode) statusNode.textContent = '当前：' + scopeLabel(active) + (status.mode === 'connected' ? ' · 正式资料库' : '');
    }).catch((error) => {
      const statusNode = document.getElementById('phase4ScopeStatus');
      if (statusNode) statusNode.textContent = error.message;
    });
  }

  async function sendHeartbeat() {
    try { await api('/api/collaboration/heartbeat', { method: 'POST', body: '{}' }); } catch (error) { /* 单机或未初始化时不打断原页面 */ }
  }

  async function initializePhase4Production() {
    try {
      await refreshCollaborationStatus();
      await pullConfiguredRepositories();
    } catch (error) {
      // 尚未初始化工作区时，继续交给原页面完成初始化。
    }
    const isHome = Boolean(document.getElementById('uploadPanel'));
    if (isHome) {
      installAdminPanel();
      installWorkbenchSources();
      installArchiveSync();
      installSealRepository();
      try { await refreshCollaborationStatus(); await loadTerminals(); await refreshSyncPanel(); } catch (error) { updateRepositoryBars(); }
    } else if (document.title.includes('资质搜索')) {
      installRepositoryScope('资质库范围');
    } else if (document.title.includes('有效期监控')) {
      installRepositoryScope('监控数据库范围');
    }
    await sendHeartbeat();
    setInterval(sendHeartbeat, 60000);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initializePhase4Production, { once: true });
  else initializePhase4Production();
})();
