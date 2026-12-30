// Pointer conveniences shared by the shell: vertical wheel scrolls horizontal bars (window strip,
// breadcrumbs, key bar) and a fast tooltip that replaces the slow native `title` popup for mouse
// and pen pointers.

import { reorderItem } from './layout-prefs.js';

const QUICK_TIP_DELAY_MS = 100;

/**
 * Wheel handler for horizontally scrollable bars. Trackpad horizontal gestures, Shift/Ctrl/Cmd
 * wheels and nested vertical scrollers are left alone; only an overflowing bar is taken over.
 */
export function createHorizontalBarWheel({ selector, getComputedStyle: computed = globalThis.getComputedStyle?.bind(globalThis) } = {}) {
  return (event) => {
    if (event.ctrlKey || event.shiftKey || event.metaKey) return false;
    if (Math.abs(event.deltaX || 0) >= Math.abs(event.deltaY || 0)) return false;
    let el = typeof event.target?.closest === 'function' ? event.target.closest(selector) : null;
    while (el && !(el.scrollWidth > el.clientWidth + 1)) {
      el = el.parentElement?.closest?.(selector) ?? el.parentNode?.closest?.(selector) ?? null;
    }
    if (!el) return false;
    for (let n = event.target; n && n !== el; n = n.parentElement ?? n.parentNode) {
      const cs = typeof computed === 'function' ? computed(n) : null;
      if (cs && (cs.overflowY === 'auto' || cs.overflowY === 'scroll') && n.scrollHeight > n.clientHeight + 1) return false;
    }
    const unit = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? el.clientWidth : 1;
    el.scrollLeft += event.deltaY * unit;
    event.preventDefault?.();
    return true;
  };
}

const _HOT_BAR_FREE_SUBTREE = '.xterm, .ws-math-layer, .pv-body, .cm-editor';

/** Attach the horizontal-bar wheel handler directly to matching bars (present and future) so document-level scroll stays passive. */
export function attachHorizontalBarWheel(doc, selector) {
  if (!doc || !selector) return () => {};
  const win = doc.defaultView;
  const handler = createHorizontalBarWheel({ selector, getComputedStyle: win?.getComputedStyle?.bind(win) });
  if (typeof doc.querySelectorAll !== 'function') {
    doc.addEventListener?.('wheel', handler, { passive: false });
    return () => doc.removeEventListener?.('wheel', handler);
  }
  const bound = new Set();
  const remove = (node) => { if (bound.delete(node)) node.removeEventListener?.('wheel', handler); };
  const bind = (node) => {
    if (!node || bound.has(node) || typeof node.addEventListener !== 'function') return;
    node.addEventListener('wheel', handler, { passive: false });
    bound.add(node);
  };
  const isElement = (node) => Boolean(node) && (node.nodeType == null || node.nodeType === 1);
  const hasChildElements = (node) => {
    if (typeof node.childElementCount === 'number') return node.childElementCount > 0;
    if (Array.isArray(node.children)) return node.children.length > 0;
    return typeof node.querySelectorAll === 'function';
  };
  const scan = (root, apply) => {
    if (!root) return;
    if (root?.matches?.(selector) || bound.has(root)) apply(root);
    for (const el of root?.querySelectorAll?.(selector) ?? []) apply(el);
  };
  const scanAdded = (node, skipSubtree) => {
    if (!isElement(node)) return;
    if (node.matches?.(selector)) bind(node);
    if (skipSubtree || !hasChildElements(node)) return;
    for (const el of node.querySelectorAll?.(selector) ?? []) bind(el);
  };
  scan(doc, bind);
  let observer = null;
  const ObserverCtor = win?.MutationObserver ?? globalThis.MutationObserver;
  if (typeof ObserverCtor === 'function' && (doc.body || doc.documentElement)) {
    observer = new ObserverCtor((records) => {
      let sawRemoval = false;
      for (const rec of records) {
        if (rec.removedNodes?.length && bound.size > 0) {
          sawRemoval = true;
          for (const node of rec.removedNodes) {
            if (!isElement(node)) continue;
            if (typeof node.isConnected !== 'boolean') scan(node, remove);
          }
        }
        if (rec.addedNodes?.length) {
          const skipSubtree = Boolean(rec.target?.closest?.(_HOT_BAR_FREE_SUBTREE));
          for (const node of rec.addedNodes) scanAdded(node, skipSubtree);
        }
      }
      if (sawRemoval && bound.size > 0) {
        for (const el of [...bound]) {
          if (el.isConnected === false) remove(el);
        }
      }
    });
    observer.observe(doc.body || doc.documentElement, { childList: true, subtree: true });
  }
  return () => {
    observer?.disconnect?.();
    for (const el of bound) remove(el);
  };
}

/**
 * Fast tooltip for every [title] element (mouse/pen only). The element's title is blanked while
 * hovered so neither it nor an ancestor raises the native popup, and restored on leave unless
 * code changed it meanwhile.
 */
export function attachQuickTooltips({ document: doc, window: win, delayMs = QUICK_TIP_DELAY_MS } = {}) {
  if (!doc?.body || typeof doc.addEventListener !== 'function') return () => {};
  let tip = null;
  let timer = null;
  let current = null;
  let saved = null;
  let px = 0;
  let py = 0;
  const hide = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
    if (current && saved !== null && current.getAttribute('title') === '') current.setAttribute('title', saved);
    saved = null;
    current = null;
    if (tip) tip.hidden = true;
  };
  const show = (text) => {
    if (!tip) {
      tip = doc.createElement('div');
      tip.setAttribute('id', 'ws-quick-tip');
      tip.className = 'ws-quick-tip';
      tip.hidden = true;
      doc.body.appendChild(tip);
    }
    tip.textContent = text;
    tip.hidden = false;
    const w = tip.offsetWidth || 0;
    const h = tip.offsetHeight || 0;
    const vw = win?.innerWidth ?? 1024;
    const vh = win?.innerHeight ?? 768;
    let x = px + 12;
    let y = py + 18;
    if (x + w > vw - 8) x = vw - w - 8;
    if (y + h > vh - 8) y = py - h - 10;
    tip.style.left = `${Math.max(8, x)}px`;
    tip.style.top = `${Math.max(8, y)}px`;
  };
  const onMove = (e) => { px = e.clientX; py = e.clientY; };
  const onOver = (e) => {
    if (e.pointerType === 'touch') return;
    px = e.clientX;
    py = e.clientY;
    const el = typeof e.target?.closest === 'function' ? e.target.closest('[title]') : null;
    if (el === current) return;
    hide();
    if (!el || el.tagName === 'IFRAME') return;
    const text = el.getAttribute('title');
    if (!text) return;
    current = el;
    saved = text;
    el.setAttribute('title', '');
    timer = setTimeout(() => {
      timer = null;
      if (current === el && el.isConnected) show(text);
    }, delayMs);
  };
  const onOut = (e) => {
    if (current && !current.contains(e.relatedTarget)) hide();
  };
  const listeners = [[doc, 'pointermove', onMove, { passive: true }], [doc, 'pointerover', onOver],
    [doc, 'pointerout', onOut], [doc, 'pointerdown', hide, true], [doc, 'scroll', hide, true],
    [win, 'blur', hide], [win, 'pagehide', hide]];
  for (const [target, type, handler, options] of listeners) target?.addEventListener?.(type, handler, options);
  return () => {
    hide();
    for (const [target, type, handler, options] of listeners) target?.removeEventListener?.(type, handler, options);
    tip?.remove?.();
  };
}

/**
 * Bind pointer and arrow-key reordering. items is a list (or getter) of ordered row nodes;
 * focusKey(row) identifies rebuilt rows. Preview/commit get (order, {from,to,key,delta,input});
 * cancel gets the original order. Render live horizontal previews or vertical offsets in the
 * adapter; only commit persists the order. Vertical drags start after a small travel threshold.
 */
export function mountReorder({ axis = 'horizontal', container, items, handleSelector, onPreview, onCommit, onCancel, focusKey = (row) => row }) {
  const horizontal = axis === 'horizontal' || axis === 'x';
  const win = container.ownerDocument?.defaultView;
  const rows = () => Array.from(typeof items === 'function' ? items() : items ?? container.children);
  const coordinate = (event) => horizontal ? event.clientX : event.clientY;
  const midpoint = (row) => {
    const rect = row.getBoundingClientRect();
    return horizontal ? rect.left + rect.width / 2 : rect.top + rect.height / 2;
  };
  let drag = null;
  let disposed = false;

  function admit(event) {
    if (disposed || event.defaultPrevented) return null;
    const handle = event.target?.closest?.(handleSelector);
    if (!handle || handle.disabled || !container.contains(handle)) return null;
    const order = rows();
    const from = order.findIndex((row) => row.contains(handle));
    return from < 0 ? null : { order, from, to: from, handle, key: focusKey(order[from]), delta: 0 };
  }

  function refocus(key) {
    if (disposed) return;
    const row = rows().find((row) => Object.is(focusKey(row), key));
    if (row) {
      const handle = row.matches(handleSelector) ? row : row.querySelector(handleSelector);
      if (handle?.isConnected) handle.focus?.({ preventScroll: true });
    }
  }

  function start(event) {
    if (drag || (event.button ?? 0) !== 0 || event.isPrimary === false) return;
    const state = admit(event);
    const startAt = coordinate(event);
    if (!state || state.order.length < 2 || !Number.isFinite(startAt)) return;
    const row = state.order[state.from];
    drag = { ...state, pointerId: event.pointerId, startAt, center: midpoint(row), active: false,
      mids: horizontal ? null : state.order.filter((_, index) => index !== state.from).map(midpoint),
      restoreFocus: state.handle.contains(container.ownerDocument?.activeElement) };
    // The container survives live preview renders and retains capture while rows move.
    try { container.setPointerCapture?.(event.pointerId); } catch { /* Window listeners cover unavailable capture. */ }
    event.preventDefault();
  }

  function detail(state, input) {
    return { from: state.from, to: state.to, key: state.key, delta: state.delta, input };
  }

  function move(event) {
    if (!drag || drag.pointerId !== event.pointerId) return;
    const state = drag;
    const delta = coordinate(event) - state.startAt;
    if (!Number.isFinite(delta) || (!state.active && Math.abs(delta) < (horizontal ? 1 : 4))) return;
    // Keep vertical geometry independent of caller-applied transforms. Live horizontal
    // projections can move and resize, so measure their current sibling midpoints.
    let index;
    if (horizontal) {
      const current = rows();
      const at = current.findIndex((row) => Object.is(focusKey(row), state.key));
      if (at < 0) return;
      index = at;
      const x = coordinate(event);
      for (let i = 0; i < current.length; i++) {
        if (i === at) continue;
        const mid = midpoint(current[i]);
        if (i > at && x > mid) index = i;
        if (i < at && x < mid) { index = i; break; }
      }
    } else {
      const center = state.center + delta;
      index = state.mids.reduce((count, mid) => count + (center > mid ? 1 : 0), 0);
    }
    const changed = state.to !== index;
    state.active = true;
    state.to = index;
    state.delta = delta;
    if (!horizontal || changed) onPreview?.(reorderItem(state.order, state.from, state.to), detail(state, 'pointer'));
  }

  function finish(commit) {
    const state = drag;
    if (!state) return;
    drag = null;
    try { container.releasePointerCapture?.(state.pointerId); } catch { /* Capture was already lost. */ }
    if (state.active) {
      if (!commit) onCancel?.(state.order.slice(), detail(state, 'pointer'));
      else onCommit?.(reorderItem(state.order, state.from, state.to), detail(state, 'pointer'));
    }
    if (state.restoreFocus) refocus(state.key);
  }

  function up(event) {
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (coordinate(event) - drag.startAt !== drag.delta) move(event);
    finish(true);
  }
  const cancel = (event) => { if (drag && (event?.pointerId == null || event.pointerId === drag.pointerId)) finish(false); };
  function keydown(event) {
    if (drag && event.key === 'Escape') { event.preventDefault(); cancel(); return; }
    if (drag) return;
    const delta = event.key === (horizontal ? 'ArrowLeft' : 'ArrowUp') ? -1
      : event.key === (horizontal ? 'ArrowRight' : 'ArrowDown') ? 1 : 0;
    if (!delta) return;
    const state = admit(event);
    if (!state) return;
    event.preventDefault();
    state.to = state.from + delta;
    if (state.to < 0 || state.to >= state.order.length) return;
    onCommit?.(reorderItem(state.order, state.from, state.to), detail(state, 'keyboard'));
    refocus(state.key);
  }
  const surface = win ?? container;
  const listeners = [[container, 'pointerdown', start], [container, 'lostpointercapture', cancel],
    [container, 'keydown', keydown], [surface, 'pointermove', move], [surface, 'pointerup', up],
    [surface, 'pointercancel', cancel], [win, 'blur', cancel]];
  for (const [target, type, handler] of listeners) target?.addEventListener(type, handler);
  return {
    cancel,
    dispose() {
      if (disposed) return;
      disposed = true;
      for (const [target, type, handler] of listeners) target?.removeEventListener(type, handler);
      cancel();
    },
  };
}

/**
 * Bind a single-pointer drag session on a resize/splitter handle.
 * Tracks at most one primary pointer at a time, attaches temporary window
 * move/up/cancel + blur + handle lostpointercapture listeners with capture fallback,
 * clears drag state before releasing pointer capture (preventing synchronous
 * lostpointercapture double-fire), and routes cancel/lost/blur/programmatic cancel
 * to onCancel exactly once.
 */
export function bindPointerDragSession(handle, {
  window: win = handle?.ownerDocument?.defaultView ?? null,
  draggingClass = 'is-dragging',
  shouldStart,
  onStart,
  onMove,
  onCommit,
  onCancel,
} = {}) {
  if (!handle || typeof handle.addEventListener !== 'function') {
    return { isActive: () => false, cancel() {}, dispose() {} };
  }
  const surface = win ?? handle;
  let active = null;
  let disposed = false;

  function detachActive() {
    surface?.removeEventListener?.('pointermove', onPointerMove);
    surface?.removeEventListener?.('pointerup', onPointerUp);
    surface?.removeEventListener?.('pointercancel', onPointerCancel);
    handle.removeEventListener?.('lostpointercapture', onPointerCancel);
    win?.removeEventListener?.('blur', onWindowBlur);
  }

  function finish(commit, event) {
    const current = active;
    if (!current) return;
    active = null;
    detachActive();
    if (draggingClass) handle.classList?.remove?.(draggingClass);
    try { handle.releasePointerCapture?.(current.pointerId); } catch { /* Capture may already be released or unsupported. */ }
    if (commit) onCommit?.(event, current.state);
    else onCancel?.(current.state);
  }

  function onPointerDown(event) {
    if (disposed || active || event?.defaultPrevented) return;
    if (event.isPrimary === false) return;
    if (typeof event.button === 'number' && event.button !== 0) return;
    if (typeof shouldStart === 'function' && !shouldStart(event)) return;
    const state = typeof onStart === 'function' ? onStart(event) : {};
    if (state === false || state === null) return;
    event.preventDefault?.();
    active = { pointerId: event.pointerId, state };
    if (draggingClass) handle.classList?.add?.(draggingClass);
    surface?.addEventListener?.('pointermove', onPointerMove);
    surface?.addEventListener?.('pointerup', onPointerUp);
    surface?.addEventListener?.('pointercancel', onPointerCancel);
    handle.addEventListener?.('lostpointercapture', onPointerCancel);
    win?.addEventListener?.('blur', onWindowBlur);
    try { handle.setPointerCapture?.(event.pointerId); } catch { /* Window listeners cover unavailable capture. */ }
  }

  function onPointerMove(event) {
    if (!active || event?.pointerId !== active.pointerId) return;
    onMove?.(event, active.state);
  }

  function onPointerUp(event) {
    if (!active || event?.pointerId !== active.pointerId) return;
    finish(true, event);
  }

  function onPointerCancel(event) {
    if (!active) return;
    if (event?.pointerId != null && event.pointerId !== active.pointerId) return;
    finish(false, event);
  }

  function onWindowBlur() {
    if (!active) return;
    finish(false, null);
  }

  handle.addEventListener('pointerdown', onPointerDown);

  return {
    isActive: () => active !== null,
    cancel() {
      if (active) finish(false, null);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      handle.removeEventListener?.('pointerdown', onPointerDown);
      if (active) finish(false, null);
      else detachActive();
    },
  };
}

const EDGE_SWIPE_DIRECT_CONTROLS = 'input, textarea, select, label, summary, [contenteditable="true"], math-field, .sel-handle, .ws-gutter, .systermgrip';
const EDGE_SWIPE_COMPACT_CONTROLS = 'button, a, [role="button"], [role="tab"], [role="option"]';

/**
 * Prevent iOS Safari / standalone PWA native left/right edge-swipe back/forward navigation.
 * Preserves multi-touch gestures, direct form/drag controls, and compact edge buttons (<120 px wide).
 */
export function attachEdgeSwipeGuard({ window: win, edgePx = 20 } = {}) {
  if (!win || typeof win.addEventListener !== 'function') return () => {};
  const onTouchStart = (event) => {
    const touches = event?.touches;
    if (!touches || touches.length !== 1) return;
    const touch = touches[0];
    const x = touch?.clientX;
    const width = Number(win.innerWidth) || 0;
    if (!Number.isFinite(x) || (x >= edgePx && (width <= 0 || x <= width - edgePx))) return;
    const target = event.target;
    if (typeof target?.closest === 'function') {
      if (target.closest(EDGE_SWIPE_DIRECT_CONTROLS)) return;
      const compact = target.closest(EDGE_SWIPE_COMPACT_CONTROLS);
      if (compact) {
        const rectWidth = compact.getBoundingClientRect?.()?.width;
        if (!Number.isFinite(rectWidth) || rectWidth < 120) return;
      }
    }
    event.preventDefault?.();
  };
  win.addEventListener('touchstart', onTouchStart, { passive: false });
  return () => { win.removeEventListener?.('touchstart', onTouchStart, { passive: false }); };
}
