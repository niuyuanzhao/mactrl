// Page lifecycle helpers: stale-asset detection (update bar or quiet reload) and the unclean-exit
// report (iOS kills the web process without any event, so a heartbeat left un-"clean" is reported
// on the next load through POST /api/diag/exit; only counts and paths, never content).

const VERSION_POLL_MS = 60000;
const FOCUS_THROTTLE_MS = 2000;
const HEARTBEAT_MS = 5000;
const STALE_PEER_MS = 12000;

const STRINGS = Object.freeze({
  updateBar: '有新版本 · 刷新页面',
  updateTitle: '将重新加载页面（终端需重新连接一次，tmux 会话不受影响）',
});

export function readAssetVersion(data) {
  if (!data || typeof data !== 'object') return null;
  const value = data.v ?? data.version;
  return typeof value === 'string' && value ? value : null;
}

/**
 * Poll /api/version (every 60 s, on visibility and throttled focus). When the served asset version
 * differs from the one this page booted with, reload quietly if nothing would be lost, otherwise
 * show a clickable update bar.
 */
export function createUpdateChecker({
  api,
  document: doc,
  bootVersion: initialVersion = null,
  isBusy = () => true,
  onStale,
  reload = () => globalThis.location?.reload?.(),
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
} = {}) {
  // The page's own asset stamp (window.__ASSET_V) is authoritative; without it the first answer is.
  let bootVersion = typeof initialVersion === 'string' && initialVersion ? initialVersion : null;
  let timer = null;
  let focusAt = Number.NEGATIVE_INFINITY;
  let stale = false;

  async function check() {
    if (doc?.visibilityState === 'hidden') return 'hidden';
    let res;
    try {
      res = await api.getJson('/api/version', { cache: 'no-store' });
    } catch {
      return 'error';
    }
    if (!res?.ok) return 'error';
    const served = readAssetVersion(res.data);
    if (!served) return 'unknown';
    if (bootVersion === null) {
      bootVersion = served;
      return 'boot';
    }
    if (served === bootVersion) return 'current';
    if (isBusy()) {
      if (!stale) {
        stale = true;
        onStale?.();
      }
      return 'prompt';
    }
    if (doc?.visibilityState !== 'hidden') reload();
    return 'reload';
  }

  function start() {
    if (timer === null) timer = setRepeat(() => { void check(); }, VERSION_POLL_MS);
    return check();
  }

  function onFocus() {
    const t = now();
    if (t - focusAt < FOCUS_THROTTLE_MS) return null;
    focusAt = t;
    return check();
  }

  function stop() {
    if (timer !== null) clearRepeat(timer);
    timer = null;
  }

  return { get bootVersion() { return bootVersion; }, get stale() { return stale; }, check, start, onFocus, stop };
}

/** Build the clickable update banner (DOM + textContent only). */
export function showUpdateBar({ document: doc, reload = () => globalThis.location?.reload?.() } = {}) {
  if (!doc?.body) return null;
  const existing = doc.getElementById?.('ws-update-bar');
  if (existing) return existing;
  const bar = doc.createElement('button');
  bar.setAttribute('type', 'button');
  bar.setAttribute('id', 'ws-update-bar');
  bar.className = 'ws-banner';
  bar.textContent = STRINGS.updateBar;
  bar.setAttribute('title', STRINGS.updateTitle);
  bar.addEventListener('click', () => reload());
  doc.body.appendChild(bar);
  return bar;
}

/** Count the mounted preview/translation DOM and record its current display mode. */
export function snapshotExitLayout({ document: doc, window: win, preview, translate, file = '', pane = 'wide' } = {}) {
  const pdf = preview?.pdfView;
  const artifact = preview?.activeDocument;
  const translated = translate?.isOn?.() && translate.showMode?.();
  const view = !file ? '' : translated === 'both' ? 'both' : translated === 'zh' ? 'tp'
    : pdf || artifact?.kind === 'pdf' ? 'pdf' : artifact?.markdown && preview?.previewMode !== 'source' ? 'md' : 'orig';
  const pageCount = pdf?.numPages ?? artifact?.numPages ?? 0;
  const usedHeap = win?.performance?.memory?.usedJSHeapSize;
  return {
    file, view, pane,
    pages: pdf?.container?.querySelectorAll?.('.pdfpage[src]').length ?? 0,
    pages_total: pageCount,
    elements: doc?.getElementsByTagName?.('*').length ?? 0,
    svgs: doc?.querySelectorAll?.('svg').length ?? 0,
    units: doc?.querySelectorAll?.('.tp-unit').length ?? 0,
    ...(Number.isFinite(usedHeap) ? { heap_mb: Math.round(usedHeap / 1048576) } : {}),
  };
}

/**
 * Heartbeat in localStorage every 5 s while visible; pagehide marks it clean. On start, a previous
 * record that is neither clean nor fresh (another live tab) is reported once to /api/diag/exit.
 */
export function startExitReporter({
  kind = 'main',
  storage,
  document: doc,
  window: win,
  snapshot = () => ({}),
  report,
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
} = {}) {
  if (!storage || typeof report !== 'function') return () => {};
  const key = `ws:alive:${kind}`;
  const read = () => {
    try { return JSON.parse(storage.getItem(key) || 'null'); } catch { return null; }
  };
  const write = (rec) => {
    try { storage.setItem(key, JSON.stringify(rec)); } catch { /* Storage full: diagnostics only. */ }
  };
  const prev = read();
  if (prev && prev.clean === false && Number.isFinite(prev.last) && now() - prev.last > STALE_PEER_MS) {
    try {
      report({ ...prev, gap: Math.round((now() - prev.last) / 1000) });
    } catch { /* Diagnostics must never break the page. */ }
  }
  let beats = 0;
  const rec = {
    kind,
    start: now(),
    clean: false,
    ua: String(win?.navigator?.userAgent ?? '').slice(0, 160),
    w: win?.innerWidth ?? 0,
    h: win?.innerHeight ?? 0,
    dpr: win?.devicePixelRatio || 1,
  };
  const beat = (fromTimer) => {
    if (fromTimer && doc?.visibilityState === 'hidden') return;
    beats += 1;
    Object.assign(rec, snapshot() ?? {}, { last: now(), beats, vis: doc?.visibilityState ?? 'visible' });
    write(rec);
  };
  beat(false);
  const timer = setRepeat(() => beat(true), HEARTBEAT_MS);
  const onVis = () => beat(false);
  const onHide = () => {
    beat(false);
    rec.clean = true;
    write(rec);
  };
  const onShow = (event) => {
    if (event?.persisted) {
      rec.clean = false;
      beat(false);
    }
  };
  doc?.addEventListener?.('visibilitychange', onVis);
  win?.addEventListener?.('pagehide', onHide);
  win?.addEventListener?.('pageshow', onShow);
  return () => {
    clearRepeat(timer);
    doc?.removeEventListener?.('visibilitychange', onVis);
    win?.removeEventListener?.('pagehide', onHide);
    win?.removeEventListener?.('pageshow', onShow);
  };
}
