// PDF text layer extraction for page translation. pdf.js `getTextContent()` items become: the page
// text sent to stage 1 (item order is content-stream order, i.e. reading order in two columns),
// the body tail used as previous-page context (footnotes filtered by font size), the line text used
// by the reference-section mask, and the figure/table bands ("asset" units) that the figure
// renderer crops later. Column layout is decided once per document by voting over sampled pages.

const MED = (a) => { const s = [...a].sort((x, y) => x - y); return s[Math.floor(s.length / 2)]; };

/** Normalized items {s,x,y,w,h} without blank runs and ICLR-style 3-digit line numbers in the margin. */
export function rawItems(textContent) {
  return (textContent?.items ?? [])
    .filter((i) => typeof i.str === 'string' && i.str.trim())
    .map((i) => ({ s: i.str, x: i.transform[4], y: i.transform[5], w: i.width, h: i.height || Math.abs(i.transform[3]) }))
    .filter((t) => !(/^\d{3}$/.test(t.s.trim()) && t.x < 90));
}

/**
 * Per-page gutter vote: scan candidate gutters between 35% and 65% of the width and score
 * min(left-only rows, right-only rows) - 0.5 * crossing rows. Returns {g, score} or null.
 */
export function detectColumns(raw, W) {
  if (raw.length < 25) return null;
  const byY = {};
  for (const i of raw) (byY[Math.round(i.y)] ||= []).push(i);
  const rows = Object.values(byY).map((a) => ({ x0: Math.min(...a.map((i) => i.x)), x1: Math.max(...a.map((i) => i.x + i.w)) }));
  if (rows.length < 20) return null;
  let best = null;
  for (let g = Math.floor(W * 0.35); g < Math.floor(W * 0.65); g += 4) {
    let L = 0;
    let R = 0;
    let X = 0;
    for (const r of rows) {
      if (r.x1 <= g) L++;
      else if (r.x0 >= g) R++;
      else X++;
    }
    const score = Math.min(L, R) - X * 0.5;
    if (!best || score > best.score) best = { g, L, R, X, score };
  }
  if (!best || best.score <= 0 || best.L < 8 || best.R < 8) return null;
  return { g: best.g, score: best.score };
}

/** Whole-document column decision: a majority of sampled pages agreeing within 12pt of the median. */
export function decideColumns(perPage) {
  const votes = perPage.filter(Boolean);
  if (votes.length < Math.max(2, Math.ceil(perPage.length * 0.5))) return null;
  const g = MED(votes.map((v) => v.g));
  const near = votes.filter((v) => Math.abs(v.g - g) <= 12);
  if (near.length < Math.max(2, Math.ceil(votes.length * 0.6))) return null;
  return { g };
}

function buildLines(items) {
  items.sort((a, b) => (Math.abs(a.y - b.y) > 2 ? b.y - a.y : a.x - b.x));
  const lines = [];
  let cur = null;
  for (const t of items) {
    if (cur && Math.abs(cur.y - t.y) <= 2) cur.items.push(t);
    else { cur = { y: t.y, items: [t] }; lines.push(cur); }
  }
  for (const l of lines) {
    l.items.sort((a, b) => a.x - b.x);
    l.x0 = Math.min(...l.items.map((i) => i.x));
    l.x1 = Math.max(...l.items.map((i) => i.x + i.w));
    l.h = MED(l.items.map((i) => i.h));
    let s = '';
    for (let k = 0; k < l.items.length; k++) {
      const it = l.items[k];
      if (k > 0) {
        const pv = l.items[k - 1];
        const gap = it.x - (pv.x + pv.w);
        if (gap > 0.18 * l.h) s += ' ';
        else if (gap > -0.05 * l.h && /[a-zA-Z]$/.test(s) && /^[a-zA-Z]/.test(it.s) && pv.h !== it.h) s += ' ';
      }
      s += it.s;
    }
    l.text = s;
  }
  return lines;
}

function groupParagraphs(lines) {
  const gaps = [];
  for (let k = 1; k < lines.length; k++) {
    const g = lines[k - 1].y - lines[k].y;
    if (g > 0 && g < 40) gaps.push(g);
  }
  const med = MED(gaps) || 11;
  const right = MED(lines.map((l) => l.x1));
  const paras = [];
  let cur = null;
  for (let k = 0; k < lines.length; k++) {
    const l = lines[k];
    const pv = lines[k - 1];
    let brk = !cur;
    if (cur && pv) {
      const gap = pv.y - l.y;
      if (gap > 1.45 * med) brk = true;
      else if (Math.abs(l.h - pv.h) > 1.0) brk = true;
      else if (pv.x1 < right - 0.12 * (right - cur.x0)) brk = true;
      else if (Math.abs(l.x0 - cur.x0) > 4) brk = true;
    }
    if (brk) {
      cur = { lines: [l], x0: l.x0, x1: l.x1 };
      paras.push(cur);
    } else {
      cur.lines.push(l);
      cur.x0 = Math.min(cur.x0, l.x0);
      cur.x1 = Math.max(cur.x1, l.x1);
    }
  }
  for (const p of paras) {
    let t = p.lines[0].text;
    for (const l of p.lines.slice(1)) t = /[A-Za-z]-$/.test(t) ? t.slice(0, -1) + l.text : t + ' ' + l.text;
    p.text = t.replace(/\s+/g, ' ').trim();
    p.n = p.lines.length;
    p.yTop = Math.max(...p.lines.map((l) => l.y + l.h));
    p.yBot = Math.min(...p.lines.map((l) => l.y));
    p.h = MED(p.lines.map((l) => l.h));
  }
  return paras;
}

// Body-like paragraph: not much smaller than body text and enough letters (script-aware gate).
function textLike(p, med) {
  if (med && p.h < med * 0.6) return false;
  const s = p.text || '';
  const letters = (s.match(/[\p{L}\p{M}]/gu) || []).length;
  const dense = (s.match(/[一-鿿぀-ヿ가-힣]/g) || []).length > letters * 0.5;
  return letters >= (dense ? 8 : 12);
}

function subtract(span, holes) {
  let segs = [span];
  for (const h of holes) {
    const out = [];
    for (const s of segs) {
      if (h.y1 <= s.y0 || h.y0 >= s.y1) { out.push(s); continue; }
      if (h.y0 > s.y0) out.push({ y0: s.y0, y1: h.y0 });
      if (h.y1 < s.y1) out.push({ y0: h.y1, y1: s.y1 });
    }
    segs = out;
  }
  return segs;
}

/**
 * Figure/table/equation bands of one page: vertical spans with no body paragraph, grown over the
 * small text inside them and merged across thin gaps. Returns asset units {page, kind:'asset',
 * bandText, bandRows, left, top, width, height} in percent of the page, top to bottom. `cols` is
 * the whole-document column decision.
 */
export function extractPage(textContent, viewport, pageNo, cols) {
  const W = viewport.width;
  const H = viewport.height;
  const raw = rawItems(textContent);
  if (!raw.length) return [];
  let gutter = null;
  if (cols) {
    const right = raw.filter((i) => i.x + i.w / 2 >= cols.g).length;
    if (right >= 8 && raw.length - right >= 8) gutter = cols.g;
  }
  const colItems = gutter
    ? [raw.filter((i) => i.x + i.w / 2 < gutter), raw.filter((i) => i.x + i.w / 2 >= gutter)]
    : [raw];
  const clamp = (v) => Math.max(0, Math.min(100, v));
  const box = (x0, x1, yTop, yBot) => {
    const L = clamp((x0 / W) * 100);
    const T = clamp(((H - yTop) / H) * 100);
    return {
      left: L, top: T,
      width: Math.max(0.5, Math.min(100 - L, ((x1 - x0) / W) * 100)),
      height: Math.max(0.5, Math.min(100 - T, ((yTop - yBot) / H) * 100)),
    };
  };
  const out = [];
  for (const col of colItems) {
    if (!col.length) continue;
    const paras = groupParagraphs(buildLines(col));
    if (!paras.length) continue;
    const bodyH = paras.filter((p) => textLike(p)).map((p) => p.h).sort((a, b) => a - b);
    const med = bodyH[bodyH.length >> 1];
    const lh = med || paras.map((p) => p.h).sort((a, b) => a - b)[paras.length >> 1] || 10;
    const flow = paras.filter((p) => textLike(p, med));
    const rest = paras.filter((p) => !textLike(p, med));
    const holes = flow.filter((f) => !rest.some((r) => r.yBot < f.yTop - 1 && r.yTop > f.yBot + 1));
    const span = { y0: Math.min(...paras.map((p) => p.yBot)), y1: Math.max(...paras.map((p) => p.yTop)) };
    const bands = subtract(span, holes.map((p) => ({ y0: p.yBot, y1: p.yTop })))
      .map((b) => {
        let { y0, y1 } = b;
        let n = 0;
        for (const r of rest) {
          if (r.yBot < y1 && r.yTop > y0) { y0 = Math.min(y0, r.yBot); y1 = Math.max(y1, r.yTop); n++; }
        }
        return { y0, y1, n };
      })
      .filter((b) => b.n || (b.y1 - b.y0) / lh >= 3);
    bands.sort((a, b) => b.y1 - a.y1);
    const merged = [];
    for (const b of bands) {
      const last = merged[merged.length - 1];
      if (last && last.y0 - b.y1 < 1.5 * lh) { last.y0 = Math.min(last.y0, b.y0); last.n += b.n; } else merged.push({ ...b });
    }
    for (const b of merged) {
      const inside = raw.filter((it) => { const cy = it.y + it.h / 2; return cy < b.y1 && cy > b.y0; });
      const rowMap = new Map();
      for (const it of inside) {
        const t = clamp(((H - (it.y + it.h / 2)) / H) * 100);
        const key = Math.round(t * 4);
        const r = rowMap.get(key);
        if (r) r.s += ' ' + it.s;
        else rowMap.set(key, { t, s: it.s });
      }
      out.push({
        page: pageNo, kind: 'asset', y: b.y1,
        bandText: inside.map((i) => i.s).join(' ').slice(0, 4000),
        bandRows: [...rowMap.values()].sort((r1, r2) => r1.t - r2.t).slice(0, 400),
        ...box(0, W, b.y1, b.y0),
      });
    }
  }
  out.sort((a, b) => b.y - a.y);
  for (const it of out) delete it.y;
  return out;
}

/** Page text for stage 1, joined in pdf.js item order with item EOLs as newlines. */
export function pageTextFromTc(tc) {
  const out = [];
  for (const it of tc?.items ?? []) {
    if (!it.str) continue;
    out.push(it.str);
    if (it.hasEOL) out.push('\n');
  }
  return out.join('').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
}

/** Last ~300 characters of body text (rows at or above the median height, longer than 20 chars). */
export function pageTailFromTc(tc) {
  const rows = new Map();
  for (const it of tc?.items ?? []) {
    if (!it.str || !it.str.trim()) continue;
    const y = Math.round(it.transform[5]);
    const h = it.height || Math.abs(it.transform[3]);
    const r = rows.get(y) || { y, h: 0, parts: [] };
    r.h = Math.max(r.h, h);
    r.parts.push(it.str);
    rows.set(y, r);
  }
  const all = [...rows.values()].sort((a, b) => b.y - a.y);
  if (!all.length) return '';
  const hs = all.map((r) => r.h).sort((a, b) => a - b);
  const med = hs[hs.length >> 1];
  const body = all.filter((r) => r.h >= med - 0.5).map((r) => r.parts.join(' ').trim()).filter((s) => s.length > 20);
  return body.join(' ').replace(/\s+/g, ' ').slice(-300);
}

/** Text layer as lines (new line on EOL or a baseline change), for the reference-section mask. */
export function referenceLines(tc) {
  const lines = [];
  let text = '';
  let y = null;
  for (const item of tc?.items ?? []) {
    if (!item.str) continue;
    const at = item.transform && item.transform[5];
    if (text && y != null && at != null && Math.abs(at - y) > 1) { lines.push(text); text = ''; }
    text += (text ? ' ' : '') + item.str;
    y = at;
    if (item.hasEOL) { lines.push(text); text = ''; y = null; }
  }
  if (text) lines.push(text);
  return lines.join('\n');
}
