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
  let disposed = false;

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
    const id = setTimer(() => {
      timers.delete(id);
      fn();
    }, ms);
    timers.add(id);
    return id;
  }

  function cancel(id) {
    if (id === null || id === undefined) return;
    timers.delete(id);
    clearTimer(id);
  }

  function every(fn, ms) {
    if (disposed) return null;
    const id = setRepeat(fn, ms);
    repeats.add(id);
    return id;
  }

  function cancelEvery(id) {
    if (id === null || id === undefined) return;
    repeats.delete(id);
    clearRepeat(id);
  }

  // Show a transient label on a button, then restore the previous (or given) label.
  function flash(btn, text, ms, { restore = btn.textContent, enable = false } = {}) {
    btn.textContent = text;
    return later(() => {
      btn.textContent = restore;
      if (enable) btn.disabled = false;
    }, ms);
  }

  // Two-step confirmation in place of the button: no native dialog (embedded web views may not
  // implement confirm()). Resolves true only on an explicit Confirm click.
  function askInline(btn, message) {
    return new Promise((resolve) => {
      const host = btn.parentNode;
      const old = btn.textContent;
      if (!host) {
        resolve(false);
        return;
      }
      btn.style.display = 'none';
      const wrap = el('span', 'svc-ask');
      const done = (value) => {
        wrap.remove();
        btn.style.display = '';
        btn.textContent = old;
        resolve(value);
      };
      wrap.append(
        el('span', '', message),
        button(KIT_STRINGS.cancel, '', '', () => done(false)),
        button(KIT_STRINGS.confirm, 'warn', '', () => done(true)),
      );
      host.insertBefore(wrap, btn);
    });
  }

  // The legacy button-bound POST: busy label while in flight, then the server's reason on the
  // button for a while (network failures: a plain "Failed"). Resolves the reply object on success,
  // null otherwise; a 401 restores the button silently (the client's auth hook takes over).
  async function postAction(path, body, btn, {
    busy = '…', sliceAt = 40, failMs = 4000, networkMs = 2500, holdDisabled = false, timeoutMs,
  } = {}) {
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = busy;
    const res = await api.postJson(path, body, timeoutMs ? { timeoutMs } : undefined);
    if (!holdDisabled) btn.disabled = false;
    if (isAuth(res)) {
      btn.disabled = false;
      btn.textContent = old;
      return null;
    }
    if (!res.ok) {
      const why = res.kind === 'network' ? '' : replyText(res);
      btn.title = why;
      flash(btn, why ? KIT_STRINGS.failedWith(why).slice(0, sliceAt) : KIT_STRINGS.failed,
        why ? failMs : networkMs, { restore: old, enable: holdDisabled });
      return null;
    }
    return res.data && typeof res.data === 'object' ? res.data : {};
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
    for (const id of timers) clearTimer(id);
    for (const id of repeats) clearRepeat(id);
    timers.clear();
    repeats.clear();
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
    postAction,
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
