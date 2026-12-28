// Double-click a sentence and its counterpart flashes: English and Chinese inside the translation
// stream, or a PDF page and the stream. A paragraph's two sides are read from the DOM as plain text
// (one U+FFFC per formula), aligned sentence by sentence and turned back into Ranges, which the CSS
// Custom Highlight API paints without touching the document. The PDF has no paragraphs, so the
// English paragraph is located in the page's text layer by the character runs both share.
import { looseKey } from '../preview/reading-geometry.js';
import { pointToTextPos } from '../preview/text-layer.js';
import { alignSentences } from './sentences.js';

const FLASH = 'tpflash';
const STEPS = Object.freeze([[true, 260], [false, 140], [true, 1300]]);
const ATOM = '\ufffc';
const SKIP = 'button, canvas, svg, script, style, .tp-figslot, .tp-assetbox';
const BLOCK = 'P, LI, DIV, BR, TD, TH, TR, H1, H2, H3, H4, H5, H6';
const GRAM = 7;
const SLACK = 60;
const COMMON = 8;
const MAX_RUNS = 400;
const LAYER_POLL_MS = 100;
const LAYER_POLLS = 20;
const CLOSERS = /^(?:\s?[)\]}”’"'.,;:!?])*/;
const pageTexts = new WeakMap();

// A PDF may set an accent as its own modifier letter ("Kone\u02c7cny"), so those are dropped.
const key = (text) => looseKey(String(text ?? '').normalize('NFKD').replace(/\p{Lm}/gu, ''));
const isText = (node) => node.nodeType === 3;

/** Visible text of `roots` as {text, spots}; a spot maps text[from..to) to a text node or a formula. */
function readText(roots, skip = () => false) {
  let text = '';
  const spots = [];
  const visit = (node) => {
    if (isText(node)) {
      const from = text.length;
      text += node.data;
      if (text.length > from) spots.push({ node, from, to: text.length });
      return;
    }
    if (!node.matches || node.matches(SKIP) || skip(node)) return;
    if (node.matches('.tp-math')) {
      spots.push({ node, from: text.length, to: text.length + 1, atom: true });
      text += ATOM;
      return;
    }
    if (text && node.matches(BLOCK) && !text.endsWith('\n')) text += '\n';
    for (const child of node.childNodes) visit(child);
  };
  for (const root of roots) {
    if (text && !text.endsWith('\n')) text += '\n';
    visit(root);
  }
  return { text, spots };
}

function rangeOf(doc, spots, start, end) {
  const inside = spots.filter((s) => s.to > start && s.from < end);
  if (!inside.length) return null;
  const [first, last] = [inside[0], inside.at(-1)];
  const range = doc.createRange();
  if (first.atom) range.setStartBefore(first.node);
  else range.setStart(first.node, Math.max(0, start - first.from));
  if (last.atom) range.setEndAfter(last.node);
  else range.setEnd(last.node, Math.min(last.to, end) - last.from);
  return range;
}

/** One range per root, so what stands between two halves of a paragraph stays dark. */
function rangesOf(doc, roots, spots, start, end) {
  return roots.map((root) => rangeOf(doc, spots.filter((s) => root.contains(s.node)), start, end)).filter(Boolean);
}

function caretAt(doc, x, y) {
  const pos = doc.caretPositionFromPoint?.(x, y);
  if (pos) return { node: pos.offsetNode, offset: pos.offset };
  const range = doc.caretRangeFromPoint?.(x, y);
  return range ? { node: range.startContainer, offset: range.startOffset } : null;
}

/** Text offset of a click, or -1 when it did not land on this text. */
function offsetAt(doc, spots, target, x, y) {
  const atom = spots.find((s) => s.atom && s.node.contains(target));
  if (atom) return atom.from;
  const caret = caretAt(doc, x, y);
  const spot = caret && spots.find((s) => s.node === caret.node);
  return spot ? Math.min(spot.from + caret.offset, spot.to - 1) : -1;
}

/** Loose key of a text: `at[i]` is the text offset behind key character i; formulas contribute their glyphs. */
function looseMap({ text, spots }, from = 0, to = text.length) {
  let loose = '';
  const at = [];
  const add = (chars, offset) => {
    const part = key(chars);
    loose += part;
    for (let i = 0; i < part.length; i++) at.push(offset);
  };
  for (const s of spots) {
    if (s.to <= from || s.from >= to) continue;
    if (s.atom) add(s.node.textContent, s.from);
    else for (let i = s.from; i < s.to; i++) add(text[i], i);
  }
  return { loose, at };
}

// Submission line numbers: three digits in the outer 15% of the page.
function inMargin(span) {
  const page = span.closest('.pdfpg').getBoundingClientRect();
  return span.getBoundingClientRect().left - page.left < page.width * 0.15;
}

/** Text layer of one page as {text, spots, loose, at, grams}, rebuilt only when its spans were. */
function pageText(spans) {
  const body = spans.filter((s) => s.dataset.furn === undefined && s.childNodes.length === 1 && isText(s.firstChild)
    && !(/^\s*\d{3}\s*$/.test(s.textContent) && inMargin(s)));
  if (!body.length) return null;
  const known = pageTexts.get(body[0]);
  if (known?.count === body.length) return known;
  const read = readText(body);
  const map = looseMap(read);
  const grams = new Map();
  for (let i = 0; i + GRAM <= map.loose.length; i++) {
    const gram = map.loose.slice(i, i + GRAM);
    if (grams.has(gram)) grams.get(gram).push(i); else grams.set(gram, [i]);
  }
  const page = { ...read, ...map, grams, count: body.length };
  pageTexts.set(body[0], page);
  return page;
}

/**
 * Stretches a paragraph key shares with a page key as [{i, p, n}] (n consecutive grams), rising in
 * both. The paragraph is one stretch of the page, so matches vote for its offset; wording that
 * occurs twice is settled by `where`, the share of the page's text before this paragraph. Grams
 * common on the page say nothing about the place and are skipped, which also bounds the work.
 */
function sharedRuns(loose, page, where = 0) {
  const byOffset = new Map();
  const votes = new Map();
  for (let i = 0; i + GRAM <= loose.length; i++) {
    const places = page.grams.get(loose.slice(i, i + GRAM)) ?? [];
    if (places.length > COMMON) continue;
    for (const p of places) {
      const runs = byOffset.get(p - i) ?? [];
      const last = runs.at(-1);
      if (last && last.i + last.n === i) last.n++; else runs.push({ i, p, n: 1 });
      byOffset.set(p - i, runs);
      const bin = Math.round((p - i) / SLACK);
      votes.set(bin, (votes.get(bin) || 0) + 1);
    }
  }
  if (!votes.size) return [];
  const score = (bin) => (votes.get(bin - 1) || 0) + votes.get(bin) + (votes.get(bin + 1) || 0);
  const bins = [...votes.keys()];
  const high = Math.max(...bins.map(score));
  const away = (bin) => Math.abs(bin * SLACK - where * page.loose.length);
  const best = bins.filter((bin) => score(bin) >= high * 0.8).reduce((a, b) => (away(b) < away(a) ? b : a)) * SLACK;
  const reach = SLACK * 2 + loose.length * 0.25;
  const runs = [...byOffset].filter(([offset]) => Math.abs(offset - best) <= reach).flatMap(([, list]) => list)
    .sort((a, b) => b.n - a.n).slice(0, MAX_RUNS).sort((a, b) => a.i - b.i || a.p - b.p);
  let top = null;
  for (const [k, run] of runs.entries()) {
    run.sum = run.n;
    for (let j = 0; j < k; j++) {
      const prev = runs[j];
      if (prev.i + prev.n > run.i || prev.p + prev.n > run.p) continue;
      const sum = prev.sum + run.n - Math.abs((run.p - run.i) - (prev.p - prev.i)) * 0.05;
      if (sum > run.sum) { run.sum = sum; run.prev = prev; }
    }
    if (!top || run.sum > top.sum) top = run;
  }
  const chain = [];
  for (let run = top; run; run = run.prev) chain.push(run);
  return chain.reverse();
}

/** Page-key interval [start, end) of the paragraph-key interval [a, b), or null when it is not there. */
function onPage(runs, page, a, b) {
  const inside = runs.map(({ i, p, n }) => {
    const from = Math.max(i, a);
    return { i: from, p: p + from - i, n: Math.min(i + n, b - GRAM + 1) - from };
  }).filter((run) => run.n > 0);
  if (!inside.length) return null;
  const [first, last] = [inside[0], inside.at(-1)];
  const start = Math.max(0, first.p - (first.i - a));
  const end = Math.min(page.loose.length, last.p + (b - last.i));
  return end > start && end - start <= (b - a) * 1.6 + SLACK ? [start, end] : null;
}

/**
 * Link the sentences of a translation stream. `flash(event, {original, pdfView})` lights the
 * counterpart of the sentence under the pointer and returns whether it found one; with `pdfView`
 * the English side is the PDF, otherwise the source text shown in the stream.
 */
export function createSentenceLink({ document: doc, window: win, flow, getUnits, setTimer = setTimeout, clearTimer = clearTimeout }) {
  let timer = null;
  const direct = (el, cls) => Array.from(el?.children ?? []).filter((c) => c.classList?.contains(cls));
  const pageOf = (el) => getUnits()[Number(el.closest('[data-i]')?.dataset.i)]?.page;

  /** Put out the highlight and forget a sentence still waiting for its page. */
  function clear() {
    clearTimer(timer);
    timer = null;
    win?.CSS?.highlights?.delete(FLASH);
  }

  function light(ranges) {
    const { CSS, Highlight } = win ?? {};
    clear();
    if (!ranges.length || !CSS?.highlights || typeof Highlight !== 'function') return false;
    const steps = win.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches ? STEPS.slice(-1) : STEPS;
    const mark = new Highlight(...ranges);
    mark.priority = 1;
    const step = (i) => {
      // A repaint of the paragraph collapses its ranges.
      if (i >= steps.length || ranges.every((range) => range.collapsed)) { clear(); return; }
      const [on, ms] = steps[i];
      if (on) CSS.highlights.set(FLASH, mark); else CSS.highlights.delete(FLASH);
      timer = setTimer(() => step(i + 1), ms);
    };
    step(0);
    return true;
  }

  // One translated paragraph and its sources. A sentence that crosses a page break is painted whole
  // on the first page, while its English stays split between the two pages' blocks.
  function paragraphOf(target) {
    const src = target.closest('.tp-src');
    let owner = src?.parentNode;
    if (!owner) {
      const item = target.closest('li');
      owner = direct(item, 'tp-src').length ? item : target.closest('.tp-blk, .tp-unit, .tp-note');
    }
    if (!owner || !flow.contains(owner)) return null;
    let weld = null;
    if (owner.dataset.tpJoined === '1') {
      weld = Array.from(flow.querySelectorAll('.tp-weld')).find((w) => w.dataset.weldSrc === String(pageOf(owner)));
    } else weld = owner.querySelector('.tp-weld');
    const head = weld?.closest('.tp-blk') ?? owner;
    const next = weld && getUnits().find((u) => u.kind === 'page' && String(u.page) === weld.dataset.weldSrc);
    const tail = Array.from(next?.el?.querySelectorAll('.tp-blk') ?? []).find((b) => b.dataset.tpJoined === '1');
    const owners = tail && tail !== head ? [head, tail] : [head];
    const srcs = owners.flatMap((o) => direct(o, 'tp-src'));
    if (!srcs.length) return null;
    const en = readText(srcs);
    const zh = readText(owners, (el) => el.classList.contains('tp-src') || el.classList.contains('tp-blk-retry'));
    return { srcs, owners, en, zh, clicked: src ? 'en' : 'zh' };
  }

  // The element at the same place on the other side, when both sides have the same shape.
  function twin(target, { srcs, owners, clicked }, selector) {
    const mine = target.closest(selector);
    const all = (roots, inSource) => roots.flatMap((r) => Array.from(r.querySelectorAll(selector)))
      .filter((el) => Boolean(el.closest('.tp-src')) === inSource);
    const sides = [all(srcs, true), all(owners, false)];
    const [here, there] = clicked === 'en' ? sides : sides.reverse();
    return here.length === there.length && here.includes(mine) ? [mine, there[here.indexOf(mine)]] : null;
  }

  function twinCell(target, para) {
    const pair = twin(target, para, 'table');
    const cell = target.closest('td, th');
    if (!pair || !cell || pair[0].rows.length !== pair[1].rows.length) return null;
    return pair[1].rows[cell.parentNode.rowIndex]?.cells[cell.cellIndex] ?? null;
  }

  // A list in a text document is one unit; its items pair by position before their sentences do.
  function itemOf(target, para) {
    const pair = twin(target, para, 'li');
    if (!pair) return para;
    const [en, zh] = para.clicked === 'en' ? pair : pair.toReversed();
    const nested = (el) => el.matches('ul, ol, .tp-src');
    return { srcs: [en], owners: [zh], en: readText([en], nested), zh: readText([zh], nested), clicked: para.clicked };
  }

  // How much of its page's source text stands before `src`, from 0 to 1.
  function placeOf(src) {
    const all = Array.from(src.closest('[data-i]').querySelectorAll('.tp-src'));
    const length = (list) => list.reduce((n, el) => n + el.textContent.length, 0);
    return length(all.slice(0, all.indexOf(src))) / Math.max(1, length(all));
  }

  // Ranges of the English interval [start, end) on the PDF pages that hold its paragraph, one per
  // text-layer span: a column break or a line number between two spans is not part of the sentence.
  // Null while a page it needs has no text layer yet.
  function pdfRanges({ srcs, en }, start, end, pdfView) {
    const ranges = [];
    for (const src of srcs) {
      const spots = en.spots.filter((s) => src.contains(s.node));
      const map = looseMap({ text: en.text, spots });
      const a = map.at.findIndex((t) => t >= start);
      const b = map.at.findLastIndex((t) => t < end) + 1;
      if (a < 0 || b <= a) continue;
      const page = pageText(pdfView.textSpans(pageOf(src)));
      if (!page) return null;
      const runs = sharedRuns(map.loose, page, placeOf(src));
      const hit = onPage(runs, page, a, b);
      if (!hit) continue;
      const [from, to] = [page.at[hit[0]], page.at[hit[1] - 1] + 1];
      // The keys hold no punctuation, so the sentence's own closing marks are added back.
      const stop = to + CLOSERS.exec(page.text.slice(to, to + 8))[0].length;
      for (const spot of page.spots) {
        if (spot.to <= from || spot.from >= stop) continue;
        const [p, q] = [page.at.findIndex((t) => t >= spot.from), page.at.findLastIndex((t) => t < spot.to)];
        // A formula may match nothing; a whole line that matches nothing is another column's.
        const shared = (run) => Math.min(q, run.p + run.n + GRAM - 2) - Math.max(p, run.p) + 1;
        if (q - p >= GRAM * 2 && !runs.some((run) => shared(run) >= GRAM)) continue;
        ranges.push(rangeOf(doc, [spot], from, stop));
      }
    }
    return ranges;
  }

  // The paragraph and English offset under a click on the PDF.
  function fromPdf(event, original, pdfView) {
    const n = Number(event.target.closest?.('.pdfpg')?.dataset.n);
    const page = n && event.target.closest('.textLayer') ? pageText(pdfView.textSpans(n)) : null;
    if (!page) return null;
    let offset = offsetAt(doc, page.spots, event.target, event.clientX, event.clientY);
    if (offset < 0) {
      // Between two spans the browser reports no caret in either; take the nearest character.
      const pos = pointToTextPos(original, event.clientX, event.clientY, null, { document: doc });
      const spot = pos && page.spots.find((s) => s.node === pos.node);
      if (!spot) return null;
      offset = Math.min(spot.from + pos.off, spot.to - 1);
    }
    const clicked = page.at.findIndex((t) => t >= offset);
    if (clicked < 0) return null;
    let best = null;
    for (const unit of getUnits()) {
      if (unit.kind !== 'page' || unit.page !== n || !unit.el) continue;
      for (const src of unit.el.querySelectorAll('.tp-src')) {
        const own = readText([src]);
        const map = looseMap(own);
        const runs = sharedRuns(map.loose, page, placeOf(src));
        if (!runs.length) continue;
        // Outside the stretch this paragraph covers, the click was on a header, a figure or a neighbour.
        const [first, last] = [runs[0], runs.at(-1)];
        if (clicked < first.p - first.i || clicked >= last.p + map.loose.length - last.i) continue;
        for (const { i, p, n: length } of runs) {
          const gap = Math.max(p - clicked, clicked - (p + length + GRAM - 2), 0);
          if (best && (gap > best.gap || (gap === best.gap && length <= best.length))) continue;
          const at = map.at[Math.min(map.at.length - 1, Math.max(0, i + clicked - p))];
          const spot = own.spots.find((s) => s.to > at);
          best = { gap, length, src, node: spot.node, into: at - spot.from };
        }
      }
    }
    const para = best && paragraphOf(best.src);
    if (!para) return null;
    return { para, at: para.en.spots.find((s) => s.node === best.node).from + best.into };
  }

  // Scroll only a sentence that is out of view: level with the click beside it, or just into view
  // when both languages share one pane.
  function reveal(box, ranges, y) {
    const { top, bottom: firstLine } = ranges[0].getBoundingClientRect();
    const bottom = Math.max(firstLine, ranges.at(-1).getBoundingClientRect().bottom);
    const view = box.getBoundingClientRect();
    if (top >= view.top && bottom <= view.bottom) return;
    if (y === null && bottom > view.top + 24 && top < view.bottom - 24) return;
    const goal = y ?? (top < view.top ? view.top + 24 : view.bottom - Math.min(bottom - top + 24, view.height - 24));
    box.scrollTop += top - goal;
  }

  // Light an English sentence on the PDF, waiting for a page whose text layer is still to be built.
  function flashOnPdf(para, [start, end], original, pdfView, y, polls = LAYER_POLLS) {
    clear();
    const ranges = pdfRanges(para, start, end, pdfView);
    if (ranges) {
      if (!light(ranges)) return false;
      reveal(original, ranges, y);
      return true;
    }
    if (polls === LAYER_POLLS) {
      const src = para.srcs[0];
      const page = pdfView.pageElement(pageOf(src))?.getBoundingClientRect();
      const view = original.getBoundingClientRect();
      if (page && (page.bottom <= view.top || page.top >= view.bottom)) pdfView.scrollToAnchor({ page: pageOf(src), rel: placeOf(src) }, original);
    }
    if (!polls || !flow.contains(para.srcs[0])) return false;
    timer = setTimer(() => flashOnPdf(para, [start, end], original, pdfView, y, polls - 1), LAYER_POLL_MS);
    return true;
  }

  function flash(event, { original = null, pdfView = null } = {}) {
    const inFlow = flow.contains(event.target);
    let para;
    let at;
    if (inFlow) {
      para = paragraphOf(event.target);
      if (!para) return false;
      if (event.target.closest('table')) {
        const cell = !pdfView && twinCell(event.target, para);
        if (!cell) return false;
        const range = doc.createRange();
        range.selectNodeContents(cell);
        return light([range]);
      }
      para = itemOf(event.target, para);
      at = offsetAt(doc, para[para.clicked].spots, event.target, event.clientX, event.clientY);
    } else if (pdfView) {
      const hit = fromPdf(event, original, pdfView);
      if (!hit) return false;
      ({ para, at } = hit);
      para.clicked = 'en';
    }
    if (!para || at < 0) return false;
    const mine = para.clicked;
    const pair = alignSentences(para.en.text, para.zh.text).find((g) => at < g[mine][1]);
    if (!pair) return false;
    if (pdfView && inFlow) return flashOnPdf(para, pair.en, original, pdfView, event.clientY);
    const other = mine === 'en' ? 'zh' : 'en';
    const ranges = rangesOf(doc, other === 'en' ? para.srcs : para.owners, para[other].spots, ...pair[other]);
    if (!light(ranges)) return false;
    reveal(flow, ranges, pdfView ? event.clientY : null);
    return true;
  }

  return { flash, clear };
}
