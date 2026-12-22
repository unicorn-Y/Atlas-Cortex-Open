const qs = new URLSearchParams(window.location.search);
const isElectron = Boolean(window.cortexWatch?.isElectron);

const state = {
  mode: qs.get('mode') || (isElectron ? 'hud' : 'console'),
  tab: 'monitor',
  hubUrl: localStorage.getItem('cw_hub_url') || qs.get('hub') || (location.protocol.startsWith('http') ? location.origin : 'http://127.0.0.1:18765'),
  fallbackUrl: localStorage.getItem('cw_fallback_url') || qs.get('fallback') || 'http://127.0.0.1:8765',
  activeBase: '',
  connKind: 'connecting',
  snapshot: null,
  selectedSessionId: '',
  selectedReviewId: '',
  expandedRules: new Set(),
  ws: null,
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add('hidden'), 2600);
}

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
}

function setMode(mode) {
  if (mode==='hud') $('tab-monitor').classList.remove('opened');
  state.mode = mode;
  document.body.dataset.mode = mode;
  timeline();
  document.querySelectorAll('.mode-btn').forEach((b) => b.classList.toggle('active', b.dataset.setMode === mode));
  if (isElectron) {
    const corner = state.snapshot?.config?.ui?.dock_corner || 'bottom-right';
    window.cortexWatch.setMode(mode, corner);
  }
}

function setTab(tab) {
  state.tab = tab;
  timeline();
  document.querySelectorAll('.nav-tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tab}`));
  if (tab === 'settings' && !$('cfg-enabled') && state.snapshot?.config) {
    renderSettings();
  }
}

async function apiFetch(path, opts = {}) {
  const candidates = [];
  if (state.activeBase) candidates.push(state.activeBase);
  if (state.hubUrl && !candidates.includes(state.hubUrl)) candidates.push(state.hubUrl);
  if (state.fallbackUrl && !candidates.includes(state.fallbackUrl)) candidates.push(state.fallbackUrl);

  let lastErr = null;
  for (const base of candidates) {
    try {
      const url = base.replace(/\/+$/, '') + path;
      let ok = false;
      let status = 0;
      let text = '';
      if (window.cortexWatch?.httpRequest) {
        const r = await window.cortexWatch.httpRequest(url, {
          method: opts.method || 'GET',
          headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
          body: opts.body,
        });
        ok = r.ok;
        status = r.status;
        text = r.text;
      } else {
        const res = await fetch(url, {
          ...opts,
          headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
        });
        ok = res.ok;
        status = res.status;
        text = await res.text();
      }
      if (!ok) {
        throw new Error(`HTTP ${status}: ${text.slice(0, 180)}`);
      }
      const data = JSON.parse(text);
      state.activeBase = base;
      state.connKind = base === state.hubUrl ? 'hub' : 'local';
      updateConnBadge();
      return data;
    } catch (err) {
      lastErr = err;
    }
  }
  state.connKind = 'offline';
  updateConnBadge();
  throw lastErr || new Error('无法连接到 Cortex Hub 或本机服务');
}

function updateConnBadge() {
  renderHealth();
  const el = $('conn-badge');
  el.className = 'conn-badge';
  if (state.connKind === 'hub') {
    el.classList.add('conn-hub');
    el.textContent = 'Hub 在线';
  } else if (state.connKind === 'local') {
    el.classList.add('conn-local');
    el.textContent = '本机';
  } else if (state.connKind === 'connecting') {
    el.classList.add('conn-connecting');
    el.textContent = '连接中...';
  } else {
    el.classList.add('conn-offline');
    el.textContent = '断线';
  }
}

async function loadSnapshot() {
  try {
    const snap = await apiFetch('/api/cortex/watchdog/snapshot?active_hours=24');
    applySnapshot(snap);
    connectWebSocket();
  } catch (err) {
    renderHealth();
    if (!state.snapshot) $('sessions-strip').innerHTML = '<details class="problem"><summary>连接失败，等待重试 · 原文</summary>'+escapeHtml(err.message)+'</details>';
  }
}

function connectWebSocket() {
  if (!state.activeBase) return;
  if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
  try {
    const wsUrl = state.activeBase.replace(/^http/, 'ws').replace(/\/+$/, '') + '/api/cortex/watchdog/ws';
    const ws = new WebSocket(wsUrl);
    state.ws = ws;
    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === 'hello' && msg.snapshot) {
          applySnapshot(msg.snapshot);
        } else if (msg.type === 'alert_created') {
          const alerts = msg.data?.alerts || [];
          const hasRed = alerts.some((a) => a.level === 'violated');
          if (hasRed && isElectron && state.snapshot?.config?.ui?.desktop_notify_on_red) {
            const first = alerts.find((a) => a.level === 'violated');
            window.cortexWatch.notify(` 规则违规: ${first.rule_title}`, first.reason || first.quote);
          }
          loadSnapshot();
        } else if (msg.type !== 'heartbeat') {
          loadSnapshot();
        }
      } catch (_) {}
    };
    ws.onclose = () => {
      state.ws = null;
      setTimeout(() => connectWebSocket(), 5000);
    };
  } catch (_) {}
}

function applySnapshot(snap) {
  state.snapshot = snap;
  if (!snap.sessions?.length) state.selectedSessionId = '';
  if (!selected() && snap.sessions?.length) {
    // Prefer a session with red lights, else most recent
    const redSess = snap.sessions.find((s) => s.red_count > 0);
    state.selectedSessionId = (redSess || snap.sessions[0]).session_id;
  }
  if (!state.selectedReviewId && snap.reviews?.length) {
    state.selectedReviewId = snap.reviews[0].id;
  }
  if (isElectron && snap.config?.ui) {
    window.cortexWatch.setWindowPrefs({
      alwaysOnTop: Boolean(snap.config.ui.always_on_top),
      opacity: Number(snap.config.ui.opacity ?? 0.96),
      shortcut: snap.config.ui.shortcut || 'Alt+Shift+W',
    });
  }
  renderAll();
}

function renderAll() {
  const snap = state.snapshot;
  if (!snap) return;
  const sum = snap.summary || {};

  const usage = snap.usage || {};
  const cacheRate = usage.prompt_tokens > 0 ? Math.round((usage.cached_tokens / usage.prompt_tokens) * 100) : 0;
  $('usage-mini').textContent = `今日 ${(usage.total_tokens || 0).toLocaleString()} tok · 缓存${cacheRate}%`;

  // Nav badges
  $('badge-rules').textContent = String(snap.rules?.length || 0);
  const bRed = $('badge-red');
  bRed.textContent = String(sum.total_red || 0);
  bRed.classList.toggle('hidden', !sum.total_red);
  const bRev = $('badge-reviews');
  bRev.textContent = String(sum.open_reviews || 0);
  bRev.classList.toggle('hidden', !sum.open_reviews);

  renderMonitor();
  renderAlertsAside();
  renderAssets();
  renderReviews();
  if (state.tab === 'settings' && !$('cfg-enabled') && snap.config) renderSettings();
}

const esc = escapeHtml;
const categories = {redline:'红线', rule:'规则', sop:'SOP', reflection:'反思'};
const selected = () => state.snapshot?.sessions?.find(s => s.session_id === state.selectedSessionId);
const empty = text => '<div class="empty-state">'+esc(text)+'</div>';
function title(s) {
  const name = s.title?.trim();
  if (name && name !== s.session_id && !/^(codex|antigravity) [a-f\d-]{6,}$/i.test(name)) return name;
  return s.user_goal || (name !== s.session_id && name) || '暂无任务摘要';
}
function status(s) {
  if (s.red_count > 0) return ['risk', s.red_count+' 违规'];
  if (s.last_error) return ['error','检查异常'];
  if (s.warn_count > 0) return ['warn',s.warn_count+' 警示'];
  return s.checks_count > 0 ? ['ok','未见风险'] : ['idle','未检查'];
}

function renderHealth() {
  const rows = state.snapshot?.sessions || [];
  const sum = state.snapshot?.summary || {};
  const issues = rows.filter(s => s.last_error).length;
  const pending = rows.filter(s => status(s)[0] === 'idle').length;
  const red = sum.total_red || rows.reduce((n,s)=>n+Number(s.red_count||0),0);
  const warn = sum.total_warn || rows.reduce((n,s)=>n+Number(s.warn_count||0),0);
  const [kind, label] = state.connKind === 'offline' ? ['error','已断线']
    : !state.snapshot ? ['idle','加载中']
    : red ? ['risk',red+' 违规']
    : issues ? ['error',warn ? `${issues} 异常 · ${warn} 警示` : issues+' 检查异常']
    : warn ? ['warn',warn+' 警示']
    : !rows.length ? ['idle','暂无活动']
    : pending ? ['idle',pending+' 未检查']
    : ['ok','未见风险'];
  $('health').textContent = label;
  $('pill-expand-btn').title = state.connKind === 'offline' ? '已断线，显示上次同步的会话' :
    `违规 ${red} · 警示 ${warn} · 检查异常 ${issues} · 待检查 ${pending}，点击查看会话`;
  $('health').className = kind;
  $('pill-stats').textContent = (state.snapshot ? rows.length : '—')+' 会话';
  $('count').textContent = (state.snapshot ? rows.length : '—');
}

function updated(s) {
  const ts = s.updated_at;
  if (!ts) return s.last_checked_at ? '上次检查 '+fmtTime(s.last_checked_at) : '';
  const date = new Date(Number(ts) ? Number(ts)*(ts>1e12?1:1000) : ts);
  if (isNaN(date.getTime())) return '';
  const mins = Math.floor((Date.now()-date)/60000);
  if (mins >= 0 && mins < 60) return mins ? mins+' 分钟前更新' : '刚刚更新';
  return (date.toDateString()===new Date().toDateString()?'今天':(date.getMonth()+1)+'月'+date.getDate()+'日')+' '+fmtTime(date.getTime()/1000).slice(0,5)+' 更新';
}
function agent(s) {
  const value = s.source_agent || '未知 Agent';
  return ({codex:'Codex',antigravity:'Antigravity',claude:'Claude',gemini:'Gemini'})[value.toLowerCase()] || value;
}
const filters = {
  all: () => true,
  errors: s => Boolean(s.last_error),
  pending: s => status(s)[0] === 'idle',
};
let filter = 'all';
function device(s) {
  return '<small title="'+esc(s.device_id)+'">'+esc(s.device_id?.replace(/^DESKTOP-/i,'') || '设备未知')+'</small>';
}
function glyph(s) {
  const star = agent(s) === 'Antigravity';
  return `<svg class="agent-icon ${star?'star':''}" viewBox="0 0 24 24" aria-hidden="true"><path d="${star?'M12 2Q13 11 22 12Q13 13 12 22Q11 13 2 12Q11 11 12 2Z':'M3 4h18v16H3zM7 9l3 3-3 3m6 0h4'}"/></svg>`;
}
function renderSessionsStrip() {
  const all = state.snapshot?.sessions || [];
  const rows = all.filter(filters[filter]);
  $('errors').textContent = all.filter(filters.errors).length;
  $('pending').textContent = all.filter(filters.pending).length;
  $('errors').classList.toggle('error',all.some(filters.errors));
  for (const btn of $('filters').children) btn.setAttribute('aria-pressed',btn.dataset.filter === filter);
  const rail = $('sessions-strip');
  const focus = document.activeElement?.dataset.sid;
  rail.innerHTML = rows.map(s => {
    const [kind,label] = status(s);
    return `<button class="session-chip" aria-current="${s===selected()}" data-sid="${esc(s.session_id)}">
      ${glyph(s)}
      <span class="line"><strong>${esc(agent(s))}</strong>${device(s)}<time>${updated(s).replace('更新','')}</time></span>
      <span class="line"><span class="excerpt" title="${esc(title(s))}">${esc(title(s))}</span><b class="${kind}">${esc(label)}</b></span>
    </button>`;
  }).join('') || empty(filter==='all'?'暂无会话':'没有符合条件的会话');
  if (focus) Array.from(rail.children).find(b=>b.dataset.sid===focus)?.focus({preventScroll:true});
}
$('filters').onclick = e => {
  const target = e.target.closest('[data-filter]');
  if (!target || !state.snapshot) return;
  filter = filter===target.dataset.filter ? 'all' : target.dataset.filter;
  $('sessions-strip').scrollTop = 0;
  renderSessionsStrip();
};

function overview() {
  const rows = state.snapshot.sessions || [];
  const errors = rows.filter(filters.errors);
  const sum = key => rows.reduce((n,s) => n+Number(s[key] || 0),0);
  const warn = state.snapshot.summary?.total_warn ?? sum('warn_count');
  const red = state.snapshot.summary?.total_red ?? sum('red_count');
  $('overview').innerHTML = `<div class="metrics">
    <span><b class="${errors.length?'error':''}">${errors.length}</b>检查异常</span>
    <span><b class="${warn?'warn':''}">${esc(warn)}</b>警示</span>
    <span><b class="${red?'risk':''}">${esc(red)}</b>违规</span>
    </div>`+errors.map(s=>`<button class="issue" data-sid="${esc(s.session_id)}" aria-current="${s===selected()}">
      <span class="line">${glyph(s)}<strong>${esc(agent(s))}</strong>${device(s)}<svg aria-hidden="true" viewBox="0 0 24 24"><path d="M10 6l6 6-6 6"/></svg></span>
      <span class="excerpt">${esc(title(s))}</span></button>`).join('');
}
$('overview').onclick = e => {
  const btn = e.target.closest('[data-sid]');
  if (!btn) return;
  filter = 'all';
  state.selectedSessionId = btn.dataset.sid;
  renderMonitor();
  $('focus').scrollTop = 0;
  document.querySelector('.session-chip[aria-current=true]')?.scrollIntoView({block:'nearest'});
  document.querySelector('.issue[aria-current=true]')?.focus({preventScroll:true});
};

$('sessions-strip').onclick = e => {
  const button = e.target.closest('[data-sid]');
  if (!button) return;
  state.selectedSessionId = button.dataset.sid;
  $('tab-monitor').classList.add('opened');
  $('focus').scrollTop = 0;
  renderMonitor();
  if ($('back').offsetWidth) $('back').focus({preventScroll:true});
};
$('back').onclick = () => {
  $('tab-monitor').classList.remove('opened');
  document.querySelector('[aria-current=true]')?.focus();
};

let recentKey = '', recentAt = 0, generation = 0;
async function timeline() {
  const id = selected()?.session_id;
  if (!id || state.mode === 'pill' || state.tab !== 'monitor') return;
  if (state.mode === 'hud' && !$('tab-monitor').classList.contains('opened')) return;
  const url = state.activeBase.replace(/\/+$/,'')+'/api/cortex/sessions/'+encodeURIComponent(id)+'?tail=true&limit=12';
  if (recentKey === url && Date.now()-recentAt < 14000) return;
  if (recentKey !== url) $('activity').innerHTML = empty('读取近期活动…');
  recentKey = url;
  recentAt = Date.now();
  const request = ++generation;
  try {
    const result = window.cortexWatch?.httpRequest
      ? await window.cortexWatch.httpRequest(url,{method:'GET'}) : await fetch(url);
    if (!result.ok) throw new Error('HTTP '+result.status);
    const data = window.cortexWatch?.httpRequest ? JSON.parse(result.text) : await result.json();
    if (generation !== request) return;
    const events = (data.session?.events || []).slice(-6).reverse();
    const labels = {user:'用户输入',assistant:'助手回复',tool:'工具返回',tool_call:'调用工具',tool_result:'工具返回',system:'系统事件',message:'消息'};
    $('activity').innerHTML = '<h2>近期活动</h2>'+ (events.map(event => {
      const t = Number(event.timestamp);
      const time = t ? fmtTime(t>1e12 ? t/1000 : t) : event.timestamp ? fmtTime(Date.parse(event.timestamp)/1000) : '—';
      const label = (event.event_type !== 'message' && labels[event.event_type]) || labels[event.role] || labels[event.event_type] || '会话事件';
      return `<div class="event"><time>${time}</time><span class="${event.is_error?'risk':''}">${esc(label)}${event.is_error?'异常':''}</span><code title="${esc(event.tool_name)}">${esc(event.tool_name)}</code></div>`;
    }).join('') || empty('暂无活动记录'));
  } catch {
    if (generation === request) $('activity').innerHTML = empty('暂时无法读取近期活动');
  }
}

function renderMonitor() {
  renderHealth();
  overview();
  renderSessionsStrip();
  const s = selected();
  $('ops').hidden = !s;
  if (!s) {
    $('tab-monitor').classList.remove('opened');
    $('task').innerHTML = empty('等待会话同步');
    $('activity').innerHTML = $('checks').innerHTML = $('led-wall').innerHTML = '';
    recentKey = '';
    generation++;
    return;
  }
  const [kind,label] = status(s);
  const error = String(s.last_error || '');
  const hint = /timeout|timed out/i.test(error) ? '请求超时，请检查网络或模型服务' :
    /401|403|unauthor/i.test(error) ? '鉴权失败，请核对服务密钥' :
    /429|rate.limit/i.test(error) ? '服务限流，请稍后重试' :
    /connect|refused/i.test(error) ? '无法连接检查服务' :
    /delimiter|unterminated|json|expecting value/i.test(error) ? '检查结果解析失败' : '上次检查未完成';
  const same = $('task').dataset.id === s.session_id;
  const wasOpen = same && document.querySelector('#task .problem[open]');
  const infoOpen = same && document.querySelector('#task .info[open]');
  const more = same && document.querySelector('#task .more[aria-expanded=true]');
  const summary = s.rolling_summary && s.rolling_summary !== title(s) ? s.rolling_summary : '';
  const longSummary = summary.length > 66;
  $('task').dataset.id = s.session_id;
  $('task').innerHTML = `<div class="line"><strong>${esc(agent(s))}</strong><small>${esc(s.device_id)}</small><b class="${kind}">${esc(label)}</b></div>
    <h1>${esc(title(s))}</h1>
    ${error?`<details class="problem" ${wasOpen?'open':''}><summary>${hint} · 原文</summary>${esc(error)}</details>`:''}
    ${summary ? `<p id="summary-text">${esc(summary)}</p>` : ''}
    ${longSummary ? `<button class="more" aria-expanded="${Boolean(more)}" aria-controls="summary-text"><span>展开摘要</span><span>收起摘要</span></button>` : ''}
    <details class="info" ${infoOpen?'open':''}><summary>会话详情</summary>${esc(s.user_goal || '')}<br>设备 · ${esc(s.device_id)}<br>ID · ${esc(s.session_id)}<br>检查序号 · ${esc(s.last_checked_seq ?? '—')}　记忆刷新 · ${esc(s.refresh_count ?? '—')}</details>`;
  const toggle = document.querySelector('#task .more');
  if (toggle) toggle.onclick = () => toggle.setAttribute('aria-expanded', String(toggle.getAttribute('aria-expanded') !== 'true'));
  $('checks').innerHTML = '<h2>检查记录</h2>'+ (s.last_checked_at ? '<time>'+fmtTime(s.last_checked_at)+'</time>　' : '') + '累计检查 '+esc(s.checks_count ?? '—')+' 次';
  timeline();
  renderLedWall();
}

function renderLedWall() {
  const s = selected();
  if (!s) return;
  const labels = {violated:'违规',warn:'警示',pass:'遵守',idle:'未涉及'};
  const unique = new Map();
  for (const rule of state.snapshot.rules || []) {
    if (rule.status !== 'active') continue;
    const light = s.rule_lights?.[rule.id] || {};
    const st = Object.hasOwn(labels,light.status) ? light.status : 'idle';
    if (st === 'idle' && !$('chk-show-idle').checked) continue;
    const key = (rule.title || rule.id).trim().toLowerCase();
    const rank = Object.keys(labels).indexOf(st);
    if (!unique.has(key) || unique.get(key).rank > rank) unique.set(key,{rule,light,st,rank});
  }
  $('led-wall').innerHTML = [...unique.values()].sort((a,b)=>a.rank-b.rank).map(({rule,light,st}) =>
    `<details data-rule="${esc(rule.id)}" ${state.expandedRules.has(rule.id)?'open':''}>
      <summary><small>${esc(categories[rule.category] || rule.category)}</small>　${esc(rule.title)}　<b class="${st}">${labels[st]}</b></summary>
      ${esc(rule.rule_text)}<p>${esc(light.reason)}</p><code>${esc(light.quote)}</code>
      <small>${esc(light.blame_type)} ${light.event_seq?'序号 '+esc(light.event_seq):''}</small>
    </details>`).join('') || empty('暂无规则判定');
  $('led-wall').querySelectorAll('details').forEach(d => d.ontoggle = () => {
    if (d.isConnected) state.expandedRules[d.open?'add':'delete'](d.dataset.rule);
  });
}

function renderAlertsAside() {
  const el = $('alerts-list');
  const alerts = state.snapshot?.alerts || [];
  if (!alerts.length) {
    el.innerHTML = '<div class="empty-state">暂无告警记录</div>';
    return;
  }
  el.innerHTML = alerts
    .slice(0, 30)
    .map((a) => `
      <div class="alert-item lvl-${esc(a.level)} ${a.user_feedback === 'false_positive' ? 'is-fp' : ''}">
        <div style="display:flex;justify-content:space-between;gap:6px">
          <strong>${a.level === 'violated' ? '违规 ·' : '警示 ·'} ${escapeHtml(a.rule_title || a.rule_id)}</strong>
          <time class="muted">${fmtTime(a.created_at)}</time>
        </div>
        <div class="muted">${escapeHtml(a.device_id)} · ${escapeHtml(a.source_agent)}</div>
        <div>${escapeHtml(a.reason)}</div>
        ${a.quote ? `<code class="quote-code">${escapeHtml(a.quote)}</code>` : ''}
        <div class="alert-actions">
          <button class="btn btn-ghost btn-xs" data-fb="confirmed" data-aid="${escapeHtml(a.id)}">确认有效</button>
          <button class="btn btn-danger btn-xs" data-fb="false_positive" data-aid="${escapeHtml(a.id)}">标记误报</button>
        </div>
      </div>`)
    .join('');

  el.querySelectorAll('[data-aid]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      try {
        await apiFetch(`/api/cortex/watchdog/alerts/${encodeURIComponent(btn.dataset.aid)}/feedback`, {
          method: 'POST',
          body: JSON.stringify({ feedback: btn.dataset.fb }),
        });
        showToast(btn.dataset.fb === 'false_positive' ? '已标为误报并降低权重' : '已确认告警有效');
        loadSnapshot();
      } catch (e) {
        showToast(e.message);
      }
    });
  });
}

function renderAssets() {
  const list = $('asset-list');
  const q = ($('asset-search').value || '').trim().toLowerCase();
  const cat = $('asset-cat').value;
  const st = $('asset-status').value;
  const rules = (state.snapshot?.rules || []).filter((r) => {
    if (cat !== 'all' && r.category !== cat) return false;
    if (st !== 'all' && r.status !== st) return false;
    if (q && !`${r.title} ${r.rule_text} ${r.when_trigger} ${r.code_anchor}`.toLowerCase().includes(q)) return false;
    return true;
  });

  if (!rules.length) {
    list.innerHTML = '<div class="empty-state">没有匹配的规则/反思条目</div>';
    return;
  }

  list.innerHTML = rules
    .map((r) => `
      <div class="asset-row">
        <div class="asset-row-top">
          <span class="led led-${r.status === 'active' ? 'pass' : r.status === 'candidate' ? 'warn' : 'idle'}"></span>
          <strong style="flex:1">${escapeHtml(r.title)}</strong>
          <span class="tag tag-${escapeHtml(r.category)}">${esc(categories[r.category] || r.category)}</span>
          <span class="tag">${esc(({active:'启用',candidate:'候选',stale:'过期',disabled:'停用'})[r.status] || r.status)}</span>
          <button class="btn btn-ghost btn-xs" data-edit-rule="${escapeHtml(r.id)}">编辑</button>
          <button class="btn btn-ghost btn-xs" data-toggle-rule="${escapeHtml(r.id)}">${r.status === 'active' ? '停用' : '启用'}</button>
          <button class="btn btn-danger btn-xs" data-del-rule="${escapeHtml(r.id)}">删</button>
        </div>
        ${r.when_trigger ? `<div class="muted">触发条件　${escapeHtml(r.when_trigger)}</div>` : ''}
        <div class="rule-card-desc">${escapeHtml(r.rule_text)}</div>
        <div class="asset-metrics">
          <span>遵守 ${r.helpful_count}</span>
          <span>违规 ${r.violated_count}</span>
          <span>误报 ${r.false_positive_count}</span>
          <span>效用分 ${r.utility_score ?? 0}</span>
          ${r.code_anchor ? `<span> ${escapeHtml(r.code_anchor)}</span>` : ''}
        </div>
      </div>`)
    .join('');

  list.querySelectorAll('[data-edit-rule]').forEach((b) => {
    b.addEventListener('click', () => {
      const r = state.snapshot.rules.find((x) => x.id === b.dataset.editRule);
      if (r) openRuleModal(r);
    });
  });
  list.querySelectorAll('[data-toggle-rule]').forEach((b) => {
    b.addEventListener('click', async () => {
      const r = state.snapshot.rules.find((x) => x.id === b.dataset.toggleRule);
      if (!r) return;
      await apiFetch(`/api/cortex/watchdog/rules/${encodeURIComponent(r.id)}`, {
        method: 'PUT',
        body: JSON.stringify({ ...r, status: r.status === 'active' ? 'disabled' : 'active' }),
      });
      showToast('规则状态已跨设备同步');
      loadSnapshot();
    });
  });
  list.querySelectorAll('[data-del-rule]').forEach((b) => {
    b.addEventListener('click', async () => {
      await apiFetch(`/api/cortex/watchdog/rules/${encodeURIComponent(b.dataset.delRule)}`, { method: 'DELETE' });
      showToast('已删除规则');
      loadSnapshot();
    });
  });
}

function renderReviews() {
  const reviews = state.snapshot?.reviews || [];
  const listEl = $('reviews-list');
  const detailEl = $('review-detail-col');
  if (!reviews.length) {
    listEl.innerHTML = '<div class="empty-state">暂无复盘案卷</div>';
    detailEl.innerHTML = '<div class="empty-state">选择会话后点击「生成复盘」，即可创建案卷。</div>';
    return;
  }

  const stText = { open: '待复盘', submitted: '待审批', applied: '已生效', dismissed: '已归档' };
  listEl.innerHTML = reviews
    .map((r) => `
      <div class="review-item ${r.id === state.selectedReviewId ? 'active' : ''}" data-revid="${escapeHtml(r.id)}">
        <div style="font-weight:600;font-size:12px">${escapeHtml(r.title || r.session_id)}</div>
        <div class="muted">${escapeHtml(r.id)} · ${stText[r.status] || r.status} · ${fmtTime(r.created_at)}</div>
      </div>`)
    .join('');

  listEl.querySelectorAll('.review-item').forEach((item) => {
    item.addEventListener('click', () => {
      state.selectedReviewId = item.dataset.revid;
      renderReviews();
    });
  });

  const cur = reviews.find((r) => r.id === state.selectedReviewId) || reviews[0];
  const patches = cur.delta_patches || [];
  detailEl.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <div>
        <div style="font-weight:700;font-size:14px">${escapeHtml(cur.title)}</div>
        <div class="muted">案卷 ID: <code>${escapeHtml(cur.id)}</code> · 会话: <code>${escapeHtml(cur.session_id)}</code> · 状态: ${stText[cur.status] || cur.status}</div>
      </div>
      <div style="display:flex;gap:6px">
        <button class="btn btn-primary btn-xs" id="btn-copy-packet"> 复制完整案卷</button>
        <button class="btn btn-ghost btn-xs" id="btn-copy-mcp">复制 MCP 指令</button>
      </div>
    </div>
    <pre class="markdown-pre">${escapeHtml(cur.packet_markdown)}</pre>
    ${cur.root_cause || cur.reflection_summary ? `
      <div class="session-focus-card">
        <div style="font-weight:700">复盘模型 (${escapeHtml(cur.reviewer_agent || 'strong')}) 深度复盘结论</div>
        <div class="focus-goal"><strong>根因：</strong>${escapeHtml(cur.root_cause)}</div>
        <div class="focus-summary"><strong>反思总结：</strong>${escapeHtml(cur.reflection_summary)}</div>
      </div>` : ''}
    ${patches.length ? `
      <div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <strong>待审批补丁 (${patches.length})</strong>
          <button class="btn btn-amber btn-xs" id="btn-apply-all-patches"> 批准并应用全部</button>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px">
          ${patches.map((p, i) => `
            <div class="patch-card">
              <div>
                <span class="tag tag-reflection">${escapeHtml(p.op)}</span>
                <strong>${escapeHtml(p.title || p.rule_id)}</strong>
                <div class="muted">${escapeHtml(p.rule_text || p.reason || '')}</div>
              </div>
              <span class="tag">${p.applied ? '已生效' : '待审批'}</span>
            </div>`).join('')}
        </div>
      </div>` : ''}
  `;

  $('btn-copy-packet')?.addEventListener('click', async () => {
    if (isElectron) await window.cortexWatch.copyText(cur.packet_markdown);
    else await navigator.clipboard.writeText(cur.packet_markdown);
    showToast('已复制完整复盘案卷，可直接粘贴给 Antigravity 或 Codex');
  });
  $('btn-copy-mcp')?.addEventListener('click', async () => {
    const prompt = `请用 cortex_watchdog_review_packet(review_id="${cur.id}") 读取这份监控案卷，深度分析原因并用 cortex_watchdog_submit_review 回写反思与规则补丁。`;
    if (isElectron) await window.cortexWatch.copyText(prompt);
    else await navigator.clipboard.writeText(prompt);
    showToast('已复制极简 MCP 召唤口令');
  });
  $('btn-apply-all-patches')?.addEventListener('click', async () => {
    try {
      await apiFetch(`/api/cortex/watchdog/reviews/${encodeURIComponent(cur.id)}/apply`, {
        method: 'POST',
        body: JSON.stringify({}),
      });
      showToast('补丁已全部生效并同步双机！');
      loadSnapshot();
    } catch (e) {
      showToast(e.message);
    }
  });
}

function renderSettings() {
  const cfg = state.snapshot?.config;
  if (!cfg) return;
  const usage = state.snapshot?.usage || {};
  const sec = cfg.secret || {};
  const agents = ['antigravity', 'codex', 'zcode', 'hermes', 'atlas', 'dsh'];
  const activeAgents = new Set(cfg.scope?.agents || []);

  $('settings-form').innerHTML = `
    <details class="cfg-group" open>
      <summary><span>1. 跨设备连接与总控</span><span class="muted">Hub 实时同步</span></summary>
      <div class="cfg-grid">
        <label class="cfg-field"><span>主 Hub 地址 (SSH 隧道 / 笔记本)</span><input id="cfg-hub-url" class="input-dark" value="${escapeHtml(state.hubUrl)}" /></label>
        <label class="cfg-field"><span>离线备用本机 Cortex 地址</span><input id="cfg-fallback-url" class="input-dark" value="${escapeHtml(state.fallbackUrl)}" /></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-enabled" ${cfg.enabled ? 'checked' : ''} /><span>启用后台自动实时巡检</span></label>
      </div>
    </details>

    <details class="cfg-group" open>
      <summary><span>2. 检查模型</span><span class="muted">${sec.has_api_key ? `已配密钥 ${escapeHtml(sec.api_key_masked)}` : '未配密钥'}</span></summary>
      <div class="cfg-grid">
        <label class="cfg-field"><span>API Base URL</span><input id="cfg-api-url" class="input-dark" value="${escapeHtml(cfg.api.base_url)}" /></label>
        <label class="cfg-field"><span>模型 ID</span><input id="cfg-api-model" class="input-dark" value="${escapeHtml(cfg.api.model)}" /></label>
        <label class="cfg-field"><span>更新 API Key (留空则保持现有密钥)</span><input id="cfg-api-key" type="password" class="input-dark" placeholder="${sec.has_api_key ? '已安全保存 ' + escapeHtml(sec.api_key_masked) : 'sk-...'}" /></label>
        <label class="cfg-field"><span>Temperature (建议 0.0)</span><input id="cfg-api-temp" type="number" step="0.1" min="0" max="1" class="input-dark" value="${cfg.api.temperature}" /></label>
        <label class="cfg-field"><span>Max Tokens</span><input id="cfg-api-maxtok" type="number" class="input-dark" value="${cfg.api.max_tokens}" /></label>
        <label class="cfg-field"><span>每日 Token 熔断上限</span><input id="cfg-api-budget" type="number" class="input-dark" value="${cfg.api.daily_token_budget}" /></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-api-bypass" ${cfg.api.bypass_proxy ? 'checked' : ''} /><span>直接连接，不使用系统代理</span></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-api-mm" ${cfg.api.multimodal_enabled ? 'checked' : ''} /><span>启用多模态视觉能力</span></label>
      </div>
      <div class="muted" style="padding:0 12px 10px">
        今日统计：调用 ${usage.calls || 0} 次 | 总计 ${(usage.total_tokens || 0).toLocaleString()} tok | 缓存命中 ${(usage.cached_tokens || 0).toLocaleString()} tok | 已拦截无效证据 ${usage.rejected_hallucinations || 0} 次
      </div>
    </details>

    <details class="cfg-group" open>
      <summary><span>3. 记忆刷新与证据核验</span><span class="muted">上下文管理</span></summary>
      <div class="cfg-grid">
        <label class="cfg-field"><span>滑动窗口保留步数 (近期增量)</span><input id="cfg-br-win" type="number" min="3" max="20" class="input-dark" value="${cfg.brain_refresh.sliding_window_events}" /></label>
        <label class="cfg-field"><span>滚动摘要字数上限</span><input id="cfg-br-sum" type="number" min="150" max="1500" class="input-dark" value="${cfg.brain_refresh.rolling_summary_max_chars}" /></label>
        <label class="cfg-field"><span>每查岗 N 次自动刷新记忆</span><input id="cfg-br-auto" type="number" min="0" max="50" class="input-dark" value="${cfg.brain_refresh.auto_refresh_every_checks}" /></label>
        <label class="cfg-field"><span>同规则告警冷却秒数</span><input id="cfg-br-cd" type="number" min="10" max="3600" class="input-dark" value="${cfg.brain_refresh.cooldown_sec}" /></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-br-verify" ${cfg.brain_refresh.evidence_strict_verify ? 'checked' : ''} /><span>严格核对证据与原文</span></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-br-topic" ${cfg.brain_refresh.auto_refresh_on_topic_shift ? 'checked' : ''} /><span>切换话题时自动刷新摘要</span></label>
      </div>
    </details>

    <details class="cfg-group">
      <summary><span>4. L1 触发阈值策略</span><span class="muted">本地筛选</span></summary>
      <div class="cfg-grid">
        <label class="cfg-field"><span>最少新增事件数</span><input id="cfg-tr-min" type="number" class="input-dark" value="${cfg.triggers.min_new_events}" /></label>
        <label class="cfg-field"><span>首次检查轮次</span><input id="cfg-tr-turn" type="number" class="input-dark" value="${cfg.triggers.check_on_turn_n}" /></label>
        <label class="cfg-field"><span>定期检查间隔（事件数）</span><input id="cfg-tr-period" type="number" class="input-dark" value="${cfg.triggers.periodic_every_events}" /></label>
        <label class="cfg-field"><span>连续报错触发阈值</span><input id="cfg-tr-err" type="number" class="input-dark" value="${cfg.triggers.consecutive_errors_threshold}" /></label>
        <label class="cfg-field"><span>重复读同文件阈值</span><input id="cfg-tr-read" type="number" class="input-dark" value="${cfg.triggers.repeat_file_read_threshold}" /></label>
        <label class="cfg-field"><span>活跃会话扫描窗口 (小时)</span><input id="cfg-tr-hrs" type="number" class="input-dark" value="${cfg.triggers.auto_scan_active_hours}" /></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-tr-corr" ${cfg.triggers.check_on_user_correction ? 'checked' : ''} /><span>用户纠正时立即检查</span></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-tr-done" ${cfg.triggers.check_on_completion_claim ? 'checked' : ''} /><span>模型报告完成或测试通过时检查</span></label>
      </div>
    </details>

    <details class="cfg-group">
      <summary><span>5. 跨设备 Agent 监控范围</span><span class="muted">全 Agent 通用</span></summary>
      <div class="cfg-grid">
        ${agents.map((ag) => `
          <label class="cfg-field-check">
            <input type="checkbox" class="cfg-agent-chk" value="${ag}" ${activeAgents.has(ag) ? 'checked' : ''} />
            <span>监控 ${ag}</span>
          </label>`).join('')}
        <label class="cfg-field-check"><input type="checkbox" id="cfg-sc-sub" ${cfg.scope.monitor_subagents ? 'checked' : ''} /><span>同时监控只读子代理</span></label>
      </div>
    </details>

    <details class="cfg-group">
      <summary><span>6. 悬浮窗外观与桌面提醒</span><span class="muted">三态浮窗偏好</span></summary>
      <div class="cfg-grid">
        <label class="cfg-field"><span>窗口不透明度 (0.5 - 1.0)</span><input id="cfg-ui-op" type="number" step="0.02" min="0.5" max="1" class="input-dark" value="${cfg.ui.opacity}" /></label>
        <label class="cfg-field"><span>停靠边角</span>
          <select id="cfg-ui-corner" class="select-dark">
            ${Object.entries({'bottom-right':'右下角','top-right':'右上角','bottom-left':'左下角','top-left':'左上角'}).map(([c, label]) => `<option value="${c}" ${cfg.ui.dock_corner === c ? 'selected' : ''}>${label}</option>`).join('')}
          </select>
        </label>
        <label class="cfg-field"><span>全局呼出/折叠快捷键</span><input id="cfg-ui-key" class="input-dark" value="${escapeHtml(cfg.ui.shortcut)}" /></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-ui-top" ${cfg.ui.always_on_top ? 'checked' : ''} /><span>窗口始终置顶</span></label>
        <label class="cfg-field-check"><input type="checkbox" id="cfg-ui-notify" ${cfg.ui.desktop_notify_on_red ? 'checked' : ''} /><span>违规时推送 Windows 通知</span></label>
      </div>
    </details>
  `;
}

function openRuleModal(rule = null) {
  $('rule-modal-title').textContent = rule ? `编辑规则: ${rule.id}` : '新增监控规则 / SOP / 反思';
  $('rm-id').value = rule?.id || '';
  $('rm-title').value = rule?.title || '';
  $('rm-category').value = rule?.category || 'rule';
  $('rm-severity').value = rule?.severity || 'warn';
  $('rm-status').value = rule?.status || 'active';
  $('rm-when').value = rule?.when_trigger || '';
  $('rm-text').value = rule?.rule_text || '';
  $('rm-anchor').value = rule?.code_anchor || '';
  $('rm-scope').value = rule?.scope || 'global';
  $('rm-scope-val').value = rule?.scope_value || '';
  $('rule-modal').classList.remove('hidden');
  $('rm-title').focus();
}

function bindEvents() {
  document.addEventListener('keydown', event => {
    if (event.key==='Escape') $('rule-modal').classList.add('hidden');
  });
  document.querySelectorAll('.mode-btn').forEach((b) => b.addEventListener('click', () => setMode(b.dataset.setMode)));
  $('pill-expand-btn').addEventListener('click', () => setMode('hud'));
  $('pill-to-hud').addEventListener('click', () => setMode('hud'));
  $('pill-to-console').addEventListener('click', () => setMode('console'));
  $('btn-hide').addEventListener('click', () => (isElectron ? window.cortexWatch.hideWindow() : setMode('pill')));

  document.querySelectorAll('.nav-tab').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
  $('chk-show-idle').addEventListener('change', renderLedWall);
  $('asset-search').addEventListener('input', renderAssets);
  $('asset-cat').addEventListener('change', renderAssets);
  $('asset-status').addEventListener('change', renderAssets);

  $('btn-scan-all').addEventListener('click', async () => {
    showToast('正在用 DeepSeek Flash 巡检活跃会话...');
    try {
      const r = await apiFetch('/api/cortex/watchdog/scan', { method: 'POST', body: JSON.stringify({ max_sessions: 3 }) });
      showToast(`巡检完成，本次评估 ${r.checked || 0} 个会话`);
      loadSnapshot();
    } catch (e) {
      showToast(e.message);
    }
  });

  $('btn-eval-now').addEventListener('click', async () => {
    if (!state.selectedSessionId) return;
    showToast('正在调用 DeepSeek Flash 实时查岗...');
    try {
      const r = await apiFetch(`/api/cortex/watchdog/evaluate/${encodeURIComponent(state.selectedSessionId)}`, {
        method: 'POST',
        body: JSON.stringify({ force: true }),
      });
      showToast(`查岗完成：新增 ${r.created_alerts?.length || 0} 条告警，拦截幻觉 ${r.rejected_hallucinations || 0} 次`);
      loadSnapshot();
    } catch (e) {
      showToast(`查岗失败: ${e.message}`);
    }
  });

  $('btn-refresh-brain').addEventListener('click', async () => {
    if (!state.selectedSessionId) return;
    try {
      const r = await apiFetch(`/api/cortex/watchdog/sessions/${encodeURIComponent(state.selectedSessionId)}/refresh`, { method: 'POST' });
      showToast(`已刷新记忆（第 ${r.session?.refresh_count || 1} 次刷新）`);
      loadSnapshot();
    } catch (e) {
      showToast(e.message);
    }
  });

  $('btn-make-review').addEventListener('click', async () => {
    if (!state.selectedSessionId) return;
    try {
      const r = await apiFetch('/api/cortex/watchdog/reviews', {
        method: 'POST',
        body: JSON.stringify({ session_id: state.selectedSessionId }),
      });
      state.selectedReviewId = r.review.id;
      showToast(`已生成案卷 ${r.review.id}，可直接发给 Antigravity/Codex`);
      await loadSnapshot();
      setTab('reviews');
    } catch (e) {
      showToast(e.message);
    }
  });

  $('btn-seed-rules').addEventListener('click', async () => {
    const r = await apiFetch('/api/cortex/watchdog/rules/seed', { method: 'POST' });
    showToast(`已从 Cortex 同步导入 ${r.inserted || 0} 条新规则/SOP`);
    loadSnapshot();
  });

  $('btn-new-rule').addEventListener('click', () => openRuleModal(null));
  $('rule-modal-close').addEventListener('click', () => $('rule-modal').classList.add('hidden'));
  $('rule-modal-cancel').addEventListener('click', () => $('rule-modal').classList.add('hidden'));
  $('rule-modal-save').addEventListener('click', async () => {
    try {
      const payload = {
        id: $('rm-id').value.trim(),
        title: $('rm-title').value.trim(),
        category: $('rm-category').value,
        severity: $('rm-severity').value,
        status: $('rm-status').value,
        when_trigger: $('rm-when').value.trim(),
        rule_text: $('rm-text').value.trim(),
        code_anchor: $('rm-anchor').value.trim(),
        scope: $('rm-scope').value,
        scope_value: $('rm-scope-val').value.trim(),
      };
      await apiFetch('/api/cortex/watchdog/rules', { method: 'POST', body: JSON.stringify(payload) });
      $('rule-modal').classList.add('hidden');
      showToast('规则已保存并同步所有设备');
      loadSnapshot();
    } catch (e) {
      showToast(e.message);
    }
  });

  $('btn-reload-cfg').addEventListener('click', async () => {
    await loadSnapshot();
    renderSettings();
    showToast('已重新读取远端配置');
  });

  $('btn-save-cfg').addEventListener('click', async () => {
    try {
      state.hubUrl = $('cfg-hub-url').value.trim() || state.hubUrl;
      state.fallbackUrl = $('cfg-fallback-url').value.trim() || state.fallbackUrl;
      localStorage.setItem('cw_hub_url', state.hubUrl);
      localStorage.setItem('cw_fallback_url', state.fallbackUrl);

      const agents = Array.from(document.querySelectorAll('.cfg-agent-chk:checked')).map((el) => el.value);
      const apiPatch = {
        base_url: $('cfg-api-url').value.trim(),
        model: $('cfg-api-model').value.trim(),
        temperature: Number($('cfg-api-temp').value),
        max_tokens: Number($('cfg-api-maxtok').value),
        daily_token_budget: Number($('cfg-api-budget').value),
        bypass_proxy: $('cfg-api-bypass').checked,
        multimodal_enabled: $('cfg-api-mm').checked,
      };
      const newKey = $('cfg-api-key').value.trim();
      if (newKey) apiPatch.api_key = newKey;

      const patch = {
        enabled: $('cfg-enabled').checked,
        api: apiPatch,
        brain_refresh: {
          sliding_window_events: Number($('cfg-br-win').value),
          rolling_summary_max_chars: Number($('cfg-br-sum').value),
          auto_refresh_every_checks: Number($('cfg-br-auto').value),
          cooldown_sec: Number($('cfg-br-cd').value),
          evidence_strict_verify: $('cfg-br-verify').checked,
          auto_refresh_on_topic_shift: $('cfg-br-topic').checked,
        },
        triggers: {
          min_new_events: Number($('cfg-tr-min').value),
          check_on_turn_n: Number($('cfg-tr-turn').value),
          periodic_every_events: Number($('cfg-tr-period').value),
          consecutive_errors_threshold: Number($('cfg-tr-err').value),
          repeat_file_read_threshold: Number($('cfg-tr-read').value),
          auto_scan_active_hours: Number($('cfg-tr-hrs').value),
          check_on_user_correction: $('cfg-tr-corr').checked,
          check_on_completion_claim: $('cfg-tr-done').checked,
        },
        scope: {
          agents,
          monitor_subagents: $('cfg-sc-sub').checked,
        },
        ui: {
          opacity: Number($('cfg-ui-op').value),
          dock_corner: $('cfg-ui-corner').value,
          shortcut: $('cfg-ui-key').value.trim(),
          always_on_top: $('cfg-ui-top').checked,
          desktop_notify_on_red: $('cfg-ui-notify').checked,
        },
      };

      await apiFetch('/api/cortex/watchdog/config', { method: 'PUT', body: JSON.stringify(patch) });
      showToast('全部配置已保存并跨设备实时同步！');
      await loadSnapshot();
      renderSettings();
    } catch (e) {
      showToast(`保存失败: ${e.message}`);
    }
  });

  if (isElectron) {
    window.cortexWatch.onModeChange((m) => {
      if (m==='hud' && state.mode!==m) $('tab-monitor').classList.remove('opened');
      state.mode = m;
      document.body.dataset.mode = m;
      timeline();
      document.querySelectorAll('.mode-btn').forEach((b) => b.classList.toggle('active', b.dataset.setMode === m));
    });
  }
}

bindEvents();
renderHealth();
setMode(state.mode);
loadSnapshot();
state.pollTimer = setInterval(loadSnapshot, 15000);
