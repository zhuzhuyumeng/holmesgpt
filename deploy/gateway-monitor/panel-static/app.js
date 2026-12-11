'use strict';
const $ = id => document.getElementById(id);
const state = {data: null, changes: new Map(), filter: 'all', search: '', page: 0, selected: null, loading: false, saving: false, error: false};
const pageSize = 12;
function uid() { try { return localStorage.getItem('uid') || JSON.parse(localStorage.getItem('user') || '{}').id || ''; } catch { return ''; } }
async function api(path, options = {}) {
  const response = await fetch('/holmes/api/' + path, {...options, credentials: 'same-origin', headers: {'X-Gateway-User': String(uid()), 'X-Holmes-Request': '1', ...(options.body ? {'Content-Type': 'application/json'} : {})}});
  let result; try { result = await response.json(); } catch { throw new Error('读取失败，请检查登录状态后刷新页面。'); }
  if (!response.ok) throw new Error(result.error || '请求失败，请稍后重试');
  return result;
}
function notice(message, error = false) { $('notice').hidden = !message; $('notice').textContent = message; $('notice').classList.toggle('error', error); }
function date(value, full = false) {
  if (!value) return '尚无记录';
  return new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', ...(full ? {second: '2-digit'} : {}), hour12: false}).format(Number(value) * 1000);
}
function duration(n) { return n >= 3600 && n % 3600 === 0 ? `${n / 3600} 小时` : n >= 60 && n % 60 === 0 ? `${n / 60} 分钟` : `${n} 秒`; }
function effective(type) { return {...type, ...(state.changes.get(type.key) || {})}; }
function dirty() {
  if (!state.data) return false;
  return state.changes.size > 0 || Number($('message-interval').value) !== state.data.settings.message_interval || Number($('repeat-interval').value) !== state.data.settings.repeat_interval;
}
function controls() {
  const types = state.data ? state.data.types.map(effective) : [];
  const selected = types.filter(t => t.enabled).length;
  $('selected-count').textContent = selected;
  $('route-count').textContent = `${selected} 类已勾选`;
  $('save').disabled = !state.data || !dirty() || state.saving;
  $('save').textContent = state.saving ? '正在保存…' : '保存推送规则';
  $('save-summary').textContent = state.data ? (dirty() ? '有未保存的修改' : `当前 ${selected} 类故障允许推送`) : '规则读取中';
  const interval = Number($('message-interval').value), repeat = Number($('repeat-interval').value);
  $('message-hint').textContent = `最多每 ${duration(interval)} 发送一条飞书消息；没有新故障时不发送。`;
  $('repeat-hint').textContent = repeat === 0 ? '同类故障不额外等待，仍受消息最短间隔限制。' : `同类故障在 ${duration(repeat)} 内再次发生，等待间隔结束后汇总发送。`;
  $('clear-selection').disabled = !selected || state.saving;
}
function change(type, patch) {
  const next = {...effective(type), ...patch};
  if (next.enabled === type.enabled && next.repeat_interval === type.repeat_interval) state.changes.delete(type.key);
  else state.changes.set(type.key, {key: type.key, enabled: next.enabled, repeat_interval: next.repeat_interval});
  render();
}
function filtered() {
  if (!state.data) return [];
  return state.data.types.map(effective).filter(t => (state.filter !== 'selected' || t.enabled) && (state.filter !== 'unknown' || t.kind === 'unknown') && `${t.title} ${t.kind_label}`.toLowerCase().includes(state.search.toLowerCase()));
}
function elem(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
function render() {
  const rows = filtered();
  state.page = Math.max(0, Math.min(state.page, Math.ceil(rows.length / pageSize) - 1));
  const visible = rows.slice(state.page * pageSize, (state.page + 1) * pageSize);
  const body = $('fault-rows'); body.replaceChildren();
  visible.forEach(type => {
    const original = state.data.types.find(t => t.key === type.key);
    const tr = elem('tr', type.enabled ? 'selected' : '');
    const cell = elem('td'); const wrap = elem('div', 'fault-cell');
    const check = elem('input'); check.type = 'checkbox'; check.checked = type.enabled; check.disabled = state.saving;
    check.setAttribute('aria-label', `向飞书推送：${type.title}`); check.addEventListener('change', () => change(original, {enabled: check.checked}));
    const info = elem('div', 'fault-info'); const name = elem('button', 'fault-name', type.title); name.title = type.title; name.addEventListener('click', () => detail(type.key));
    const meta = elem('div', 'fault-meta'); meta.append(elem('span', 'tag' + (type.kind === 'unknown' ? ' unknown' : ''), type.kind_label));
    meta.append(elem('span', type.enabled ? 'selected-text' : '', type.enabled ? '已勾选推送' : '仅记录'));
    if (state.changes.has(type.key)) meta.append(elem('span', '', '· 未保存'));
    if (type.repeat_interval !== null) meta.append(elem('span', '', `· 间隔 ${duration(type.repeat_interval)}`));
    info.append(name, meta); wrap.append(check, info); cell.append(wrap);
    const count = elem('td'); count.append(elem('div', 'number', Number(type.recent).toLocaleString()), elem('div', 'subnumber', `14天 ${Number(type.total).toLocaleString()}`));
    const when = elem('td', 'when', date(type.last_seen));
    const action = elem('td'); const open = elem('button', 'row-arrow', '↗'); open.setAttribute('aria-label', '查看故障详情'); open.addEventListener('click', () => detail(type.key)); action.append(open);
    tr.append(cell, count, when, action); body.append(tr);
  });
  $('empty').hidden = rows.length > 0 || !state.data;
  $('result-count').textContent = `共 ${rows.length} 类${state.search ? '匹配故障' : '故障'}`;
  $('page-label').textContent = `第 ${state.page + 1} / ${Math.max(1, Math.ceil(rows.length / pageSize))} 页`;
  $('prev').disabled = state.page === 0; $('next').disabled = (state.page + 1) * pageSize >= rows.length;
  $('select-page').disabled = !visible.length || state.saving;
  $('select-page').checked = visible.length > 0 && visible.every(t => t.enabled);
  $('select-page').indeterminate = visible.some(t => t.enabled) && !visible.every(t => t.enabled);
  if (state.data) {
    $('type-count').textContent = state.data.types.length; $('all-count').textContent = state.data.types.length;
    $('unknown-count').textContent = state.data.types.filter(t => t.kind === 'unknown').length;
  }
  controls();
}
function health(data) {
  const collected = Number(data.status.last_collect || 0);
  const healthy = collected && data.now - collected < 90;
  $('health-dot').className = healthy ? 'healthy' : 'warning'; $('health-label').textContent = healthy ? '采集运行中' : '采集延迟，请检查服务';
  $('collected').textContent = date(collected); $('delivered').textContent = date(data.status.last_delivery);
  $('analysis-label').textContent = data.analysis_enabled ? 'AI 分析已开启' : 'AI 分析未开启';
  $('webhook-label').textContent = data.feishu_configured ? '飞书通道已配置' : '飞书通道尚未配置';
  $('audit').textContent = data.audit.length ? `最近保存 ${date(data.audit[0].created, true)} · 用户 ${data.audit[0].actor}` : '尚未修改规则';
  if (data.status.last_delivery_error) notice('最近一次推送失败，系统会按规则重试。错误类型：' + data.status.last_delivery_error, true);
}
async function load(manual = false) {
  if (state.loading || state.saving) return;
  if (dirty()) { if (manual) notice('你有未保存的修改，请先保存，再刷新记录。', true); return; }
  state.loading = true; $('refresh').disabled = true;
  try {
    const data = await api('state'); state.data = data; state.changes.clear();
    $('message-interval').value = data.settings.message_interval; $('repeat-interval').value = data.settings.repeat_interval;
    $('settings-fields').disabled = false; $('select-page').disabled = false;
    if (state.error || manual) notice(''); state.error = false;
    health(data); render();
  } catch (e) { state.error = true; notice(e.message, true); $('health-label').textContent = '连接或身份验证失败'; $('health-dot').className = 'warning'; }
  finally { state.loading = false; $('refresh').disabled = false; }
}
async function detail(key) {
  state.selected = key;
  const type = effective(state.data.types.find(t => t.key === key));
  $('detail-title').textContent = type.title; $('detail-enabled').checked = type.enabled; $('detail-repeat').value = type.repeat_interval ?? '';
  $('incident-list').textContent = '正在读取最近记录…'; $('detail').showModal();
  try {
    const result = await api('incidents?key=' + encodeURIComponent(key));
    if (state.selected !== key) return;
    $('incident-list').replaceChildren();
    if (!result.incidents.length) $('incident-list').textContent = '最近 14 天没有此类故障记录。';
    result.incidents.forEach(row => {
      const article = elem('article', 'incident');
      const disposition = row.delivered ? `已推送 ${date(row.delivered)}` : row.suppressed ? '未勾选期间 · 仅记录' : row.attempts ? `发送失败 · 待重试（${row.attempts} 次）` : '等待推送间隔';
      const head = elem('div', 'incident-head'); head.append(elem('span', '', `#${row.id} · ${date(row.created, true)} · ${row.count} 次`), elem('span', '', disposition));
      const details = elem('details'); const summary = elem('summary', '', '查看完整错误记录'); details.append(summary, elem('pre', '', row.message));
      article.append(head, details);
      if (row.analysis) { const analysis = elem('details'); analysis.append(elem('summary', '', '查看 AI 分析'), elem('pre', '', row.analysis)); article.append(analysis); }
      $('incident-list').append(article);
    });
  } catch (e) { $('incident-list').textContent = e.message; }
}
$('close-detail').addEventListener('click', () => $('detail').close());
$('detail-enabled').addEventListener('change', () => change(state.data.types.find(t => t.key === state.selected), {enabled: $('detail-enabled').checked}));
$('detail-repeat').addEventListener('change', () => {
  const input = $('detail-repeat'); if (!input.reportValidity()) return;
  change(state.data.types.find(t => t.key === state.selected), {repeat_interval: input.value === '' ? null : Number(input.value)});
});
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!state.data || state.saving) return;
  state.saving = true; render(); $('settings-fields').disabled = true;
  try {
    await api('settings', {method: 'POST', body: JSON.stringify({revision: state.data.revision, settings: {message_interval: Number($('message-interval').value), repeat_interval: Number($('repeat-interval').value)}, types: [...state.changes.values()]})});
    state.changes.clear(); state.data.settings = {message_interval: Number($('message-interval').value), repeat_interval: Number($('repeat-interval').value)};
    state.saving = false; await load(); notice('推送规则已保存。未勾选的故障只记录，不会向飞书发送。');
  } catch (e) { notice(e.message, true); }
  finally { state.saving = false; $('settings-fields').disabled = false; render(); }
});
['message-interval', 'repeat-interval'].forEach(id => $(id).addEventListener('input', controls));
document.querySelectorAll('[data-preset]').forEach(button => button.addEventListener('click', () => { const [interval, repeat] = button.dataset.preset.split(','); $('message-interval').value = interval; $('repeat-interval').value = repeat; controls(); }));
document.querySelectorAll('[data-filter]').forEach(button => button.addEventListener('click', () => { state.filter = button.dataset.filter; state.page = 0; document.querySelectorAll('[data-filter]').forEach(b => b.classList.toggle('active', b === button)); render(); }));
$('search').addEventListener('input', () => { state.search = $('search').value; state.page = 0; render(); });
$('prev').addEventListener('click', () => { state.page--; render(); }); $('next').addEventListener('click', () => { state.page++; render(); });
$('refresh').addEventListener('click', () => load(true));
$('select-page').addEventListener('change', () => { const enabled = $('select-page').checked; const visible = filtered().slice(state.page * pageSize, (state.page + 1) * pageSize); visible.forEach(type => { const original = state.data.types.find(t => t.key === type.key); const next = {...effective(original), enabled}; if (next.enabled === original.enabled && next.repeat_interval === original.repeat_interval) state.changes.delete(type.key); else state.changes.set(type.key, {key: type.key, enabled, repeat_interval: next.repeat_interval}); }); render(); });
$('clear-selection').addEventListener('click', () => { state.data.types.forEach(type => { if (effective(type).enabled) state.changes.set(type.key, {key: type.key, enabled: false, repeat_interval: effective(type).repeat_interval}); }); render(); });
window.addEventListener('beforeunload', e => { if (dirty()) { e.preventDefault(); e.returnValue = ''; } });
load(); setInterval(() => { if (!document.hidden && !$('detail').open) load(); }, 30000);
