/* Harness 协同工作台 · 前端
 * 数据来源（全部真实接口）：
 *   /api/sessions*           会话 CRUD / 消息 / 插话
 *   /api/artifacts/tree, /api/artifacts  文件树与预览
 *   /api/status              引擎状态（节点、成本、步骤）
 *   /api/events              SSE 实时事件
 */
'use strict';

const $ = (id) => document.getElementById(id);
const state = { sessions: [], active: null, detail: null, status: null, treeRoot: 'session', mode: 'send' };

const AGENT = {
  N1:  { name: 'WorkBuddy', label: '主控 · 派单', color: '#3b6ef5', letter: 'W' },
  N1Q: { name: '千问', label: '外部检索 · 异构复核', color: '#8b5cf6', letter: 'Q' },
  N2:  { name: 'Harness', label: '首席开发工程师 / 主程', color: '#8b5cf6', letter: 'H' },
  N3:  { name: 'Kimi', label: '视觉设计师 / 图形生成', color: '#ec4899', letter: 'K' },
  N4:  { name: 'Marvis', label: '本地资料与大文件管理', color: '#14a3a3', letter: 'M' },
  N5:  { name: 'Harness', label: '一审质检员', color: '#8b5cf6', letter: 'H' },
  N6:  { name: 'WorkBuddy', label: '二审', color: '#3b6ef5', letter: 'W' },
  N7:  { name: '豆包', label: '三审 + 总结', color: '#f0803c', letter: 'D' },
  N8:  { name: 'WorkBuddy', label: '收口 · 发布确认', color: '#3b6ef5', letter: 'W' },
};

async function api(path, opts) {
  const o = Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {});
  const r = await fetch(path, o);
  try { return await r.json(); } catch { return { ok: false, error: 'bad json' }; }
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}
function toast(msg) {
  const t = $('toast'); t.textContent = msg; t.classList.add('on');
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove('on'), 1800);
}
function shortTime(iso) { return (iso || '').slice(11, 19) || ''; }

/* ---------------- 左栏 ---------------- */
async function loadSessions() {
  const q = $('search').value.trim();
  const r = await api('/api/sessions?q=' + encodeURIComponent(q));
  state.sessions = r.sessions || [];
  renderSessions();
}

function sessColor(s) {
  const palette = ['#3b6ef5', '#8b5cf6', '#ec4899', '#14a3a3', '#f0803c', '#0ea5c7'];
  let h = 0; for (const ch of (s.sid || '')) h = (h * 31 + ch.charCodeAt(0)) % palette.length;
  return palette[h];
}

function renderSessions() {
  const box = $('sessionList');
  if (!state.sessions.length) {
    box.innerHTML = '<div style="padding:12px;color:#7b8794">还没有会话，点「＋ 新建」</div>';
    $('sessCount').textContent = '0 个会话';
    return;
  }
  const groups = {};
  state.sessions.forEach((s) => { const g = s.group || 'multi-agent'; (groups[g] = groups[g] || []).push(s); });
  let html = '';
  Object.keys(groups).forEach((g) => {
    html += `<div class="group">▾ ${esc(g)}</div>`;
    groups[g].forEach((s) => {
      const st = (s.status === 'ok' || s.status === 'success') ? 'ok'
        : s.status === 'running' ? 'run'
        : s.status === 'paused' ? 'pause'
        : s.status === 'stopped' ? 'stop' : '';
      html += `<div class="sess ${state.active === s.sid ? 'on' : ''}" data-sid="${esc(s.sid)}">
        <span class="av" style="background:${sessColor(s)}">${esc((s.title || '·').slice(0, 1))}</span>
        <div class="body">
          <div class="t">${esc(s.title)}</div>
          <div class="m"><span class="st ${st}"></span>${esc(s.status || 'new')} · ${esc(shortTime(s.updated))}</div>
        </div></div>`;
    });
  });
  box.innerHTML = html;
  box.querySelectorAll('.sess').forEach((el) => {
    el.onclick = () => selectSession(el.dataset.sid);
    el.oncontextmenu = (e) => { e.preventDefault(); sessionMenu(el.dataset.sid); };
  });
  $('sessCount').textContent = state.sessions.length + ' 个会话';
}

async function newSession() {
  const r = await api('/api/sessions', { method: 'POST', body: JSON.stringify({ title: '新会话 ' + new Date().toLocaleTimeString() }) });
  if (!r.ok) return toast('新建失败');
  await loadSessions();
  await selectSession(r.session.sid);
  toast('会话已创建');
}

async function sessionMenu(sid) {
  const title = prompt('重命名（留空则归档）', '');
  if (title === null) return;
  if (title.trim()) {
    await api('/api/sessions/' + sid, { method: 'POST', body: JSON.stringify({ action: 'rename', title: title.trim() }) });
  } else {
    await api('/api/sessions/' + sid, { method: 'POST', body: JSON.stringify({ action: 'archive' }) });
  }
  await loadSessions();
  if (state.active === sid) selectSession(sid);
}

async function selectSession(sid) {
  state.active = sid;
  const r = await api('/api/sessions/' + sid);
  if (!r.ok) return toast('打不开会话');
  state.detail = r;
  renderSessions(); renderChat(); renderNodes(); renderTop();
  await loadTree(sid);
  localStorage.setItem('desk.sid', sid);
}

/* ---------------- 中栏 ---------------- */
function renderTop() {
  const meta = (state.detail && state.detail.session) || {};
  $('topName').textContent = meta.title || '未选择会话';
  const s = state.status || {};
  const map = { running: ['run', '运行中'], success: ['ok', '已完成'], paused: ['pause', '已暂停'], stopped: ['stop', '已停止'] };
  const pair = map[s.state] || ['stop', '空闲'];
  $('topBadge').className = 'badge ' + pair[0];
  $('topState').textContent = pair[1];
  $('mNode').textContent = (s.ok_count || 0) + '/' + (s.step_count || 0);
  $('mCost').textContent = '¥' + Number(s.cost || 0).toFixed(2);
}

function renderNodes() {
  const st = (state.detail && state.detail.state) || {};
  const nodes = st.nodes || [];
  $('nodebar').innerHTML = nodes.map((n) => {
    const s = n.status;
    const cls = (s === 'done' || s === 'ok') ? 'done' : s === 'running' ? 'run'
      : (s === 'failed' || s === 'blocked') ? 'blocked' : '';
    const mark = (s === 'done' || s === 'ok') ? '✓' : s === 'running' ? '▶' : '·';
    return `<span class="node ${cls}">${mark} ${esc(n.id)}</span>`;
  }).join('') || '<span class="node">· 尚无节点</span>';
  const meta = (state.detail && state.detail.session) || {};
  $('midTitle').textContent = meta.title || '会话详情';
  $('midRun').textContent = st.run_id || '未开始';
}

function renderEngine() {
  const box = $('enginebar');
  const s = state.status || {};
  const steps = s.steps || [];
  if (!steps.length) { box.innerHTML = '<span class="node">· 引擎空闲</span>'; return; }
  box.innerHTML = steps.map((x, i) => {
    const cls = x.status === 'ok' ? 'done' : (x.status === 'failed' || x.status === 'blocked') ? 'blocked' : 'run';
    const mark = x.status === 'ok' ? '✓' : '▶';
    const sim = x.meta && x.meta.simulated ? '（模拟）' : '';
    return `<span class="node ${cls}" title="${esc(x.error || x.artifact || '')}">${mark} ${i + 1}. ${esc((x.name || '').slice(0, 12))}${sim}</span>`;
  }).join('');
}

function renderChat() {
  const msgs = (state.detail && state.detail.messages) || [];
  const box = $('chat');
  if (!msgs.length) { box.innerHTML = '<div class="sys"><span class="line"></span>会话是空的，发一条消息开始</div>'; return; }
  box.innerHTML = msgs.map((m) => {
    const role = m.role || 'agent';
    if (role === 'system') return `<div class="sys"><span class="line"></span>${esc(m.text)} · ${esc(shortTime(m.at))}</div>`;
    if (m.artifact) {
      return `<div class="msg"><span class="av" style="background:#3b6ef5">${esc(String(m.node || 'A')[0])}</span>
        <div class="col"><div class="who"><b>${esc(m.node || 'artifact')}</b><span>${esc(shortTime(m.at))}</span></div>
        <div class="artifact" data-path="${esc(m.artifact)}"><span class="ico">{}</span>
          <div><div class="nm">${esc(String(m.artifact).split(/[\\/]/).pop())}</div>
          <div class="meta">${esc(m.node || '')} · artifacts · ${esc(m.trust || 'untrusted')}</div></div></div></div></div>`;
    }
    const isUser = role === 'user';
    const a = AGENT[m.node] || (isUser ? { name: '我', label: '', color: '#3b6ef5', letter: '我' }
      : { name: role, label: '', color: '#7b8794', letter: String(role).slice(0, 1).toUpperCase() });
    return `<div class="msg ${isUser ? 'user' : ''}">
      <span class="av" style="background:${a.color}">${esc(a.letter)}</span>
      <div class="col">
        <div class="who"><b>${esc(a.name)}</b>${a.label ? '（' + esc(a.label) + '）' : ''}<span>${esc(shortTime(m.at))}</span></div>
        <div class="bubble">${esc(m.text)}</div>
      </div></div>`;
  }).join('');
  box.querySelectorAll('.artifact').forEach((el) => {
    el.onclick = () => { switchTab('files'); openFile(el.dataset.path, null); };
  });
  box.scrollTop = box.scrollHeight;
}

/* ---------------- 发送 / 插话 / 控制 ---------------- */
async function send() {
  const ta = $('ta'); const text = ta.value.trim();
  if (!text || !state.active) return;
  const mode = state.mode;
  ta.value = '';
  if (mode === 'send') {
    await api('/api/sessions/' + state.active + '/message', { method: 'POST', body: JSON.stringify({ role: 'user', text }) });
  } else {
    const r = await api('/api/sessions/' + state.active + '/interject', { method: 'POST', body: JSON.stringify({ type: mode, text }) });
    toast(r.ok ? '插话已入队，下一个安全点生效' : '插话失败：' + (r.error || ''));
  }
  await selectSession(state.active);
}

async function ctrl(path, label) {
  const r = await api(path, { method: 'POST', body: JSON.stringify({}) });
  toast(r.ok === false ? label + '失败' : label + '已发送');
  await refreshStatus();
}

/* ---------------- 右栏 ---------------- */
async function loadTree(sid) {
  const r = await api('/api/artifacts/tree?root=' + encodeURIComponent(state.treeRoot) +
    '&sid=' + encodeURIComponent(state.treeRoot === 'session' ? (sid || '') : ''));
  if (!r.ok) { $('tree').innerHTML = '<div style="color:#7b8794;padding:8px">读不到目录</div>'; return; }
  $('tree').innerHTML = renderTree(r.tree || [], 0);
  $('tree').querySelectorAll('[data-path]').forEach((el) => {
    el.onclick = () => openFile(el.dataset.path, el);
  });
}

const FILE_ICO = { '.json': '{}', '.jsonl': '≡', '.md': 'M', '.svg': '◈', '.csv': '⊞', '.py': 'Py' };

function renderTree(nodes, depth) {
  return nodes.map((n) => {
    const pad = 6 + depth * 12;
    if (n.type === 'dir') {
      return `<div class="row dir" style="padding-left:${pad}px">📁 ${esc(n.name)}</div>` +
        renderTree(n.children || [], depth + 1);
    }
    const ext = (n.name.match(/\.[^.]+$/) || [''])[0].toLowerCase();
    return `<div class="row" data-path="${esc(n.path)}" style="padding-left:${pad}px">
      <span style="color:#7b8794">${esc(FILE_ICO[ext] || '·')}</span>${esc(n.name)}
      <span class="size">${(n.size || 0)} B</span></div>`;
  }).join('');
}

async function openFile(path, el) {
  document.querySelectorAll('#tree .row.on').forEach((x) => x.classList.remove('on'));
  if (el) el.classList.add('on');
  const r = await api('/api/artifacts?path=' + encodeURIComponent(path));
  const head = $('prevName'); const body = $('prevBody');
  if (!r.ok) { head.textContent = '读取失败'; body.innerHTML = '<pre>' + esc(r.error || '') + '</pre>'; return; }
  head.innerHTML = `<span>${esc(String(path).split(/[\\/]/).pop())}</span>
    <span class="chip">${(r.size || 0)} B</span>`;
  if (r.text !== undefined) {
    body.innerHTML = '<pre>' + esc(r.text) + '</pre>' +
      (r.truncated ? '<div style="color:#e2942b;font-size:11px;margin-top:6px">（已截断，仅显示前 512KB）</div>' : '');
  } else if (r.base64) {
    body.innerHTML = `<img src="data:${r.mime};base64,${r.base64}" style="max-width:100%;border-radius:8px">`;
  } else {
    body.innerHTML = '<pre>（二进制文件）</pre>';
  }
}

function renderTask() {
  const s = state.status || {};
  const st = (state.detail && state.detail.state) || {};
  const ctx = (state.detail && state.detail.context) || {};
  const ev = s.precheck || {};
  const steps = s.steps || [];
  const rows = [
    ['引擎状态', s.state || 'idle'],
    ['节点进度', (s.ok_count || 0) + ' / ' + (s.step_count || 0)],
    ['本轮成本', '¥' + Number(s.cost || 0).toFixed(4)],
    ['验收', ev.acceptance || '—'],
    ['完整性', String(ev.integrity)],
    ['评测', (ev.eval_verdict || '—') + ' · 门禁 ' + (ev.gates || '—')],
    ['工件数', ev.artifacts || '—'],
    ['上下文澄清', String((ctx.requirement_clarifications || []).length) + ' 条'],
    ['截断事件', String(ctx.truncation_events || 0)],
    ['当前 run', st.run_id || '未开始'],
  ];
  $('taskBody').innerHTML =
    '<table style="width:100%;border-collapse:collapse">' +
    rows.map((r) => `<tr><td style="color:#7b8794;padding:3px 0">${esc(r[0])}</td>
      <td style="text-align:right;font-weight:600">${esc(r[1])}</td></tr>`).join('') + '</table>' +
    '<div style="margin-top:12px;color:#7b8794">最近步骤</div>' +
    (steps.length ? steps.slice(-6).map((x) =>
      `<div style="padding:2px 0">${x.status === 'ok' ? '✓' : '·'} ${esc((x.name || '').slice(0, 18))}
       <span style="color:#a3adba">${esc((x.meta && x.meta.cost_source) || '')}</span></div>`).join('')
      : '<div style="color:#a3adba">暂无</div>');
}

async function renderTaskExtra() {
  const box = document.getElementById('taskExtra');
  if (!box) return;
  const [au, rc] = await Promise.all([api('/api/audit?n=8'), api('/api/reconcile')]);
  let html = '';
  if (rc && rc.ok && rc.period) {
    html += '<div style="margin-top:12px;color:#7b8794">成本对账（' + esc(rc.period) + '）</div>';
    html += '<div style="padding:2px 0">' + esc(rc.provider || '-') + ' ' + esc(String(rc.calls || 0)) +
      ' 次 · 估算 ¥' + Number(rc.estimate_cny || 0).toFixed(4) +
      ' · 余额差 ¥' + Number(rc.balance_delta_cny || 0).toFixed(4) +
      ' · 偏差 ' + (rc.deviation_pct === null ? '待快照' : (rc.deviation_pct + '%')) + '</div>';
  }
  if (au && au.ok && (au.rows || []).length) {
    html += '<div style="margin-top:12px;color:#7b8794">网关审计（最近 ' + au.rows.length + ' 条）</div>';
    html += au.rows.slice().reverse().map(function (x) {
      return '<div style="padding:1px 0;font-size:11.5px;color:#4b5563">' + esc(x.ts) + ' ' +
        esc(x.path) + ' · ' + esc(x.code) + ' · ' + esc(x.caller || '-') + ' · ' + esc(x.fp || '') + '</div>';
    }).join('');
  }
  box.innerHTML = html;
}

/* ---------------- 记忆 / 编排 ---------------- */
async function renderMemory() {
  const d = await api('/api/memory');
  const box = $('memList');
  if (!d || !box) return;
  const shared = d.shared || [];
  const agents = d.agents || [];

  const sel = $('memScope');
  if (sel) {
    const cur = sel.value;
    sel.innerHTML = '<option value="shared">共享区（' + shared.length + '）</option>' +
      agents.map(function (a) { return '<option value="' + esc(a.id) + '">' + esc(a.label || a.id) + '（' + a.count + '）</option>'; }).join('');
    sel.value = cur || 'shared';
  }

  const scope = sel ? sel.value : 'shared';
  let items = [];
  if (scope === 'shared') items = shared;
  else {
    const a = agents.find(function (x) { return x.id === scope; });
    items = (a && a.items) || [];
  }

  if (!items.length) { box.innerHTML = '<div style="padding:8px;color:#7b8794">这个区还没有记忆</div>'; return; }
  box.innerHTML = items.map(function (e) {
    return '<div class="row" style="align-items:flex-start">' +
      '<div style="flex:1"><div style="font-weight:600">' + esc(e.key) + '</div>' +
      '<div style="color:#4b5563">' + esc(e.value) + '</div>' +
      '<div style="color:#a3adba;font-size:11px">' + esc(e.source || '') + ' · ' + esc(e.t || '') + '</div></div>' +
      '<span class="size" data-del="' + esc(String(e.id)) + '" data-scope="' + esc(scope) + '" style="cursor:pointer;color:#e05252">×</span></div>';
  }).join('');
  box.querySelectorAll('[data-del]').forEach(function (el) {
    el.onclick = async function () {
      const scope2 = el.dataset.scope;
      await api('/api/memory/delete', { method: 'POST', body: JSON.stringify({
        scope: scope2 === 'shared' ? 'shared' : 'private',
        agent: scope2 === 'shared' ? '' : scope2, id: el.dataset.del }) });
      renderMemory();
    };
  });
}

async function renderFlow() {
  const d = await api('/api/workflow');
  const box = $('flowList');
  if (!box) return;
  const steps = (d && d.steps) || [];
  if (!steps.length) { box.innerHTML = '<div style="padding:8px;color:#7b8794">编排表为空（workflow.json 未配置步骤）</div>'; return; }
  box.innerHTML = steps.map(function (x, i) {
    return '<div class="row"><span class="size" style="margin:0 6px 0 0">' + (i + 1) + '</span>' +
      '<div style="flex:1"><div style="font-weight:600">' + esc(x.name || '') + '</div>' +
      '<div style="color:#a3adba;font-size:11px">' + esc(x.role || '') + ' · ' + esc(x.source || '') +
      (x.call ? ' · call=' + esc(x.call) : '') + (x.node ? ' · ' + esc(x.node) : '') + '</div></div></div>';
  }).join('');
}

function switchTab(name) {
  document.querySelectorAll('#tabs .tab').forEach((x) => x.classList.toggle('on', x.dataset.tab === name));
  document.querySelectorAll('.pane').forEach((x) => x.classList.toggle('on', x.id === 'pane-' + name));
  if (name === 'task') { renderTask(); renderTaskExtra(); }
  if (name === 'memory') renderMemory();
  if (name === 'flow') renderFlow();
  if (name === 'browser' && $('bFrame').src === 'about:blank') loadBrowser($('bUrl').value.trim());
}

/* ---------------- 状态 ---------------- */
async function refreshStatus() {
  const s = await api('/api/status');
  if (!s || s.error) { $('gwText').textContent = '网关离线'; return; }
  state.status = s;
  $('gwText').textContent = '网关在线';
  renderTop(); renderEngine();
  if ($('pane-task').classList.contains('on')) renderTask();
}

async function refreshDetail() {
  if (!state.active) return;
  const r = await api('/api/sessions/' + state.active);
  if (!r.ok) return;
  const before = ((state.detail && state.detail.messages) || []).length;
  state.detail = r;
  if ((r.messages || []).length !== before) { renderChat(); renderNodes(); }
}

/* ---------------- SSE ---------------- */
let es = null, retries = 0;
function connectEvents() {
  if (es) { try { es.close(); } catch { } }
  es = new EventSource('/api/events');
  es.onopen = () => { retries = 0; };
  es.onerror = () => { retries++; if (retries > 3) setTimeout(connectEvents, 1500); };
  es.onmessage = (e) => {
    let p; try { p = JSON.parse(e.data); } catch { return; }
    const d = p.data || {};
    if (p.event === 'session.message' && d.sid === state.active) refreshDetail();
    else if (p.event === 'session.created') loadSessions();
    else if (p.event === 'session.interject') {
      if (d.sid === state.active) { toast(d.status === 'applied' ? '插话已生效' : '插话已入队'); refreshDetail(); }
    } else if (p.event === 'engine.state') {
      if (d.state === 'paused') toast('已在安全点暂停，点「继续」恢复');
      if (d.safepoint !== undefined) $('midSafepoint').textContent = '安全点 SP' + d.safepoint;
      refreshStatus();
    } else if (p.event === 'engine.log') {
      refreshStatus();
      if (d.level === 'INTERJECT') { toast('插话已生效'); refreshDetail(); }
    }
  };
}

/* ---------------- 绑定 ---------------- */
$('newBtn').onclick = newSession;
$('search').oninput = loadSessions;
$('sendBtn').onclick = send;
$('ta').addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send(); });

document.querySelectorAll('#modes .mode[data-mode]').forEach((b) => {
  b.onclick = () => {
    document.querySelectorAll('#modes .mode[data-mode]').forEach((x) => x.classList.remove('on'));
    b.classList.add('on');
    state.mode = b.dataset.mode;
    $('hint').textContent = state.mode === 'send'
      ? '💡 普通消息进入会话记录；工作流运行中建议用「插话」。'
      : state.mode === 'clarify'
      ? '💡 澄清作为上下文补丁追加，影响未开始的节点；已完成工件若受影响会走 rework。'
      : '💡 补充资料按数据通道处理（data_only），不进入指令通道。';
  };
});
$('pauseBtn').onclick = () => ctrl('/api/pause', '打断请求');
$('stopBtn').onclick = () => ctrl('/api/stop', '停止');
$('resumeBtn').onclick = () => ctrl('/api/resume', '继续');

document.querySelectorAll('#tabs .tab').forEach((t) => { t.onclick = () => switchTab(t.dataset.tab); });
document.querySelectorAll('#treeRoots .mode').forEach((b) => {
  b.onclick = () => {
    document.querySelectorAll('#treeRoots .mode').forEach((x) => x.classList.remove('on'));
    b.classList.add('on'); state.treeRoot = b.dataset.root; loadTree(state.active);
  };
});
$('bUrl').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadBrowser($('bUrl').value.trim()); });

var ALLOWED_URL = function (u) {
  try {
    var x = new URL(u);
    return x.hostname === '127.0.0.1' || x.hostname === 'localhost' || u === 'about:blank';
  } catch (e) { return false; }
};

function loadBrowser(url) {
  if (!ALLOWED_URL(url)) { toast('只允许本机地址（127.0.0.1 / localhost）'); return; }
  document.getElementById('bFrame').src = url;
  document.getElementById('bUrl').value = url;
}


function bindMemory() {
  var b = $('memAdd'); if (!b) return;
  b.onclick = async function () {
    var scope = $('memScope').value, key = $('memKey').value.trim(), val = $('memVal').value.trim();
    if (!key || !val) { toast('键和值都要填'); return; }
    var r = await api('/api/memory', { method: 'POST', body: JSON.stringify({
      scope: scope === 'shared' ? 'shared' : 'private',
      agent: scope === 'shared' ? '' : scope, key: key, value: val }) });
    if (r && r.ok) { $('memKey').value = ''; $('memVal').value = ''; toast('已写入'); renderMemory(); }
    else toast('写入失败');
  };
  var sel = $('memScope'); if (sel) sel.onchange = renderMemory;
}
bindMemory();
/* ---------------- 启动 ---------------- */
(async function boot() {
  await loadSessions();
  const last = localStorage.getItem('desk.sid');
  const pick = state.sessions.find((s) => s.sid === last) || state.sessions[0];
  if (pick) await selectSession(pick.sid);
  else { renderChat(); renderNodes(); await loadTree(''); }
  await refreshStatus();
  connectEvents();
  setInterval(refreshStatus, 30000);
})();
