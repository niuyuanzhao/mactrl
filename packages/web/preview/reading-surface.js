// Integration of reading-position sync with the mounted preview: geometry adapter, isolated-frame
// channel, scroll/gesture/visibility/pagehide wiring, the restoring overlay, the follow toggle, the
// last-document restore on boot, and the separate preview window. One call wires everything and one
// `dispose()` removes every listener, timer, control and channel it created.
import { createReadingGeometry } from './reading-geometry.js';
import { createFrameChannel } from './reading-frame.js';
import { createPreviewPopout, isPopoutWindow } from './popout.js';
import { pvPath } from './open-files.js';
import { openExternal } from '../terminal/links.js';

const ACTIVE_KEY = 'ws_pv_active';
const FOCUS_PEEK_THROTTLE_MS = 3000;
const NAV_KEYS = new Set(['PageUp', 'PageDown', 'Home', 'End', ' ', 'ArrowUp', 'ArrowDown']);
const SVG_NS = 'http://www.w3.org/2000/svg';
const DOCK_ICON_PATH = 'M9.5 2H3.5A1.5 1.5 0 0 0 2 3.5v9A1.5 1.5 0 0 0 3.5 14H12a1.5 1.5 0 0 0 1.5-1.5V8M14 2L7.5 8.5M7.5 4.5v4h4';
const HOLD_STYLE = Object.freeze([
  ['position', 'absolute'], ['inset', '0'], ['z-index', '5'], ['display', 'flex'], ['flex-direction', 'column'],
  ['align-items', 'center'], ['justify-content', 'center'], ['gap', '8px'], ['background', 'var(--surface)'],
]);

const copy = Object.freeze({
  restoring: '正在恢复阅读位置…',
  startHere: '从当前位置开始',
  followOn: '跟读：开',
  followOff: '跟读：关',
  followTitle: '打开的文件与跟读',
  filesShow: '▤',
  filesShowTitle: '展开文件栏',
  popOut: '⧉',
  popOutTitle: '在独立窗口中打开（可拖动到其他显示器）',
  dock: '移回主窗口',
  dockTitle: '移回主窗口',
});

function makeDockIcon(doc) {
  const mk = (tag) => (typeof doc.createElementNS === 'function' ? doc.createElementNS(SVG_NS, tag) : doc.createElement(tag));
  const svg = mk('svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('width', '16');
  svg.setAttribute('height', '16');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.5');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  const path = mk('path');
  path.setAttribute('d', DOCK_ICON_PATH);
  svg.appendChild(path);
  return svg;
}

function readItem(storage, key) {
  try { return storage?.getItem(key) ?? null; } catch { return null; }
}

/**
 * Wire reading sync to a mounted files-preview view. Returns `{ dispose, popOut, pullBack,
 * restoreLast, popout, frame }`; `restoreLast()` runs the boot sequence once (popout hand-off in a
 * popout window; otherwise "is the preview already popped out?" and then the last document).
 */
export function wireReadingSurface({
  document: doc,
  window: win,
  view,
  readingSync,
  openFiles,
  followHost = null,
  isDetachedSurface = isPopoutWindow(win?.location),
  notify = null,
  timers = globalThis,
  now = () => Date.now(),
  channelFactory = undefined,
  dir = null,
  isPaneVisible = null,
  onPoppedChange = null,
  onExplainAsk = null,
  onReattach = null,
  onSessionsRefresh = null,
  onFrameSelection = null,
  onShowFiles = null,
} = {}) {
  if (!doc || !win || !view?.elements || !readingSync || !openFiles) {
    throw new TypeError('Expected document, window, a mounted preview view, reading sync and open files.');
  }
  const { previewRoot, previewHeader, previewBody, previewFrame } = view.elements;
  const offs = [];
  const controls = [];
  const local = win.localStorage ?? null;
  const session = win.sessionStorage ?? null;
  let rememberedActive = readItem(session, ACTIVE_KEY) ?? readItem(local, ACTIVE_KEY) ?? '';
  let holdNode = null;
  let lastPeekAt = 0;
  let lastFileKey = null;
  let disposed = false;
  let popout = null;

  function listen(target, type, handler, options) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, handler, options);
    offs.push(() => target.removeEventListener(type, handler, options));
  }

  function rememberActive(id) {
    rememberedActive = id || '';
    try {
      session?.setItem(ACTIVE_KEY, rememberedActive);
      if (!isDetachedSurface) local?.setItem(ACTIVE_KEY, rememberedActive);
    } catch { /* Private mode keeps the choice for this page only. */ }
  }

  function paneShown() {
    if (doc.visibilityState === 'hidden') return false;
    if (popout?.popped || popout?.retired) return false;
    if (typeof isPaneVisible === 'function') return Boolean(isPaneVisible());
    return !previewRoot?.hidden && !previewRoot?.parentNode?.hidden;
  }

  const frame = createFrameChannel({
    getFrame: () => previewFrame,
    getDocumentRel: () => readingSync.state.rel,
    timers,
    now,
    onReady: () => { if (geometry.kind() === 'orig') readingSync.reveal(); },
    onPosition: (_pos, source) => {
      if (source === 'user' && geometry.kind() === 'orig' && paneShown()) readingSync.frameUserScroll();
    },
    onGesture: () => { if (geometry.kind() === 'orig' && paneShown()) readingSync.userGesture(); },
    onOpenLink: (rel, name) => { void view.openAndReloadDocument(rel, name); },
    onExternal: (url) => openExternal(url, { window: win, document: doc }),
    onSelection: (message) => onFrameSelection?.(message),
  });

  const geometry = createReadingGeometry({ document: doc, view, frame, isPaneVisible: paneShown });

  function setHold(on) {
    if (!on) {
      if (holdNode) previewBody?.style?.removeProperty?.('position');
      holdNode?.remove?.();
      holdNode = null;
      return;
    }
    if (holdNode || !previewBody) return;
    const node = doc.createElement('div');
    node.setAttribute('data-role', 'reading-hold');
    node.setAttribute('role', 'status');
    // A covering layer (CSSOM, no inline markup): the restoring view is read-only until placed.
    previewBody.style?.setProperty?.('position', 'relative');
    for (const [prop, value] of HOLD_STYLE) node.style?.setProperty?.(prop, value);
    const label = doc.createElement('div');
    label.className = 'ws-pane-meta';
    label.textContent = copy.restoring;
    const button = doc.createElement('button');
    button.className = 'ws-btn ctl-xs';
    button.setAttribute('type', 'button');
    button.textContent = copy.startHere;
    const takeOver = () => readingSync.takeOver();
    const block = (event) => event.preventDefault?.();
    button.addEventListener('click', takeOver);
    // The overlay is read-only: wheel and touch scrolling over it must not move the document.
    node.addEventListener('wheel', block, { passive: false });
    node.addEventListener('touchmove', block, { passive: false });
    node.appendChild(label);
    node.appendChild(button);
    previewBody.appendChild(node);
    holdNode = node;
  }

  const detachSurface = readingSync.attachSurface({
    ...geometry,
    pageHidden: () => doc.visibilityState === 'hidden',
    busy: () => view.reloading === true,
    setHold,
  });

  const unobserve = readingSync.observe((state, change) => {
    if (change === 'open_list') return;
    if (change === 'close') rememberActive('');
    const key = state.rel ? `${state.id ?? ''}\u0000${state.rel}` : null;
    if (key === lastFileKey) return;
    lastFileKey = key;
    if (state.id) rememberActive(state.id);
    popout?.syncUrl();
  });

  function gesture(event) {
    const target = event?.target;
    if (target === previewRoot || target?.closest?.('.pv-body')) readingSync.userGesture();
  }

  listen(previewRoot, 'scroll', (event) => readingSync.onScroll(event.target), { capture: true, passive: true });
  for (const type of ['wheel', 'touchstart', 'pointerdown']) listen(previewRoot, type, gesture, { capture: true, passive: true });
  listen(previewRoot, 'keydown', (event) => { if (NAV_KEYS.has(event.key)) gesture(event); }, true);
  listen(win, 'message', (event) => frame.handleMessage(event));

  function reveal(sync) {
    if (!paneShown()) return;
    readingSync.reveal(sync);
    void view.checkPreviewUpdate?.();
  }

  listen(doc, 'visibilitychange', () => {
    if (doc.visibilityState === 'hidden') void readingSync.flush();
    else reveal(true);
  });
  listen(win, 'pageshow', () => reveal(true));
  listen(win, 'focus', () => {
    // Focus arrives in bursts; throttle here so a following visibilitychange is never swallowed.
    const at = now();
    if (at - lastPeekAt < FOCUS_PEEK_THROTTLE_MS) return;
    lastPeekAt = at;
    void readingSync.syncNewer(false, true);
  });
  listen(win, 'pagehide', () => {
    const nav = win.navigator;
    readingSync.beacon(typeof nav?.sendBeacon === 'function' ? (url, blob) => nav.sendBeacon(url, blob) : null);
  });

  function activeItem() {
    const item = rememberedActive ? openFiles.state.list.find(({ id }) => id === rememberedActive) : null;
    return item ? { rel: pvPath(item.rel), name: item.name } : null;
  }

  /** Legacy rpRestoreLast: reopen this window's last choice, else the newest shared item, else the pointer. */
  async function restoreLastDocument() {
    const intent = readingSync.intent;
    if (readingSync.state.rel || isDetachedSurface) return;
    const refreshed = await openFiles.refresh();
    const superseded = () => disposed || intent !== readingSync.intent || readingSync.state.rel || popout?.popped;
    if (superseded()) return;
    const list = openFiles.state.list;
    const remembered = rememberedActive ? list.find(({ id }) => id === rememberedActive) : null;
    if (remembered) {
      await view.openAndReloadDocument(pvPath(remembered.rel), remembered.name);
      return;
    }
    // A device that never chose follows the newest shared item; one that closed everything stays empty.
    const chosen = readItem(session, ACTIVE_KEY) !== null || readItem(local, ACTIVE_KEY) !== null;
    if (!refreshed || chosen) return;
    if (list.length) {
      const latest = list.find(({ id }) => id === openFiles.state.lastActiveId)
        || [...list].sort((a, b) => ((b.updated_at ?? 0) - (a.updated_at ?? 0)) || ((b.ord ?? 0) - (a.ord ?? 0)))[0];
      await view.openAndReloadDocument(pvPath(latest.rel), latest.name);
      return;
    }
    const last = await readingSync.last();
    if (superseded() || typeof last?.rel !== 'string' || !last.rel) return;
    await view.openAndReloadDocument(pvPath(last.rel), last.name || pvPath(last.rel));
  }

  popout = createPreviewPopout({
    window: win,
    document: doc,
    ...(channelFactory !== undefined ? { channelFactory } : {}),
    isPopout: isDetachedSurface,
    timers,
    now,
    reading: {
      current: () => (readingSync.state.rel ? { rel: readingSync.state.rel, name: readingSync.state.name } : null),
      snapshot: () => readingSync.snapshot(),
      flush: () => readingSync.flush(),
      open: (rel, name, opts) => view.openAndReloadDocument(rel, name, opts),
      close: (keepPointer) => view.closeDocument({ keepPointer }),
      restoreLast: () => restoreLastDocument(),
      activeItem,
    },
    dir,
    stubHost: previewBody,
    onPoppedChange: (popped) => {
      if (!popped) reveal(true);
      onPoppedChange?.(popped);
    },
    onExplainAsk,
    onReattach,
    onSessionsRefresh,
    notify,
  });

  if (popout.isPopout && view.onDirectoryChange) offs.push(view.onDirectoryChange(popout.syncUrl));

  view.setOpenInterceptor((rel, name, opts) => {
    if (!popout.popped) return false;
    return popout.openInPopout(rel, name, { cloud: Boolean(opts?.cloud) });
  });

  function addControl(label, title, action, onClick, {
    host = previewHeader, prepend = false, before = null, icon = null, id = '', className = 'ws-btn ctl-xs',
  } = {}) {
    if (!host) return null;
    const button = doc.createElement('button');
    button.className = className;
    if (id && !doc.getElementById?.(id)) button.setAttribute('id', id);
    button.setAttribute('type', 'button');
    button.setAttribute('data-action', action);
    button.setAttribute('title', title);
    button.setAttribute('aria-label', title);
    if (icon) button.appendChild(icon);
    else if (label !== undefined && label !== null) button.textContent = label;
    button.addEventListener('click', onClick);
    if (prepend && host.firstChild && typeof host.insertBefore === 'function') host.insertBefore(button, host.firstChild);
    else if (before && before.parentNode === host && typeof host.insertBefore === 'function') host.insertBefore(button, before);
    else host.appendChild(button);
    controls.push(() => {
      button.removeEventListener('click', onClick);
      button.remove?.();
    });
    return button;
  }

  const pvFollowHost = doc.getElementById?.('pvstrip-follow-host') ?? null;
  const pvMenu = doc.getElementById?.('pvmenu') ?? null;
  const pvMenuFiles = doc.getElementById?.('pvmenufiles') ?? null;
  const resolvedFollowHost = followHost ?? pvFollowHost ?? (pvMenu && pvMenuFiles ? pvMenu : previewHeader);
  const followInMenu = resolvedFollowHost !== previewHeader;
  const followBtn = addControl('', copy.followTitle, 'preview-follow', () => {
    readingSync.setFollowEnabled(!readingSync.followEnabled);
    paintFollow();
  }, {
    host: resolvedFollowHost,
    prepend: followInMenu,
    id: 'pvfollow',
    className: followInMenu ? 'ws-btn ctl-sm pv-follow-btn' : 'ws-btn ctl-xs pv-follow-btn',
  });
  function paintFollow() {
    if (!followBtn) return;
    followBtn.textContent = readingSync.followEnabled ? copy.followOn : copy.followOff;
    followBtn.setAttribute('aria-pressed', String(readingSync.followEnabled));
    followBtn.classList?.toggle?.('is-active', Boolean(readingSync.followEnabled));
  }
  paintFollow();
  if (popout.isPopout && typeof onShowFiles === 'function' && !doc.getElementById?.('filesshow')) {
    addControl(copy.filesShow, copy.filesShowTitle, 'pop-files-show', () => onShowFiles(), {
      prepend: true,
      id: 'filesshow',
      className: 'ws-btn ctl-sm ws-icon-btn',
    });
  }
  const hideBtn = view.elements.hidePreviewBtn ?? doc.getElementById?.('pvhide') ?? null;
  if (popout.isPopout) {
    addControl('', copy.dockTitle, 'preview-dock', () => { void popout.retire(); }, {
      id: 'pvdock',
      before: hideBtn,
      icon: makeDockIcon(doc),
      className: 'ws-btn ctl-sm ws-icon-btn',
    });
  } else if (popout.available) {
    addControl(copy.popOut, copy.popOutTitle, 'preview-pop', () => { void popout.popOut(); }, {
      id: 'pvpop',
      before: hideBtn,
      className: 'ws-btn ctl-sm ws-icon-btn',
    });
  }

  let booted = null;
  function restoreLast() {
    if (disposed) return Promise.resolve();
    if (!booted) {
      if (isDetachedSurface) void openFiles.refresh();
      booted = popout.boot();
    }
    return booted;
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    for (const off of offs.splice(0)) off();
    for (const remove of controls.splice(0)) remove();
    view.setOpenInterceptor(null);
    unobserve();
    detachSurface();
    setHold(false);
    frame.dispose();
    popout.dispose();
  }

  return {
    dispose,
    popOut: () => popout.popOut(),
    pullBack: () => popout.pull(),
    restoreLast,
    get popout() { return popout; },
    get frame() { return frame; },
  };
}
