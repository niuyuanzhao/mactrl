// Explainer scroll ownership state machine: the single writer of the stream's scrollTop.
// Two explicit modes: `following` (pinned to the bottom) and `reading` (the user scrolled up; never
// pulled back). Only an upward user intent (wheel up, touch pull-down, scrolling up by more than
// upwardDragPx) enters `reading`; scrolling back within stickyThresholdPx of the bottom or the
// jump button returns to `following`. Geometry growth while following re-pins to the bottom and
// records the programmatic position so the resulting scroll event is not mistaken for the user.
// beforeHide() freezes {mode, anchor} before the panel is hidden; afterShow() restores it two frames
// later. prependKeepingAnchor() compensates history prepends by the first visible turn's shift.

function nonNegative(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function anchorsFromDom(flow, inner) {
  if (!flow || !inner || typeof inner.querySelectorAll !== 'function') return [];
  const flowTop = flow.getBoundingClientRect?.().top ?? 0;
  const out = [];
  for (const node of inner.querySelectorAll('[data-ev-id],[data-turn-id]')) {
    const id = node.dataset?.turnId || node.dataset?.evId;
    if (!id || typeof node.getBoundingClientRect !== 'function') continue;
    const rect = node.getBoundingClientRect();
    out.push({ id, top: rect.top - flowTop, bottom: rect.bottom - flowTop });
  }
  return out;
}

export function createExplainScroller({
  measureViewport = null,
  setScrollTop = null,
  measureAnchors = null,
  onUiChange = null,
  requestFrame = (fn) => setTimeout(fn, 0),
  stickyThresholdPx = 72,
  upwardDragPx = 24,
  jumpDistancePx = 48,
} = {}) {
  if ((measureViewport !== null && typeof measureViewport !== 'function') ||
      (setScrollTop !== null && typeof setScrollTop !== 'function')) {
    throw new TypeError('Expected measureViewport and setScrollTop callbacks.');
  }
  if (!nonNegative(stickyThresholdPx) || !nonNegative(upwardDragPx) || !nonNegative(jumpDistancePx)) {
    throw new TypeError('Expected nonnegative scroll thresholds.');
  }

  let measure = measureViewport;
  let write = setScrollTop;
  let anchorsOf = measureAnchors;
  let notifyUi = onUiChange;
  let mode = 'following';
  let ignoreScrollToTop = null;
  let lastScrollTop = 0;
  let hasUnreadBelow = false;
  let savedBeforeHide = null;
  let suppressSave = false;
  let destroyed = false;
  let touchY = null;
  let detachDom = null;

  function viewport() {
    const metrics = typeof measure === 'function' ? measure() : null;
    if (!metrics || !nonNegative(metrics.scrollTop) || !nonNegative(metrics.clientHeight) ||
        !nonNegative(metrics.scrollHeight)) {
      return null;
    }
    return metrics;
  }

  function distanceFromBottom(metrics = viewport()) {
    if (!metrics) return 0;
    return Math.max(0, metrics.scrollHeight - metrics.scrollTop - metrics.clientHeight);
  }

  function updateUi() {
    const showJump = mode === 'reading' && distanceFromBottom() > jumpDistancePx;
    notifyUi?.({ mode, showJump, hasNew: showJump && hasUnreadBelow });
  }

  function writeScrollTop(top) {
    const metrics = viewport();
    if (!metrics || typeof write !== 'function') return null;
    const maxTop = Math.max(0, metrics.scrollHeight - metrics.clientHeight);
    const clamped = Math.max(0, Math.min(top, maxTop));
    ignoreScrollToTop = clamped;
    write(clamped);
    lastScrollTop = clamped;
    updateUi();
    return clamped;
  }

  function visible(metrics = viewport()) {
    return Boolean(metrics) && metrics.clientHeight > 0;
  }

  function scrollToBottom() {
    mode = 'following';
    hasUnreadBelow = false;
    const metrics = viewport();
    if (visible(metrics)) return writeScrollTop(metrics.scrollHeight);
    updateUi();
    return null;
  }

  function followIfPinned() {
    const metrics = viewport();
    if (mode === 'following' && visible(metrics)) return writeScrollTop(metrics.scrollHeight);
    return null;
  }

  function noteNewContent() {
    if (mode === 'following') return followIfPinned();
    hasUnreadBelow = true;
    updateUi();
    return null;
  }

  // intent: 'bottom' | 'top' | 'keep' (with the pre-render scrollTop) | undefined (follow if pinned).
  function commitAfterRender(intent, top) {
    if (intent === 'bottom') return scrollToBottom();
    if (intent === 'top') {
      mode = 'reading';
      return writeScrollTop(0);
    }
    if (intent === 'keep' && mode !== 'following') {
      return writeScrollTop(nonNegative(top) ? top : (viewport()?.scrollTop ?? 0));
    }
    const pinned = followIfPinned();
    if (pinned === null) updateUi();
    return pinned;
  }

  function onGeometryChange() {
    if (destroyed || suppressSave || !visible()) return null;
    const pinned = followIfPinned();
    if (pinned === null) updateUi();
    return pinned;
  }

  function onUserScroll() {
    const metrics = viewport();
    if (destroyed || suppressSave || !visible(metrics)) return mode;
    const current = metrics.scrollTop;
    if (ignoreScrollToTop !== null && Math.abs(current - ignoreScrollToTop) <= 3) {
      ignoreScrollToTop = null;
      lastScrollTop = current;
      updateUi();
      return mode;
    }
    ignoreScrollToTop = null;
    if (current < lastScrollTop - upwardDragPx) {
      mode = 'reading';
    } else if (current >= lastScrollTop && distanceFromBottom(metrics) <= stickyThresholdPx) {
      mode = 'following';
      hasUnreadBelow = false;
    }
    lastScrollTop = current;
    updateUi();
    return mode;
  }

  function onWheel(deltaY) {
    if (typeof deltaY === 'number' && deltaY < 0) {
      mode = 'reading';
      updateUi();
    }
    return mode;
  }

  function onTouchStart(clientY) {
    touchY = typeof clientY === 'number' ? clientY : null;
  }

  function onTouchMove(clientY) {
    if (touchY !== null && typeof clientY === 'number' && clientY - touchY > 8) {
      mode = 'reading';
      updateUi();
    }
    return mode;
  }

  function anchors() {
    return typeof anchorsOf === 'function' ? (anchorsOf() ?? []) : [];
  }

  function firstVisibleAnchor() {
    const metrics = viewport();
    if (!metrics) return null;
    for (const anchor of anchors()) {
      if (anchor && anchor.id && anchor.bottom > 4) {
        return { id: anchor.id, docTop: anchor.top + metrics.scrollTop, offset: anchor.top };
      }
    }
    return null;
  }

  function findAnchor(id) {
    if (!id) return null;
    return anchors().find((anchor) => anchor && anchor.id === id) ?? null;
  }

  function beforeHide() {
    const metrics = viewport();
    if (!metrics || suppressSave) return savedBeforeHide;
    const anchor = metrics.clientHeight > 0 ? firstVisibleAnchor() : null;
    savedBeforeHide = Object.freeze({
      mode,
      scrollTop: metrics.scrollTop,
      anchorId: anchor ? anchor.id : null,
      anchorOffset: anchor ? anchor.offset : 0,
    });
    suppressSave = true;
    return savedBeforeHide;
  }

  function afterShow(snapshot = savedBeforeHide) {
    const snap = snapshot;
    const restore = () => {
      if (destroyed || !visible()) return;
      suppressSave = false;
      if (!snap || snap.mode === 'following') {
        scrollToBottom();
        return;
      }
      mode = 'reading';
      const anchor = findAnchor(snap.anchorId);
      const metrics = viewport();
      if (anchor && metrics) writeScrollTop(metrics.scrollTop + anchor.top - snap.anchorOffset);
      else writeScrollTop(snap.scrollTop || 0);
    };
    requestFrame(() => requestFrame(restore));
  }

  function prependKeepingAnchor(insertFn) {
    if (typeof insertFn !== 'function') throw new TypeError('Expected an insert callback.');
    const prevMode = mode;
    const before = viewport();
    const anchor = firstVisibleAnchor();
    insertFn();
    const after = viewport();
    if (after) {
      const moved = anchor ? findAnchor(anchor.id) : null;
      if (moved) {
        const shift = moved.top + after.scrollTop - anchor.docTop;
        if (shift !== 0) writeScrollTop(after.scrollTop + shift);
      } else if (before) {
        writeScrollTop(before.scrollTop + Math.max(0, after.scrollHeight - before.scrollHeight));
      }
    }
    mode = prevMode;
    updateUi();
  }

  // Bind wheel/touch/scroll/jump-button listeners and ResizeObserver to real elements; missing
  // measurement callbacks default to the flow element.
  function attach({ flow, inner = null, jumpButton = null, ResizeObserver: RO = globalThis.ResizeObserver ?? null, onUi = null } = {}) {
    if (!flow || typeof flow.addEventListener !== 'function') throw new TypeError('Expected a flow element.');
    detachDom?.();
    if (typeof measure !== 'function') {
      measure = () => ({ scrollTop: flow.scrollTop || 0, clientHeight: flow.clientHeight || 0, scrollHeight: flow.scrollHeight || 0 });
    }
    if (typeof write !== 'function') write = (top) => { flow.scrollTop = top; };
    if (typeof anchorsOf !== 'function') anchorsOf = () => anchorsFromDom(flow, inner);
    if (typeof onUi === 'function') notifyUi = onUi;
    const handlers = [
      [flow, 'wheel', (event) => onWheel(event?.deltaY)],
      [flow, 'touchstart', (event) => onTouchStart(event?.touches?.[0]?.clientY)],
      [flow, 'touchmove', (event) => onTouchMove(event?.touches?.[0]?.clientY)],
      [flow, 'scroll', () => onUserScroll()],
    ];
    if (jumpButton) handlers.push([jumpButton, 'click', () => scrollToBottom()]);
    for (const [target, type, fn] of handlers) target.addEventListener(type, fn, { passive: true });
    const observer = typeof RO === 'function' ? new RO(() => onGeometryChange()) : null;
    if (observer) {
      if (inner) observer.observe(inner);
      observer.observe(flow);
    }
    detachDom = () => {
      for (const [target, type, fn] of handlers) target.removeEventListener(type, fn, { passive: true });
      observer?.disconnect?.();
      detachDom = null;
    };
    return detachDom;
  }

  function destroy() {
    destroyed = true;
    detachDom?.();
  }

  return {
    get state() {
      return Object.freeze({
        mode, sticky: mode === 'following', userDetached: mode === 'reading', hasUnreadBelow,
        suppressSave, savedBeforeHide, stickyThresholdPx,
      });
    },
    get mode() { return mode; },
    scrollToBottom,
    noteNewContent,
    commitAfterRender,
    onGeometryChange,
    onUserScroll,
    onWheel,
    onTouchStart,
    onTouchMove,
    beforeHide,
    afterShow,
    prependKeepingAnchor,
    attach,
    destroy,
  };
}
