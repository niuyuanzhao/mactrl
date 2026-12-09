// Exact XObject figure boxes (POST /api/figbox) and caption/sublabel growth over the PDF text
// layer. Exact rectangles from PDF Form XObjects replace overlapping heuristic asset bands while
// leaving non-overlapping bands (tables, equations, TikZ drawings) intact.

const GROW_UP = 0.4;
const GROW_MAX = 3.0;
const GROW_GAP = 1.2;
const GROW_X = 0.5;
const FIGBOX_PATH = '/api/figbox';
const FIGBOX_TIMEOUT_MS = 45000;

/** Whether two percentage-based page boxes overlap vertically. */
export function overlapsY(box, unit) {
  const a0 = box.top;
  const a1 = box.top + box.height;
  const b0 = unit.top;
  const b1 = unit.top + unit.height;
  return Math.min(a1, b1) - Math.max(a0, b0) > 0;
}

/**
 * Grow a PDF XObject box downward over smaller-than-body sublabels (stopping at body-sized
 * captions or wide gaps), upward within a 0.4% cap without touching the line above, and
 * horizontally by 0.5% for rotated axis labels. Pure given `tcByPage` (Map<page, {tc, W, H}>).
 */
export function growExact(box, page, tcByPage) {
  const pageNo = box?.page ?? page;
  const e = tcByPage && tcByPage.get(pageNo);
  if (!e || !e.tc || !e.H) return box;
  const H = e.H;
  const Wp = e.W || 612;
  const items = (e.tc.items ?? [])
    .filter((i) => typeof i.str === 'string' && i.str.trim())
    .map((i) => {
      const h = i.height || Math.abs(i.transform[3]);
      return {
        top: ((H - i.transform[5] - h) / H) * 100,
        bot: ((H - i.transform[5]) / H) * 100,
        h,
        x0: (i.transform[4] / Wp) * 100,
        x1: ((i.transform[4] + (i.width || 0)) / Wp) * 100,
        letters: (i.str.match(/[\p{L}\p{M}]/gu) || []).length,
      };
    });
  const body = items.filter((i) => i.letters >= 3).map((i) => i.h).sort((a, b) => a - b);
  const med = body.length ? body[body.length >> 1] : 0;
  let bot = box.top + box.height;
  if (med > 0) {
    const limit = bot + GROW_MAX;
    for (;;) {
      const next = items
        .filter((i) => i.top >= bot - 0.05 && i.top < limit)
        .sort((a, b) => a.top - b.top)[0];
      if (!next || next.top - bot > GROW_GAP) break;
      if (next.h >= med * 0.8) break;
      bot = Math.min(limit, next.bot + Math.max(0.15, (next.h / H) * 100 * 0.35));
    }
  }
  const above = items
    .filter((i) => i.bot <= box.top + 0.05)
    .sort((a, b) => b.bot - a.bot)[0];
  const room = above ? Math.max(0, box.top - above.bot - 0.05) : GROW_UP;
  const top = Math.max(0, box.top - Math.min(GROW_UP, room));
  const l = Math.max(0, box.left - GROW_X);
  const r = Math.min(100, box.left + box.width + GROW_X);
  return {
    page: pageNo,
    left: l,
    width: r - l,
    top,
    height: Math.min(100 - top, bot - top),
  };
}

/**
 * Merge exact figure boxes into `units`: drop heuristic asset bands that overlap an exact box on
 * the same page, and insert exact asset units (`exact: true`, `figIdx`) right after each page unit.
 */
export function mergeExactBoxes(units, boxes, tcByPage = null) {
  if (!Array.isArray(units) || !Array.isArray(boxes) || !boxes.length) return units;
  const byPage = new Map();
  for (const b0 of boxes) {
    if (!b0 || typeof b0 !== 'object') continue;
    const b = growExact(b0, b0.page, tcByPage);
    if (!byPage.has(b.page)) byPage.set(b.page, []);
    byPage.get(b.page).push(b);
  }
  const out = [];
  for (const u of units) {
    if (u.kind === 'asset' && byPage.has(u.page) && byPage.get(u.page).some((b) => overlapsY(b, u))) continue;
    out.push(u);
    if (u.kind === 'page' && byPage.has(u.page)) {
      byPage.get(u.page).forEach((b, bi) => {
        out.push({
          page: u.page,
          kind: 'asset',
          exact: true,
          figIdx: bi,
          left: b.left,
          top: b.top,
          width: b.width,
          height: b.height,
        });
      });
    }
  }
  return out;
}

/**
 * Fetch exact PDF figure boxes from POST /api/figbox and splice them into `units`.
 * Returns {units, ok, count, why?}: on failure or empty boxes, returns the original `units`
 * intact so heuristic bands remain as the fallback.
 */
export async function applyExactBoxes({
  units,
  srcPath,
  api = null,
  fetch: fetchImpl = null,
  tcByPage = null,
  isCurrent = () => true,
  signal = undefined,
} = {}) {
  if (!Array.isArray(units) || !srcPath) return { units: units ?? [], ok: false, count: 0, why: 'no_path' };
  let data = null;
  try {
    if (api && typeof api.postJson === 'function') {
      const res = await api.postJson(FIGBOX_PATH, { path: srcPath }, { signal, timeoutMs: FIGBOX_TIMEOUT_MS });
      if (!res?.ok) return { units, ok: false, count: 0, why: res?.error || `http_${res?.status || 0}` };
      data = res.data;
    } else if (typeof fetchImpl === 'function') {
      const res = await fetchImpl(FIGBOX_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: srcPath }),
        signal,
      });
      if (!res?.ok) return { units, ok: false, count: 0, why: `http_${res?.status || 0}` };
      data = await res.json();
    } else {
      return { units, ok: false, count: 0, why: 'no_transport' };
    }
  } catch (err) {
    return { units, ok: false, count: 0, why: err?.name || 'network' };
  }
  if (!isCurrent()) return { units, ok: false, count: 0, why: 'stale' };
  if (!data || !data.ok || !Array.isArray(data.boxes) || !data.boxes.length) {
    return { units, ok: Boolean(data?.ok), count: 0, why: data?.why || 'empty' };
  }
  return { units: mergeExactBoxes(units, data.boxes, tcByPage), ok: true, count: data.boxes.length };
}
