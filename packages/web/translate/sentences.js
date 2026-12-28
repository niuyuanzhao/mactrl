// Sentence pairs of one translated paragraph. Both sides are visible text with one U+FFFC per formula;
// they are cut into sentences and matched in order by length and by the numbers, names, citations and
// formulas a translation keeps. Pure functions over strings.
const OPEN = '([{（［｛【〔〈《', CLOSE = ')]}）］｝】〕〉》';
const CLOSERS = CLOSE + '"\'”’」』»';
const TERMINAL = '.?!。？！';
const ABBR = /(?:^|[^\p{L}])(?:Figs?|Eqs?|Secs?|Refs?|Tab|No|vs|cf|al|e\.g|i\.e|Mr|Mrs|Ms|Dr|Prof|Sr|Jr)$/iu;
const FULLWIDTH_DIGIT = /[0-9０-９]/;
const INITIAL = /(?:^|[^\p{L}])\p{Lu}\p{M}*$/u;
const AFTER_INITIAL = /^(?:\s*[,，]|[-‐]\p{Lu}\.|\s+\p{Lu})/u;
const DOTTED = /(?:[A-Za-z]\.)+[A-Za-z]$/;
const AFTER_DOTTED = /^\s+(?:\p{Lu}\p{Ll}+(?![\p{L}.])|\p{Lu}\s+\p{Ll})/u;
const space = (c) => c !== undefined && /\s/u.test(c);
const member = (chars, c) => c !== undefined && chars.includes(c);

function pieces(text, lang, semicolons = false) {
  const out = [], brackets = [];
  let start = 0;
  const append = (end, soft, terminal = true) => {
    while (start < end && space(text[start])) start++;
    while (end > start && space(text[end - 1])) end--;
    if (start < end) out.push({ start, end, soft, terminal });
    start = end;
  };
  // The Markdown seam rule in stages.js also keeps abbreviations and consumes closers;
  // visible text instead needs bracket state and allows compact Chinese boundaries.
  for (let i = 0; i < text.length; i++) {
    const c = text[i], open = OPEN.indexOf(c);
    if (open >= 0) { brackets.push(CLOSE[open]); continue; }
    if (c === brackets.at(-1)) { brackets.pop(); continue; }
    const soft = member(';；', c);
    if (soft ? !semicolons : !member(TERMINAL, c)) continue;
    if (c === '.') {
      const after = text[i + 1];
      if (FULLWIDTH_DIGIT.test(after ?? '') || /[A-Za-z]/.test(after ?? '') && /[A-Za-z0-9]/.test(text[i - 1] ?? '')) continue;
      const before = text.slice(Math.max(0, i - 24), i), following = text.slice(i + 1, i + 25);
      if (ABBR.test(before) || INITIAL.test(before) && AFTER_INITIAL.test(following) ||
          DOTTED.test(before) && !AFTER_DOTTED.test(following)) continue;
    }
    let end = i + 1, depth = brackets.length;
    while (end < text.length) {
      const next = text[end];
      if (next === brackets[depth - 1]) depth--;
      else if (!member(CLOSERS, next) && (soft || !member(TERMINAL, next))) break;
      end++;
    }
    const inside = brackets.length, next = text[end];
    brackets.length = depth;
    i = end - 1;
    if (depth || inside && (soft || /^[\t ]*[,;:，；：、]/.test(text.slice(end, end + 16)))) continue;
    if (!soft && lang === 'en' && '.?!'.includes(c) && next !== undefined && !space(next)) continue;
    append(end, soft);
  }
  append(text.length, false, false);
  if (out.length) out.at(-1).soft = false;
  return out;
}

/** Split visible English or Chinese text into trimmed UTF-16 ranges [start, end). */
export function splitSentences(text, lang) {
  return pieces(text, lang).map(({ start, end }) => ({ start, end }));
}

const ANCHOR = /\[\s*\d+(?:\s*[,–-]\s*\d+)*\s*\]|\d+(?:[.,]\d+)*|[A-Za-z][A-Za-z\d]*(?:-[A-Za-z\d]+)*|\ufffc/g;
function features(text, parts) {
  const totals = new Map();
  for (const part of parts) {
    const s = text.slice(part.start, part.end).normalize('NFKC');
    part.length = s.replace(/\s/g, '').length;
    part.tokens = new Map();
    for (const [raw] of s.matchAll(ANCHOR)) {
      if (/^[A-Za-z]$/.test(raw)) continue;
      const key = raw.toLowerCase().replace(/\s/g, '').replace(/(\d),(?=\d{3}(?:[.,]|$))/g, '$1');
      part.tokens.set(key, (part.tokens.get(key) ?? 0) + 1);
      totals.set(key, (totals.get(key) ?? 0) + 1);
    }
  }
  return totals;
}

// Cache the short spans considered by the DP, so each transition compares precomputed features.
function spans(parts, weights) {
  return parts.map((_, i) => {
    const out = [], tokens = new Map();
    let hard = 0, length = 0, mass = 0;
    for (let j = i; j < parts.length && hard < 3 && j - i < 12; j++) {
      const part = parts[j];
      length += part.length;
      for (const [key, count] of part.tokens) if (weights.has(key)) {
        tokens.set(key, (tokens.get(key) ?? 0) + count);
        mass += weights.get(key) * count;
      }
      out.push({ next: j + 1, length, tokens: new Map(tokens), mass, soft: part.soft, cutCost: hard * 2.7 });
      if (!part.soft) hard++;
    }
    return out;
  });
}

/** Align two visible paragraphs into ordered pairs of trimmed UTF-16 ranges, or [] if either is blank. */
export function alignSentences(en, zh) {
  let e = pieces(en, 'en'), z = pieces(zh, 'zh');
  if (!e.length || !z.length) return [];
  if (e.length !== z.length) { e = pieces(en, 'en', true); z = pieces(zh, 'zh', true); }
  const et = features(en, e), zt = features(zh, z), weights = new Map();
  for (const [key, count] of et) if (zt.has(key) || key === '\ufffc') {
    const base = key === '\ufffc' ? 2 : key[0] === '[' ? 3.5 : /^\d/.test(key) ? 2.5 : 2;
    weights.set(key, key === '\ufffc' ? base : base / Math.sqrt(Math.max(count, zt.get(key))));
  }
  if (zt.has('\ufffc')) weights.set('\ufffc', 2);
  const chars = (parts) => parts.reduce((n, p) => n + p.length, 0);
  // Shrink the paragraph ratio toward the pooled non-space character ratio (0.4822).
  const ratio = (chars(z) + 120 * 0.4822) / (chars(e) + 120);
  const a = spans(e, weights), b = spans(z, weights), width = z.length + 1;
  const cost = new Float64Array((e.length + 1) * width).fill(Infinity);
  const prev = new Int32Array(cost.length).fill(-1);
  cost[0] = 0;
  for (let i = 0; i < e.length; i++) for (let j = 0; j < z.length; j++) {
    const at = i * width + j;
    if (cost[at] === Infinity) continue;
    for (const x of a[i]) for (const y of b[j]) {
      if ((x.next === e.length) !== (y.next === z.length)) continue;
      const last = x.next === e.length;
      // A page seam can truncate only one side; don't shift earlier groups to balance its length.
      let expected = x.length * ratio;
      if (last && z.at(-1).terminal && !e.at(-1).terminal) expected = Math.max(expected, y.length);
      const actual = last && !z.at(-1).terminal && e.at(-1).terminal ? Math.max(expected, y.length) : y.length;
      const delta = (actual - expected) / Math.sqrt(5 + 2 * (actual + expected));
      let mismatch = x.mass + y.mass;
      for (const [key, count] of x.tokens) mismatch -= 2 * weights.get(key) * Math.min(count, y.tokens.get(key) ?? 0);
      const softCost = x.soft && y.soft ? 5.4 : x.soft || y.soft ? 2.4 + Math.min(mismatch, 4) : 0;
      const value = cost[at] + x.cutCost + y.cutCost + mismatch + softCost + Math.abs(delta) * Math.min(Math.abs(delta), 4);
      const next = x.next * width + y.next;
      if (value < cost[next]) { cost[next] = value; prev[next] = at; }
    }
  }
  const range = (parts, i, j) => [parts[i].start, parts[j - 1].end];
  const group = (i, j, ni, nj) => ({ en: range(e, i, ni), zh: range(z, j, nj) });
  if (prev.at(-1) < 0) return [group(0, 0, e.length, z.length)];
  const result = [];
  for (let at = prev.length - 1; at > 0;) {
    const before = prev[at];
    result.push(group(Math.floor(before / width), before % width, Math.floor(at / width), at % width));
    at = before;
  }
  return result.reverse();
}
