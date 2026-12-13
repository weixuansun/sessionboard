'use strict';

/* ================= Workbench: SSE, Inbox, Tabs, Split Pane, Approvals, Meta ================= */

let sseSource = null;
let sseConnected = false;
let notifEnabled = localStorage.getItem('sb-notif') === '1';
let prevSessionStates = new Map();
let quickReplyOpen = new Set();

let openTabs = [];
try {
  openTabs = JSON.parse(localStorage.getItem('sb-open-tabs') || '[]');
  if (!Array.isArray(openTabs)) openTabs = [];
} catch (e) { openTabs = []; }

let splitOpen = localStorage.getItem('sb-split-open') === '1';
let splitTarget = null;
try {
  splitTarget = JSON.parse(localStorage.getItem('sb-split-target') || 'null');
} catch (e) { splitTarget = null; }
let splitWorkflow = null;
let splitChatUI = null;
let splitPendingSend = null;
let splitViewKey = null;

function saveTabs(){
  try { localStorage.setItem('sb-open-tabs', JSON.stringify(openTabs.slice(0, 12))); } catch (e) {}
}

function saveSplitState(){
  try {
    localStorage.setItem('sb-split-open', splitOpen ? '1' : '0');
    localStorage.setItem('sb-split-target', JSON.stringify(splitTarget));
  } catch (e) {}
}

function findBoardSession(host, tool, id){
  const h = host || 'local';
  return ((board && board.sessions) || []).find(
    s => (s.host || 'local') === h && s.tool === tool && s.id === id
  ) || null;
}

function sessionDisplayName(s){
  if (!s) return '—';
  if (s.title && s.title.trim()) return s.title.trim();
  if (s.first_prompt && s.first_prompt.trim()) return trunc(s.first_prompt.trim(), 48);
  return (s.project || '') + ' #' + shortId(s.id);
}

function makeGitBadge(s){
  if (!s || !s.git_branch) return null;
  const b = el('span', 'git-badge' + (s.is_worktree ? ' wt' : ''),
    (s.is_worktree ? '⎇ wt:' : '⎇ ') + s.git_branch);
  b.title = s.is_worktree
    ? 'Git Worktree 分支：' + s.git_branch + (s.cwd ? '\n' + s.cwd : '')
    : 'Git 分支：' + s.git_branch;
  return b;
}

function makeTagRow(tags){
  if (!tags || !tags.length) return null;
  const row = el('div', 'tag-row');
  tags.forEach(t => row.appendChild(el('span', 'tag-chip', '#' + t)));
  return row;
}

/* ================= Notifications & Title Badge ================= */

function updateNotifBtn(){
  const btn = $('notif-btn');
  if (!btn) return;
  btn.classList.toggle('on', notifEnabled);
  btn.textContent = notifEnabled ? '🔔 提醒开' : '🔔';
}

function toggleNotifications(){
  if (!('Notification' in window)){
    alert('当前浏览器不支持桌面通知');
    return;
  }
  if (notifEnabled){
    notifEnabled = false;
    localStorage.setItem('sb-notif', '0');
    updateNotifBtn();
    return;
  }
  if (Notification.permission === 'granted'){
    notifEnabled = true;
    localStorage.setItem('sb-notif', '1');
    updateNotifBtn();
    return;
  }
  Notification.requestPermission().then(p => {
    notifEnabled = (p === 'granted');
    localStorage.setItem('sb-notif', notifEnabled ? '1' : '0');
    updateNotifBtn();
  });
}

function checkNotifications(sessions){
  const needAttention = sessions.filter(
    s => s.state === 'waiting' || s.state === 'done_unread'
  );
  document.title = (needAttention.length ? '(' + needAttention.length + ') ' : '') + 'sessionboard';

  const isFirst = prevSessionStates.size === 0;
  const nextMap = new Map();
  sessions.forEach(s => {
    const key = sessionKeyOf(s.host, s.tool, s.id);
    const prev = prevSessionStates.get(key);
    nextMap.set(key, {state: s.state, kind: s.last_event_kind});
    if (isFirst || !notifEnabled || !('Notification' in window) || Notification.permission !== 'granted') return;
    const becamePerm = s.last_event_kind === 'permission_request' &&
      (!prev || prev.kind !== 'permission_request');
    const becameWait = s.state === 'waiting' && (!prev || prev.state === 'running');
    const becameDone = s.state === 'done_unread' && (!prev || prev.state === 'running');
    if (becamePerm || becameWait || becameDone){
      const title = becamePerm
        ? '需要审批 · ' + sessionDisplayName(s)
        : (becameWait ? '等待回复 · ' + sessionDisplayName(s) : '已完成 · ' + sessionDisplayName(s));
      const body = (s.ai_summary && s.ai_summary.text) || s.last_action || s.first_prompt || '';
      try {
        const n = new Notification(title, {body: trunc(body, 120), tag: key});
        n.onclick = () => {
          window.focus();
          location.hash = sessionPath(s);
          n.close();
        };
      } catch (e) {}
    }
  });
  prevSessionStates = nextMap;
}

/* ================= SSE Real-time Sync ================= */

function updateSseBadge(){
  const b = $('sse-badge');
  if (!b) return;
  b.classList.toggle('live', sseConnected);
  b.textContent = sseConnected ? '● 实时' : '◌ 轮询';
  b.title = sseConnected ? 'SSE 实时推送已连接' : '使用轮询同步（等待 SSE 连接）';
}

function wbApplyBoard(d, changedKeys){
  if (!d) return;
  connOk();
  serverOffset = (d.now || Date.now()) - Date.now();
  board = d;
  lastPollAt = Date.now();
  checkNotifications(d.sessions || []);
  renderHeader();
  renderInbox();
  renderBoard();
  renderSidebar();
  renderTabBar();
  if (hostsOpen && hostsPanelUI) renderHostList();
  if (splitOpen && !splitTarget) renderSplitPane();

  if (Array.isArray(changedKeys) && changedKeys.length){
    if (route.view === 'detail'){
      const mainKey = sessionKeyOf(route.host, route.tool, route.id);
      if (changedKeys.includes(mainKey)) loadDetail();
    }
    if (splitOpen && splitTarget){
      const spKey = sessionKeyOf(splitTarget.host, splitTarget.tool, splitTarget.id);
      if (changedKeys.includes(spKey)) loadSplit();
    }
  }
}

function startSSE(){
  if (!('EventSource' in window)) return;
  if (sseSource){
    try { sseSource.close(); } catch (e) {}
    sseSource = null;
  }
  try {
    const es = new EventSource('/api/events');
    sseSource = es;
    es.onopen = () => {
      sseConnected = true;
      updateSseBadge();
    };
    es.addEventListener('board', ev => {
      sseConnected = true;
      updateSseBadge();
      try {
        const d = JSON.parse(ev.data);
        wbApplyBoard(d, d.changed_keys || []);
      } catch (e) {}
    });
    es.onerror = () => {
      sseConnected = false;
      updateSseBadge();
    };
  } catch (e) {
    sseConnected = false;
    updateSseBadge();
  }
}

/* ================= Tabs ================= */

function registerTab(host, tool, id, label){
  const h = host || 'local';
  const key = sessionKeyOf(h, tool, id);
  const existing = openTabs.find(t => sessionKeyOf(t.host, t.tool, t.id) === key);
  if (existing){
    if (label) existing.label = label;
  } else {
    openTabs.push({host: h, tool, id, label: label || ('#' + shortId(id))});
    if (openTabs.length > 10) openTabs.shift();
  }
  saveTabs();
  renderTabBar();
}

function closeTab(host, tool, id){
  const key = sessionKeyOf(host, tool, id);
  openTabs = openTabs.filter(t => sessionKeyOf(t.host, t.tool, t.id) !== key);
  saveTabs();
  if (route.view === 'detail' && sessionKeyOf(route.host, route.tool, route.id) === key){
    if (openTabs.length){
      const next = openTabs[openTabs.length - 1];
      location.hash = sessionPath(next);
    } else {
      location.hash = '';
    }
  }
  renderTabBar();
}

function renderTabBar(){
  const bar = $('tabbar');
  if (!bar) return;
  if (!openTabs.length && !splitOpen){
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  bar.replaceChildren();

  const bTab = el('button', 'wtab' + (route.view === 'board' ? ' active' : ''), '⊞ 看板');
  bTab.addEventListener('click', () => { location.hash = ''; });
  bar.appendChild(bTab);

  const curMainKey = route.view === 'detail' ? sessionKeyOf(route.host, route.tool, route.id) : null;
  const curSplitKey = (splitOpen && splitTarget) ? sessionKeyOf(splitTarget.host, splitTarget.tool, splitTarget.id) : null;

  openTabs.forEach(t => {
    const key = sessionKeyOf(t.host, t.tool, t.id);
    const live = findBoardSession(t.host, t.tool, t.id);
    const label = live ? sessionDisplayName(live) : (t.label || ('#' + shortId(t.id)));
    const state = live ? live.state : 'history';
    const cls = 'wtab' + (key === curMainKey ? ' active' : '') + (key === curSplitKey ? ' in-split' : '');
    const tab = el('div', cls);
    tab.title = label + (key === curSplitKey ? '（已在右侧分屏打开）' : '');
    tab.appendChild(el('span', 'wtab-dot ' + state));
    tab.appendChild(el('span', 'wtab-lbl', label));
    const x = el('button', 'wtab-x', '×');
    x.title = '关闭标签';
    x.addEventListener('click', ev => {
      ev.stopPropagation();
      closeTab(t.host, t.tool, t.id);
    });
    tab.appendChild(x);
    tab.addEventListener('click', () => {
      location.hash = sessionPath(t);
    });
    bar.appendChild(tab);
  });
}

/* ================= Inbox / Needs Attention ================= */

function renderInbox(){
  const box = $('inbox');
  if (!box) return;
  if (!board || route.view !== 'board'){
    box.hidden = true;
    return;
  }
  const items = (board.sessions || []).filter(s =>
    matchesHost(s) && (s.state === 'waiting' || s.state === 'done_unread')
  );
  if (!items.length){
    box.hidden = true;
    return;
  }
  const prio = s => {
    if (s.last_event_kind === 'permission_request') return 0;
    if (s.state === 'waiting') return 1;
    return 2;
  };
  items.sort((a, b) => prio(a) - prio(b) || (b.updated_at || 0) - (a.updated_at || 0));

  box.hidden = false;
  box.replaceChildren();
  const perms = items.filter(s => s.last_event_kind === 'permission_request').length;
  const head = el('div', 'inbox-head');
  head.appendChild(el('span', 'inbox-title',
    '⚡ 待处理队列 (' + items.length + ')'));
  head.appendChild(el('span', 'inbox-sub',
    perms ? perms + ' 个等待审批 · 点条目或直接操作' : '等待回复或刚完成的会话'));
  box.appendChild(head);

  const list = el('div', 'inbox-list');
  items.slice(0, 8).forEach(s => {
    const isPerm = s.last_event_kind === 'permission_request';
    const row = el('div', 'inbox-item' + (isPerm ? ' perm' : ''));
    row.appendChild(toolBadge(s.tool));
    if (s.host && s.host !== 'local') row.appendChild(hostChip(s.host));

    const main = el('div', 'inbox-main');
    const l1 = el('div', 'inbox-line1');
    l1.appendChild(el('span', 'inbox-name', sessionDisplayName(s)));
    const gb = makeGitBadge(s);
    if (gb) l1.appendChild(gb);
    l1.appendChild(statusPill(s.state));
    if (isPerm) l1.appendChild(el('span', 'mini-btn warn', '需审批'));
    main.appendChild(l1);

    const desc = (s.ai_summary && s.ai_summary.text) || s.last_action || s.first_prompt || '';
    main.appendChild(el('div', 'inbox-line2', trunc(desc, 110)));
    row.appendChild(main);

    const acts = el('div', 'inbox-acts');
    if (isPerm && s.can_approve){
      const acc = el('button', 'mini-btn ok', '✓ 批准');
      acc.title = '发送 Enter 批准当前请求';
      acc.addEventListener('click', ev => {
        ev.stopPropagation();
        acc.disabled = true;
        apiPost(sessionApi(s.host, s.tool, s.id, 'approve'), {choice: 'accept'})
          .then(() => loadBoard());
      });
      const rej = el('button', 'mini-btn danger', '✕ 拒绝');
      rej.title = '发送 Esc 拒绝当前请求';
      rej.addEventListener('click', ev => {
        ev.stopPropagation();
        rej.disabled = true;
        apiPost(sessionApi(s.host, s.tool, s.id, 'approve'), {choice: 'reject'})
          .then(() => loadBoard());
      });
      acts.appendChild(acc);
      acts.appendChild(rej);
    }
    const sp = el('button', 'mini-btn', '◫ 分屏');
    sp.title = '在右侧分屏面板打开';
    sp.addEventListener('click', ev => {
      ev.stopPropagation();
      openSplit(s.host || 'local', s.tool, s.id);
    });
    acts.appendChild(sp);
    row.appendChild(acts);

    row.addEventListener('click', () => {
      if (splitOpen) openSplit(s.host || 'local', s.tool, s.id);
      else location.hash = sessionPath(s);
    });
    list.appendChild(row);
  });
  box.appendChild(list);
}

/* ================= Metadata Modal (Title / Tags / Note) ================= */

function openMetaModal(s, hostOverride, onSaved){
  const host = hostOverride || s.host || 'local';
  const body = openModal('编辑会话信息');
  const titleI = textInput('给这个任务起个易识别的名字，例如：重构鉴权 / 修复测试', s.title || '');
  const tagsI = textInput('用逗号分隔，例如：backend, urgent, worktree', (s.tags || []).join(', '));
  const noteT = document.createElement('textarea');
  noteT.placeholder = '记录该 agent 的目标、约束或待办备注…';
  noteT.value = s.note || '';
  body.appendChild(field('会话标题', titleI));
  body.appendChild(field('标签（逗号分隔，最多 8 个）', tagsI));
  body.appendChild(field('备注', noteT));
  const err = el('div', 'merr');
  body.appendChild(err);
  const acts = el('div', 'mactions');
  const cancel = el('button', 'mbtn', '取消');
  cancel.addEventListener('click', closeModal);
  const ok = el('button', 'mbtn primary', '保存');
  acts.appendChild(cancel);
  acts.appendChild(ok);
  body.appendChild(acts);

  const submit = async () => {
    ok.disabled = true;
    err.textContent = '';
    const tags = tagsI.value.split(/[,，]/).map(x => x.trim()).filter(Boolean);
    const r = await apiPostStatus(sessionApi(host, s.tool, s.id, 'meta'), {
      title: titleI.value,
      tags,
      note: noteT.value
    });
    if (r.status === 200 && r.data.ok){
      closeModal();
      loadBoard();
      if (onSaved) onSaved();
    } else {
      ok.disabled = false;
      err.textContent = (r.data && r.data.error) || '保存失败';
    }
  };
  ok.addEventListener('click', submit);
  titleI.addEventListener('keydown', ev => { if (ev.key === 'Enter') submit(); });
  setTimeout(() => titleI.focus(), 30);
}

/* ================= Terminal Pane Snapshot Modal ================= */

function openPaneModal(host, tool, id, title){
  const body = openModal('终端快照 · ' + (title || shortId(id)));
  const info = el('div', 'mhint', '正在读取 tmux 窗格内容…');
  const pre = el('pre', 'pane-pre', '');
  body.appendChild(info);
  body.appendChild(pre);
  const acts = el('div', 'mactions');
  const refBtn = el('button', 'mbtn', '↻ 刷新');
  const closeBtn = el('button', 'mbtn primary', '关闭');
  closeBtn.addEventListener('click', closeModal);
  acts.appendChild(refBtn);
  acts.appendChild(closeBtn);
  body.appendChild(acts);

  const fetchPane = async () => {
    refBtn.disabled = true;
    info.textContent = '读取中…';
    try {
      const d = await apiGet(sessionApi(host, tool, id, 'pane'));
      info.textContent = 'tmux pane: ' + (d.pane || '?') + ' · 仅显示最新屏幕内容';
      pre.textContent = d.text || '（空）';
      pre.scrollTop = pre.scrollHeight;
    } catch (e) {
      info.textContent = '无法获取 tmux 窗格内容（会话可能已退出或不在 tmux 中）';
    } finally {
      refBtn.disabled = false;
    }
  };
  refBtn.addEventListener('click', fetchPane);
  fetchPane();
}

/* ================= Reusable Approval Box & Lifecycle Actions ================= */

function renderApprovalBox(d, host, onAfter){
  const ctl = (d && d.control) || {};
  if (d.last_event_kind !== 'permission_request' || !ctl.can_approve) return null;
  const box = el('div', 'approve-box');
  const head = el('div', 'approve-head');
  head.appendChild(el('span', 'approve-title', '⚠ Agent 正在等待你的权限审批'));
  const ref = el('button', 'mini-btn', '↻ 刷新终端画面');
  ref.style.marginLeft = 'auto';
  ref.addEventListener('click', () => { if (onAfter) onAfter(); });
  head.appendChild(ref);
  box.appendChild(head);

  if (ctl.approval_text){
    box.appendChild(el('pre', 'approve-pre', ctl.approval_text));
  } else {
    box.appendChild(el('div', 'mhint', '未能抓取到审批文本，可点右上角刷新或点“终端”查看完整屏幕。'));
  }

  const btns = el('div', 'approve-btns');
  const sendChoice = async (choice, labelBtn) => {
    btns.querySelectorAll('button').forEach(b => { b.disabled = true; });
    const r = await apiPostStatus(sessionApi(host, d.tool, d.id, 'approve'), {choice});
    if (r.status === 200 && r.data.ok){
      setTimeout(() => { loadBoard(); if (onAfter) onAfter(); }, 350);
    } else {
      btns.querySelectorAll('button').forEach(b => { b.disabled = false; });
      alert((r.data && r.data.error) || '审批发送失败');
    }
  };
  const bAcc = el('button', 'mini-btn ok', '✓ 批准 (Enter)');
  bAcc.addEventListener('click', () => sendChoice('accept', bAcc));
  const bRej = el('button', 'mini-btn danger', '✕ 拒绝 (Esc)');
  bRej.addEventListener('click', () => sendChoice('reject', bRej));
  const bY = el('button', 'mini-btn', '发送 y');
  bY.addEventListener('click', () => sendChoice('y', bY));
  const bN = el('button', 'mini-btn', '发送 n');
  bN.addEventListener('click', () => sendChoice('n', bN));
  btns.appendChild(bAcc);
  btns.appendChild(bRej);
  btns.appendChild(bY);
  btns.appendChild(bN);
  box.appendChild(btns);
  box.appendChild(el('div', 'approve-hint', '直接向对应 tmux 窗格发送按键；如需多选项操作可回终端 attach。'));
  return box;
}

function renderLifecycleActions(d, host, onAfter, includeSplitBtn){
  const wrap = el('div', 'detail-acts');
  const ctl = (d && d.control) || {};

  const editBtn = el('button', 'mini-btn', '✎ 命名/标签');
  editBtn.addEventListener('click', () => openMetaModal(d, host, onAfter));
  wrap.appendChild(editBtn);

  if (includeSplitBtn){
    const spBtn = el('button', 'mini-btn', '◫ 分屏');
    spBtn.title = '在右侧分屏面板打开此会话';
    spBtn.addEventListener('click', () => openSplit(host, d.tool, d.id));
    wrap.appendChild(spBtn);
  }

  if (ctl.pane){
    const paneBtn = el('button', 'mini-btn', '>_ 终端');
    paneBtn.title = '查看当前 tmux 终端屏幕快照';
    paneBtn.addEventListener('click', () =>
      openPaneModal(host, d.tool, d.id, sessionDisplayName(d))
    );
    wrap.appendChild(paneBtn);
  }

  if (ctl.can_interrupt){
    const intBtn = el('button', 'mini-btn warn', '⏹ 中断');
    intBtn.title = '向 agent 发送 Ctrl+C 中断当前执行';
    intBtn.addEventListener('click', async () => {
      intBtn.disabled = true;
      const r = await apiPostStatus(sessionApi(host, d.tool, d.id, 'interrupt'), {key: 'ctrl_c'});
      intBtn.disabled = false;
      if (r.status === 200 && r.data.ok){
        setTimeout(() => { loadBoard(); if (onAfter) onAfter(); }, 350);
      } else {
        alert((r.data && r.data.error) || '中断失败');
      }
    });
    wrap.appendChild(intBtn);
  }

  if (ctl.can_stop){
    const stopBtn = el('button', 'mini-btn danger', '✕ 停止');
    stopBtn.title = '关闭该会话的 tmux 窗格 / 终止后台进程';
    stopBtn.addEventListener('click', async () => {
      if (!confirm('确定停止并关闭会话「' + sessionDisplayName(d) + '」？这会关闭其 tmux 窗格。')) return;
      stopBtn.disabled = true;
      const r = await apiPostStatus(sessionApi(host, d.tool, d.id, 'stop'), {});
      stopBtn.disabled = false;
      if (r.status === 200 && r.data.ok){
        setTimeout(() => { loadBoard(); if (onAfter) onAfter(); }, 400);
      } else {
        alert((r.data && r.data.error) || '停止失败');
      }
    });
    wrap.appendChild(stopBtn);
  }
  return wrap;
}

/* ================= Split-Screen Right Workbench Pane ================= */

function updateSplitBtn(){
  const btn = $('split-btn');
  if (!btn) return;
  btn.classList.toggle('on', splitOpen);
  btn.textContent = splitOpen ? '◫ 分屏开' : '◫ 分屏';
}

function toggleSplit(){
  splitOpen = !splitOpen;
  saveSplitState();
  updateSplitBtn();
  const sp = $('split-pane');
  if (sp) sp.hidden = !splitOpen;
  if (splitOpen){
    if (splitTarget) loadSplit();
    else renderSplitPane();
  }
  renderTabBar();
}

function openSplit(host, tool, id){
  const h = host || 'local';
  splitOpen = true;
  splitTarget = {host: h, tool, id};
  splitWorkflow = null;
  splitViewKey = null;
  saveSplitState();
  updateSplitBtn();
  const s = findBoardSession(h, tool, id);
  registerTab(h, tool, id, s ? sessionDisplayName(s) : ('#' + shortId(id)));
  const sp = $('split-pane');
  if (sp) sp.hidden = false;
  renderSplitPane();
  loadSplit();
}

function closeSplit(){
  splitOpen = false;
  saveSplitState();
  updateSplitBtn();
  const sp = $('split-pane');
  if (sp) sp.hidden = true;
  renderTabBar();
}

async function loadSplit(){
  if (!splitOpen || !splitTarget) return;
  const t = splitTarget;
  try {
    const d = await apiGet(sessionApi(t.host, t.tool, t.id));
    if (!splitTarget || sessionKeyOf(splitTarget.host, splitTarget.tool, splitTarget.id) !==
        sessionKeyOf(t.host, t.tool, t.id)) return;
    if (splitPendingSend){
      const key = sessionKeyOf(t.host, t.tool, t.id);
      const turns = d.turns || [];
      const last = turns.length ? turns[turns.length - 1] : null;
      const age = Date.now() - (splitPendingSend.at || 0);
      if (splitPendingSend.key !== key ||
          turns.length > splitPendingSend.turns ||
          (last && last.prompt === splitPendingSend.prompt) ||
          (splitPendingSend.slash && age > 8000) ||
          age > 120000){
        splitPendingSend = null;
      }
    }
    splitWorkflow = d;
    renderSplitPane();
  } catch (e) {
    if (e.message !== 'unauthorized') connLost();
  }
}

function buildSplitChatUI(key, host, tool, id){
  const wrap = el('div', 'chat-input');
  const note = el('div', 'ctl-note');
  const row = el('div', 'chat-input-row');
  const ta = document.createElement('textarea');
  ta.rows = 2;
  ta.placeholder = '给右侧分屏会话发消息…（Ctrl/Cmd+Enter）';
  const btn = el('button', 'send-btn', '发送');
  const err = el('div', 'send-err');
  err.hidden = true;
  row.appendChild(ta);
  row.appendChild(btn);
  wrap.appendChild(note);
  wrap.appendChild(row);
  wrap.appendChild(err);

  const doSend = async () => {
    const text = ta.value.trim();
    if (!text || btn.disabled) return;
    btn.disabled = true;
    err.hidden = true;
    const r = await apiPost(sessionApi(host, tool, id, 'send'), {prompt: text});
    btn.disabled = false;
    if (r && r.ok){
      splitPendingSend = {
        key, prompt: text, at: Date.now(),
        slash: text.startsWith('/'),
        turns: ((splitWorkflow && splitWorkflow.turns) || []).length
      };
      ta.value = '';
      loadSplit();
      loadBoard();
    } else {
      err.textContent = '发送失败：' + ((r && r.error) || '网络错误');
      err.hidden = false;
    }
  };
  btn.addEventListener('click', doSend);
  ta.addEventListener('keydown', ev => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter'){
      ev.preventDefault();
      doSend();
    }
  });
  return {key, wrap, note, ta, btn, err};
}

function renderSplitPane(){
  const sp = $('split-pane');
  if (!sp) return;
  sp.hidden = !splitOpen;
  if (!splitOpen) return;

  const prevScrollEl = sp.querySelector('.sp-scroll');
  const prevScroll = prevScrollEl ? prevScrollEl.scrollTop : 0;
  const wasNear = prevScrollEl
    ? (prevScrollEl.scrollHeight - prevScrollEl.scrollTop - prevScrollEl.clientHeight < 80)
    : true;

  sp.replaceChildren();

  const bar = el('div', 'sp-bar');
  if (splitTarget && splitWorkflow){
    bar.appendChild(toolBadge(splitWorkflow.tool));
    bar.appendChild(el('span', 'sp-bar-title', sessionDisplayName(splitWorkflow)));
    bar.appendChild(statusPill(splitWorkflow.state));
  } else {
    bar.appendChild(el('span', 'sp-bar-title', '◫ 分屏工作区'));
  }
  bar.appendChild(el('span', 'sp-bar-spacer'));

  if (splitTarget){
    const fullBtn = el('button', 'mini-btn', '↗ 主视图');
    fullBtn.title = '在主区域全屏打开';
    fullBtn.addEventListener('click', () => {
      location.hash = sessionPath(splitTarget);
    });
    bar.appendChild(fullBtn);
    const pickBtn = el('button', 'mini-btn', '切换');
    pickBtn.addEventListener('click', () => {
      splitTarget = null;
      splitWorkflow = null;
      saveSplitState();
      renderSplitPane();
      renderTabBar();
    });
    bar.appendChild(pickBtn);
  }
  const closeB = el('button', 'mini-btn', '×');
  closeB.title = '关闭分屏';
  closeB.addEventListener('click', closeSplit);
  bar.appendChild(closeB);
  sp.appendChild(bar);

  const sc = el('div', 'sp-scroll');
  sp.appendChild(sc);

  if (!splitTarget){
    const emp = el('div', 'sp-empty');
    emp.appendChild(el('div', null, '选择一个活跃会话在右侧并行查看与操控，或点击任意卡片上的「◫」按钮。'));
    const active = ((board && board.sessions) || [])
      .filter(s => s.state !== 'history' || s.pinned)
      .sort((a, b) => stateRank(a) - stateRank(b) || (b.updated_at || 0) - (a.updated_at || 0));
    if (active.length){
      const picker = el('div', 'sp-picker');
      active.slice(0, 12).forEach(s => {
        const it = el('button', 'sp-pick-item');
        it.appendChild(toolBadge(s.tool));
        it.appendChild(el('span', 'sp-pick-name', sessionDisplayName(s)));
        it.appendChild(statusPill(s.state));
        it.addEventListener('click', () => openSplit(s.host || 'local', s.tool, s.id));
        picker.appendChild(it);
      });
      emp.appendChild(picker);
    }
    sc.appendChild(emp);
    return;
  }

  if (!splitWorkflow){
    sc.appendChild(el('div', 'detail-loading', '正在加载右侧会话…'));
    return;
  }

  const d = splitWorkflow;
  const host = splitTarget.host || 'local';
  const skey = 'split|' + sessionKeyOf(host, d.tool, d.id);

  // meta & lifecycle bar
  const metaBar = el('div', 'card-title-row');
  const gb = makeGitBadge(d);
  if (gb) metaBar.appendChild(gb);
  metaBar.appendChild(renderLifecycleActions(d, host, loadSplit, false));
  sc.appendChild(metaBar);

  const tr = makeTagRow(d.tags);
  if (tr) sc.appendChild(tr);
  if (d.note) sc.appendChild(el('div', 'note-banner', d.note));

  // timeline
  const turns = d.turns || [];
  const tl = el('div', 'chat');
  if (!turns.length){
    tl.appendChild(el('div', 'detail-loading', '还没有对话记录。'));
  }
  turns.forEach((t, ti) => {
    const isLast = ti === turns.length - 1;
    const ub = el('div', 'bubble user');
    ub.appendChild(promptBlock(t && t.prompt, skey + '|p' + ti));
    tl.appendChild(ub);
    const steps = (t && t.steps) || [];
    if (steps.length){
      const tk = skey + '|turn' + ti;
      const open = turnExpanded(tk, isLast);
      const dur = turnDuration(t, turns[ti + 1] || null);
      const tg = el('button', 'steps-toggle', open
        ? '▾ ' + steps.length + ' 步'
        : '已处理 ' + steps.length + ' 步' + (dur ? ' · 用时 ' + fmtDur(dur) : '') + ' ▸');
      tg.addEventListener('click', () => { toggleTurn(tk, isLast); renderSplitPane(); });
      tl.appendChild(tg);
      if (open){
        const wrap = el('div', 'chat-steps');
        renderSteps(wrap, steps, {
          turn: t,
          subagents: (t && t.subagents) || [],
          prefix: skey + '|t' + ti
        });
        tl.appendChild(wrap);
      }
    }
    if (t && t.conclusion){
      const ab = el('div', 'agent-msg');
      ab.appendChild(mdRender(t.conclusion));
      tl.appendChild(ab);
    }
  });
  if (splitPendingSend && splitPendingSend.key === sessionKeyOf(host, d.tool, d.id)){
    tl.appendChild(el('div', 'agent-msg pending', '已发送，等待 agent…'));
  }
  sc.appendChild(tl);

  const abox = renderApprovalBox(d, host, loadSplit);
  if (abox) sc.appendChild(abox);

  const plainKey = sessionKeyOf(host, d.tool, d.id);
  if (!splitChatUI || splitChatUI.key !== plainKey){
    splitChatUI = buildSplitChatUI(plainKey, host, d.tool, d.id);
  }
  const ctl = d.control || {};
  splitChatUI.ta.disabled = !ctl.can_send;
  splitChatUI.btn.disabled = !ctl.can_send;
  splitChatUI.note.replaceChildren();
  if (ctl.mode) splitChatUI.note.appendChild(el('span', 'ctl-mode', ctl.mode));
  if (!ctl.can_send && ctl.reason) splitChatUI.note.appendChild(el('span', 'ctl-reason', ctl.reason));
  sc.appendChild(splitChatUI.wrap);

  const first = splitViewKey !== plainKey;
  splitViewKey = plainKey;
  if (first || wasNear) sc.scrollTop = sc.scrollHeight;
  else sc.scrollTop = prevScroll;
}

/* ================= Card Enhancements Hook ================= */

function wbEnhanceCard(card, s, top, bottom){
  const key = sessionKeyOf(s.host, s.tool, s.id);
  const gb = makeGitBadge(s);
  if (gb) top.appendChild(gb);

  if (s.title || (s.tags && s.tags.length)){
    const titleWrap = el('div', null);
    if (s.title){
      const row = el('div', 'card-title-row');
      row.appendChild(el('span', 'card-custom-title', s.title));
      titleWrap.appendChild(row);
    }
    const tr = makeTagRow(s.tags);
    if (tr) titleWrap.appendChild(tr);
    card.insertBefore(titleWrap, top.nextSibling);
  }

  const acts = el('div', 'card-acts');

  // Instant approval right on the card
  if (s.last_event_kind === 'permission_request' && s.can_approve){
    const acc = el('button', 'mini-btn ok', '✓ 批准');
    acc.addEventListener('click', ev => {
      ev.stopPropagation();
      acc.disabled = true;
      apiPost(sessionApi(s.host, s.tool, s.id, 'approve'), {choice: 'accept'})
        .then(() => loadBoard());
    });
    const rej = el('button', 'mini-btn danger', '✕');
    rej.title = '拒绝审批 (Esc)';
    rej.addEventListener('click', ev => {
      ev.stopPropagation();
      rej.disabled = true;
      apiPost(sessionApi(s.host, s.tool, s.id, 'approve'), {choice: 'reject'})
        .then(() => loadBoard());
    });
    acts.appendChild(acc);
    acts.appendChild(rej);
  } else if (s.state === 'waiting' && board && board.control_settings && board.control_settings.send_enabled){
    const qrBtn = el('button', 'mini-btn', '💬');
    qrBtn.title = '快速回复';
    qrBtn.addEventListener('click', ev => {
      ev.stopPropagation();
      if (quickReplyOpen.has(key)) quickReplyOpen.delete(key);
      else quickReplyOpen.add(key);
      renderBoard();
    });
    acts.appendChild(qrBtn);
  }

  const editB = el('button', 'mini-btn', '✎');
  editB.title = '编辑标题 / 标签 / 备注';
  editB.addEventListener('click', ev => {
    ev.stopPropagation();
    openMetaModal(s);
  });
  acts.appendChild(editB);

  const spB = el('button', 'mini-btn', '◫');
  spB.title = '在右侧分屏打开';
  spB.addEventListener('click', ev => {
    ev.stopPropagation();
    openSplit(s.host || 'local', s.tool, s.id);
  });
  acts.appendChild(spB);

  bottom.insertBefore(acts, bottom.lastChild);

  if (quickReplyOpen.has(key)){
    const qr = el('div', 'quick-reply');
    qr.addEventListener('click', ev => ev.stopPropagation());
    const inp = document.createElement('input');
    inp.type = 'text';
    inp.placeholder = '快速回复并按 Enter 发送…';
    const sendB = el('button', 'mini-btn ok', '发');
    const doQuickSend = async () => {
      const txt = inp.value.trim();
      if (!txt) return;
      sendB.disabled = true;
      inp.disabled = true;
      const r = await apiPostStatus(sessionApi(s.host, s.tool, s.id, 'send'), {prompt: txt});
      if (r.status === 200 && r.data.ok){
        quickReplyOpen.delete(key);
        loadBoard();
      } else {
        sendB.disabled = false;
        inp.disabled = false;
        alert((r.data && r.data.error) || '发送失败');
      }
    };
    sendB.addEventListener('click', doQuickSend);
    inp.addEventListener('keydown', ev => {
      if (ev.key === 'Enter'){ ev.preventDefault(); doQuickSend(); }
      if (ev.key === 'Escape'){ quickReplyOpen.delete(key); renderBoard(); }
    });
    qr.appendChild(inp);
    qr.appendChild(sendB);
    card.appendChild(qr);
    setTimeout(() => inp.focus(), 20);
  }
}

/* ================= Init Workbench ================= */

(function initWorkbench(){
  const nb = $('notif-btn');
  if (nb) nb.addEventListener('click', toggleNotifications);
  const sb = $('split-btn');
  if (sb) sb.addEventListener('click', toggleSplit);
  updateNotifBtn();
  updateSplitBtn();
  updateSseBadge();
  if (typeof route !== 'undefined' && route.view === 'detail'){
    registerTab(route.host, route.tool, route.id, '#' + shortId(route.id));
  }
  renderTabBar();
  if (typeof renderInbox === 'function') renderInbox();
  if (splitOpen){
    const sp = $('split-pane');
    if (sp) sp.hidden = false;
    if (splitTarget) loadSplit();
    else renderSplitPane();
  }
  startSSE();
})();
