// Requests from an agent (`/mcp/webui`): show a file, report what is on screen, switch the view. The
// page answers with what it really did, and a page that was hidden or asleep asks for the last file
// it may have missed once the user is back.
import { pvPath } from '../preview/open-files.js';

const REPLY_URL = '/api/ui/reply';
const PENDING_URL = '/api/ui/pending';
/** A key press this recent means the user is still writing. */
const TYPING_MS = 8000;
/** Reading another document this recently: do not take it away. */
const READING_MS = 30000;
const SEEN_LIMIT = 64;

const copy = Object.freeze({
  view: '查看',
  dismiss: '不看',
  arrived: (name) => `助手打开了「${name}」`,
});

/** Name the device the way its owner would: iPhone, iPad, Mac, … */
export function deviceName(navigator, { standalone = false } = {}) {
  const ua = String(navigator?.userAgent ?? '');
  const touch = Number(navigator?.maxTouchPoints) > 1;
  const kind = /iPhone/.test(ua) ? 'iPhone'
    : /iPad/.test(ua) || (/Macintosh/.test(ua) && touch) ? 'iPad'
      : /Android/.test(ua) ? (/Mobile/.test(ua) ? 'Android phone' : 'Android tablet')
        : /CrOS/.test(ua) ? 'Chromebook'
          : /Macintosh/.test(ua) ? 'Mac'
            : /Windows/.test(ua) ? 'Windows PC'
              : /Linux/.test(ua) ? 'Linux PC' : 'browser';
  return standalone ? `${kind} (home-screen app)` : kind;
}

function editable(element) {
  const tag = element?.tagName;
  return tag === 'TEXTAREA' || tag === 'INPUT' || element?.isContentEditable === true;
}

/**
 * `hooks`: `views()` lists the visible views, `file()` the displayed document path or null,
 * `isNarrow()`, `isPopped()` (the preview lives in its own window, which answers for itself),
 * `open(target, name, {page, line})` resolves to null or a reason, `go(view)`.
 */
export function createUiControl({
  api, document: doc, window: win, hooks, isDetached = false, device = 'browser', surface = null,
  now = () => Date.now(), scheduleTimer = (fn, ms) => setTimeout(fn, ms),
}) {
  const id = surface ?? win?.crypto?.randomUUID?.() ?? `${now()}-${Math.random()}`;
  const handled = new Set();
  const offs = [];
  let touched = now();
  let typed = -Infinity;
  let read = -Infinity;
  let notice = null;
  let asking = false;
  let disposed = false;

  const visible = () => doc?.visibilityState !== 'hidden';

  function listen(target, type, handler) {
    target?.addEventListener?.(type, handler, { capture: true, passive: true });
    offs.push(() => target?.removeEventListener?.(type, handler, { capture: true }));
  }

  function onTouch(event) {
    touched = now();
    if (isDetached || event.target?.closest?.('#preview-pane')) read = touched;
  }

  for (const type of ['pointerdown', 'wheel', 'touchmove']) listen(doc, type, onTouch);
  for (const type of ['keydown', 'input', 'compositionupdate']) {
    listen(doc, type, () => { touched = now(); typed = touched; });
  }

  function reply(request, outcome) {
    const body = {
      id: request.id, surface: id, device, visible: visible(), idle: Math.max(0, (now() - touched) / 1000),
      views: hooks.views(), file: hooks.file(), detached: isDetached, shown: false, done: true, reason: '', ...outcome,
    };
    return api.postJson(REPLY_URL, { ...body, reason: String(body.reason || '').slice(0, 200) });
  }

  function keyboardUp() {
    const vv = win?.visualViewport;
    return Boolean(vv) && (win.innerHeight || 0) - vv.height > 120;
  }

  /** Whether bringing `target` up now would take something away from the user. */
  function busy(target) {
    const current = hooks.views().includes('preview') ? hooks.file() : null;
    if (current && current !== target && now() - read < READING_MS) return true;
    // Beside the terminal the preview disturbs nobody who types; on one-pane layouts it replaces it.
    if (isDetached || !hooks.isNarrow()) return false;
    return editable(doc?.activeElement) && (keyboardUp() || now() - typed < TYPING_MS);
  }

  function dropNotice() {
    notice?.remove();
    notice = null;
  }

  function offer(request) {
    dropNotice();
    const bar = doc.createElement('div');
    bar.className = 'ws-ui-notice';
    bar.setAttribute('role', 'status');
    const text = doc.createElement('span');
    text.textContent = copy.arrived(request.name);
    const open = doc.createElement('button');
    open.className = 'ws-btn ctl-sm is-active';
    open.textContent = copy.view;
    const close = doc.createElement('button');
    close.className = 'ws-btn ctl-sm';
    close.textContent = copy.dismiss;
    for (const button of [open, close]) button.setAttribute('type', 'button');
    open.addEventListener('click', () => { dropNotice(); void present(request); });
    close.addEventListener('click', () => { dropNotice(); void reply(request, { reason: 'the user dismissed it' }); });
    bar.append(text, open, close);
    doc.body.appendChild(bar);
    notice = bar;
  }

  async function present(request) {
    dropNotice();
    let reason;
    try {
      reason = await hooks.open(request.rel, request.name, { page: request.page, line: request.line });
    } catch (error) {
      reason = String(error?.message ?? error);
    }
    if (disposed) return;
    await reply(request, reason ? { reason } : { shown: visible(), reason: visible() ? '' : 'hidden' });
  }

  async function show(request) {
    if (typeof request.rel !== 'string' || typeof request.name !== 'string') return;
    if (hooks.isPopped()) { await reply(request, { reason: 'popped' }); return; }
    // A hidden page changes nothing behind the user's back; it asks again when it is looked at.
    if (!visible()) { await reply(request, { reason: 'hidden' }); return; }
    if (handled.has(request.id)) return;
    handled.add(request.id);
    if (handled.size > SEEN_LIMIT) handled.delete(handled.values().next().value);
    if (busy(pvPath(request.rel))) {
      offer(request);
      await reply(request, { reason: 'busy' });
      return;
    }
    void reply(request, { done: false });
    await present(request);
  }

  function onEvent(request) {
    if (disposed || typeof request?.id !== 'string') return;
    if (request.op === 'show') void show(request);
    else if (request.op === 'state') void reply(request, {});
    else if (request.op === 'go') {
      if (!isDetached && visible()) hooks.go(request.view);
      void reply(request, {});
    }
  }

  /** Pick up the last file shown while this page was hidden, asleep or not open yet. */
  async function catchUp() {
    if (disposed || asking || !visible()) return;
    asking = true;
    try {
      const result = await api.getJson(`${PENDING_URL}?surface=${encodeURIComponent(id)}`, { cache: 'no-store' });
      if (!disposed && result.ok && result.data?.show) await show(result.data.show);
    } finally {
      asking = false;
    }
  }

  listen(doc, 'visibilitychange', () => {
    if (!visible()) return;
    touched = now();
    scheduleTimer(() => void catchUp(), 300);
  });

  return {
    onEvent, catchUp,
    dispose() {
      disposed = true;
      dropNotice();
      for (const off of offs.splice(0)) off();
    },
  };
}
