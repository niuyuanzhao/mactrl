// Separate preview window ("pop out"). The main window and the popout talk over one
// BroadcastChannel; window references are only used for focus()/close()/.closed because the main
// window loses them on reload while the popout lives on. Reading positions travel with the
// messages (and a one-shot localStorage hand-off), never through a server round trip.
//
// Messages (field `t`):
//   main -> popout  open{rel,name,cloud}  pull  ping  yield
//   popout -> main  here{rel,name,dir}  alive{rel,name,dir}  opened{rel}
//                   gone{why:'pulled'|'closed',rel,name,pos,dir}  claim{rel,name}
// The main window treats the popout as gone on any of: gone{closed} (sent on pagehide), a closed
// window reference (checked every second), or heartbeat silence (6 s, then a ping with 1.5 s grace).
import { WaiterRegistry } from '../shared/events.js';
import { normalizePreviewMode } from '../shared/layout-prefs.js';
import { confirmUnload } from '../shared/window-lease.js';

export const POPOUT_CHANNEL = 'ws-pop';

const GEOM_KEY = 'pop:geom';
const HANDOFF_PREFIX = 'pop:h:';
const PRE_KEY = 'pop:pre';
const HOST_KEY = 'pop:host';

const timing = Object.freeze({
  check: 1000, silence: 6000, pingWait: 1500, pullWait: 1500,
  stubDelay: 300, claimWait: 1000, bootWait: 300, alive: 2000, geomEvery: 15000, geomDebounce: 300,
  openWait: 120000,
});

const copy = Object.freeze({
  noChannel: '此浏览器无法打开独立窗口（不支持 BroadcastChannel）',
  blocked: '新窗口被浏览器拦截',
  popStub: '预览已移回主窗口 · 关闭此窗口：⌘W',
  continueHere: '在此窗口继续',
  movedTitle: '预览 · 已移回主窗口',
  openFailed: (detail) => `打开文档失败：${detail}`,
});

/** True when the page was opened as the preview popout (`?pop=1`). */
export function isPopoutWindow(location) {
  try {
    return new URLSearchParams(location?.search ?? '').has('pop');
  } catch {
    return false;
  }
}

function readJson(storage, key) {
  try {
    return JSON.parse(storage?.getItem(key) || 'null');
  } catch {
    return null;
  }
}

/**
 * Map the position a popout hands back. A popout left in side-by-side mode returns to the state
 * the main window had before popping out (stored under `pop:pre`); every other position passes.
 */
export function popBackPos(pos, rel, storage) {
  if (!pos || !pos.tp || pos.tp.mode !== 'both') return pos;
  let pref = 'auto';
  try { pref = normalizePreviewMode(storage?.getItem?.('ws:preview-mode')); } catch { pref = 'auto'; }
  if (pref !== 'auto') return pos;
  const pre = readJson(storage, PRE_KEY);
  if (!pre || pre.rel !== rel || pre.tp?.on) {
    const mode = pre?.rel === rel && pre.tp?.mode === 'src' ? 'src' : 'zh';
    return { ...pos, tp: { ...pos.tp, mode } };
  }
  const at = pos.at;
  return {
    v: 1, view: 'pdf', tp: { on: false, mode: 'zh' },
    at: Number.isFinite(at?.page) ? { page: at.page, rel: Number.isFinite(at.prel) ? at.prel : (at.rel || 0) } : null,
  };
}

function randomToken(win) {
  const cryptoApi = win?.crypto ?? globalThis.crypto;
  return Array.from(cryptoApi.getRandomValues(new Uint32Array(4)), (n) => n.toString(16).padStart(8, '0')).join('');
}

function storageKeys(storage) {
  const keys = [];
  for (let i = 0; i < (storage?.length ?? 0); i++) {
    const key = storage.key(i);
    if (typeof key === 'string') keys.push(key);
  }
  return keys;
}

/**
 * Create the popout controller for either side. Waits use WaiterRegistry (global timers);
 * every other timer goes through `timers` and is released by `dispose()`.
 */
export function createPreviewPopout({
  window: win,
  document: doc = win?.document ?? null,
  storage = win?.localStorage ?? null,
  sessionStorage = win?.sessionStorage ?? null,
  // Only the window's own BroadcastChannel counts (legacy `'BroadcastChannel' in window`); none means off.
  channelFactory = (name) => (typeof win?.BroadcastChannel === 'function' ? new win.BroadcastChannel(name) : null),
  isPopout = isPopoutWindow(win?.location),
  timers = globalThis,
  now = () => Date.now(),
  reading,
  dir = null,
  stubHost = null,
  onPoppedChange = null,
  onExplainAsk = null,
  onReattach = null,
  onSessionsRefresh = null,
  notify = null,
} = {}) {
  const hooks = ['current', 'snapshot', 'flush', 'open', 'close', 'restoreLast', 'activeItem'];
  if (!win || !reading || hooks.some((name) => typeof reading[name] !== 'function')) {
    throw new TypeError('Expected a window and the reading hooks.');
  }
  let channel = null;
  try {
    channel = typeof channelFactory === 'function' ? channelFactory(POPOUT_CHANNEL) : null;
  } catch {
    channel = null;
  }
  const registry = new WaiterRegistry();
  const pendingTimeouts = new Set();
  const intervals = new Set();
  const offs = [];
  const geomSaved = Object.create(null);
  let disposed = false;
  let booted = false;
  let popped = false;
  let popWin = null;
  let seenAt = 0;
  let popLast = null;
  let checkTimer = null;
  let pinging = false;
  let pulling = false;
  let retired = null;
  let lastDir = null;
  let stub = null;
  let geomTimer = null;
  let explainRouteSeq = 0;
  const seenExplainIds = new Set();

  function freshExplainRequest(m) {
    if (!m || typeof m.request_id !== 'string' || !m.request_id) return false;
    if (!Number.isFinite(m.expires_at) || m.expires_at <= now()) return false;
    if (seenExplainIds.has(m.request_id)) return false;
    seenExplainIds.add(m.request_id);
    if (seenExplainIds.size > 256) {
      const oldest = seenExplainIds.values().next().value;
      if (oldest !== undefined) seenExplainIds.delete(oldest);
    }
    return true;
  }

  const hostId = (() => {
    if (!channel) return '';
    if (isPopout) return new URLSearchParams(win.location?.search ?? '').get('host') || '';
    try {
      const host = sessionStorage.getItem(HOST_KEY) || randomToken(win);
      sessionStorage.setItem(HOST_KEY, host);
      return host;
    } catch {
      return randomToken(win);
    }
  })();

  function later(fn, ms) {
    const id = timers.setTimeout(() => {
      pendingTimeouts.delete(id);
      if (!disposed) fn();
    }, ms);
    pendingTimeouts.add(id);
    return id;
  }

  function cancelLater(id) {
    if (id === null) return;
    timers.clearTimeout(id);
    pendingTimeouts.delete(id);
  }

  function every(fn, ms) {
    const id = timers.setInterval(() => { if (!disposed) fn(); }, ms);
    intervals.add(id);
    return id;
  }

  function stopEvery(id) {
    if (id === null) return;
    timers.clearInterval(id);
    intervals.delete(id);
  }

  function listen(target, type, handler) {
    target?.addEventListener?.(type, handler);
    offs.push(() => target?.removeEventListener?.(type, handler));
  }

  function send(message) {
    try { channel?.postMessage(message); } catch { /* A broken channel behaves like no channel. */ }
  }

  function wait(predicate, ms) {
    return disposed ? Promise.resolve(null) : registry.wait(predicate, ms);
  }

  function snap() {
    try { return reading.snapshot() ?? null; } catch { return null; }
  }

  function currentDir() {
    const value = dir?.get?.();
    return typeof value === 'string' ? value : undefined;
  }

  function openDocument(rel, name, opts) {
    return Promise.resolve()
      .then(() => reading.open(rel, name, opts))
      .catch((error) => { notify?.(copy.openFailed(error?.message ?? String(error))); });
  }

  // Inner size, not outer: window.open width/height address the content area.
  function saveGeom(key = GEOM_KEY) {
    const cur = JSON.stringify({ x: win.screenX, y: win.screenY, w: win.innerWidth, h: win.innerHeight });
    if (geomSaved[key] === cur) return;
    try {
      storage.setItem(key, cur);
      geomSaved[key] = cur;
    } catch { /* Without storage every popout opens at the default size. */ }
  }

  function features(key = GEOM_KEY) {
    const g = readJson(storage, key);
    const screen = win.screen ?? {};
    const availW = Number.isFinite(screen.availWidth) ? screen.availWidth : 1480;
    const availH = Number.isFinite(screen.availHeight) ? screen.availHeight : 1080;
    const w = Math.round((g && g.w) || Math.min(1400, availW - 80));
    const h = Math.round((g && g.h) || Math.min(1000, availH - 80));
    let spec = `popup,width=${w},height=${h}`;
    if (g && Number.isFinite(g.x) && Number.isFinite(g.y)) spec += `,left=${Math.round(g.x)},top=${Math.round(g.y)}`;
    return spec;
  }

  function removeStub() {
    if (!stub) return;
    stub.off();
    stub.node.remove?.();
    stub = null;
  }

  function renderStub(host, text, label, onClick) {
    if (!isPopout || !host || !doc || stub) return;
    const node = doc.createElement('div');
    if (!doc.getElementById?.('popstub')) node.setAttribute('id', 'popstub');
    node.setAttribute('data-role', 'popout-stub');
    node.setAttribute('role', 'status');
    const message = doc.createElement('div');
    message.className = 'ws-pane-meta';
    message.textContent = text;
    const button = doc.createElement('button');
    button.className = 'ws-btn ctl-xs';
    button.setAttribute('type', 'button');
    button.textContent = label;
    button.addEventListener('click', onClick);
    node.appendChild(message);
    node.appendChild(button);
    host.appendChild(node);
    stub = { node, off: () => button.removeEventListener('click', onClick) };
  }

  /* ── Main window ──────────────────────────────────────────────────────── */

  function focusPopout() {
    try { popWin?.focus(); } catch { /* Reference may be gone after a reload. */ }
  }

  function enterPopped(w) {
    popped = true;
    if (w) popWin = w;
    seenAt = now();
    if (reading.current()) reading.close(true);
    onPoppedChange?.(true);
    stopEvery(checkTimer);
    checkTimer = every(check, timing.check);
  }

  function exitPopped(file, pos) {
    if (!popped) return;
    popped = false;
    popWin = null;
    stopEvery(checkTimer);
    checkTimer = null;
    removeStub();
    onPoppedChange?.(false);
    if (lastDir !== null && dir && lastDir !== currentDir()) void dir.set(lastDir);
    lastDir = null;
    if (file && file.rel) {
      void openDocument(file.rel, file.name || file.rel,
        { pos: pos || undefined, mapPos: (p) => popBackPos(p, file.rel, storage) });
      return;
    }
    const item = reading.activeItem();
    if (item?.rel && !reading.current()) {
      void openDocument(item.rel, item.name || item.rel, { mapPos: (p) => popBackPos(p, item.rel, storage) });
    }
  }

  async function popOut() {
    if (disposed || isPopout) return false;
    if (!channel) {
      notify?.(copy.noChannel);
      return false;
    }
    if (popped) {
      focusPopout();
      return true;
    }
    // Open synchronously inside the click handler or the browser drops the user gesture.
    let w = null;
    try { w = win.open('about:blank', '_blank', features()); } catch { w = null; }
    if (!w) {
      notify?.(copy.blocked);
      return false;
    }
    const file = reading.current();
    const query = new URLSearchParams({ pop: '1', host: hostId });
    const cwd = currentDir();
    if (cwd) query.set('dir', cwd);
    if (file) {
      const pos = snap();
      const nonce = now().toString(36) + Math.random().toString(36).slice(2, 7);
      try {
        for (const key of storageKeys(storage)) if (key.startsWith(HANDOFF_PREFIX)) storage.removeItem(key);
        if (pos) storage.setItem(HANDOFF_PREFIX + nonce, JSON.stringify({ rel: file.rel, pos }));
        storage.setItem(PRE_KEY, JSON.stringify({ rel: file.rel, view: pos ? pos.view : null, tp: pos ? pos.tp : null }));
      } catch { /* The popout falls back to the server position. */ }
      query.set('path', file.rel);
      query.set('name', file.name || file.rel);
      query.set('h', nonce);
      try { await reading.flush(); } catch { /* The hand-off carries the position anyway. */ }
    }
    if (disposed) return false;
    enterPopped(w);
    try {
      w.location.replace(new URL(`/?${query.toString()}`, win.location.href).href);
    } catch {
      exitPopped(file);
      return false;
    }
    return true;
  }

  async function pull() {
    if (!popped || pulling) return;
    pulling = true;
    send({ t: 'pull' });
    const m = await wait((x) => x.t === 'gone' && x.why === 'pulled', timing.pullWait);
    pulling = false;
    if (disposed) return;
    if (popWin && !popWin.closed) {
      try { popWin.close(); } catch { /* Some hosts cannot close script-opened windows. */ }
    }
    if (m) exitPopped(m.rel ? { rel: m.rel, name: m.name } : null, m.pos);
    else exitPopped(popLast, null);
  }

  function gone(m) {
    const file = m && m.rel ? { rel: m.rel, name: m.name } : popLast;
    exitPopped(file, m && m.pos);
  }

  function check() {
    if (!popped) return;
    if (popWin && popWin.closed) {
      gone(null);
      return;
    }
    if (now() - seenAt < timing.silence || pinging) return;
    pinging = true;
    send({ t: 'ping' });
    void wait((x) => x.t === 'here', timing.pingWait).then((reply) => {
      pinging = false;
      if (!disposed && !reply && popped && now() - seenAt >= timing.silence) gone(null);
    });
  }

  function openInPopout(rel, name, { cloud = false } = {}) {
    send({ t: 'open', rel, name, cloud: Boolean(cloud) });
    focusPopout();
    return wait((m) => m.t === 'opened' && m.rel === rel, timing.openWait);
  }

  function onMain(m) {
    if (typeof m.dir === 'string') lastDir = m.dir;
    if (['here', 'alive', 'opened', 'claim'].includes(m.t)) {
      seenAt = now();
      if (typeof m.rel === 'string' && m.rel) popLast = { rel: m.rel, name: m.name || m.rel };
    }
    if (m.t === 'here' && !popped) {
      enterPopped(null);
    } else if (m.t === 'claim') {
      void Promise.resolve()
        .then(() => (reading.current() ? reading.flush() : null))
        .catch(() => {})
        .then(() => {
          if (disposed) return;
          if (!popped) enterPopped(null);
          send({ t: 'yield' });
        });
    } else if (m.t === 'gone' && popped && m.why === 'pulled') {
      if (!pulling) gone(m);
    } else if (m.t === 'gone' && popped) {
      // pagehide fires for reloads too: a reloading popout says `here` again before the recheck.
      const at = now();
      confirmUnload({
        later,
        ref: popWin,
        stillPending: () => popped && seenAt <= at,
        onGone: () => gone(m),
      });
    } else if (m.t === 'preview-explain-ask' && typeof m.request_id === 'string' && m.request_id) {
      if (!popped || !hostId || m.host !== hostId || !freshExplainRequest(m)) return;
      const seq = ++explainRouteSeq;
      const ack = (ok) => send({
        t: 'preview-explain-ack',
        host: hostId,
        request_id: m.request_id,
        accepted: ok === true && seq === explainRouteSeq,
      });
      if (typeof onExplainAsk !== 'function') {
        ack(false);
        return;
      }
      Promise.resolve()
        .then(() => onExplainAsk(m.ctx, { expiresAt: m.expires_at }))
        .then(ack, () => ack(false));
    } else if (m.t === 'reattach' && typeof m.sid === 'string' && m.sid && typeof m.rel === 'string') {
      if (typeof onReattach !== 'function') return;
      Promise.resolve()
        .then(() => onReattach({ rel: m.rel, sid: m.sid, name: m.name || m.rel }))
        .then((res) => {
          if (!disposed) send({ t: 'reattached', sid: m.sid, ...(res && typeof res === 'object' ? res : { ok: false }) });
        }, () => {
          if (!disposed) send({ t: 'reattached', sid: m.sid, ok: false });
        });
    } else if (m.t === 'sessions-refresh') {
      onSessionsRefresh?.();
    }
  }

  /* ── Popout window ────────────────────────────────────────────────────── */

  function here() {
    if (retired) return;
    const file = reading.current();
    send({ t: 'here', rel: file?.rel ?? null, name: file?.name ?? null, dir: currentDir() });
  }

  async function retire() {
    if (!isPopout || retired) return;
    const file = reading.current();
    retired = file ? { rel: file.rel, name: file.name } : {};
    saveGeom();
    const pos = file ? snap() : null;
    try { await reading.flush(); } catch { /* The snapshot travels with the message. */ }
    if (disposed) return;
    send({ t: 'gone', why: 'pulled', rel: file?.rel ?? null, name: file?.name ?? null, pos, dir: currentDir() });
    try { win.close(); } catch { /* Hosts that cannot close the window show the stub. */ }
    later(showRetiredStub, timing.stubDelay);
  }

  function showRetiredStub() {
    if (!retired) return;
    const file = retired;
    if (reading.current()) reading.close(true);
    if (doc) doc.title = copy.movedTitle;
    renderStub(stubHost ?? doc?.body ?? null, copy.popStub, copy.continueHere, async () => {
      removeStub();
      retired = null;
      send({ t: 'claim', rel: file.rel, name: file.name });
      await wait((m) => m.t === 'yield', timing.claimWait);
      if (disposed) return;
      if (file.rel) void openDocument(file.rel, file.name || file.rel);
      here();
    });
  }

  function onPop(m) {
    if (retired) return;
    if (m.t === 'open' && typeof m.rel === 'string' && m.rel) {
      void openDocument(m.rel, m.name, m.cloud ? { cloud: true } : undefined)
        .then(() => { if (!disposed) send({ t: 'opened', rel: m.rel }); });
    } else if (m.t === 'ping') {
      here();
    } else if (m.t === 'pull') {
      void retire();
    } else if (m.t === 'sessions-refresh') {
      onSessionsRefresh?.();
    }
  }

  function askExplain(ctx, timeoutMs = 4000) {
    if (!isPopout || !channel || !hostId || retired || disposed) return Promise.resolve(false);
    const requestId = `ex_${now().toString(36)}_${randomToken(win).slice(0, 8)}`;
    const expiresAt = now() + timeoutMs;
    const ack = wait((m) => m.t === 'preview-explain-ack' && m.host === hostId && m.request_id === requestId, timeoutMs);
    send({ t: 'preview-explain-ask', host: hostId, request_id: requestId, expires_at: expiresAt, ctx });
    return ack.then((reply) => Boolean(reply && reply.accepted === true));
  }

  function reattach(project, timeoutMs = 4000) {
    if (!isPopout || !channel || retired || disposed || !project?.sid) return Promise.resolve(null);
    const ack = wait((m) => m.t === 'reattached' && m.sid === project.sid, timeoutMs);
    send({ t: 'reattach', rel: project.rel ?? '', sid: project.sid, name: project.name || project.rel || '' });
    return ack;
  }

  function notifySessionsChanged() {
    if (disposed || !channel) return;
    send({ t: 'sessions-refresh' });
  }

  function syncUrl(directory) {
    if (!isPopout || !booted || disposed) return;
    try {
      const query = new URLSearchParams(win.location.search);
      // The two commits are independent: initial browsing cannot erase a file still opening,
      // and opening a file cannot overwrite the directory still loading from the boot URL.
      if (directory !== undefined) {
        const cwd = directory?.relPath;
        if (typeof cwd !== 'string') return;
        if (cwd) query.set('dir', cwd);
        else query.delete('dir');
      } else {
        const file = reading.current();
        if (file?.rel) {
          query.set('path', file.rel);
          query.set('name', file.name || file.rel);
        } else {
          query.delete('path');
          query.delete('name');
        }
      }
      const next = `/?${query.toString()}`;
      if (next !== win.location.pathname + win.location.search) win.history.replaceState(null, '', next);
    } catch { /* The address bar is cosmetic for the current document. */ }
  }

  function bootPopout() {
    const query = new URLSearchParams(win.location.search);
    const rel = query.get('path');
    const name = query.get('name') || rel;
    let hand = null;
    const nonce = query.get('h');
    if (nonce) {
      // The hand-off is single use; a reload reads the server position instead.
      hand = readJson(storage, HANDOFF_PREFIX + nonce);
      try { storage.removeItem(HANDOFF_PREFIX + nonce); } catch { /* Stale keys are pruned by popOut. */ }
      query.delete('h');
      try { win.history.replaceState(null, '', `/?${query.toString()}`); } catch { /* Cosmetic. */ }
    }
    const browsing = dir?.set?.(query.get('dir') || '');
    here();
    every(() => {
      if (retired) return;
      const file = reading.current();
      send({ t: 'alive', rel: file?.rel ?? null, name: file?.name ?? null, dir: currentDir() });
    }, timing.alive);
    every(() => saveGeom(), timing.geomEvery);
    listen(win, 'resize', () => {
      cancelLater(geomTimer);
      geomTimer = later(() => { geomTimer = null; saveGeom(); }, timing.geomDebounce);
    });
    listen(win, 'pagehide', () => {
      saveGeom();
      if (retired) return;
      const file = reading.current();
      send({ t: 'gone', why: 'closed', rel: file?.rel ?? null, name: file?.name ?? null,
        pos: file ? snap() : null, dir: currentDir() });
    });
    const opts = hand && hand.rel === rel && hand.pos ? { pos: hand.pos } : undefined;
    return Promise.all([browsing, rel ? openDocument(rel, name, opts) : null]).then(() => {
      if (!disposed && rel) here();
    });
  }

  function boot() {
    if (disposed || booted) return Promise.resolve();
    booted = true;
    if (isPopout) return bootPopout();
    if (!channel) return Promise.resolve().then(() => reading.restoreLast());
    send({ t: 'ping' });
    return wait((m) => m.t === 'here', timing.bootWait).then((m) => {
      if (disposed || reading.current()) return undefined;
      if (m) {
        if (!popped) enterPopped(null);
        return undefined;
      }
      return reading.restoreLast();
    });
  }

  function onMessage(event) {
    if (disposed) return;
    const m = event?.data && typeof event.data === 'object' ? event.data : {};
    while (registry.resolve(m));
    if (isPopout) onPop(m);
    else onMain(m);
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    for (const id of pendingTimeouts) timers.clearTimeout(id);
    pendingTimeouts.clear();
    for (const id of intervals) timers.clearInterval(id);
    intervals.clear();
    checkTimer = null;
    for (const off of offs.splice(0)) off();
    registry.clear();
    removeStub();
    if (channel) {
      channel.removeEventListener?.('message', onMessage);
      try { channel.close(); } catch { /* Already closed. */ }
    }
  }

  channel?.addEventListener?.('message', onMessage);

  return {
    get popped() { return popped; },
    get retired() { return retired !== null; },
    get hostId() { return hostId; },
    get isPopout() { return isPopout; },
    get available() { return channel !== null; },
    boot,
    popOut,
    pull,
    retire,
    openInPopout,
    askExplain,
    reattach,
    notifySessionsChanged,
    syncUrl,
    dispose,
  };
}
