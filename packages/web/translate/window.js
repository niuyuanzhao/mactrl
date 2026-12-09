// Sliding translation window: translate only near what is being read. The window is an index
// neighbourhood around the unit under the 35% anchor line (not a pixel margin, so it does not
// depend on rendered heights): +-15 paragraphs for text, +-2 pages for PDF. Each pass computes the
// whole wanted set and the difference to drop, so scrolling away removes queued work.
import { unitAtAnchor } from './anchor.js';

/** Window radius per source family. */
export const WINDOW_RADIUS = Object.freeze({ text: 15, pdf: 2 });
/** Scroll throttle: recompute at most once per 150 ms. */
export const WINDOW_DELAY_MS = 150;

/** Index (u.idx) of the unit nearest the anchor line of `flow` (asset bands skipped), or -1. */
export function anchorUnitIndex(units, flow) {
  return unitAtAnchor(units, flow, { skipAssets: true })?.u.idx ?? -1;
}

/**
 * Plan one window pass around units[anchor]. Returns {want, drop, figs}: units with a cache key
 * inside the radius that are not queued yet, queued units outside it that have no translation yet,
 * and figure units inside the radius (load-only, never unloaded).
 */
export function planWindow(units, anchor, { pdf = false } = {}) {
  const want = [];
  const drop = [];
  const figs = [];
  const center = units[anchor];
  if (!center) return { want, drop, figs };
  const radius = pdf ? WINDOW_RADIUS.pdf : WINDOW_RADIUS.text;
  for (const u of units) {
    const d = pdf ? Math.abs(u.page - center.page) : Math.abs(u.idx - anchor);
    if (u.kind === 'fig' && Math.abs(u.idx - anchor) <= radius) figs.push(u);
    if (!u.ckey) continue;
    if (d <= radius) { if (!u.enqueued) want.push(u); } else if (u.enqueued && !u.zh && !u.hit) drop.push(u);
  }
  return { want, drop, figs };
}

/** Throttle: schedule() runs `run` once, `delayMs` after the first call of a burst. */
export function createWindowThrottle({ run, setTimer, clearTimer, delayMs = WINDOW_DELAY_MS }) {
  let timer = null;
  return {
    schedule() {
      if (timer !== null) return;
      timer = setTimer(() => { timer = null; run(); }, delayMs);
    },
    cancel() {
      if (timer !== null) clearTimer(timer);
      timer = null;
    },
    get pending() { return timer !== null; },
  };
}
