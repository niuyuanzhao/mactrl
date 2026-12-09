// Pointer conveniences shared by the shell: vertical wheel scrolls horizontal bars (window strip,
// breadcrumbs, key bar) and a fast tooltip that replaces the slow native `title` popup for mouse
// and pen pointers.

const QUICK_TIP_DELAY_MS = 100;

/**
 * Wheel handler for horizontally scrollable bars. Trackpad horizontal gestures, Shift/Ctrl/Cmd
 * wheels and nested vertical scrollers are left alone; only an overflowing bar is taken over.
 */
export function createHorizontalBarWheel({ selector, getComputedStyle: computed = globalThis.getComputedStyle } = {}) {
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

/** Delegate the horizontal-bar wheel to current and future matching bars. */
export function attachHorizontalBarWheel(doc, selector) {
  const handler = createHorizontalBarWheel({ selector, getComputedStyle: doc?.defaultView?.getComputedStyle?.bind(doc.defaultView) });
  doc?.addEventListener?.('wheel', handler, { passive: false });
  return () => doc?.removeEventListener?.('wheel', handler);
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
  const restore = () => {
    if (current && saved !== null && current.getAttribute('title') === '') current.setAttribute('title', saved);
    saved = null;
  };
  const hide = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
    restore();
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
  const onScroll = () => {
    if (!current && timer === null && (!tip || tip.hidden)) return;
    hide();
  };
  doc.addEventListener('pointermove', onMove, { passive: true });
  doc.addEventListener('pointerover', onOver);
  doc.addEventListener('pointerout', onOut);
  doc.addEventListener('pointerdown', hide, true);
  doc.addEventListener('scroll', onScroll, true);
  win?.addEventListener?.('blur', hide);
  win?.addEventListener?.('pagehide', hide);
  return () => {
    hide();
    doc.removeEventListener('pointermove', onMove, { passive: true });
    doc.removeEventListener('pointerover', onOver);
    doc.removeEventListener('pointerout', onOut);
    doc.removeEventListener('pointerdown', hide, true);
    doc.removeEventListener('scroll', onScroll, true);
    win?.removeEventListener?.('blur', hide);
    win?.removeEventListener?.('pagehide', hide);
    tip?.remove?.();
  };
}
