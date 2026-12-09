// Two-stage parse layer for page translation. Stage 1 turns a page image plus its text layer into
// English Markdown blocks separated by `@@B` lines; stage 2 turns numbered English blocks into
// Chinese blocks keyed by `@@N`. This module folds sentences split by page breaks or display math
// into one sent block, restores them afterwards, masks the reference section, checks per-block
// prose echoes and splits the cross-page sentence back onto both pages. Pure functions over
// strings and page records; `pages` is the ordered list of page units of the current document.
import { checkableProse } from './prose.js';

/** Characters of neighbour-page context sent with stage 2 (each side). */
export const CTX_CHARS = 600;
/** Characters of the next page's head appended to an unfinished last block (overfill). */
export const OVERLAP_CHARS = 400;

// Seam markers: a sentence cut by a page turn, a figure, a table or display math.
const CONT_RE = /^\[\[(PAGE|FIG|TAB|EQ)-CONT\]\]$/;
const NOT_FIG = '(?!(?:FIGURE|FIG|TABLE|TAB|图|表|图表)\\])';
// Shape-based (models translate marker names); figure markers belong to FIG_ANY. Global: replace() only.
export const CONT_ANY = new RegExp(
  '\\[\\[(?:PAGE|FIG|TAB|EQ)-CONT\\]\\]'
  + '|^\\s*\\[\\[' + NOT_FIG + '[^\\][\\s]{1,10}\\]\\]'
  + '|^\\s*\\[(?!\\d+\\])' + NOT_FIG + '[^\\][\\s]{1,10}\\](?=\\s|$)'
  + '|^[ \\t]*@@(?:PAGE|FIG|TAB|EQ)-CONT[ \\t]*$', 'gm');
/** Figure placeholder markers by shape (including translated names). Global: replace()/split() only. */
export const FIG_ANY = /\[\[(?!(?:PAGE|FIG|TAB|EQ)-CONT\]\])[^\][\s]{1,12}\]\]/g;
const MID_CONT = /\[\[(?:FIG|TAB|EQ)-CONT\]\]|^[ \t]*@@(?:FIG|TAB|EQ)-CONT[ \t]*$/gm;
export const PAGE_CONT = /\[\[PAGE-CONT\]\]/;
const S1_AT_CONT = /^@@((?:PAGE|FIG|TAB|EQ)-CONT)$/gm;
const FENCE = /^\s*(```|~~~)/;
const EQ_BLOCK = /^\s*\$\$/;
const DISPLAY_MATH = /\$\$[\s\S]*?\$\$/g;
const LIST_ITEM = /^\s*([-*+]|\d+[.)])\s+/;

const hasText = (value) => typeof value === 'string' && value.trim() !== '';

/** Collapse whitespace for context strings. */
export function ctxClean(s) {
  return String(s || '').replace(/\s+/g, ' ').trim();
}

/** Drop every seam marker and trim. */
export function contClean(s) {
  return String(s || '').replace(CONT_ANY, '').trim();
}

/** Stage-1 output to blocks: split on anchored `@@B` lines (`@@EN` is a prefix of `@@END`). */
export function parseEnBlocks(txt) {
  return String(txt).split(/^@@B$/m).map((s) => s.trim()).filter(Boolean);
}

/** Normalize `@@EQ-CONT`-style whole-line seam drift to the `[[EQ-CONT]]` protocol spelling. */
export function canonS1(txt) {
  return String(txt || '').replace(S1_AT_CONT, '[[$1]]');
}

/** Stage-2 output to Map(id -> Chinese block) keyed by `@@N` id, never by position. */
export function parseZhBlocks(txt) {
  const out = new Map();
  const re = /^@@(\d+)$\n?([\s\S]*?)(?=^@@\d+$|$(?![\s\S]))/gm;
  let m;
  while ((m = re.exec(String(txt))) !== null) {
    const zh = (m[2] || '').trim();
    if (zh) out.set(Number(m[1]), zh);
  }
  return out;
}

/** Serialize Map(id -> text) back into the `@@N` stream, ascending by id. */
export function zhStream(map) {
  return [...map].sort((a, b) => a[0] - b[0]).map(([id, text]) => '@@' + id + '\n' + text).join('\n');
}

/** Index ranges inside $…$, $$…$$, `…` and [[…]] where a split must never fall. */
function banSpans(s) {
  const ban = [];
  const banRe = /\$\$[\s\S]*?\$\$|\$[^$\n]*\$|`[^`]*`|\[\[[^\]]*\]\]/g;
  let bm;
  while ((bm = banRe.exec(s)) !== null) ban.push([bm.index, bm.index + bm[0].length]);
  return ban;
}

const safeAt = (ban) => (i) => !ban.some(([a, b]) => a < i && i < b);

/**
 * Split text at the punctuation nearest the length ratio enTailLen:enHeadLen (sentence end, then
 * comma, then space; table text only on line boundaries; never inside banned spans). Returns
 * [front, back]; [s, ''] when no candidate lies within 15%-85%.
 */
export function splitRatio(zh, enTailLen, enHeadLen) {
  const s = String(zh || '');
  if (!s) return ['', ''];
  const target = Math.floor(s.length * enTailLen / Math.max(1, enTailLen + enHeadLen));
  const safe = safeAt(banSpans(s));
  const lines = s.split('\n');
  if (lines.some((l) => /^\s*\|/.test(l))) {
    let pos = 0;
    let best = -1;
    let bestd = Infinity;
    for (const l of lines) {
      pos += l.length + 1;
      const d = Math.abs(pos - target);
      if (d < bestd && safe(pos)) { best = pos; bestd = d; }
    }
    if (best >= 0) return [s.slice(0, best).trimEnd(), s.slice(best).trimStart()];
  }
  for (const pat of [/[。！？；]/g, /[，、,]/g, /\s/g]) {
    const cands = [];
    let m;
    while ((m = pat.exec(s)) !== null) {
      const i = m.index + m[0].length;
      if (safe(i)) cands.push(i);
    }
    if (!cands.length) continue;
    const best = cands.reduce((a, b) => (Math.abs(b - target) < Math.abs(a - target) ? b : a));
    if (best / s.length > 0.15 && best / s.length < 0.85) {
      return [s.slice(0, best).trimEnd(), s.slice(best).trimStart()];
    }
  }
  return [s, ''];
}

/** End index of the first sentence in the overfill text (punctuation followed by space/end), or -1. */
function ovSentEnd(ovText) {
  const m = /[.!?。！?]["'")\]]*(?=\s|$)/.exec(String(ovText || ''));
  return m ? m.index + m[0].length : -1;
}

let zhSegmenter;
function wordSegmenter() {
  if (zhSegmenter !== undefined) return zhSegmenter;
  try { zhSegmenter = new Intl.Segmenter('zh', { granularity: 'word' }); } catch { zhSegmenter = null; }
  return zhSegmenter;
}

/**
 * Split at the Intl.Segmenter word boundary nearest the ratio keepLen:dropLen (no edge gate, never
 * inside banned spans). Returns [front, back] or null when no legal boundary exists.
 */
export function wordSplit(s, keepLen, dropLen) {
  const text = String(s || '');
  if (!text) return null;
  const target = text.length * keepLen / Math.max(1, keepLen + dropLen);
  const safe = safeAt(banSpans(text));
  const seg = wordSegmenter();
  if (!seg) return null;
  const bounds = [];
  for (const w of seg.segment(text)) {
    const end = w.index + w.segment.length;
    if (end > 0 && end < text.length && safe(end)) bounds.push(end);
  }
  if (!bounds.length) return null;
  const best = bounds.reduce((a, b) => (Math.abs(b - target) < Math.abs(a - target) ? b : a));
  const back = text.slice(best).trimStart();
  return back ? [text.slice(0, best).trimEnd(), back] : null;
}

/** A block that ends mid-sentence (model seam marker, or no closing punctuation and >= 40 letters). */
export function seamAfter(block) {
  const p = String(block || '').trim();
  if (!p || FENCE.test(p)) return false;
  if (CONT_RE.test((p.split('\n').pop() || '').trim())) return true;
  if (/^#/.test(p) || /^\[\[FIGURE\]\]/.test(p)) return false;
  if (/[.!?:;)"”。！?]$/.test(p)) return false;
  if (p.endsWith('$$') || p.endsWith('|')) return false;
  return (p.match(/[A-Za-z]/g) || []).length >= 40;
}

/** Display math, a table or a figure block: the only blocks that can interrupt a sentence. */
function isInterrupter(block) {
  const p = String(block || '').trim();
  return /^\$\$/.test(p) || /^\s*\|/.test(p) || /^\[\[FIGURE\]\]/.test(p);
}

const unjoinable = (block) => isInterrupter(block) || FENCE.test(String(block || ''));

/** Overfill only when the last sent block is unfinished and the next page's head is plain prose. */
export function needOverfill(lastSent, after) {
  return Boolean(lastSent && seamAfter(lastSent) && after && !unjoinable(after));
}

const proseJoinText = (blocks, parts) => parts.map((k) => contClean(blocks[k])).filter(Boolean).join(' ');
const eqJoinText = (blocks, parts, eq) => parts.concat(eq).sort((a, b) => a - b)
  .map((k) => contClean(blocks[k])).filter(Boolean).join('\n\n');

/**
 * Fold stage-1 blocks into the blocks sent to stage 2. Returns {send, plan}; plan entries are
 * {kind:'plain', i, sendIdx} or {kind:'join', parts, mid, eq?, sendIdx}. A short [[PAGE-CONT]]
 * head joins the next block; an unfinished block interrupted by display math travels with the math
 * (eq); one interrupted by a table or figure is joined around it (mid, not sent). `keep` indexes
 * (reference blocks) are always plain.
 */
export function foldCont(blocks, keep = new Set()) {
  const send = [];
  const plan = [];
  let i = 0;
  while (i < blocks.length) {
    const b = blocks[i];
    if (keep.has(i)) {
      plan.push({ kind: 'plain', i, sendIdx: send.length });
      send.push(b);
      i++;
      continue;
    }
    if (PAGE_CONT.test(b) && i + 1 < blocks.length && b.replace(CONT_ANY, '').trim().length < 80
        && !keep.has(i + 1) && !unjoinable(blocks[i + 1])) {
      plan.push({ kind: 'join', parts: [i, i + 1], mid: [], sendIdx: send.length });
      send.push([b, blocks[i + 1]].map((x) => x.replace(CONT_ANY, '').trim()).filter(Boolean).join(' '));
      i += 2;
      continue;
    }
    if (seamAfter(b) && i + 2 < blocks.length && isInterrupter(blocks[i + 1])
        && !keep.has(i + 1) && !keep.has(i + 2) && !FENCE.test(blocks[i + 2])) {
      const parts = [i];
      const mid = [i + 1];
      let j = i + 2;
      for (;;) {
        parts.push(j);
        if (seamAfter(blocks[j]) && j + 2 < blocks.length && !keep.has(j + 1) && !keep.has(j + 2)
            && isInterrupter(blocks[j + 1]) && !FENCE.test(blocks[j + 2])) {
          mid.push(j + 1);
          j += 2;
        } else break;
      }
      if (mid.every((m) => EQ_BLOCK.test(blocks[m]))) {
        plan.push({ kind: 'join', parts, mid: [], eq: mid, sendIdx: send.length });
        send.push(eqJoinText(blocks, parts, mid));
      } else {
        plan.push({ kind: 'join', parts, mid, sendIdx: send.length });
        send.push(proseJoinText(blocks, parts));
      }
      i = j + 1;
      continue;
    }
    plan.push({ kind: 'plain', i, sendIdx: send.length });
    send.push(b);
    i++;
  }
  return { send, plan };
}

/** Whether a stage-1 page has a sentence folded together with its display math. */
export function hasEqJoin(en) {
  return foldCont(parseEnBlocks(en)).plan.some((p) => p.eq && p.eq.length);
}

/** Split one Chinese sentence into lens.length pieces by English length ratios (punctuation, then words). */
function ratioPieces(s, lens) {
  const out = [];
  let rest = String(s || '').replace(/[ \t]{2,}/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
  for (let i = 0; i < lens.length - 1; i++) {
    const tail = lens.slice(i + 1).reduce((a, b) => a + b, 0);
    let cut = splitRatio(rest, lens[i], tail);
    if (!cut[1]) cut = wordSplit(rest, lens[i], tail) || [rest, ''];
    out.push(cut[0].trim());
    rest = cut[1].trim();
  }
  out.push(rest);
  return out;
}

/**
 * Inverse of foldCont: spread stage-2 output (Map sendIdx+1 -> text) back over the original block
 * order with the matching English. zh[i] === '' means merged into an earlier block; null means no
 * translation. Display math sent with a sentence is swapped back to the English source when the
 * formula count matches, otherwise the sentence is split by ratio around the formulas.
 */
export function pairUp(blocks, plan, zhMap) {
  const zh = new Array(blocks.length).fill(null);
  const en = blocks.slice();
  for (const p of plan) {
    const z = zhMap.get(p.sendIdx + 1);
    if (p.kind === 'plain') {
      zh[p.i] = z || null;
      continue;
    }
    for (let k = 1; k < p.parts.length; k++) { zh[p.parts[k]] = ''; en[p.parts[k]] = ''; }
    const eq = p.eq || [];
    if (eq.length) {
      const got = z ? (z.match(DISPLAY_MATH) || []).length : 0;
      if (!z || got === eq.length) {
        let n = 0;
        zh[p.parts[0]] = z ? z.replace(DISPLAY_MATH, () => blocks[eq[n++]].trim()) : null;
      } else {
        const pieces = ratioPieces(z.replace(DISPLAY_MATH, ' '), p.parts.map((k) => contClean(blocks[k]).length));
        const seq = [];
        pieces.forEach((s, k) => {
          if (s) seq.push(s);
          if (k < eq.length) seq.push(blocks[eq[k]].trim());
        });
        zh[p.parts[0]] = seq.join('\n\n');
      }
      en[p.parts[0]] = eqJoinText(blocks, p.parts, eq);
      for (const m of eq) { zh[m] = ''; en[m] = ''; }
      continue;
    }
    zh[p.parts[0]] = z || null;
    en[p.parts[0]] = proseJoinText(blocks, p.parts);
    for (const m of p.mid) { zh[m] = blocks[m]; en[m] = blocks[m]; }
  }
  return { zh, en };
}

/** Strip seam markers from both languages; report whether (and where) the page continues the previous one. */
export function stripSeams(merged) {
  const contRe = new RegExp(CONT_ANY.source);
  const pageMark = (s) => contRe.test(String(s || '').replace(MID_CONT, ''));
  const strip = (s) => String(s || '').replace(CONT_ANY, '').replace(/^\s+/, '');
  let cont = false;
  let contIdx = -1;
  for (let i = 0; i < merged.length; i++) {
    if (contIdx < 0 && (pageMark(merged[i].md) || pageMark(merged[i].en))) {
      cont = true;
      contIdx = i;
    }
    merged[i] = { ...merged[i], md: strip(merged[i].md), en: strip(merged[i].en) };
  }
  if (merged.length && !merged[0].md.trim()) {
    merged.shift();
    if (contIdx >= 0) contIdx--;
  }
  return { cont, contIdx };
}

/** The page `delta` positions away from `u` in the page list, or null. */
export function neighbour(pages, u, delta) {
  const i = Array.isArray(pages) ? pages.indexOf(u) : -1;
  return i >= 0 ? (pages[i + delta] || null) : null;
}

/** Head or tail block of a page's stage-1 output, joined forward until a sentence ends (head only). */
function s1Edge(page, which) {
  if (!page || !page.en) return '';
  const blocks = parseEnBlocks(page.en);
  if (!blocks.length) return '';
  if (which !== 'head') return ctxClean(blocks[blocks.length - 1].replace(CONT_ANY, ''));
  let head = ctxClean(blocks[0].replace(CONT_ANY, ''));
  for (let i = 1; i < blocks.length && head.length < OVERLAP_CHARS
       && ovSentEnd(head.slice(0, OVERLAP_CHARS)) < 0 && !/[.!?:;)"”。！？]$/.test(head); i++) {
    const nx = blocks[i];
    if (/^#/.test(nx) || unjoinable(nx)) break;
    head = ctxClean(head + ' ' + nx.replace(CONT_ANY, ''));
  }
  return head;
}

/** First CTX_CHARS of the next page's text layer (cache-key input; never the stage-1 output). */
function nextHead(pages, u) {
  const next = neighbour(pages, u, 1);
  return next ? ctxClean(next.text).slice(0, CTX_CHARS) : '';
}

// ── Reference section mask: a document interval opened by a References heading ─────────────────
/** Classify a heading line: {ref:true|false|null, level} or null when the line is not a heading. */
function referenceHeading(line) {
  const raw = String(line || '').trim();
  const mark = /^(#{1,6})\s+/.exec(raw);
  const clean = raw.replace(/^#{1,6}\s+/, '').replace(/\s+#+\s*$/, '').replace(/\*\*|__/g, '');
  const number = /^(\d+(?:\.\d+)*[.)]?|[IVXLCDM]+[.)]?|[A-Z][.)])\s+/.exec(clean);
  const level = mark ? mark[1].length : 2 + (number ? (number[1].replace(/[.)]$/, '').match(/\./g) || []).length : 0);
  const text = (number ? clean.slice(number[0].length) : clean).trim();
  if (/^(?:references|bibliography|参考文献)\s*[:：]?$/i.test(text)) return { ref: true, level };
  if (/^(?:appendi(?:x|ces)(?:\s+[A-Z0-9]+)?(?:\s*[:：.-]?\s+[^.!?]{1,100})?|supplement(?:ary)?(?:\s+(?:material|information))?(?:\s*[:：.-]?\s+[^.!?]{1,100})?|acknowledg(?:e)?ments?|附录[^。！？]{0,100}|补充材料[^。！？]{0,100}|致谢)\s*$/i.test(text)) {
    return { ref: false, level };
  }
  const numbered = number && (/[A-Z]/.test(number[1]) || /^\d{1,2}(?:\.\d+)*[.)]?$/.test(number[1]))
    && /^[\p{L}][\p{L}\p{M} \t:：-]{0,100}$/u.test(text) && text.trim().split(/\s+/).length <= 12;
  return mark || numbered ? { ref: null, level } : null;
}

function applyHeadings(state, headings) {
  let next = state;
  for (const h of headings) {
    if (h.ref === true) next = { on: true, level: h.level };
    else if (h.ref === false || (next.on && h.level <= next.level)) next = { on: false, level: 2 };
  }
  return next;
}

function referenceStep(state, text) {
  const headings = [];
  for (const line of String(text || '').split('\n')) {
    const h = referenceHeading(line);
    if (h) headings.push(h);
  }
  return applyHeadings(state, headings);
}

const refEffects = new WeakMap();
const refExits = new WeakMap();

function referencePageEffect(p) {
  const text = String((p.refText !== undefined ? p.refText : p.text) || '');
  const en = String(p.en || '');
  const cached = refEffects.get(p);
  if (cached && cached.text === text && cached.en === en) return cached;
  const hasBoundary = text.split('\n').some((line) => referenceHeading(line));
  const src = hasBoundary ? text : (en || text);
  const headings = src.split('\n').map(referenceHeading).filter(Boolean);
  const effect = { text, en, headings };
  refEffects.set(p, effect);
  return effect;
}

/** Indexes of `blocks` that fall inside the References section, inherited across earlier pages. */
export function referenceMask(pages, u, blocks) {
  let state = { on: false, level: 2 };
  if (u && Array.isArray(pages)) {
    for (const p of pages) {
      if (p === u || p.page >= u.page) break;
      const eff = referencePageEffect(p);
      const c = refExits.get(p);
      if (c && c.pages === pages && c.eff === eff && c.inOn === state.on && c.inLevel === state.level) {
        state = c.out;
      } else {
        const out = applyHeadings(state, eff.headings);
        refExits.set(p, { pages, eff, inOn: state.on, inLevel: state.level, out });
        state = out;
      }
    }
  }
  const keep = new Set();
  const raw = String((u && (u.refText !== undefined ? u.refText : u.text)) || '');
  const norm = (s) => String(s).toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
  const lines = raw.split('\n');
  const normLines = lines.map(norm);
  let cursor = 0;
  for (let i = 0; i < blocks.length; i++) {
    const needle = norm(blocks[i]).slice(0, 48);
    if (needle.length >= 20) {
      const at = normLines.findIndex((line, j) => j >= cursor && line.includes(needle));
      if (at >= 0) { state = referenceStep(state, lines.slice(cursor, at).join('\n')); cursor = at + 1; }
    }
    state = referenceStep(state, blocks[i]);
    if (state.on) keep.add(i);
  }
  return keep;
}

/**
 * Read-only neighbour context for stage 2: the facing page's stage-1 edge block, falling back to
 * the text layer; blank when that edge is inside the reference section.
 */
export function s1Ctx(pages, u) {
  const prev = neighbour(pages, u, -1);
  const next = neighbour(pages, u, 1);
  const edgeBlocks = (p) => (!p ? [] : p.en ? parseEnBlocks(p.en)
    : String(p.refText !== undefined ? p.refText : p.text || '').split('\n').filter((s) => s.trim()));
  const prevBlocks = edgeBlocks(prev);
  const nextBlocks = edgeBlocks(next);
  const beforeRef = prevBlocks.length && referenceMask(pages, prev, prevBlocks).has(prevBlocks.length - 1);
  const afterRef = nextBlocks.length && referenceMask(pages, next, nextBlocks).has(0);
  const before = s1Edge(prev, 'tail') || ctxClean(u.prevTail);
  const after = s1Edge(next, 'head') || nextHead(pages, u);
  return { before: beforeRef ? '' : before.slice(-CTX_CHARS), after: afterRef ? '' : after.slice(0, CTX_CHARS) };
}

// ── Per-block prose check ─────────────────────────────────────────────────────────────────────
/** 1-based ids of blocks with checkable prose, skipping `keep` (0-based) and `skip` (1-based) ids. */
function checkableBlockIds(enBlocks, keep = new Set(), skip = new Set()) {
  const ids = [];
  for (let i = 1; i <= enBlocks.length; i++) {
    if (keep.has(i - 1) || skip.has(i)) continue;
    if (checkableProse(contClean(enBlocks[i - 1]), '').checkable) ids.push(i);
  }
  return ids;
}

function missedIds(enBlocks, ids, zhMap) {
  return ids.filter((id) => {
    const z = zhMap.get(id);
    return !hasText(z) || checkableProse(contClean(enBlocks[id - 1]), contClean(z)).echoed;
  });
}

/** Restore stage-2 output onto the page and blank reference blocks (shared by screen and cache gate). */
function pagePairs(pages, u, blocks, zhMap, refPlan) {
  const keep = referenceMask(pages, u, blocks);
  const { plan } = foldCont(blocks, new Set(Array.isArray(refPlan) ? refPlan : []));
  const paired = pairUp(blocks, plan, zhMap);
  if (keep.has(blocks.length - 1)) { u.ovLen = 0; u.ovText = ''; }
  for (const i of keep) { paired.zh[i] = blocks[i]; paired.en[i] = ''; }
  return { ...paired, keep, plan };
}

/**
 * Per-block echo check of a restored page. Returns {en, keep, plan, mergedAway, zhMap, miss,
 * echoed, allMissed}: miss lists checkable block ids without Chinese; echoed those present but
 * English; allMissed when every checkable block missed.
 */
export function checkPageProse(pages, u, blocks, restored, refPlan) {
  const { zh, en, keep, plan } = pagePairs(pages, u, blocks, restored, refPlan);
  const mergedAway = new Set();
  const zhMap = new Map();
  zh.forEach((z, i) => {
    if (z === '') mergedAway.add(i + 1);
    else if (z) zhMap.set(i + 1, z);
  });
  const notSent = new Set(mergedAway);
  for (const p of plan) for (const i of p.mid || []) notSent.add(i + 1);
  const checkable = checkableBlockIds(en, keep, notSent);
  const miss = missedIds(en, checkable, zhMap);
  const echoed = miss.filter((id) => zhMap.has(id));
  const allMissed = checkable.length > 0 && miss.length === checkable.length;
  return { en, keep, plan, mergedAway, zhMap, miss, echoed, allMissed };
}

/** Map original block ids (1-based) to the stage-2 send ids that carry them. */
export function proseSendIds(check, ids) {
  const wanted = new Set(ids);
  return check.plan.filter((p) => wanted.has((p.kind === 'plain' ? p.i : p.parts[0]) + 1)).map((p) => p.sendIdx + 1);
}

// ── Cross-page sentence: split one authoritative translation back onto both pages ─────────────
function cutOpenOverlap(last, ovLen, nextHeadMd) {
  const s = String(last.md || '');
  if (!s) return false;
  const enLen = Math.max(1, (last.en || '').length);
  const p = Math.floor(s.length * enLen / (enLen + ovLen));
  let cut = -1;
  const h = String(nextHeadMd || '').replace(CONT_ANY, '').trim();
  if (h) {
    const lo = Math.max(0, p - 15);
    const b = h.slice(0, 2 * (s.length - lo) + 40);
    for (let i = lo; i + 4 <= s.length; i++) {
      const g = s.slice(i, i + 4);
      if (/[一-鿿][^一-鿿]*[一-鿿]/.test(g) && b.includes(g)) { cut = i; break; }
    }
  }
  let kept;
  if (cut >= 0) {
    if (!safeAt(banSpans(s))(cut)) return false;
    kept = s.slice(0, cut).trimEnd();
  } else {
    const ws = wordSplit(s, enLen, ovLen);
    if (!ws) return false;
    kept = ws[0];
  }
  if (!kept) return false;
  last.md = kept;
  return true;
}

/**
 * Trim the overfill out of the page's last block: cut the extra translation at the sentence end
 * nearest the overfill's first sentence, then split the kept text at the page-boundary ratio on a
 * word boundary; the back half goes to u.ovSplit for the next page. Every failure leaves the
 * block untouched (duplication is tolerable, dropped text is not).
 */
export function trimOverlap(u, merged, ovTextOpt, nextHeadMd) {
  if (u) { u.ovSplit = ''; u.ovOpen = false; }
  if (!u || !u.ovLen || !merged || !merged.length) return false;
  const last = merged[merged.length - 1];
  if (!last || !last.md || last.fallback) return false;
  const ovText = ovTextOpt !== undefined ? String(ovTextOpt) : String(u.ovText || '');
  if (ovText.length !== u.ovLen - 1) return false;
  const se = ovSentEnd(ovText);
  if (se < 0) {
    if (nextHeadMd == null) u.ovOpen = true;
    return cutOpenOverlap(last, ovText.length, nextHeadMd);
  }
  const enLen = Math.max(1, (last.en || '').length);
  const dropEn = ovText.length - se;
  let kept = last.md;
  if (dropEn > 0) {
    const s = last.md;
    const target = Math.floor(s.length * (enLen + 1 + se) / (enLen + 1 + se + dropEn));
    const safe = safeAt(banSpans(s));
    const pat = /[。！？.!?][”’")\]）】》」』]*/g;
    let best = -1;
    let bestd = Infinity;
    let m;
    while ((m = pat.exec(s)) !== null) {
      const i = m.index + m[0].length;
      if (i >= s.length) break;
      const d = Math.abs(i - target);
      if (safe(i) && d < bestd) { best = i; bestd = d; }
    }
    if (best < 0) return false;
    kept = s.slice(0, best).trimEnd();
  }
  const ws = wordSplit(kept, enLen, 1 + se);
  if (!ws) return false;
  last.md = ws[0];
  u.ovSplit = ws[1];
  return true;
}

/**
 * Replace the duplicated first sentence of this page's continuation block with the previous page's
 * back half (prev.ovSplit). Fails toward keeping this page's own translation.
 */
export function replaceDupeHead(u, merged, prevPg) {
  if (!u || !u.cont || u.contIdx < 0 || !merged || !merged[u.contIdx]) return false;
  if (!prevPg || typeof prevPg.ovSplit !== 'string' || !prevPg.ovSplit) return false;
  const dupe = merged[u.contIdx];
  if (!dupe.md || dupe.fallback) return false;
  const zhEnd = /[。！？][”’")\]）】》」』]*/.exec(dupe.md);
  if (!zhEnd) { dupe.md = prevPg.ovSplit; return true; }
  const rest = dupe.md.slice(zhEnd.index + zhEnd[0].length).trim();
  dupe.md = rest ? prevPg.ovSplit + rest : prevPg.ovSplit;
  return true;
}

/** First stage-2 block of a page (pre-strip), or null when the page has no translation yet. */
function headZhOf(p) {
  if (!p || !p.zh) return null;
  const m = parseZhBlocks(p.zh);
  return m.size ? m.get(Math.min(...m.keys())) || null : null;
}

/** Pair list items one-to-one when both sides are pure lists of equal length (>= 2 items). */
export function pairListItems(b) {
  const md = String(b.md || '');
  const en = String(b.en || '');
  if (!md || !en) return null;
  const zl = md.split('\n').filter((l) => l.trim());
  const el = en.split('\n').filter((l) => l.trim());
  if (zl.length < 2 || zl.length !== el.length) return null;
  if (!zl.every((l) => LIST_ITEM.test(l)) || !el.every((l) => LIST_ITEM.test(l))) return null;
  return zl.map((l, i) => ({ md: l, en: el[i] }));
}

/** Strip a list item marker (the <li> draws its own). */
export function stripListMarker(s) {
  return String(s || '').replace(LIST_ITEM, '');
}

/**
 * Compose a painted page from {en, zh}: per-block {en, md, origIdx, fallback?} with missing or
 * echoed blocks falling back to English, page-number blocks dropped, the overfill trimmed and the
 * duplicated continuation head replaced. Mutates u.cont/contIdx/ovSplit/ovOpen. Returns
 * {status:'ok', merged} | {status:'empty'} | {status:'untranslated'}.
 */
export function composePage(pages, u, res) {
  const enBlocks = parseEnBlocks(res.en);
  if (!enBlocks.length) return { status: 'empty' };
  const { en: enArr, keep, mergedAway, zhMap, miss, allMissed } =
    checkPageProse(pages, u, enBlocks, parseZhBlocks(res.zh), u.refplan);
  if (allMissed && miss.some((id) => zhMap.has(id))) return { status: 'untranslated' };
  const missSet = new Set(miss);
  const merged = enBlocks.map((e, i) => {
    if (mergedAway.has(i + 1)) return null;
    const z = zhMap.get(i + 1);
    const en = keep.has(i) ? '' : (enArr[i] || e);
    return z && !missSet.has(i + 1) ? { en, md: z, origIdx: i } : { en: '', md: en, fallback: true, origIdx: i };
  }).filter(Boolean)
    .filter((b) => !(/^\s*\d{1,4}\s*$/.test(b.en || '') && /^\s*\d{1,4}\s*$/.test(b.md || '')));
  trimOverlap(u, merged, undefined, headZhOf(neighbour(pages, u, 1)));
  const seam = stripSeams(merged);
  u.cont = seam.cont;
  u.contIdx = seam.contIdx;
  if (u.cont && keep.has(enBlocks.findIndex((e) => PAGE_CONT.test(e)))) { u.cont = false; u.contIdx = -1; }
  replaceDupeHead(u, merged, neighbour(pages, u, -1));
  return { status: 'ok', merged };
}
