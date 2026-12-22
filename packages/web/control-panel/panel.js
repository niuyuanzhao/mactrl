// Shared kit for the control-panel pages: DOM builders, tracked timers, the inline two-step
// confirmation, transient button labels, the page error box and legacy reply decoding.
// mountControlPanel builds one kit and hands it to every page; nothing here touches the DOM,
// the network or a timer at import time.
//
// Page contract (every create*Page(kit) factory returns this shape):
//   root            element the shell places in the page body (built at mount, no network)
//   open()          the page became the visible tab (legacy svc.js show(v) branch)
//   close()         tab switched away or panel closed: stop timers, abort in-flight requests
//   refresh()       the reload button on a self-drawn page: refetch without dropping drafts
//   onVisibility(v) optional: document visibility changed while the page is open
//   dispose()       release everything; the page is never reopened
// Button-bound writes go through kit.postAction (one state machine for every legacy POST button).

import { confirmInline, cancelInlineConfirmation, reconcileKeyed } from '../shared/ui.js';
import { observeSnapshot } from '../shared/events.js';

const SVGNS = 'http://www.w3.org/2000/svg';

export const KIT_STRINGS = Object.freeze({
  confirm: '确定',
  cancel: '取消',
  failed: '失败',
  failedWith: (why) => `失败：${why}`,
});

/** Sub-port reverse proxies relative to the workspace port (legacy SVC_PROXIES offsets). */
export const SERVICE_PROXY_OFFSETS = Object.freeze({ bifrost: 1, cpa: 2, code: 6, a2a: 7, gw: 8, gwlogin: 12 });

/**
 * Base URL of a sub-port proxy computed from the page location (never a loopback literal):
 * the same arithmetic serves both the direct listener and the serve entrance, whose sub-port
 * entrances sit at the same offsets from the main entrance.
 */
export function proxyBase(location, offset) {
  const port = (Number(location?.port) || 80) + offset;
  return `${location?.protocol ?? 'http:'}//${location?.hostname ?? ''}:${port}/`;
}

/** Short token count: 1,048,576 -> "1.05M", 272,000 -> "272K", 512 -> "512". */
export function formatCompactTokens(n) {
  if (n >= 1e6) return `${Math.round(n / 1e4) / 100}M`;
  if (n >= 1e3) return `${Math.round(n / 1e3)}K`;
  return String(n);
}

/** Human text for a failed ApiResult in the legacy `{error, detail}` shape. */
export function replyText(res, fallback = '') {
  const data = res?.data && typeof res.data === 'object' ? res.data : null;
  const detail = typeof data?.detail === 'string' && data.detail ? data.detail : '';
  const error = typeof data?.error === 'string' && data.error ? data.error : '';
  return detail || error || res?.error || fallback;
}

/** Create the shared control-panel DOM, timer, observation, action and grid kit. */
export function createPanelKit({
  document: doc,
  window: win = doc?.defaultView ?? null,
  api,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  notify = null,
} = {}) {
  if (!doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a document.');
  if (!api || typeof api.getJson !== 'function' || typeof api.postJson !== 'function') {
    throw new TypeError('Expected an API client.');
  }
  const timers = new Set();
  const repeats = new Set();
  const observations = new Map();
  const owners = new Set();
  let disposed = false;

  const timerPort = { setTimeout: later, clearTimeout: cancel };

  function el(tag, className, text) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function button(text, className, title, onClick) {
    const node = el('button', className, text);
    node.type = 'button';
    node.setAttribute('type', 'button');
    if (title) node.title = title;
    if (typeof onClick === 'function') node.addEventListener('click', onClick);
    return node;
  }

  // Text that may end in an ellipsis: the tooltip always starts with the full text, then any detail
  // lines, so whatever is clipped can still be read.
  function clipTitle(node, text, ...details) {
    node.title = [text, ...details].filter((part) => part !== undefined && part !== null && part !== '').join('\n');
    return node;
  }

  function clipped(tag, className, text, ...details) {
    return clipTitle(el(tag, className, text), String(text ?? ''), ...details);
  }

  function svg(tag, attrs = {}) {
    const node = doc.createElementNS(SVGNS, tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, String(value));
    return node;
  }

  function later(fn, ms) {
    if (disposed) return null;
    const id = setTimer.call(win, () => {
      timers.delete(id);
      fn();
    }, ms);
    timers.add(id);
    return id;
  }

  function cancel(id) {
    if (id === null || id === undefined) return;
    timers.delete(id);
    clearTimer.call(win, id);
  }

  function every(fn, ms) {
    if (disposed) return null;
    const id = setRepeat.call(win, fn, ms);
    repeats.add(id);
    return id;
  }

  function cancelEvery(id) {
    if (id === null || id === undefined) return;
    repeats.delete(id);
    clearRepeat.call(win, id);
  }

  // Show a transient label on a button, then restore the previous (or given) label.
  function flash(btn, text, ms, { restore = btn.textContent, enable = false } = {}) {
    btn.textContent = text;
    return later(() => {
      btn.textContent = restore;
      if (enable) btn.disabled = false;
    }, ms);
  }

  // Two-step confirmation in place of the button backed by shared/ui.js::confirmInline.
  function askInline(btn, message, { owner = btn?.parentNode, detail, confirmLabel = KIT_STRINGS.confirm, cancelLabel = KIT_STRINGS.cancel } = {}) {
    const host = btn?.parentNode;
    if (!host || !owner?.isConnected || !btn.isConnected) return Promise.resolve(false);
    const old = btn.textContent;
    btn.style.display = 'none';
    owners.add(owner);
    const pending = confirmInline(owner, { anchor: btn, message, detail, confirmLabel, cancelLabel });
    const slot = btn.nextSibling;
    if (slot?.classList?.contains('inline-confirmation')) {
      slot.classList.add('svc-ask');
      const [ok, no] = slot.querySelectorAll('button');
      if (ok && no) { ok.classList.add('warn'); slot.insertBefore(no, ok); }
      if (btn.parentNode === host) host.insertBefore(slot, btn);
    }
    return pending.finally(() => { owners.delete(owner); btn.style.display = ''; btn.textContent = old; });
  }

  const cancelAsk = (owner) => { if (owner) { cancelInlineConfirmation(owner); owners.delete(owner); } };
  const cancelObservation = (key) => {
    if (key === undefined) { for (const c of observations.values()) c.abort(); observations.clear(); return; }
    observations.get(key)?.abort(); observations.delete(key);
  };

  async function observe(key, load, publish, { onError } = {}) {
    if (disposed) return null;
    cancelObservation(key);
    const ctl = new AbortController();
    observations.set(key, ctl);
    const current = () => !disposed && !ctl.signal.aborted && observations.get(key) === ctl;
    try {
      const result = await load({ signal: ctl.signal, current });
      if (!current()) return null;
      publish?.(result, { signal: ctl.signal, current });
      return result;
    } catch (error) {
      if (current()) onError?.(error);
      return null;
    } finally {
      if (observations.get(key) === ctl) observations.delete(key);
    }
  }

  const pollSnapshot = (opts) => observeSnapshot({ ...opts, timers: timerPort });

  function createFollow({ firstMs, intervalMs, max, active, read, onSample, onGiveUp }) {
    let count = 0;
    const obs = pollSnapshot({
      firstMs, intervalMs, read, want: () => active() && count < max,
      accept(res) {
        if (onSample(res) === true) obs.suspend();
        else if (++count >= max) onGiveUp?.();
      },
      onError() { if (++count >= max) onGiveUp?.(); },
    });
    return { start() { obs.suspend(); count = 0; obs.wake(); }, stop: obs.suspend, dispose: obs.dispose };
  }

  async function postAction(path, body, btn, { timeoutMs, confirm = null, interpret = null, after = null,
    busy = '…', sliceAt = 40, failMs = 4000, networkMs = 2500, holdDisabled = false } = {}) {
    if (disposed || !btn) return null;
    if (confirm && (!(await askInline(btn, typeof confirm === 'string' ? confirm : confirm.message, typeof confirm === 'object' ? confirm : undefined)) || disposed || !btn.isConnected)) return null;
    const old = btn.textContent;
    btn.disabled = true;
    if (busy !== null) btn.textContent = busy;
    let res;
    try { res = await api.postJson(path, body, timeoutMs ? { timeoutMs } : undefined); }
    catch (e) { res = { ok: false, kind: 'network', status: 0, data: null, error: e?.message || '' }; }
    if (disposed) return null;
    if (isAuth(res)) { btn.disabled = false; btn.textContent = old; return null; }
    const got = typeof interpret === 'function' ? interpret(res, btn, old) : null;
    if (got?.handled) return got.value ?? null;
    if (!holdDisabled) btn.disabled = false;
    if (got ? !got.ok : !res?.ok) {
      const why = got?.why ?? (res?.kind === 'network' ? '' : replyText(res));
      const label = got?.label ?? (why ? KIT_STRINGS.failedWith(why).slice(0, sliceAt) : KIT_STRINGS.failed);
      btn.title = why;
      if (got?.persistLabel) { btn.textContent = label; if (holdDisabled) btn.disabled = false; }
      else flash(btn, label, got?.delayMs ?? (why ? failMs : networkMs), { restore: old, enable: holdDisabled });
      return null;
    }
    const data = got?.data ?? (res?.data && typeof res.data === 'object' ? res.data : {});
    if (typeof after === 'function') await after(data, res, { btn, old });
    return data;
  }

  function card({ title, className = 'svc-rt', tag = 'section', titleTag = 'span', badge = null, headerExtras = [] } = {}) {
    const node = el(tag, className), hd = el('div', 'rt-hd');
    hd.append(clipped(titleTag, 'rt-nm', title), ...[badge, ...headerExtras].filter(Boolean));
    node.appendChild(hd);
    return { node, header: hd };
  }

  function listEditor({ hint, items, renderRow, createEmpty, addLabel, addAriaLabel, saveLabel, cancelLabel, onSave, onCancel }) {
    const frag = doc.createDocumentFragment(), sec = el('section', 'svc-rt'), ul = el('ul'), add = el('div', 'svc-pick'), ft = el('div', 'svc-ft');
    if (hint) frag.appendChild(el('div', 'svc-hd', hint));
    items.forEach((item, i) => { const li = el('li'); li.appendChild(renderRow(item, i)); ul.appendChild(li); });
    const addBtn = button(addLabel, '', '', () => createEmpty());
    if (addAriaLabel) addBtn.setAttribute('aria-label', addAriaLabel);
    add.appendChild(addBtn); sec.append(ul, add);
    const save = button(saveLabel, '', '', () => onSave(save));
    ft.append(save, button(cancelLabel, 'ghost', '', onCancel));
    frag.append(sec, ft);
    return frag;
  }

  function renderGrid({ kind = 'table', className = '', ariaLabel = '', corner = '', columns = [], rows = [], rowHeader = null, cell } = {}) {
    const colLabel = (c) => (typeof c === 'string' ? c : c.label);
    if (kind === 'matrix') {
      const wrap = el('div', className), head = el('div', 'er eh');
      head.append(el('span', 'en', corner), ...columns.map((c) => el('span', 'eh-col', colLabel(c))));
      wrap.appendChild(head);
      rows.forEach((row, r) => {
        const line = el('div', 'er');
        if (rowHeader) line.appendChild(rowHeader(row, r));
        columns.forEach((col, c) => line.appendChild(cell(row, col, r, c)));
        wrap.appendChild(line);
      });
      return wrap;
    }
    const table = el('table', className);
    if (ariaLabel) table.setAttribute('aria-label', ariaLabel);
    const th = (text, scope) => { const n = el('th', '', text); n.setAttribute('scope', scope); return n; };
    const fill = (node, v) => { if (typeof v === 'string') node.textContent = v; else if (v && v !== node) node.appendChild(v); return node; };
    const thead = el('thead'), hr = el('tr'), tbody = el('tbody');
    if (corner != null) hr.appendChild(th(corner, 'col'));
    for (const col of columns) hr.appendChild(th(colLabel(col), 'col'));
    thead.appendChild(hr);
    rows.forEach((row, r) => {
      const tr = el('tr');
      if (rowHeader) { const h = th('', 'row'); tr.appendChild(fill(h, rowHeader(row, h, r))); }
      columns.forEach((col, c) => { const td = el('td'); tr.appendChild(fill(td, cell(row, col, td, r, c))); });
      tbody.appendChild(tr);
    });
    table.append(thead, tbody);
    return table;
  }

  // Page-level error: wrapped in .err so grid containers span it across every column.
  function failIn(box, message) {
    box.textContent = '';
    box.appendChild(el('div', 'err', message));
  }

  function pageHidden() {
    return doc.hidden === true || doc.visibilityState === 'hidden';
  }

  function isAuth(res) {
    return res?.kind === 'auth';
  }

  function dispose() {
    disposed = true;
    cancelObservation();
    for (const owner of [...owners]) cancelInlineConfirmation(owner);
    owners.clear();
    for (const id of timers) cancel(id);
    for (const id of repeats) cancelEvery(id);
  }

  return {
    doc,
    win,
    api,
    el,
    button,
    clipped,
    clipTitle,
    svg,
    later,
    cancel,
    every,
    cancelEvery,
    flash,
    askInline,
    cancelAsk,
    observe,
    cancelObservation,
    pollSnapshot,
    createFollow,
    postAction,
    card,
    listEditor,
    renderGrid,
    reconcileKeyed,
    failIn,
    pageHidden,
    isAuth,
    replyText,
    formatCompactTokens,
    notify: (message) => notify?.(message),
    get pendingTimers() { return timers.size + repeats.size; },
    get disposed() { return disposed; },
    dispose,
  };
}
