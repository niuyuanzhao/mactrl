// Two-stage parse layer for page translation. Stage 1 turns a page image plus its text layer into
// English Markdown blocks separated by `@@B` lines; stage 2 turns numbered English blocks into
// Chinese blocks keyed by `@@N`. This module folds sentences split by display math, figures or
// tables into one sent block, decides cross-page seams from both pages' labelled stage-1 blocks
// (stage 1 sees one page only), restores stage-2 output, masks the reference section, checks
// per-block prose echoes and splits the cross-page sentence back onto both pages. Pure functions
// over strings and page records; `pages` is the ordered list of page units of the current document.
import {
  closeInlineMath, divideTables, inspectMath, mathStructureError, normalizeMath, stageOneMathError,
} from '../shared/md-rules.js';
import { backfillEquationLabels } from './pdf-extract.js';
import { checkableProse } from './prose.js';

/** Characters of neighbour-page context sent with stage 2 (each side). */
export const CTX_CHARS = 600;
/** Characters of the next page's head appended to an unfinished last block (overfill). */
export const OVERLAP_CHARS = 400;

// Seam markers: a sentence cut by a page turn, a figure, a table or display math.
const CONT_RE = /^\[\[(PAGE|FIG|TAB|EQ)-CONT\]\]$/;
const NOT_FIG = '(?!(?:FIGURE|FIG|TABLE|TAB|图|表|图表|MATH-\\d+-\\d+)\\])';
// Shape-based (models translate marker names); figure markers belong to FIG_ANY. Global: replace() only.
export const CONT_ANY = new RegExp(
  '\\[\\[(?:PAGE|FIG|TAB|EQ)-CONT\\]\\]'
  + '|^\\s*\\[\\[' + NOT_FIG + '[^\\][\\s]{1,10}\\]\\]'
  + '|^\\s*\\[(?!\\d+\\])' + NOT_FIG + '[^\\][\\s]{1,10}\\](?=\\s|$)'
  + '|^[ \\t]*@@(?:PAGE|FIG|TAB|EQ)-CONT[ \\t]*$', 'gm');
/** Figure placeholder markers by shape (including translated names). Global: replace()/split() only. */
export const FIG_ANY = /\[\[(?!(?:PAGE|FIG|TAB|EQ)-CONT\]\]|MATH-\d+-\d+\]\])[^\][\s]{1,12}\]\]/g;
const MID_CONT = /\[\[(?:FIG|TAB|EQ)-CONT\]\]|^[ \t]*@@(?:FIG|TAB|EQ)-CONT[ \t]*$/gm;
const S1_AT_CONT = /^@@((?:PAGE|FIG|TAB|EQ)-CONT)$/gm;
const FENCE = /^\s*(```|~~~)/;
const EQ_BLOCK = /^\s*\$\$/;
const MATH_PLACEHOLDER_RE = /\[\[MATH-(\d+)-(\d+)\]\]/g;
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

const PAGE_NUMBER = /^\s*\d{1,4}\s*$/;
const MARKDOWN_FENCE_INFO = /^(?:markdown|md|gfm)$/i;
const ZH_SLOT_LINE = /^@@(\d+)$/m;

function fenceLine(line) {
  const m = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  return m && (m[1][0] !== '`' || !m[2].includes('`'))
    ? { mark: m[1], info: m[2].replace(/^[ \t]+|[ \t]+$/g, '') } : null;
}

// Use the math parser's opaque code ranges; only inspect the two delimiter lines.
function* codeFences(value) {
  if (!value.includes('```') && !value.includes('~~~')) return;
  const text = value.replace(/\r\n/g, '\n');
  for (const [start, end] of inspectMath(text).code) {
    if (start && text[start - 1] !== '\n') continue;
    const raw = text.slice(start, end).replace(/\n$/, '');
    const first = raw.indexOf('\n');
    const open = fenceLine(first < 0 ? raw : raw.slice(0, first));
    if (!open) continue;
    const last = raw.lastIndexOf('\n');
    const close = last < 0 ? null : fenceLine(raw.slice(last + 1));
    const closed = Boolean(close && !close.info && close.mark[0] === open.mark[0] && close.mark.length >= open.mark.length);
    yield { info: open.info, start, end, closed, body: first < 0 ? '' : raw.slice(first + 1, closed ? last : undefined) };
  }
}

// A plain fence is only a wrapper when a protocol marker is inside it. Require the actual
// closing delimiter to be the last line, so separate code blocks cannot masquerade as one wrapper.
function unwrapMarkdownFence(text, marker, prefix = '') {
  const trimmed = text.replace(/\r\n/g, '\n').trim();
  const lead = trimmed.startsWith(prefix) ? prefix : '';
  const payload = trimmed.slice(lead.length).trimStart();
  const open = fenceLine(payload.split('\n', 1)[0]);
  if (!open || (open.info ? !MARKDOWN_FENCE_INFO.test(open.info) : !marker)) return text;
  const fence = codeFences(payload).next().value;
  if (!fence || fence.start || fence.end !== payload.length) return text;
  if (marker && (!fence.closed || !marker.test(fence.body))) return text;
  return lead + fence.body.trim();
}

function fenceError(text, source) {
  for (const fence of codeFences(text)) {
    if (MARKDOWN_FENCE_INFO.test(fence.info.split(/[ \t]/, 1)[0])) return 'unexpected_code_fence';
    if (!fence.closed) return 'unclosed_code_fence';
    if (source !== undefined && codeFences(source).next().done) return 'unexpected_code_fence';
  }
  return '';
}

function stripLoneFence(text, source) {
  if (!codeFences(source).next().done) return text;
  const fences = [...codeFences(text)];
  if (fences.length !== 1 || fences[0].closed) return text;
  const { start, info } = fences[0];
  if (info && !MARKDOWN_FENCE_INFO.test(info)) return text;
  const normalized = text.replace(/\r\n/g, '\n');
  const newline = normalized.indexOf('\n', start);
  const clean = normalized.slice(0, start) + (newline < 0 ? '' : normalized.slice(newline + 1));
  return clean.trim() || text;
}

const TEXT_GROUP = /\\(text|textrm|textup|textnormal|mbox|textit|textbf)\s*\{/y;
const TEXT_MARK = { textit: '*', textbf: '**' };
const SPACING = '(?:\\s|~|\\\\(?:qquad|quad|[,;:! ]))*';
const EDGE_SPACING = new RegExp(`^${SPACING}|${SPACING}$`, 'g');
const wordCount = (text) => (text.match(/\p{L}{2,}/gu) ?? []).length;

/** A formula split at its outermost \text{…} groups as {prose, words}; null when it is laid out as math. */
function proseOfFormula(tex) {
  if (/\\begin\s*\{|\\\\|(?<!\\)&|\\tag\b/.test(tex)) return null;
  const parts = [];
  let words = 0;
  const math = (raw) => {
    const body = raw.replace(EDGE_SPACING, '');
    if ((body.match(/\\left(?![a-zA-Z])/g) ?? []).length !== (body.match(/\\right(?![a-zA-Z])/g) ?? []).length) return false;
    const [, core, stop = ''] = /^([\s\S]*?)((?<!\\)[.,;:])?$/.exec(body);
    if (body) parts.push(core ? ` $${core.trim()}$${stop} ` : stop);
    return true;
  };
  let depth = 0;
  let from = 0;
  for (let i = 0; i < tex.length; i++) {
    if (tex[i] === '{') depth++;
    else if (tex[i] === '}') depth--;
    if (tex[i] !== '\\') continue;
    TEXT_GROUP.lastIndex = i;
    const open = depth === 0 ? TEXT_GROUP.exec(tex) : null;
    if (!open) { i++; continue; }
    let close = TEXT_GROUP.lastIndex;
    for (let inner = 1; close < tex.length; close++) {
      if (tex[close] === '\\') close++;
      else if (tex[close] === '{') inner++;
      else if (tex[close] === '}' && --inner === 0) break;
    }
    const text = tex.slice(TEXT_GROUP.lastIndex, close).replace(/\\([%&#_$])/g, '$1');
    if (close >= tex.length || /\\|\$/.test(text) || !math(tex.slice(from, i))) return null;
    const mark = text.trim() ? TEXT_MARK[open[1]] ?? '' : '';
    parts.push(mark ? text.replace(/^(\s*)([\s\S]*?)(\s*)$/, `$1${mark}$2${mark}$3`) : text);
    words += wordCount(text);
    i = close;
    from = close + 1;
  }
  if (!math(tex.slice(from))) return null;
  const prose = parts.join('').replace(/\s+/g, ' ').replace(/ ([.,;:)])/g, '$1').trim();
  return inspectMath(prose).error ? null : { prose, words };
}

/**
 * Prose that stage 1 wrote as display math (an italic theorem statement, one $$\text{…}$$ per printed
 * line) back to one paragraph with inline math: a formula is copied, never translated. A run counts when
 * one of its lines has at least six words outside the math; its shorter lines need three.
 */
function proseBlocks(blocks) {
  const readable = blocks.map((b) => {
    if (!/\\(?:text|mbox)/.test(b) || !pureDisplayBlock(b)) return null;
    const [span] = inspectMath(contClean(b)).spans;
    const line = span.label ? null : proseOfFormula(span.tex);
    return line && line.words >= 3 ? line : null;
  });
  const out = [];
  for (let i = 0; i < blocks.length; i++) {
    let end = i;
    while (readable[end]) end++;
    if (!readable.slice(i, end).some((line) => line.words >= 6)) {
      out.push(...blocks.slice(i, Math.max(end, i + 1)));
      i = Math.max(end, i + 1) - 1;
      continue;
    }
    // What follows is no equation any more, so it does not interrupt the sentence before it.
    if (out.length) out.push(out.pop().replace(/\n[ \t]*\[\[EQ-CONT\]\][ \t]*$/, ''));
    out.push(readable.slice(i, end).map((line) => line.prose)
      .reduce((text, line) => (/\p{Ll}-$/u.test(text) && /^\p{Ll}/u.test(line) ? text.slice(0, -1) + line : `${text} ${line}`)));
    i = end - 1;
  }
  return out;
}

/**
 * Canonical stage-1 text: remove protocol and Markdown-only wrappers, normalize seam markers,
 * drop standalone page numbers, separate headings from the prose that follows, and turn prose
 * written as formulas back into prose. Untouched text is returned as is, so repeated calls are stable.
 */
export function canonS1(txt, equationLabels) {
  const s = unwrapMarkdownFence(String(txt || ''), /^@@B$/m, '@@B\n').replace(S1_AT_CONT, '[[$1]]');
  const out = [];
  let changed = false;
  for (const raw of parseEnBlocks(s)) {
    const b = unwrapMarkdownFence(raw);
    if (b !== raw) changed = true;
    if (PAGE_NUMBER.test(b)) { changed = true; continue; }
    const brk = /^#/.test(b) ? b.search(/\n[ \t]*\n/) : -1;
    if (brk > 0) {
      changed = true;
      out.push(normalizeMath(b.slice(0, brk).trim()), normalizeMath(b.slice(brk).trim()));
      continue;
    }
    const norm = divideTables(normalizeMath(b));
    if (norm !== b) changed = true;
    out.push(norm);
  }
  const blocks = proseBlocks(out);
  if (blocks.length !== out.length || blocks.some((b, i) => b !== out[i])) changed = true;
  return backfillEquationLabels(changed && blocks.length ? `@@B\n${blocks.join('\n@@B\n')}` : s, equationLabels);
}

/** Validate a canonicalized Stage-1 page transcription; returns '' when structurally valid. */
export function stageOneError(en) {
  const raw = String(en || '');
  if (!/^@@B$/m.test(raw)) return 'bad_protocol';
  const blocks = parseEnBlocks(raw);
  if (!blocks.length) return 'no_blocks';
  for (const b of blocks) {
    const err = fenceError(b) || stageOneMathError(b);
    if (err) return err;
  }
  return '';
}

/** Whether a Stage-1 block is purely one valid display equation (no prose to translate). */
export function pureDisplayBlock(block) {
  const trimmed = contClean(block);
  if (!trimmed) return false;
  const parsed = inspectMath(trimmed);
  return !parsed.error && parsed.spans.length === 1 && parsed.spans[0].display
    && parsed.spans[0].start === 0 && parsed.spans[0].end === trimmed.length && !parsed.spans[0].suffix;
}

/** Replace each display equation in a Stage-2 slot with a slot-scoped literal placeholder. */
export function maskDisplayMath(text, slotId) {
  const src = String(text ?? '');
  const parsed = inspectMath(src);
  if (parsed.error) return { text: src, tokens: [] };
  const displays = parsed.spans.filter((s) => s.display);
  if (!displays.length) return { text: src, tokens: [] };
  const tokens = displays.map((s, idx) => ({
    token: `[[MATH-${slotId}-${idx + 1}]]`,
    formula: normalizeMath(src.slice(s.start, s.end)),
  }));
  let masked = src;
  for (let k = displays.length - 1; k >= 0; k--) {
    masked = masked.slice(0, displays[k].start) + tokens[k].token + masked.slice(displays[k].end);
  }
  return { text: masked, tokens };
}

/** Restore slot math; when the live slot source is supplied, also repair or reject leaked code fences. */
export function unmaskDisplayMath(reply, mask, source = undefined) {
  const raw = String(reply ?? '');
  const text = source === undefined ? raw : stripLoneFence(raw, source);
  const err = source === undefined ? '' : fenceError(text, source);
  if (err) return { ok: false, error: err, text: '' };
  const expected = Array.isArray(mask?.tokens) ? mask.tokens : [];
  const allowed = new Set(expected.map((t) => t.token));
  const counts = new Map();
  for (const m of text.matchAll(MATH_PLACEHOLDER_RE)) {
    const tok = m[0];
    if (!allowed.has(tok)) return { ok: false, error: 'unknown_math_placeholder', text: '' };
    counts.set(tok, (counts.get(tok) || 0) + 1);
  }
  if (!expected.length) return { ok: true, error: '', text };
  for (const { token } of expected) {
    const c = counts.get(token) || 0;
    if (c === 0) return { ok: false, error: 'missing_math_placeholder', text: '' };
    if (c > 1) return { ok: false, error: 'duplicate_math_placeholder', text: '' };
  }
  const probe = inspectMath(text);
  if (probe.error) return { ok: false, error: probe.error, text: '' };
  if (probe.spans.some((s) => s.display)) return { ok: false, error: 'unexpected_display_math', text: '' };
  let out = text;
  for (const { token, formula } of expected) {
    const at = out.indexOf(token);
    const before = out.slice(0, at).replace(/[ \t]+$/, '');
    const after = out.slice(at + token.length).replace(/^[ \t]+/, '');
    const pre = !before ? '' : before.endsWith('\n\n') ? '' : before.endsWith('\n') ? '\n' : '\n\n';
    const post = !after ? '' : after.startsWith('\n\n') ? '' : after.startsWith('\n') ? '\n' : '\n\n';
    out = before + pre + formula + post + after;
  }
  return { ok: true, error: '', text: out };
}

/** Lookup from Stage-2 slot id to its source text (undefined when Stage 1 has no such slot). */
function slotSources(stage1, { cut = null, refplan = null, ovt = '' } = {}) {
  const enBlocks = applyCut(parseEnBlocks(stage1), cut);
  const { send } = foldCont(enBlocks, new Set(Array.isArray(refplan) ? refplan : []));
  return (id) => (send[id - 1] !== undefined && id === send.length && ovt ? `${send[id - 1]} ${ovt}` : send[id - 1]);
}

/** Unwrap a complete cached Stage-2 reply; put back dropped closing `$` and table dividers slot by slot. */
export function repairStageTwo(stage1, zh, layout) {
  if (typeof zh !== 'string') return zh;
  const text = unwrapMarkdownFence(zh, ZH_SLOT_LINE);
  const zhMap = parseZhBlocks(text);
  const source = slotSources(stage1, layout);
  let changed = false;
  for (const [id, z] of zhMap) {
    const src = source(id);
    const fixed = divideTables(src === undefined ? z : closeInlineMath(src, z));
    if (fixed === z) continue;
    zhMap.set(id, fixed);
    changed = true;
  }
  return changed ? zhStream(zhMap) : text;
}

/** Validate cached Stage-2 output against its Stage-1 blocks; returns '' when structurally sound. */
export function stageTwoCacheError(stage1, zh, layout) {
  const text = String(zh ?? '');
  if (MATH_PLACEHOLDER_RE.test(text)) { MATH_PLACEHOLDER_RE.lastIndex = 0; return 'math_placeholder'; }
  MATH_PLACEHOLDER_RE.lastIndex = 0;
  const zhMap = parseZhBlocks(text);
  if (!zhMap.size) return fenceError(text) || inspectMath(text).error;
  const source = slotSources(stage1, layout);
  for (const [id, z] of zhMap) {
    const src = source(id);
    const err = fenceError(z, src) || (src === undefined ? '' : mathStructureError(contClean(src), contClean(z)));
    if (err) return err;
  }
  return '';
}

/**
 * Stage-2 output to [{id, text}] in reply order. An `@@N` line opens block N; any other whole-line
 * `@@NAME` (an echoed `@@CTX-AFTER` section) closes the open block, and its text belongs to no block.
 */
function zhEntries(txt) {
  const out = [];
  let cur = null;
  for (const line of unwrapMarkdownFence(String(txt), ZH_SLOT_LINE).split('\n')) {
    const id = ZH_SLOT_LINE.exec(line);
    if (id) { cur = { id: Number(id[1]), lines: [] }; out.push(cur); continue; }
    if (/^@@[A-Z][A-Z-]*$/.test(line)) { cur = null; continue; }
    if (cur) cur.lines.push(line);
  }
  return out.map((e) => ({ id: e.id, text: e.lines.join('\n').trim() }));
}

/** Stage-2 output to Map(id -> Chinese block) keyed by `@@N` id, never by position. */
export function parseZhBlocks(txt) {
  const out = new Map();
  for (const { id, text } of zhEntries(txt)) if (text) out.set(id, text);
  return out;
}

/**
 * A stage-2 reply to a request of `n` blocks as Map(1..n -> text). Ids are trusted, except when the
 * reply has exactly n blocks and its only defects are ids outside 1..n or repeated ids: then the
 * blocks are taken in reply order.
 */
export function replyBlocks(txt, n) {
  const entries = zhEntries(txt);
  const ids = entries.map((e) => e.id);
  const exact = ids.every((id, k) => ids.indexOf(id) === k && id >= 1 && id <= n);
  const out = new Map();
  if (!exact && entries.length === n) {
    entries.forEach((e, k) => { if (e.text) out.set(k + 1, e.text); });
    return out;
  }
  for (const e of entries) if (e.text && e.id >= 1 && e.id <= n && !out.has(e.id)) out.set(e.id, e.text);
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

// A dot after these never ends a sentence (decimals never match: a digit follows the dot).
const SENT_ABBR = /(?:^|[^\p{L}])(?:Figs?|Eqs?|Secs?|Refs?|Tab|No|vs|cf|al|e\.g|i\.e)$/u;

/**
 * Sentence ends of English text as [{end, next}]: `end` follows the punctuation and its closers
 * (quotes, brackets, Markdown emphasis), `next` is where the next sentence starts. Math is masked
 * first; a dot after a listed abbreviation is not an end; a single capital letter with a dot is.
 * When unsure the rule ends the sentence: cutting early can only leave a repeat, never drop words.
 */
export function sentenceEnds(text) {
  const s = String(text || '');
  const masked = s.replace(/\$\$[\s\S]*?\$\$|\$[^$\n]*\$/g, (m) => 'x'.repeat(m.length));
  const out = [];
  const re = /[.!?。！？]["'”’)\]*_]*(?=\s|$)/g;
  let m;
  while ((m = re.exec(masked)) !== null) {
    if (masked[m.index] === '.' && SENT_ABBR.test(masked.slice(0, m.index))) continue;
    const end = m.index + m[0].length;
    let next = end;
    while (next < s.length && /\s/.test(s[next])) next++;
    out.push({ end, next });
  }
  return out;
}

/** End index of the first sentence of `text`, or -1. */
function firstSentenceEnd(text) {
  const e = sentenceEnds(text)[0];
  return e ? e.end : -1;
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

/**
 * Whether a block ends mid-sentence: a trailing page-local seam marker, or prose of at least 40
 * letters whose last sentence has no end by the shared sentence rule. Headings, figures, tables,
 * display math and code never do; a closing colon, semicolon, parenthesis or quote counts as an end.
 */
export function seamAfter(block) {
  const p = String(block || '').trim();
  if (!p || FENCE.test(p)) return false;
  if (CONT_RE.test((p.split('\n').pop() || '').trim())) return true;
  if (/^#/.test(p) || /^\[\[FIGURE\]\]/.test(p)) return false;
  if (p.endsWith('$$') || p.endsWith('|')) return false;
  const text = p.replace(CONT_ANY, '').trim();
  if (/[:;)"”]$/.test(text)) return false;
  const ends = sentenceEnds(text);
  if (ends.length && ends[ends.length - 1].end >= text.length) return false;
  return (text.match(/[A-Za-z]/g) || []).length >= 40;
}

/** Stage-1 block label: 'figure' | 'table' (its caption is inside) | 'equation' | 'code' | 'heading' | 'body'. */
export function blockKind(block) {
  const p = String(block || '').trim();
  if (/^\[\[FIGURE\]\]/.test(p)) return 'figure';
  if (p.split('\n').some((l) => /^\s*\|/.test(l))) return 'table';
  if (EQ_BLOCK.test(p)) return 'equation';
  if (FENCE.test(p)) return 'code';
  if (/^#/.test(p)) return 'heading';
  return 'body';
}

const ASSET_KINDS = new Set(['figure', 'table', 'equation', 'code']);

/** Index of the first (dir 1) or last (dir -1) block that is not a figure, table, equation or code. */
function textEdgeIdx(blocks, dir) {
  for (let k = 0; k < blocks.length; k++) {
    const i = dir > 0 ? k : blocks.length - 1 - k;
    if (!ASSET_KINDS.has(blockKind(blocks[i]))) return i;
  }
  return -1;
}

/** The page's last text block when it is body outside the references, else -1 (trailing assets skipped). */
export function seamTailIdx(blocks, keep = new Set()) {
  const i = textEdgeIdx(blocks, -1);
  return i >= 0 && blockKind(blocks[i]) === 'body' && !keep.has(i) ? i : -1;
}

/** The page's first text block when it is body outside the references, else -1 (leading assets skipped). */
export function seamHeadIdx(blocks, keep = new Set()) {
  const i = textEdgeIdx(blocks, 1);
  return i >= 0 && blockKind(blocks[i]) === 'body' && !keep.has(i) ? i : -1;
}

/**
 * Cross-page seam between consecutive pages, read off both pages' labelled stage-1 blocks: the
 * previous page's last body block ends mid-sentence and this page's first text block is body.
 * Returns {tail, head, at, cont} — `at` is where the continued sentence ends inside the trimmed
 * blocks[head] (its length when the sentence does not end there), `cont` that sentence — or null.
 */
export function pageSeam(prevBlocks, prevKeep, blocks, keep) {
  const tail = seamTailIdx(prevBlocks, prevKeep);
  const head = seamHeadIdx(blocks, keep);
  if (tail < 0 || head < 0 || !seamAfter(prevBlocks[tail])) return null;
  const b = blocks[head].trim();
  const end = firstSentenceEnd(b);
  const at = end > 0 ? end : b.length;
  const cont = contClean(b.slice(0, at));
  return cont ? { tail, head, at, cont } : null;
}

/** Stage-1 blocks with the continued sentence split off as its own block (`cut` = [head, at]). */
export function applyCut(blocks, cut) {
  if (!Array.isArray(cut) || cut.length !== 2) return blocks;
  const [i, at] = cut;
  const b = typeof blocks[i] === 'string' ? blocks[i].trim() : '';
  const rest = b && at > 0 ? b.slice(at).trim() : '';
  if (!rest) return blocks;
  return [...blocks.slice(0, i), b.slice(0, at).trim(), rest, ...blocks.slice(i + 1)];
}

/** A page's stage-1 blocks as sent and painted: its continued sentence (u.cut) is a block of its own. */
export function pageBlocks(u, en = u && u.en) {
  return applyCut(parseEnBlocks(en || ''), u && u.cut);
}

/** The plan entry whose send slot carries block `i` (plain, or any part of a join). */
export function slotOf(plan, i) {
  return (plan || []).find((p) => (p.kind === 'plain' ? p.i === i : p.parts.includes(i))) || null;
}

/** Display math, a table or a figure block: the only blocks that can interrupt a sentence. */
function isInterrupter(block) {
  const p = String(block || '').trim();
  return /^\$\$/.test(p) || /^\s*\|/.test(p) || /^\[\[FIGURE\]\]/.test(p);
}

const unjoinable = (block) => isInterrupter(block) || FENCE.test(String(block || ''));

/** Index of the text that goes on with the sentence cut at block `i`, past everything in between, or -1. */
function sentenceRest(blocks, i, keep) {
  if (!seamAfter(blocks[i])) return -1;
  let j = i + 1;
  while (j < blocks.length && !keep.has(j) && isInterrupter(blocks[j])) j++;
  const found = j > i + 1 && j < blocks.length && !keep.has(j) && !FENCE.test(blocks[j]) && blockKind(blocks[j]) !== 'heading';
  return found ? j : -1;
}

/**
 * Whether a stage-2 reply stored before version 8 no longer fits its page. `blocks` is stage 1 as stored,
 * `now` as read today: prose written as a formula was never translated, and a cut sentence used to take
 * the second block after it as its rest, whatever that was.
 */
export function slotsMovedSinceV7(blocks, now) {
  if (blocks.length !== now.length || blocks.some((b, i) => EQ_BLOCK.test(b) !== EQ_BLOCK.test(now[i]))) return true;
  return blocks.some((b, i) => i + 2 < blocks.length && isInterrupter(blocks[i + 1]) && seamAfter(b)
    && (isInterrupter(blocks[i + 2]) || blockKind(blocks[i + 2]) === 'heading'));
}

const proseJoinText = (blocks, parts) => parts.map((k) => contClean(blocks[k])).filter(Boolean).join(' ');
const eqJoinText = (blocks, parts, eq) => parts.concat(eq).sort((a, b) => a - b)
  .map((k) => normalizeMath(contClean(blocks[k]))).filter(Boolean).join('\n\n');
/** An interrupter with words to translate (a captioned figure or a table); display math never is. */
const midSendable = (block) => !EQ_BLOCK.test(block) && /\p{L}{2}/u.test(contClean(block).replace(FIG_ANY, ''));

/**
 * Fold stage-1 blocks into the blocks sent to stage 2. Returns {send, plan}; plan entries are
 * {kind:'plain', i, sendIdx, inside?} or {kind:'join', parts, mid, eq?, sendIdx}. An unfinished
 * block interrupted by display math travels with the math (eq); one interrupted by a table or figure
 * is joined around it. A captioned figure
 * or a table there gets its own slot (a plain entry with `inside` = the sentence's first block, sent
 * just before the sentence so the last slot still carries the page's last prose); one without words
 * stays in `mid` and is copied verbatim. `keep` indexes (reference blocks) are always plain.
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
    let rest = sentenceRest(blocks, i, keep);
    if (rest > 0) {
      const parts = [i];
      const mid = [];
      let j = i;
      for (; rest > 0; rest = sentenceRest(blocks, j, keep)) {
        for (let m = j + 1; m < rest; m++) mid.push(m);
        parts.push(rest);
        j = rest;
      }
      if (mid.every((m) => EQ_BLOCK.test(blocks[m]))) {
        plan.push({ kind: 'join', parts, mid: [], eq: mid, sendIdx: send.length });
        send.push(eqJoinText(blocks, parts, mid));
      } else {
        for (const m of mid.filter((k) => midSendable(blocks[k]))) {
          plan.push({ kind: 'plain', i: m, inside: i, sendIdx: send.length });
          send.push(blocks[m]);
        }
        plan.push({ kind: 'join', parts, mid: mid.filter((k) => !midSendable(blocks[k])), sendIdx: send.length });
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

/**
 * Replace every display-math span (including any external equation label) in `z` with the
 * canonical English source spans when counts and boundaries match; returns null on mismatch or
 * structural corruption so callers retry or fall back instead of fabricating placement.
 */
function restoreDisplayMath(z, sources) {
  if (!z) return null;
  const parsed = inspectMath(z);
  const fatal = parsed.error && parsed.error !== 'double_script' && parsed.error !== 'dangling_script'
    && parsed.error !== 'unbalanced_braces';
  if (fatal) return null;
  const displays = parsed.spans.filter((s) => s.display);
  if (displays.length !== sources.length) return null;
  if (parsed.spans.some((s) => !s.display && s.error)) return null;
  let out = z;
  for (let k = displays.length - 1; k >= 0; k--) {
    const d = displays[k];
    out = out.slice(0, d.start) + normalizeMath(sources[k].trim()) + out.slice(d.end);
  }
  return out;
}

/**
 * Inverse of foldCont: spread stage-2 output (Map sendIdx+1 -> text) back over the original block
 * order with the matching English. zh[i] === '' means merged into an earlier block; null means no
 * translation (including slots whose display-math structure does not match the source). Only the
 * wordless interrupters left in `mid` are copied; a sent one is a plain entry like any other.
 */
export function pairUp(blocks, plan, zhMap) {
  const zh = new Array(blocks.length).fill(null);
  const en = blocks.slice();
  for (const p of plan) {
    const z = zhMap.get(p.sendIdx + 1);
    if (p.kind === 'plain') {
      if (!z) { zh[p.i] = null; continue; }
      const srcParsed = inspectMath(blocks[p.i]);
      const srcDisplays = !srcParsed.error
        ? srcParsed.spans.filter((s) => s.display).map((s) => blocks[p.i].slice(s.start, s.end))
        : [];
      if (srcDisplays.length) {
        zh[p.i] = restoreDisplayMath(z, srcDisplays);
        en[p.i] = normalizeMath(blocks[p.i]);
      } else {
        zh[p.i] = inspectMath(z).error ? null : z;
      }
      continue;
    }
    for (let k = 1; k < p.parts.length; k++) { zh[p.parts[k]] = ''; en[p.parts[k]] = ''; }
    const eq = p.eq || [];
    if (eq.length) {
      zh[p.parts[0]] = z ? restoreDisplayMath(z, eq.map((k) => blocks[k])) : null;
      en[p.parts[0]] = eqJoinText(blocks, p.parts, eq);
      for (const m of eq) { zh[m] = ''; en[m] = ''; }
      continue;
    }
    zh[p.parts[0]] = z && !inspectMath(z).error ? z : null;
    en[p.parts[0]] = proseJoinText(blocks, p.parts);
    for (const m of p.mid) { zh[m] = blocks[m]; en[m] = blocks[m]; }
  }
  return { zh, en };
}

/** Strip seam markers from both languages and drop a first block left empty. */
export function stripSeams(merged) {
  const strip = (s) => String(s || '').replace(CONT_ANY, '').replace(/^\s+/, '');
  for (let i = 0; i < merged.length; i++) {
    merged[i] = { ...merged[i], md: strip(merged[i].md), en: strip(merged[i].en) };
  }
  if (merged.length && !merged[0].md.trim()) merged.shift();
}

/** The page `delta` positions away from `u` in the page list, or null. */
export function neighbour(pages, u, delta) {
  const i = Array.isArray(pages) ? pages.indexOf(u) : -1;
  return i >= 0 ? (pages[i + delta] || null) : null;
}

/**
 * Head or tail text block of a page's stage-1 output (figures, tables, equations and code skipped),
 * the head joined forward until a sentence ends.
 */
function s1Edge(page, which) {
  if (!page || !page.en) return '';
  const blocks = pageBlocks(page);
  if (!blocks.length) return '';
  if (which !== 'head') {
    const t = textEdgeIdx(blocks, -1);
    return ctxClean(blocks[t >= 0 ? t : blocks.length - 1].replace(CONT_ANY, ''));
  }
  const h = Math.max(0, textEdgeIdx(blocks, 1));
  let head = ctxClean(blocks[h].replace(CONT_ANY, ''));
  for (let i = h + 1; i < blocks.length && head.length < OVERLAP_CHARS
       && firstSentenceEnd(head.slice(0, OVERLAP_CHARS)) < 0 && !/[.!?:;)"”。！？]$/.test(head); i++) {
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
  if (seamTailIdx(blocks, keep) < 0) { u.ovLen = 0; u.ovText = ''; }
  for (const i of keep) { paired.zh[i] = blocks[i]; paired.en[i] = ''; }
  return { ...paired, keep, plan };
}

/**
 * Per-block echo check of a restored page. Returns {en, keep, plan, mergedAway, zhMap, miss,
 * echoed, allMissed}: miss lists checkable block ids without Chinese; echoed those present but
 * English; allMissed when every checkable block missed. Only merged-away blocks and the copied
 * wordless interrupters (`mid`) are exempt; a figure or table sent from inside a sentence is checked.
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
  const tail = seamTailIdx(blocks, keep);
  const tailSlot = tail >= 0 ? slotOf(plan, tail) : null;
  const tailId = tailSlot ? (tailSlot.kind === 'plain' ? tailSlot.i : tailSlot.parts[0]) + 1 : -1;
  const ovText = u && typeof u.ovText === 'string' && u.ovLen ? u.ovText : '';
  const mathBad = [];
  const mathMissing = [];
  for (let id = 1; id <= en.length; id++) {
    if (keep.has(id - 1) || notSent.has(id)) continue;
    const src = id === tailId && ovText ? `${en[id - 1]} ${ovText}` : en[id - 1];
    const z = zhMap.get(id);
    if (z) {
      if (mathStructureError(contClean(src), contClean(z))) mathBad.push(id);
    } else if (inspectMath(src).spans.length > 0 && !pureDisplayBlock(src)) {
      mathMissing.push(id);
    }
  }
  const checkable = checkableBlockIds(en, keep, notSent);
  const proseMiss = missedIds(en, checkable, zhMap);
  const miss = [...new Set([...proseMiss, ...mathBad, ...mathMissing])].sort((a, b) => a - b);
  const echoed = proseMiss.filter((id) => zhMap.has(id));
  const checkableAll = [...new Set([...checkable, ...mathBad, ...mathMissing])];
  const allMissed = checkableAll.length > 0 && miss.length === checkableAll.length;
  return { en, keep, plan, mergedAway, zhMap, miss, echoed, mathBad, allMissed };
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
  const se = firstSentenceEnd(ovText);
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
 * Replace this page's continued-sentence block (its own block, see applyCut) with the previous
 * page's back half of the whole sentence (prev.ovSplit). Fails toward keeping this page's own
 * translation of that sentence.
 */
export function replaceDupeHead(u, merged, prevPg) {
  if (!u || !u.cont || u.contIdx < 0 || !merged || !merged[u.contIdx]) return false;
  if (!prevPg || typeof prevPg.ovSplit !== 'string' || !prevPg.ovSplit) return false;
  const dupe = merged[u.contIdx];
  if (!dupe.md || dupe.fallback) return false;
  dupe.md = prevPg.ovSplit;
  return true;
}

/** Stage-2 text of a page's continued-sentence block, or null before it is translated. */
function contZhOf(p) {
  if (!p || !p.zh || !Array.isArray(p.cut)) return null;
  const { plan } = foldCont(pageBlocks(p), new Set(Array.isArray(p.refplan) ? p.refplan : []));
  const slot = slotOf(plan, p.cut[0]);
  return slot ? parseZhBlocks(p.zh).get(slot.sendIdx + 1) || null : null;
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
 * echoed blocks falling back to English, page-number blocks dropped, the overfill trimmed off the
 * seam tail block and the continued-sentence block replaced. Mutates u.cont/contIdx/tailIdx/
 * ovSplit/ovOpen. Returns {status:'ok', merged} | {status:'empty'} | {status:'untranslated'}.
 */
export function composePage(pages, u, res) {
  const enBlocks = pageBlocks(u, res.en);
  if (!enBlocks.length) return { status: 'empty' };
  const { en: enArr, keep, plan, mergedAway, zhMap, miss, allMissed } =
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
  const tail = seamTailIdx(enBlocks, keep);
  const slot = tail >= 0 ? slotOf(plan, tail) : null;
  const tailOrig = slot ? (slot.kind === 'plain' ? slot.i : slot.parts[0]) : -1;
  const target = merged.find((b) => b.origIdx === tailOrig);
  trimOverlap(u, target ? [target] : [], undefined, contZhOf(neighbour(pages, u, 1)));
  stripSeams(merged);
  const head = Array.isArray(u.cut) && !keep.has(u.cut[0]) ? u.cut[0] : -1;
  u.contIdx = head >= 0 ? merged.findIndex((b) => b.origIdx === head) : -1;
  u.cont = u.contIdx >= 0;
  u.tailIdx = tailOrig >= 0 ? merged.findIndex((b) => b.origIdx === tailOrig) : -1;
  replaceDupeHead(u, merged, neighbour(pages, u, -1));
  return { status: 'ok', merged };
}
