// Terminal viewport stability guards from legacy app.js:
// 1. healSplitBase: works around xterm.js 6.0.0 reflow split-brain (viewportY !== baseY with
//    scrollback:0) by trying scrollToBottom() first and falling back to a rows+1/rows bounce.
// 2. createSizeFlipGuard: stops rapid alternating resize oscillation (A <-> B four times within
//    3 s) by latching on the smaller area until an explicit window resize or refit resets it.
// 3. attachVisualViewport: mirrors window.visualViewport into --vtop/--vvh/--kb CSS variables so
//    iOS soft keyboards shrink the layout instead of covering the terminal and key bar.

const FLIP_COUNT = 4;
const FLIP_WINDOW_MS = 3000;
const KB_UP_PX = 100;
const DOC_SCROLL_SETTLE_MS = 300;
const FOCUSOUT_SETTLE_MS = 120;

/**
 * Repair xterm's viewportY !== baseY split-brain on scrollback:0 terminals.
 * Returns 'ok' when consistent, 'scrolled' if scrollToBottom fixed it, 'bounced' if a rows+1/rows
 * resize ran, or 'noop' when term is absent or resize threw.
 */
export function healSplitBase(term, sendSize = null) {
  if (!term?.buffer?.active) return 'noop';
  const active = () => term.buffer.active;
  if (active().viewportY === active().baseY) return 'ok';
  try { term.scrollToBottom?.(); } catch { /* Ignore inconsistent buffer error. */ }
  if (active().viewportY === active().baseY) return 'scrolled';
  const { cols, rows } = term;
  if (!Number.isSafeInteger(cols) || !Number.isSafeInteger(rows) || cols < 1 || rows < 1) return 'noop';
  try {
    term.resize(cols, rows + 1);
    sendSize?.(rows + 1, cols);
    term.resize(cols, rows);
    sendSize?.(rows, cols);
    return 'bounced';
  } catch {
    return 'noop';
  }
}

/**
 * Fuse against oscillating terminal resize loops (e.g. classic scrollbar appearing/disappearing).
 * `shouldBlock(cur, next)` returns true when an alternating A<->B sequence has reached FLIP_COUNT
 * inside FLIP_WINDOW_MS and `next` is larger (keeping the smaller size latched until `reset()`).
 */
export function createSizeFlipGuard({ now = () => Date.now() } = {}) {
  let changes = [];
  let hold = false;

  const area = (dims) => dims.split('x').reduce((acc, n) => acc * Number(n), 1);

  function shouldBlock(cur, next) {
    if (hold) return true;
    const t = now();
    changes = changes.filter((c) => t - c.t < FLIP_WINDOW_MS);
    changes.push({ from: cur, to: next, t });
    if (changes.length < FLIP_COUNT) return false;
    const recent = changes.slice(-FLIP_COUNT);
    const a = recent[0].from;
    const b = recent[0].to;
    const flapping = recent.every((c, i) => (i % 2 === 0 ? c.from === a && c.to === b : c.from === b && c.to === a));
    if (!flapping) return false;
    hold = true;
    return area(next) > area(cur);
  }

  function reset() {
    hold = false;
    changes = [];
  }

  return {
    get held() { return hold; },
    shouldBlock,
    reset,
  };
}

/**
 * Mirror `window.visualViewport` into `--vtop`, `--vvh`, and `--kb` CSS variables so iOS soft
 * keyboards shrink the layout instead of covering the terminal and key bar. Resets the size-flip
 * guard whenever the keyboard crosses KB_UP_PX, settles stray document scroll offsets, and triggers
 * `onViewportChange` (debounced resize to tmux). Returns a disposer.
 */
export function attachVisualViewport({
  window: win,
  document: doc,
  onKeyboardToggle = null,
  onViewportChange = null,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
} = {}) {
  const vv = win?.visualViewport;
  const rootStyle = doc?.documentElement?.style;
  if (!vv || !rootStyle || typeof rootStyle.setProperty !== 'function') return () => {};
  let kbUp = false;
  let lastVtop = '';
  let lastVvh = '';
  let lastKb = '';
  let settleTimer = null;
  let focusTimer = null;
  const offs = [];
  const on = (target, type, fn, opts) => {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, fn, opts);
    offs.push(() => target.removeEventListener(type, fn, opts));
  };

  function apply() {
    const zoomed = (vv.scale || 1) > 1.05;
    const vtop = zoomed ? 0 : Math.max(0, Math.round(vv.offsetTop || 0));
    const vvh = (!zoomed && vv.height > 0) ? Math.round(vv.height) : 0;
    const kb = Math.max(0, Math.round((win.innerHeight || 0) - (vv.height || 0) - (vv.offsetTop || 0)));
    const vtopStr = `${vtop}px`;
    const vvhStr = vvh ? `${vvh}px` : '100%';
    const kbStr = `${kb}px`;
    if (vtopStr !== lastVtop) { lastVtop = vtopStr; rootStyle.setProperty('--vtop', vtopStr); }
    if (vvhStr !== lastVvh) { lastVvh = vvhStr; rootStyle.setProperty('--vvh', vvhStr); }
    if (kbStr !== lastKb) { lastKb = kbStr; rootStyle.setProperty('--kb', kbStr); }
    if ((kb > KB_UP_PX) !== kbUp) {
      kbUp = !kbUp;
      onKeyboardToggle?.(kbUp);
    }
    if (kb <= KB_UP_PX && (win.scrollX || win.scrollY)) {
      win.scrollTo?.(0, 0);
      if (settleTimer !== null) clearTimer(settleTimer);
      settleTimer = setTimer(() => {
        settleTimer = null;
        if (win.scrollX || win.scrollY) win.scrollTo?.(0, 0);
      }, DOC_SCROLL_SETTLE_MS);
    }
    onViewportChange?.({ kbUp, vtop, vvh, kb });
  }

  on(vv, 'resize', apply);
  on(vv, 'scroll', apply);
  on(win, 'scroll', () => {
    if (!kbUp && (win.scrollX || win.scrollY)) win.scrollTo?.(0, 0);
  }, { passive: true });
  on(doc, 'focusout', () => {
    if (focusTimer !== null) clearTimer(focusTimer);
    focusTimer = setTimer(() => { focusTimer = null; apply(); }, FOCUSOUT_SETTLE_MS);
  });
  apply();

  return () => {
    if (settleTimer !== null) clearTimer(settleTimer);
    if (focusTimer !== null) clearTimer(focusTimer);
    for (const off of offs.splice(0)) off();
  };
}
