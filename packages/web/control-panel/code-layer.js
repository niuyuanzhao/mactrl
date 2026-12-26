// Code layer: browser VS Code (code-server) through the sub-port proxy, as a full-screen overlay
// with exclusive takeover. Parent-side states: 'none' (never loaded here), 'live' (loaded, possibly
// hidden: desktop keeps it for instant reopen) and 'evicted' (another tab claimed it; iframe gone).
// A new instance (new iframe) is created only on an explicit open, reload or "take over here";
// a background page never claims on its own. Messages are trusted by window identity
// (e.source === the current iframe's window), so late messages from a removed iframe are ignored.
import { WaiterRegistry } from '../shared/events.js';
import { SERVICE_PROXY_OFFSETS, proxyBase } from './panel.js';

const HANDOVER_WAIT_MS = 1000;

export const CODE_STRINGS = Object.freeze({
  title: '代码',
  close: '关闭',
  closeLabel: '关闭代码',
  reload: '重新接管',
  popOut: '在新标签页中打开',
  frameTitle: 'code-server',
  gone: '代码已在另一处打开',
  takeOver: '在此处接管',
});

export function createCodeLayer(kit, {
  host,
  onSuspendUnderlying = null,
  onResumeUnderlying = null,
  onPopOut = null,
  onOpen = null,
  onClose = null,
  standalone = false,
}) {
  const { el, button, win, api } = kit;
  const root = el('div', 'cp-code');
  root.hidden = true;
  const bar = el('header', 'cp-codebar ph');
  const closeLeft = button('✕', 'codex', CODE_STRINGS.close);
  closeLeft.setAttribute('aria-label', CODE_STRINGS.closeLabel);
  const reloadBtn = button('↻', 'cp-codereload', CODE_STRINGS.reload);
  reloadBtn.setAttribute('aria-label', CODE_STRINGS.reload);
  const pop = el('a', 'cp-codepop', '⧉');
  pop.setAttribute('target', '_blank');
  pop.setAttribute('rel', 'noopener noreferrer');
  pop.setAttribute('title', CODE_STRINGS.popOut);
  pop.setAttribute('aria-label', CODE_STRINGS.popOut);
  const closeRight = button('✕', 'codex', CODE_STRINGS.close);
  closeRight.setAttribute('aria-label', CODE_STRINGS.closeLabel);
  bar.append(closeLeft, el('span', 'codetitle', CODE_STRINGS.title), el('span', 'grow'), reloadBtn, pop, closeRight);
  const gone = el('div', 'cp-codegone ph');
  gone.hidden = true;
  const take = button(CODE_STRINGS.takeOver, 'cp-codetake');
  const goneClose = button('✕', '', CODE_STRINGS.close);
  gone.append(el('span', '', CODE_STRINGS.gone), take, goneClose);
  root.append(bar, gone);
  host.appendChild(root);

  let frame = null;
  let state = 'none';
  let inst = '';
  let disposed = false;
  let suspended = false;
  let visibilityToken = 0;
  const handoverWaiters = new WaiterRegistry({ timers: { setTimeout: kit.later, clearTimeout: kit.cancel } });
  const cleanups = [];

  const want = () => proxyBase(win?.location, SERVICE_PROXY_OFFSETS.code);
  const wantOrigin = () => {
    try { return new URL(want()).origin; } catch { return '*'; }
  };

  function isCoarse() {
    try {
      return Boolean(win?.matchMedia?.('(pointer: coarse)')?.matches);
    } catch {
      return false;
    }
  }

  function postHost(fr) {
    try {
      fr?.contentWindow?.postMessage({ ws: 'code-host', win: Boolean(standalone), bar: standalone ? false : isCoarse() }, wantOrigin());
    } catch {
      // A cross-origin navigation in progress: the injected buttons stay as they are.
    }
  }

  function postVis(fr, open) {
    try {
      fr?.contentWindow?.postMessage({ t: 'ws-code-vis', open: Boolean(open) }, wantOrigin());
    } catch {
      // Not ready or navigating.
    }
  }

  function syncBar() {
    bar.hidden = !gone.hidden;
    pop.setAttribute('href', want());
  }

  // Replace the element instead of changing src: navigating the old VS Code away stalls on its
  // beforeunload, while removal disconnects it cleanly so the new owner can adopt its terminals.
  function fresh(src) {
    const fr = el('iframe', 'cp-codeframe');
    fr.setAttribute('allow', 'clipboard-read; clipboard-write');
    fr.setAttribute('title', CODE_STRINGS.frameTitle);
    if (src) fr.setAttribute('src', src);
    // Wait for load: the injected script registers its listener with the page's own scripts.
    fr.addEventListener('load', () => postHost(fr));
    if (frame) frame.replaceWith(fr);
    else root.appendChild(fr);
    frame = fr;
    inst = '';
    if (src) {
      state = 'live';
      gone.hidden = true;
      syncBar();
    }
  }

  // Ask a live instance to hand its final state over (at most 1 s) before it is replaced.
  function handover() {
    const fr = frame;
    if (disposed || state !== 'live' || !fr?.contentWindow) return Promise.resolve();
    const targetWindow = fr.contentWindow;
    const wait = handoverWaiters.sendAndWait(
      (msg) => msg?.source === targetWindow && msg.data === 'ws-code-handed',
      () => {
        try {
          targetWindow.postMessage('ws-code-handover', wantOrigin());
        } catch {
          wait.cancel();
        }
      },
      { timeoutMs: HANDOVER_WAIT_MS },
    );
    return wait.then(() => undefined);
  }

  function evicted() {
    fresh(null);
    state = 'evicted';
    if (!root.hidden) {
      gone.hidden = false;
      syncBar();
    }
  }

  async function checkOwner(target) {
    const asked = inst;
    const res = await api.getJson(`/api/code/owner?now=1&inst=${encodeURIComponent(asked)}`,
      { cache: 'no-store', credentials: 'include' });
    // Legacy reply {owner: bool}: owner === false means another instance took over while this page
    // slept; reclaim, since opening means "use it here".
    if (res.ok && res.data?.owner === false && !root.hidden && inst === asked && !disposed) fresh(target);
  }

  function open() {
    if (disposed) return;
    if (root.hidden) visibilityToken++;
    root.hidden = false;
    onOpen?.();
    const coarse = isCoarse();
    if (coarse && !suspended) {
      suspended = true;
      onSuspendUnderlying?.();
    }
    syncBar();
    const target = want();
    if (state !== 'live' || frame?.getAttribute('src') !== target) {
      fresh(target);
      return;
    }
    postHost(frame);
    if (!coarse) postVis(frame, true);
    if (inst) void checkOwner(target);
  }

  function close() {
    if (root.hidden) return;
    const token = ++visibilityToken;
    const closing = frame;
    root.hidden = true;
    onClose?.();
    if (suspended) {
      suspended = false;
      onResumeUnderlying?.();
    }
    // Take focus back so later keystrokes do not go to a hidden editor.
    try {
      closing?.blur?.();
      win?.focus?.();
    } catch {
      // Focus APIs may be unavailable.
    }
    if (isCoarse()) {
      // Touch devices share one content process with the iframe: hand over, then unload it.
      void handover().then(() => {
        if (token === visibilityToken && root.hidden && frame === closing && !disposed) {
          fresh(null);
          state = 'none';
        }
      });
    } else {
      // Desktop keeps the instance loaded for an instant reopen.
      postVis(closing, false);
    }
  }

  function reloadInstance() {
    const token = visibilityToken;
    const reloading = frame;
    void handover().then(() => {
      if (token === visibilityToken && !root.hidden && frame === reloading && !disposed) fresh(want());
    });
  }

  function onMessage(e) {
    const expectedOrigin = wantOrigin();
    if (typeof e.origin === 'string' && e.origin && expectedOrigin !== '*' && e.origin !== expectedOrigin) return;
    if (e.data === 'ws-code-handed') {
      handoverWaiters.resolve({ source: e.source, data: e.data });
      return;
    }
    const fr = frame;
    if (!fr || e.source !== fr.contentWindow) return;
    const data = e.data;
    if (data === 'ws-code-close') close();
    else if (data === 'ws-code-popout') {
      if (!isCoarse() && typeof onPopOut === 'function' && onPopOut() === true) return;
      // A top-level tab with noopener gets its own content process (the point on touch devices).
      win?.open?.(want(), '_blank', 'noopener,noreferrer');
      close();
    } else if (data === 'ws-code-evicted') evicted();
    else if (data === 'ws-code-reload') reloadInstance();
    else if (data && data.ws === 'code-inst') inst = String(data.inst || '');
    else if (data && data.ws === 'code-ready') postHost(fr);
  }

  function onKey(e) {
    if (e.key !== 'Escape' || root.hidden) return;
    e.preventDefault?.();
    close();
  }

  function listen(target, type, fn) {
    target?.addEventListener?.(type, fn);
    cleanups.push(() => target?.removeEventListener?.(type, fn));
  }

  listen(win, 'message', onMessage);
  listen(kit.doc, 'keydown', onKey);
  try {
    const mq = win?.matchMedia?.('(pointer: coarse)');
    listen(mq, 'change', () => {
      syncBar();
      postHost(frame);
    });
  } catch {
    // matchMedia unavailable.
  }
  closeLeft.addEventListener('click', close);
  closeRight.addEventListener('click', close);
  reloadBtn.addEventListener('click', reloadInstance);
  pop.addEventListener('click', (event) => {
    if (!isCoarse() && typeof onPopOut === 'function' && onPopOut() === true) {
      event?.preventDefault?.();
      return;
    }
    pop.setAttribute('href', want());
    // The native noopener link opens first; then the embedded instance is closed.
    kit.later(close, 0);
  });
  take.addEventListener('click', () => fresh(want()));
  goneClose.addEventListener('click', close);

  return {
    root,
    open,
    close,
    handover,
    get state() { return state; },
    get frame() { return frame; },
    get isOpen() { return !root.hidden; },
    dispose() {
      disposed = true;
      if (suspended) {
        suspended = false;
        onResumeUnderlying?.();
      }
      handoverWaiters.clear();
      for (const off of cleanups.splice(0)) off();
      root.remove?.();
      frame = null;
    },
  };
}
