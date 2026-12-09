// Translation reading positions use the 35% anchor line. PDF marks retain their legacy unit
// signature and ratios, with a source-backed paragraph mark when the translation has painted.
import { READING_ANCHOR, looseKey } from '../preview/reading-geometry.js';
import { hashText } from './cache.js';
import { rawItems } from './pdf-extract.js';

const ANCHOR_SIG = 40;
const PDF_KEY = 24;
const MIN_PDF_KEY = 12;
const pdfIndexes = new WeakMap();
const clampRatio = (n) => Math.min(1, Math.max(0, n));
const anchorAt = (box) => box.scrollTop + box.clientHeight * READING_ANCHOR;
const scrollOrigin = (box) => box.getBoundingClientRect().top - box.scrollTop;
const normalized = (text) => looseKey(String(text ?? '').normalize('NFKD'));

function paragraphNodes(unit, previous) {
  const weld = unit.cont === false ? null : Array.from(previous?.el?.querySelectorAll('.tp-weld') ?? [])
    .find((node) => node.dataset.weldSrc === String(unit.page));
  const blocks = Array.from(unit.el?.querySelectorAll('.tp-blk') ?? []);
  const joined = weld ? (unit.contIdx >= 0 ? unit.contIdx : Math.max(0, blocks.findIndex((blk) => blk.dataset.tpJoined === '1'))) : -1;
  const nodes = [];
  for (const [i, blk] of blocks.entries()) {
    for (const src of blk.querySelectorAll('.tp-src')) {
      const local = src.parentNode?.matches?.('li') ? src.parentNode : blk;
      nodes.push({ src, node: i === joined ? weld : local, index: nodes.length });
    }
  }
  return nodes;
}

function paragraphBox(node, base) {
  const rect = node.getBoundingClientRect();
  if (!(rect.height > 0)) return null;
  // An inline weld can wrap; use its first line, not its old block or a union of its fragments.
  const top = node.getClientRects?.()[0]?.top ?? rect.top;
  return rect.bottom > top ? { top: top - base, height: rect.bottom - top } : null;
}

function paragraphSig(src) {
  const key = normalized(Array.from(sourceRuns(src)).join(''));
  return key ? hashText(key) : '';
}

function readParagraph(units, flow, hit) {
  const base = scrollOrigin(flow);
  const pages = units.filter((u) => u.kind === 'page' && u.el);
  const current = unitAtAnchor(pages, flow, { contain: true })?.u;
  if (!current) return null;
  const i = pages.indexOf(current);
  // A continuation is rendered on the previous page and can overlap its final paragraph.
  for (const j of [i + 1, i]) {
    const u = pages[j];
    if (!u) continue;
    for (const { src, node, index } of paragraphNodes(u, pages[j - 1])) {
      if (j !== i && !node.classList.contains('tp-weld')) continue;
      const box = paragraphBox(node, base);
      if (!box || hit.mid < box.top || hit.mid >= box.top + box.height) continue;
      const sig = paragraphSig(src);
      if (sig) return { u: current, mark: { page: u.page, index, sig, rel: (hit.mid - box.top) / box.height } };
    }
  }
  return null;
}

function findParagraph(units, flow, mark) {
  if (!mark?.sig || !Number.isFinite(mark.page)) return null;
  const pages = units.filter((u) => u.kind === 'page' && u.el);
  const order = pages.map((u, i) => ({ u, previous: pages[i - 1], distance: Math.abs(u.page - mark.page) }));
  order.sort((a, b) => a.distance - b.distance);
  const base = scrollOrigin(flow);
  for (const { u, previous } of order) {
    // The ordinal breaks ties between identical paragraphs on the same page.
    const hits = paragraphNodes(u, previous).filter(({ src }) => paragraphSig(src) === mark.sig);
    hits.sort((a, b) => Math.abs(a.index - mark.index) - Math.abs(b.index - mark.index));
    for (const { node } of hits) {
      const box = paragraphBox(node, base);
      if (box) return box;
    }
  }
  return null;
}

/** Anchor signature of a unit: its text (or Markdown) without leading line-number rows, 40 chars. */
function sigOf(u) {
  let t = String((u && (u.text || u.md)) || '').trim();
  t = t.replace(/^(?:\d{1,3}[ \t]*\n)+\s*/, '');
  return t.slice(0, ANCHOR_SIG);
}

/** Rendered unit whose signature (or raw prefix) and `sig` are prefixes of each other. */
function unitBySig(units, sig) {
  if (!sig) return null;
  for (const u of units) {
    if (!u.el) continue;
    const s = sigOf(u);
    const raw = String(u.text || u.md || '').trim().slice(0, ANCHOR_SIG);
    if (s && (s === sig || s.startsWith(sig) || sig.startsWith(s))) return u;
    if (raw && (raw === sig || raw.startsWith(sig) || sig.startsWith(raw))) return u;
  }
  return null;
}

const ratioIn = (el, mid) => (el.offsetHeight > 0 ? clampRatio((mid - el.offsetTop) / el.offsetHeight) : 0);

/**
 * Rendered unit under the 35% anchor line of `flow`: the first unit containing the line when
 * `contain`, otherwise the nearest vertical center (offsetTop/offsetHeight only, no layout query).
 * `skipAssets` ignores PDF figure bands. Returns {u, mid} or null.
 */
export function unitAtAnchor(units, flow, { contain = false, skipAssets = false } = {}) {
  if (!flow) return null;
  const mid = anchorAt(flow);
  let best = null;
  let bd = Infinity;
  for (const u of units) {
    if (!u.el || (skipAssets && u.kind === 'asset')) continue;
    const top = u.el.offsetTop || 0;
    const h = u.el.offsetHeight || 0;
    if (contain && top <= mid && mid < top + h) return { u, mid };
    const d = Math.abs(top + h / 2 - mid);
    if (d < bd) { bd = d; best = u; }
  }
  return best ? { u: best, mid } : null;
}

/** Where the stream is being read as {page, rel} (page units use the in-unit ratio). */
export function flowPos(units, flow) {
  const hit = unitAtAnchor(units, flow);
  if (!hit) return null;
  const { u, mid } = hit;
  return { page: u.page, rel: u.kind === 'page' ? ratioIn(u.el, mid) : (u.top || 0) / 100 };
}

/** Mark the current stream position; retain legacy unit geometry where no exact paragraph is visible. */
export function readFlowMark(units, flow, srcKind) {
  if (!flow || !units.length || !flow.scrollTop) return null;
  const hit = unitAtAnchor(units, flow, { contain: srcKind !== 'pdf' });
  if (!hit) return null;
  const exact = srcKind === 'pdf' ? readParagraph(units, flow, hit) : null;
  const u = exact?.u ?? hit.u;
  const sig = sigOf(u);
  if (!sig) return null;
  const rel = ratioIn(u.el, hit.mid);
  if (srcKind !== 'pdf' || !Number.isFinite(u.page)) return { sig, rel, mode: 'zh' };
  const prel = u.kind === 'page' ? rel : (u.top || 0) / 100;
  return { sig, rel, mode: 'zh', page: u.page, prel, ...(exact ? { paragraph: exact.mark } : {}) };
}

const setTop = (flow, top) => { flow.scrollTop = Math.max(0, top); };
const placeAt = (box, y) => setTop(box, y - box.clientHeight * READING_ANCHOR);

/** Scroll to the source-matched paragraph; `exact` waits for it rather than using the unit fallback. */
export function applyMarkToFlow(units, flow, mark, { exact = false } = {}) {
  if (!flow || !mark) return false;
  const paragraph = findParagraph(units, flow, mark.paragraph);
  if (paragraph) {
    const rel = Number.isFinite(mark.paragraph.rel) ? clampRatio(mark.paragraph.rel) : 0;
    placeAt(flow, paragraph.top + paragraph.height * rel);
    return true;
  }
  if (exact && mark.paragraph) return false;
  const hit = (mark.paragraph && unitBySig(units.filter((u) => u.page === mark.page), mark.sig)) || unitBySig(units, mark.sig);
  if (!hit?.el) return false;
  placeAt(flow, hit.el.offsetTop + hit.el.offsetHeight * (mark.rel || 0));
  return true;
}

// Stop before generated formula and figure text, which does not match the PDF text layer.
function* sourceRuns(node) {
  if (node.classList?.contains('katex') || node.classList?.contains('tp-figslot')) { yield null; return; }
  if (node.childNodes?.length) {
    for (const child of node.childNodes) yield* sourceRuns(child);
  } else yield node.textContent;
}

function sourcePrefix(src) {
  let key = '';
  for (const run of sourceRuns(src)) {
    if (run === null) break;
    key += normalized(run);
    if (key.length >= PDF_KEY) break;
  }
  return key.length >= MIN_PDF_KEY ? key.slice(0, PDF_KEY) : '';
}

function pdfTextIndex(entry) {
  if (!(entry?.H > 0) || !entry.tc) return null;
  if (pdfIndexes.has(entry)) return pdfIndexes.get(entry);
  let text = '';
  const rows = [];
  for (const { s, y, h } of rawItems(entry.tc)) {
    const key = normalized(s);
    if (!key || !Number.isFinite(y + h)) continue;
    text += key;
    const rel = clampRatio(1 - (y + h) / entry.H);
    for (let i = 0; i < key.length; i++) rows.push(rel);
  }
  const index = { text, rows };
  pdfIndexes.set(entry, index);
  return index;
}

function pdfPagePoints(u, previous, entry, page, flowBase, pdfBase) {
  if (!page) return [];
  const index = pdfTextIndex(entry);
  if (!index?.text) return [];
  const frame = page.getBoundingClientRect();
  if (!(frame.height > 0)) return [];
  // The crop frame may hide page margins. The inner width is always scaled from the full page.
  const full = page.querySelector('.pdfin')?.getBoundingClientRect();
  const scaledHeight = full?.width > 0 && entry.W > 0 ? full.width * entry.H / entry.W : frame.height;
  const points = [];
  let start = 0;
  for (const { src, node } of paragraphNodes(u, previous)) {
    const key = sourcePrefix(src);
    if (!key) continue;
    const at = index.text.indexOf(key, start);
    if (at < 0) continue;
    start = at + key.length;
    const y = (full?.top ?? frame.top) + index.rows[at] * scaledHeight;
    if (y < frame.top || y > frame.bottom) continue;
    const box = paragraphBox(node, flowBase);
    if (box) points.push([box.top, y - pdfBase]);
  }
  return points;
}

// Keep the longest strictly increasing sequence in both axes (PDF columns can reset y).
function monotonePoints(points) {
  points.sort(([flowA, pdfA], [flowB, pdfB]) => flowA - flowB || pdfA - pdfB);
  const lengths = points.map(() => 1);
  const previous = points.map(() => -1);
  let best = -1;
  for (const [i, [flowY, pdfY]] of points.entries()) {
    for (let j = 0; j < i; j++) {
      if (points[j][0] >= flowY || points[j][1] >= pdfY || lengths[j] + 1 <= lengths[i]) continue;
      lengths[i] = lengths[j] + 1;
      previous[i] = j;
    }
    if (best < 0 || lengths[i] > lengths[best]) best = i;
  }
  const increasing = [];
  for (let i = best; i >= 0; i = previous[i]) increasing.push(points[i]);
  return increasing.reverse();
}

/**
 * Follow the paragraph anchors on the driving side ('flow'/'original', or the corresponding scroll
 * box). Reads current geometry and writes only the other scrollTop. False leaves both untouched so
 * callers can fall back to page ratios when fewer than two anchors bracket the reading line.
 */
export function syncPdfParagraphs({ units, flow, original, pdfView, textByPage, from }) {
  if (!(flow?.clientHeight > 0 && original?.clientHeight > 0) || !pdfView || !textByPage) return false;
  const flowDrives = from === 'flow' || from === flow;
  if (!flowDrives && from !== 'original' && from !== original) return false;
  const page = flowDrives ? unitAtAnchor(units, flow, { contain: true })?.u.page : pdfView.pageAtAnchor(original)?.page;
  if (!Number.isFinite(page) || !pdfTextIndex(textByPage.get(page))?.text) return false;
  const flowBase = scrollOrigin(flow);
  const pdfBase = scrollOrigin(original);
  const pages = new Map(units.filter((u) => u.kind === 'page' && u.el).map((u) => [u.page, u]));
  const points = [];
  for (let n = page - 1; n <= page + 1; n++) {
    const u = pages.get(n);
    if (u) points.push(...pdfPagePoints(u, pages.get(n - 1), textByPage.get(n), pdfView.pageElement(n), flowBase, pdfBase));
  }
  const anchors = monotonePoints(points);
  const axis = flowDrives ? 0 : 1;
  const mid = anchorAt(flowDrives ? flow : original);
  if (anchors.length < 2 || mid < anchors[0][axis] || mid > anchors.at(-1)[axis]) return false;
  const i = anchors.findIndex((a) => a[axis] >= mid && a !== anchors[0]);
  const [a, b] = [anchors[i - 1], anchors[i]];
  const ratio = (mid - a[axis]) / (b[axis] - a[axis]);
  const out = 1 - axis;
  placeAt(flowDrives ? original : flow, a[out] + ratio * (b[out] - a[out]));
  return true;
}

/** Scroll the stream to {page, rel} on that page's translation unit; false when it is not rendered. */
export function placeFlow(units, flow, p) {
  const u = p && units.find((x) => x.kind === 'page' && x.page === p.page && x.el);
  if (!u || !flow) return false;
  setTop(flow, u.el.offsetTop + u.el.offsetHeight * (p.rel || 0) - flow.clientHeight * READING_ANCHOR);
  return true;
}

/**
 * Unit containing a loose-key anchor from another view: the whole first paragraph (48 chars) in
 * document order, then the shortest unit containing the first 24, then a unit that is itself the
 * anchor's prefix. TeX command names are stripped. Returns {u, frac} or null.
 */
function unitForSig(units, sig) {
  const head = String(sig || '').split(/\n\s*\n/)[0].replace(/\\[a-zA-Z]+\*?/g, ' ');
  const full = looseKey(head).slice(0, 48);
  if (full.length >= 12) {
    for (const u of units) {
      if (!u.el) continue;
      const k = looseKey(u.text || u.md || '');
      const i = k.indexOf(full);
      if (i >= 0) return { u, frac: k.length ? i / k.length : 0 };
    }
  }
  const q24 = looseKey(sig).slice(0, 24);
  if (q24.length >= 6) {
    let best = null;
    let bestLen = Infinity;
    let bestAt = 0;
    for (const u of units) {
      if (!u.el) continue;
      const k = looseKey(u.text || u.md || '');
      const at = k.indexOf(q24);
      if (at >= 0 && k.length < bestLen) { best = u; bestLen = k.length; bestAt = at; }
    }
    if (best) return { u: best, frac: bestLen ? bestAt / bestLen : 0 };
  }
  const q = looseKey(String(sig || '').replace(/\\[a-zA-Z]+\*?/g, ' ')).slice(0, 40);
  if (q.length < 6) return null;
  for (const u of units) {
    if (!u.el) continue;
    const k = looseKey(u.text || u.md || '');
    if (k.length >= 4 && q.startsWith(k)) return { u, frac: 0 };
    const i = k.indexOf(q.slice(0, 24));
    if (i >= 0) return { u, frac: k.length ? i / k.length : 0 };
  }
  return null;
}

/** Scroll the stream to a cross-view {sig, rel} anchor; null means "the other side is at the top". */
export function placeFlowSig(units, flow, at) {
  if (!flow) return false;
  if (!at) { setTop(flow, 0); return true; }
  if (!at.sig) return false;
  const hit = unitForSig(units, at.sig);
  if (!hit || !hit.u.el) return false;
  const rel = hit.frac > 0 ? hit.frac : (Number.isFinite(at.rel) ? at.rel : 0);
  setTop(flow, hit.u.el.offsetTop + hit.u.el.offsetHeight * rel - flow.clientHeight * READING_ANCHOR);
  return true;
}
