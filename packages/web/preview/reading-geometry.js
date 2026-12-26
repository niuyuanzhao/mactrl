// Reading-position geometry for the live preview: which view is on screen, which element scrolls,
// and how each view measures and places the 35% anchor line (PDF page + in-page ratio, text character
// offset + content signature, Markdown block + signature, isolated frame block, image fraction,
// translation unit + in-unit ratio).
// Every placement is content-anchored; pixel offsets never cross a document or zoom change.

/** Fraction of the scroll box height where the reading anchor line sits. */
export const READING_ANCHOR = 0.35;
const SIG_LENGTH = 40;
const LOOSE_QUERY = 24;
const LOOSE_MIN = 6;

/**
 * Loose content key shared by every cross-view comparison: lowercase letters and digits only
 * (any script), so Markdown markup, wrapping and punctuation never break a match.
 */
export function looseKey(text) {
  return String(text || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
}

/**
 * Character offset at which the horizontal line `y` crosses a text node, by binary search over
 * Range rectangles (geometry only; no hit testing). `box` narrows large texts by scroll fraction.
 */
export function charOffsetAtY(doc, node, len, y, box = null) {
  if (len <= 0) return 0;
  const range = doc.createRange();
  // A range spanning only whitespace or a line break can measure all-zero; widen until it has a box.
  const bottomOf = (i) => {
    for (let w = 1; w <= 8 && i + w <= len; w++) {
      range.setStart(node, i);
      range.setEnd(node, i + w);
      const rect = range.getBoundingClientRect();
      if (rect.width || rect.height) return rect.bottom;
    }
    return null;
  };
  let lo = 0;
  let hi = Math.max(0, len - 1);
  if (box && len > 2048 && box.scrollHeight > 0) {
    const frac = Math.min(1, Math.max(0, (box.scrollTop + box.clientHeight * READING_ANCHOR) / box.scrollHeight));
    const est = Math.floor(frac * len);
    const pad = Math.min(Math.max(1024, Math.floor(len * 0.04)), 16384);
    const bLo = Math.max(0, est - pad);
    const bHi = Math.min(len - 1, est + pad);
    const vLo = bLo > 0 ? bottomOf(bLo) : -Infinity;
    const vHi = bHi < len - 1 ? bottomOf(bHi) : Infinity;
    if ((bLo === 0 || (vLo !== null && vLo <= y)) && (bHi === len - 1 || (vHi !== null && vHi > y))) {
      lo = bLo;
      hi = bHi;
    }
  }
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const b = bottomOf(mid);
    if (b === null) { lo = mid + 1; continue; }
    if (b <= y) lo = mid + 1; else hi = mid;
  }
  return lo;
}

/**
 * Geometry adapter over a mounted files preview, including its late-bound translation controller.
 * Passive placement changes only scroll position; forward restore may also apply translation state.
 */
export function createReadingGeometry({
  document: doc,
  view,
  frame = null,
  isPaneVisible = () => doc?.visibilityState !== 'hidden',
} = {}) {
  if (!doc || !view?.elements) throw new TypeError('Expected a document and a mounted preview view.');
  const { sourcePre, renderedPane, previewFrame } = view.elements;
  let looseMap = null;
  let inheritedTp = null;

  function mdView() {
    const node = renderedPane?.firstElementChild ?? null;
    return node?.classList?.contains('mdview') ? node : null;
  }

  function textNode() {
    const node = sourcePre?.firstChild ?? null;
    return node && node.nodeType === 3 ? node : null;
  }

  function nodeText(node) {
    return node?.nodeValue ?? node?.data ?? '';
  }

  /** On-screen view: 'tp' | 'pdf' | 'text' | 'md' | 'orig' | 'img' | 'none', or null without a document. */
  function kind() {
    const active = view.activeDocument;
    if (!active || typeof active.kind !== 'string') return null;
    const tr = view.translateController;
    if (tr?.on && tr.active && tr.flow && tr.mode !== 'src') return 'tp';
    if (active.kind === 'frame') return frame?.ready ? 'orig' : 'none';
    if (active.kind === 'pdf') return view.pdfView ? 'pdf' : 'none';
    if (active.kind === 'image') return 'img';
    if (active.kind !== 'text') return 'none';
    if (view.previewMode === 'rendered' && mdView()) return 'md';
    return view.previewMode === 'source' && textNode() ? 'text' : 'none';
  }

  function box(current = kind()) {
    if (current === 'tp') return view.translateController?.flow ?? null;
    if (current === 'text') return sourcePre ?? null;
    if (current === 'orig') return previewFrame ?? null;
    if (current === 'pdf' || current === 'md' || current === 'img') return renderedPane ?? null;
    return view.previewMode === 'source' ? sourcePre ?? null : renderedPane ?? null;
  }

  function visible() {
    return Boolean(isPaneVisible());
  }

  function hasGeometry(target = box()) {
    return visible() && Boolean(target) && target.clientHeight > 0 && target.scrollHeight > 0;
  }

  function anchorY(target) {
    return target.getBoundingClientRect().top + target.clientHeight * READING_ANCHOR;
  }

  function loaded() {
    const current = kind();
    if (!current || current === 'none' || !hasGeometry(box(current))) return false;
    if (current === 'tp') return view.translateController?.hasUnits() === true;
    if (current === 'pdf') {
      const pdf = view.pdfView;
      return Boolean(pdf?.container) && pdf.container.querySelectorAll('.pdfpage').length >= pdf.numPages;
    }
    if (current === 'text') return Boolean(nodeText(textNode()));
    if (current === 'md') return true;
    if (current === 'img') {
      const img = renderedPane.querySelector('img');
      return Boolean(img?.complete && img.naturalWidth);
    }
    return current === 'orig' && Boolean(frame?.ready);
  }

  function markText() {
    const node = textNode();
    const text = nodeText(node);
    if (!node || !text) return null;
    let off = charOffsetAtY(doc, node, text.length, anchorY(sourcePre), sourcePre);
    const lim = Math.min(text.length, off + 200);
    while (off < lim && /\s/.test(text[off])) off++;
    return { sig: text.slice(off, off + SIG_LENGTH), off, len: text.length };
  }

  function scrollTextTo(node, text, off) {
    const range = doc.createRange();
    range.setStart(node, Math.min(off, Math.max(0, text.length - 1)));
    range.setEnd(node, Math.min(off + 1, text.length));
    sourcePre.scrollTop += range.getBoundingClientRect().top - anchorY(sourcePre);
    return true;
  }

  function applyText(at) {
    const node = textNode();
    if (!hasGeometry(sourcePre) || !node || !at) return false;
    const text = nodeText(node);
    let off = -1;
    if (at.sig) {
      let i = text.indexOf(at.sig);
      let bd = Infinity;
      while (i >= 0) {
        const d = Math.abs(i - (at.off || 0));
        if (d < bd) { bd = d; off = i; }
        i = text.indexOf(at.sig, i + 1);
      }
      if (off < 0 && at.sig.length > LOOSE_QUERY) off = text.indexOf(at.sig.slice(0, LOOSE_QUERY));
    }
    if (off < 0) {
      // A stored offset is trusted only when the text is byte-for-byte the same length as when measured.
      if (!Number.isFinite(at.off) || at.len !== text.length) return false;
      off = at.off;
    }
    return scrollTextTo(node, text, off);
  }

  function applyTextLoose(at) {
    if (applyText(at)) return true;
    const node = textNode();
    if (!hasGeometry(sourcePre) || !node || !at?.sig) return false;
    const text = nodeText(node);
    if (!looseMap || looseMap.text !== text) {
      const parts = [];
      const idx = [];
      for (const m of text.matchAll(/[\p{L}\p{N}]+/gu)) {
        const seg = m[0].toLowerCase();
        parts.push(seg);
        for (let j = 0; j < seg.length; j++) idx.push(m.index + j);
      }
      looseMap = { text, loose: parts.join(''), idx };
    }
    const q = looseKey(at.sig).slice(0, LOOSE_QUERY);
    if (q.length < LOOSE_MIN) return false;
    const k = looseMap.loose.indexOf(q);
    if (k < 0) return false;
    return scrollTextTo(node, text, looseMap.idx[k]);
  }

  function markMd() {
    const blocks = Array.from(mdView()?.children ?? []);
    if (!blocks.length) return null;
    const y = anchorY(renderedPane);
    let lo = 0;
    let hi = blocks.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const r = blocks[mid].getBoundingClientRect();
      if (r.top + r.height < y) lo = mid + 1; else hi = mid;
    }
    let best = null;
    let bd = Infinity;
    const consider = (el) => {
      const r = el.getBoundingClientRect();
      if (!r.height) return false;
      const d = y < r.top ? r.top - y : y > r.bottom ? y - r.bottom : 0;
      if (d >= bd) return false;
      const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (!txt) return false;
      bd = d;
      best = { txt, r };
      return d === 0;
    };
    if (!consider(blocks[lo])) {
      // Expand outward from the crossing block until no unvisited neighbour can be closer.
      search: for (let step = 1; step < blocks.length; step++) {
        let anyCloser = false;
        for (const i of [lo - step, lo + step]) {
          if (i < 0 || i >= blocks.length) continue;
          const r = blocks[i].getBoundingClientRect();
          if (!r.height || (i < lo ? y - r.bottom : r.top - y) < bd) anyCloser = true;
          if (consider(blocks[i])) break search;
        }
        if (best && !anyCloser) break;
      }
    }
    if (!best) return null;
    const rel = best.r.height > 0 ? Math.min(1, Math.max(0, (y - best.r.top) / best.r.height)) : 0;
    return { sig: best.txt.slice(0, SIG_LENGTH), rel };
  }

  function applyMd(at) {
    if (!hasGeometry(renderedPane)) return false;
    if (!at) {
      renderedPane.scrollTop = 0;
      return true;
    }
    if (!at.sig) return false;
    const q = looseKey(at.sig).slice(0, LOOSE_QUERY);
    if (q.length < LOOSE_MIN) return false;
    let hit = null;
    let frac = 0;
    for (const el of mdView()?.children ?? []) {
      const k = looseKey(el.textContent || '');
      const i = k.indexOf(q);
      if (i >= 0) { hit = el; frac = k.length ? i / k.length : 0; break; }
    }
    if (!hit) return false;
    const rel = frac < 0.02 && Number.isFinite(at.rel) ? at.rel : frac;
    const r = hit.getBoundingClientRect();
    renderedPane.scrollTop += (r.top + r.height * rel) - anchorY(renderedPane);
    return true;
  }

  function applyPdf(at) {
    const pdf = view.pdfView;
    if (!pdf || !hasGeometry(renderedPane) || !at || !Number.isFinite(at.page)) return false;
    return pdf.scrollToAnchor(at, renderedPane) === true;
  }

  function applyImage(at) {
    if (!hasGeometry(renderedPane)) return false;
    const span = Math.max(1, renderedPane.scrollHeight - renderedPane.clientHeight);
    renderedPane.scrollTop = (at?.frac || 0) * span;
    return true;
  }

  /** Snapshot of the current view as the legacy position record, or null when it cannot be measured. */
  function snapshot() {
    const current = kind();
    if (!loaded()) return null;
    const tr = view.translateController;
    const tp = { on: false, mode: 'zh' };
    if (current === 'tp') {
      const mark = tr.captureAnchor();
      if (!mark && tr.flow.scrollTop > 0) return null;
      return { v: 1, view: current, tp: { on: true, mode: tr.mode, mark: mark ?? null }, at: mark ?? null };
    }
    if (tr?.on && tr.active && tr.mode === 'src') Object.assign(tp, { on: true, mode: 'src', mark: null });
    else if (inheritedTp?.on) Object.assign(tp, { on: true, mode: inheritedTp.mode, mark: null });
    if (current === 'orig') return { v: 1, view: current, tp, at: frame.position };
    if (current === 'pdf') return { v: 1, view: current, tp, at: view.pdfView.pageAtAnchor(renderedPane) };
    if (current === 'text') return { v: 1, view: current, tp, at: markText() };
    if (current === 'md') return { v: 1, view: current, tp, at: markMd() };
    const span = Math.max(1, renderedPane.scrollHeight - renderedPane.clientHeight);
    return { v: 1, view: current, tp, at: { frac: renderedPane.scrollTop / span } };
  }

  /** Forward restore may change translation state; null delegates placement to the source view. */
  async function restoreTranslate(pos, valid) {
    const tr = view.translateController;
    if (!pos.tp || !tr || (!pos.tp.on && !tr.on)) return null;
    const stillValid = () => valid() && view.translateController === tr;
    if (!stillValid()) return false;
    const storedMode = pos.tp.mode || 'zh';
    const mode = pos.tp.on && typeof view.resolveTranslateMode === 'function'
      ? view.resolveTranslateMode(storedMode)
      : storedMode;
    const skipBoot = typeof view.shouldSkipTranslateRestore === 'function'
      ? view.shouldSkipTranslateRestore(storedMode)
      : (mode === 'src' && storedMode !== 'src');
    if (pos.tp.on && mode === 'src' && !tr.on && skipBoot) {
      inheritedTp = { on: true, mode: storedMode };
      view.setInheritedTranslate?.(true, storedMode);
      return null;
    }
    inheritedTp = null;
    view.setInheritedTranslate?.(false);
    const tpMark = mode === 'src' ? null : (pos.tp.mark ?? (pos.view === 'tp' ? pos.at : null));
    if (pos.tp.on && mode !== 'src') view.setSplitDriver?.('tp');
    const result = await tr.applyState({ ...pos.tp, mode, mark: tpMark }, { stillValid });
    if (!stillValid()) return false;
    if (result?.noContent || !pos.tp.on || mode === 'src') return null;
    if (tpMark) return result?.back === true;
    if (pos.at) return null;
    if (kind() !== 'tp') return false;
    if (!hasGeometry()) return visible();
    tr.flow.scrollTop = 0;
    return true;
  }

  /** Same-view placement: only when the stored view matches the screen, never changes mode. */
  async function applyLight(pos, canPlace = () => true, matchByContent = false) {
    if (!pos || !hasGeometry() || !canPlace()) return false;
    const current = kind();
    if (pos.view !== current) return false;
    if (current === 'tp') {
      const tr = view.translateController;
      const mark = pos.tp?.mark ?? pos.at;
      if ((mark?.mode ?? pos.tp?.mode) === 'src' || !tr.hasUnits()) return false;
      if (tr.mode === 'both') view.setSplitDriver?.('tp');
      if (mark) return tr.applyMark(mark, { stillValid: () => canPlace() && view.translateController === tr });
      tr.flow.scrollTop = 0;
      return true;
    }
    if (current === 'pdf') return applyPdf(pos.at);
    if (current === 'text') return applyText(pos.at);
    if (current === 'md') return applyMd(pos.at);
    if (current === 'img') return applyImage(pos.at);
    if (current === 'orig') {
      const at = pos.at;
      if (matchByContent && at?.sig) return frame.goto({ sig: at.sig, rel: at.rel });
      if (!at || at.b === undefined || at.b === null) return false;
      return frame.goto({ b: at.b, rel: at.rel });
    }
    return false;
  }

  /**
   * Cross-view placement (legacy rpApplyCross): paged sources by page + in-page ratio, everything
   * else by the loose content key of the stored signature. Never switches the view.
   */
  async function applyCross(pos, canPlace = () => true) {
    if (!hasGeometry() || !canPlace()) return false;
    const at = pos?.at;
    if (!at) return false;
    const current = kind();
    const page = Number.isFinite(at.page) ? { page: at.page, rel: Number.isFinite(at.prel) ? at.prel : (at.rel || 0) } : null;
    if (current === 'tp') {
      const tr = view.translateController;
      if (tr.mode === 'both') view.setSplitDriver?.('tp');
      return (page && tr.placePage(page)) || (Boolean(at.sig) && tr.placeSig(at)) || false;
    }
    if (page && current === 'pdf') return applyPdf(page);
    if (typeof at.sig === 'string' && at.sig) {
      if (current === 'text') return applyTextLoose(at);
      if (current === 'md') return applyMd(at);
      if (current === 'orig') return frame.goto({ sig: at.sig, rel: at.rel });
    }
    return false;
  }

  function viewStamp() {
    return `${kind()}:${view.previewMode ?? ''}:${view.translateController?.mode ?? ''}`;
  }

  /** Whether a scroll event target is the element that carries the reading position. */
  function isScrollTarget(target) {
    const current = box();
    if (!target) return false;
    if (view.translateController?.mode === 'both' && view.translateController?.on && view.translateController?.active) {
      return target === (view.splitDriver === 'pdf' ? renderedPane : current);
    }
    return target === current;
  }

  return {
    kind, box, visible, hasGeometry, loaded, snapshot, restoreTranslate, applyLight, applyCross, viewStamp, isScrollTarget,
    resetCache() { looseMap = null; inheritedTp = null; view.setInheritedTranslate?.(false); },
  };
}
