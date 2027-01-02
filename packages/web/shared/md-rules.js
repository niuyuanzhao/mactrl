// markdown-it rule plugins and table planning for md-dom (port of the legacy md.js rules).
// Pure functions over markdown-it state and source strings; no DOM access.

const NUM_STRIP = /\*\*|\$|\\(?:pm|mp|times|cdot|approx|sim)|[±×·−–—\s%^{}()~≈<>]/g;
const FIGMARK = /^\[\[(?!(?:PAGE|FIG|TAB|EQ)-CONT\]\])[^\][\s]{1,12}\]\]/;
const BLOCK_START = /^\s*(#{1,6}\s|>|\||```|~~~|\$\$|\[\[)/;
const LIST_START = /^\s*([-*+]|\d+[.)])\s+/;
const LATEX_ENV_RE = /^\\begin\{(equation\*?|align\*?|alignat\*?|gather\*?|aligned|alignedat|gathered|cases|matrix|pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\}/;

/**
 * Inline-math detector shared by inline parsing and table cell splitting.
 * Returns the index of the closing `$` when text[i] opens inline math, otherwise -1.
 * Pandoc rules: no whitespace after the opening or before the closing `$`; a digit after
 * the closing `$` is accepted only when the body looks like math (no spaces, has a command). A
 * `$` inside a code span that starts after the opening one does not close it.
 */
export function mathClose(text, i) {
  if (text[i] !== '$' || escapedAt(text, i) || text[i - 1] === '$' || /[\s$]/.test(text[i + 1])) return -1;
  for (let end = i + 2; end < Math.min(text.length, i + 400) && text[end] !== '\n'; end++) {
    if (text[end] !== '$' || escapedAt(text, end)) continue;
    if (text[end + 1] === '$' || /\s/.test(text[end - 1])) return -1;
    const body = text.slice(i + 1, end);
    if (body.split('`').length % 2 === 0) return -1;
    return !/\d/.test(text[end + 1] || '') || (!/\s/.test(body) && body.includes('\\')) ? end : -1;
  }
  return -1;
}

function escapedAt(text, i) {
  let start = i;
  while (start > 0 && text[start - 1] === '\\') start--;
  return (i - start) % 2 !== 0;
}

// Printed equation labels: (2), (2a), (A.1), (S1), (3.2), etc.
const EQ_LABEL = String.raw`(?:[A-Z]\.?)?\d{1,6}(?:[.\-]\d{1,4}){0,3}[a-zA-Z]?`;
export const DISPLAY_LABEL_RE = new RegExp(`^\\((${EQ_LABEL})\\)$`);
const NUMBER_SUFFIX = new RegExp(`^[ \\t]*\\((${EQ_LABEL})\\)[ \\t]*$`);
const DUPLICATE_SUFFIX = new RegExp(`^[ \\t]*\\(${EQ_LABEL}\\)[ \\t]*\\(${EQ_LABEL}\\)`);
// Deliberate display spacing, not ordinary TeX spaces: f\, (0) may still be a function call.
const SPACED_LABEL = new RegExp(String.raw`(?:\\(?:q?quad|hfill|hspace\*?\s*\{[^{}]+\})\s*)+\((${EQ_LABEL})\)\s*$`);
const SHORT_SPACED_LABEL = new RegExp(String.raw`(?:\\[,;:]|~|[ \t]+)\s*\((${EQ_LABEL})\)\s*$`);
const DISPLAY_OPERAND = /[=+*/<>^_&−:-]$|\\(?:times|cdot|pm|mp|leq?|geq?|ne[q]?|approx|in|to)$/;
const taggable = (body) => body && !DISPLAY_OPERAND.test(body) && !texSyntaxError(body);
const DISPLAY_BOUNDARY = /^[ \t]*(?:@@(?:B|\d+|[A-Z]+(?:-[A-Z]+)*)[ \t]*$|\[\[|#{1,6}[ \t]|>|\||`{3}|~{3}|(?:[-*+]|\d+[.)])[ \t])/;
const TEXT_CMD_RE = /^\\(?:text|textrm|textbf|textit|textsf|texttt|mbox|hbox)\s*\{/;
const SCRIPT_SPACING_RE = /^\\[,;:!]/;
const SAFE_MATH_CMDS = new Set([
  '\\left', '\\right', '\\big', '\\Big', '\\bigg', '\\Bigg', '\\bigl', '\\bigr', '\\Bigl', '\\Bigr',
  '\\dots', '\\ldots', '\\cdots', '\\vdots', '\\ddots', '\\le', '\\leq', '\\ge', '\\geq', '\\ne', '\\neq',
  '\\to', '\\rightarrow', '\\leftarrow', '\\Rightarrow', '\\Leftarrow', '\\mapsto', '\\times', '\\cdot',
  '\\pm', '\\mp', '\\sim', '\\approx', '\\equiv', '\\propto', '\\in', '\\notin', '\\subset', '\\subseteq',
  '\\cup', '\\cap', '\\infty', '\\partial', '\\nabla', '\\top', '\\perp', '\\circ', '\\ast', '\\star',
  '\\text', '\\textrm', '\\textbf', '\\textit', '\\mathrm', '\\mathbf', '\\mathcal', '\\mathbb', '\\boldsymbol',
  '\\operatorname', '\\quad', '\\qquad', '\\,', '\\;', '\\:', '\\!', '\\ ', '\\%', '\\{', '\\}', '\\|', '\\\\',
]);

// Scan a math body outside \text{...} for deterministic TeX syntax corruptions (unbalanced braces,
// doubled superscripts/subscripts like `^^*`, or subscripts/superscripts attached to spacing commands like `B_\,`).
function texSyntaxError(tex) {
  let depth = 0;
  let textDepth = 0;
  let inTextMath = false;
  for (let i = 0; i < tex.length; i++) {
    const ch = tex[i];
    if (ch === '\\') {
      if (textDepth === 0) {
        const m = TEXT_CMD_RE.exec(tex.slice(i));
        if (m) {
          depth++;
          textDepth = 1;
          inTextMath = false;
          i += m[0].length - 1;
          continue;
        }
      }
      i++;
      continue;
    }
    if (ch === '{') {
      depth++;
      if (textDepth > 0) textDepth++;
      continue;
    }
    if (ch === '}') {
      depth--;
      if (depth < 0) return 'unbalanced_braces';
      if (textDepth > 0) {
        textDepth--;
        if (textDepth === 0 && inTextMath) return 'unclosed_math';
      }
      continue;
    }
    if (textDepth > 0) {
      if (ch === '$') {
        if (tex[i + 1] === '$') return 'unclosed_math';
        inTextMath = !inTextMath;
      }
      continue;
    }
    if (ch === '$') return 'unclosed_math';
    if (ch === '^' || ch === '_') {
      const rest = tex.slice(i + 1).trimStart();
      if (!rest || rest[0] === ch || SCRIPT_SPACING_RE.test(rest)) {
        return rest[0] === ch ? 'double_script' : 'dangling_script';
      }
    }
  }
  return depth !== 0 ? 'unbalanced_braces' : '';
}

/** Canonical explicit display tag, including custom labels that backfill must leave alone. */
export function displayMathTag(tex) {
  for (const m of tex.matchAll(/\\tag(\*)?\s*(?=\{)/g)) {
    if (escapedAt(tex, m.index)) continue;
    const value = /^\{([^{}]*)\}/.exec(tex.slice(m.index + m[0].length))?.[1]?.trim() ?? '';
    return { label: m[1] ? DISPLAY_LABEL_RE.exec(value)?.[1] ?? value : value };
  }
  return null;
}

function normalizeDisplayLabel(tex, external) {
  if (displayMathTag(tex)) return tex;
  const m = SPACED_LABEL.exec(tex);
  if (m && !escapedAt(tex, m.index)) {
    const body = tex.slice(0, m.index).trimEnd();
    // Do not turn an empty display or an operand immediately after an operator into a tag.
    if (taggable(body) && (!external || m[1] === external)) {
      return `${body}\n\\tag{${m[1]}}`;
    }
  }
  if (!external) return tex;
  // The same number sometimes appears both inside and outside the closing dollars. The external
  // suffix confirms the tag even when the in-math spacing alone would be ambiguous.
  const short = SHORT_SPACED_LABEL.exec(tex);
  const body = short?.[1] === external && !escapedAt(tex, short.index) ? tex.slice(0, short.index).trimEnd() : '';
  return `${taggable(body) ? body : tex}\n\\tag{${external}}`;
}

// Read an opening line and its continuation without crossing a paragraph or protocol boundary.
// Inline `$...$` inside `\text{...}` is permitted (valid KaTeX); stray `$` outside `\text{...}` is rejected.
function readDisplay(line, start, limit) {
  const first = line(start);
  const open = first.search(/\S/);
  if (open < 0 || !first.startsWith('$$', open)) return null;
  const body = [];
  const invalid = { next: start + 1, raw: first.slice(open), tex: '', suffix: '', error: 'unclosed_math' };
  let textDepth = 0;
  let inTextMath = false;
  for (let n = start; n < limit; n++) {
    const raw = line(n);
    if (n > start && (!raw.trim() || DISPLAY_BOUNDARY.test(raw))) break;
    const from = n === start ? open + 2 : 0;
    for (let i = from; i < raw.length; i++) {
      const ch = raw[i];
      if (ch === '\\') {
        if (textDepth === 0) {
          const m = TEXT_CMD_RE.exec(raw.slice(i));
          if (m) { textDepth = 1; inTextMath = false; i += m[0].length - 1; continue; }
        }
        i++;
        continue;
      }
      if (textDepth > 0) {
        if (ch === '{') textDepth++;
        else if (ch === '}') {
          textDepth--;
          if (textDepth === 0 && inTextMath) return invalid;
        } else if (ch === '$') {
          if (raw[i + 1] === '$') return invalid;
          inTextMath = !inTextMath;
        }
        continue;
      }
      if (ch !== '$') continue;
      if (raw[i + 1] !== '$' || raw[i + 2] === '$') return invalid;
      body.push(raw.slice(from, i));
      const tex = body.join('\n').trim();
      if (!tex) return invalid;
      const tail = raw.slice(i + 2);
      const duplicate = DUPLICATE_SUFFIX.test(tail);
      const label = duplicate ? undefined : NUMBER_SUFFIX.exec(tail)?.[1];
      const normalized = normalizeDisplayLabel(tex, label);
      const startLine = first.slice(open);
      const lastLine = raw.slice(n === start ? open : 0, i + 2);
      const source = n === start ? lastLine : [startLine, ...body.slice(1, -1), lastLine].join('\n');
      return { next: n + 1, open, raw: source + (label || duplicate ? tail.trimEnd() : ''),
        tex: normalized, normalized: Boolean(label || normalized !== tex),
        suffix: label || duplicate ? '' : tail.trim(), label, error: duplicate ? 'duplicate_math_label' : '' };
    }
    body.push(raw.slice(from));
  }
  return invalid;
}

const FENCE_LINE = /^ {0,3}(`{3,}(?!`)([^`\n]*)|~{3,}([^\n]*))$/;
const FENCE_MARK = /^ {0,3}(`{3,}|~{3,})/;
const CODE_RUN = /`+/g;

/**
 * Inspect PDF Markdown math and opaque code, returning source offsets and the first structural error.
 * `stray` lists every single `$` that neither opens nor closes a formula, prices included.
 */
export function inspectMath(value) {
  const text = String(value ?? '');
  const lines = text.split('\n');
  const offsets = [0];
  for (const line of lines) offsets.push(offsets.at(-1) + line.length + 1);
  const lineOf = (n) => lines[n];
  const spans = [];
  const code = [];
  const stray = [];
  let error = '';
  let n = 0;
  let i = 0;
  while (n < lines.length) {
    const start = offsets[n];
    const end = offsets[n + 1] - 1;
    if (i === start) {
      const fence = FENCE_LINE.test(lines[n]) && FENCE_MARK.exec(lines[n])?.[1];
      if (fence) {
        const close = new RegExp(`^ {0,3}${fence[0]}{${fence.length},}[ \\t]*$`);
        let next = n + 1;
        while (next < lines.length && !close.test(lines[next])) next++;
        n = Math.min(next + 1, lines.length);
        i = offsets[n];
        code.push([start, Math.min(i, text.length)]);
        continue;
      }
      const display = readDisplay(lineOf, n, lines.length);
      if (display) {
        error ||= display.error;
        if (!display.error) {
          const at = start + display.open;
          const syn = texSyntaxError(display.tex);
          error ||= syn;
          spans.push({ start: at, end: at + display.raw.length, tex: display.tex, display: true,
            label: display.label, normalized: display.normalized, suffix: display.suffix, error: syn });
          n = display.next - 1;
          i = display.suffix ? at + display.raw.length : offsets[n + 1];
          if (!display.suffix) n++;
        } else { n = display.next; i = offsets[n]; }
        continue;
      }
    }
    if (i >= end) {
      if (i === end) i++;
      n++;
      continue;
    }
    if (text[i] === '`' && !escapedAt(text, i)) {
      CODE_RUN.lastIndex = i;
      const run = CODE_RUN.exec(text)[0];
      let match;
      while ((match = CODE_RUN.exec(text)) && match[0].length !== run.length) continue;
      if (match && !/\n[ \t]*(?:\n|@@|```|~~~|\$\$)/.test(text.slice(i, match.index))) {
        const next = match.index + run.length;
        code.push([i, next]);
        i = next;
        continue;
      }
      i += run.length;
      continue;
    }
    if (text.startsWith('$$', i) && !escapedAt(text, i)) { error ||= 'display_math_boundary'; i += 2; continue; }
    const close = mathClose(text, i);
    if (close >= 0) {
      const tex = text.slice(i + 1, close);
      const syn = texSyntaxError(tex);
      error ||= syn;
      spans.push({ start: i, end: close + 1, tex, display: false, error: syn });
      i = close + 1;
    } else {
      if (text[i] === '$' && !escapedAt(text, i)) stray.push(i);
      i++;
    }
  }
  return { spans, code, stray, error };
}

// The text after a candidate end still belongs to the formula: a letter, digit or `$` glued to it, an
// operator, or TeX before the next `$` or code span.
const FORMULA_GOES_ON = /^(?:[\w([$]|[.,]\d|\s*[{}=+\-*/<>&']|[^$\n`]*(?:[\^_]|\\[A-Za-z]))/;
const PRICE = /^\$(\d+(?:[.,]\d+)*)(?![.,]?\d|\s*[\\^_{=])/;
// A formula that lost a `$` pairs with its neighbour's, so its body ends in prose.
const ENDS_IN_PROSE = /[,;:\u3000-\u303f\u3400-\u9fff\uff00-\uffef]$/;

const priceAt = (text, i) => PRICE.exec(text.slice(i, i + 40))?.[1];
const inlineTex = (parsed) => parsed.spans.filter((s) => !s.display).map((s) => s.tex);

/** Source inline formulas that occur less often in the candidate, longest first. */
function missingFormulas(source, candidate) {
  const left = new Map();
  for (const tex of inlineTex(source)) left.set(tex, (left.get(tex) || 0) + 1);
  for (const tex of inlineTex(candidate)) if (left.has(tex)) left.set(tex, left.get(tex) - 1);
  return [...left].filter(([, n]) => n > 0).map(([tex]) => tex).sort((a, b) => b.length - a.length);
}

/**
 * Put back the closing `$` a translator dropped. Only a formula of the source that the candidate
 * lacks is closed, where it stands verbatim behind a `$` that is loose or that borrowed the opening
 * `$` of the next formula. A number the source also gives as a price is left alone.
 */
export function closeInlineMath(source, candidate) {
  const original = String(source ?? '');
  const from = inspectMath(original);
  const formulas = [...new Set(inlineTex(from))];
  const prices = new Set(from.stray.map((i) => priceAt(original, i)));
  let text = String(candidate ?? '');
  for (;;) {
    const parsed = inspectMath(text);
    const borrowers = parsed.spans.filter((s) => !s.display && formulas.some((tex) => text.startsWith(tex, s.end)));
    const opens = [...borrowers.map((s) => s.start), ...parsed.stray].sort((a, b) => a - b);
    const missing = opens.length ? missingFormulas(from, parsed).filter((tex) => !prices.has(tex)) : [];
    let end = -1;
    for (const at of opens) {
      const tex = missing.find((t) => text.startsWith(t, at + 1));
      if (!tex || FORMULA_GOES_ON.test(text.slice(at + 1 + tex.length))) continue;
      end = at + 1 + tex.length;
      break;
    }
    if (end < 0) return text;
    text = `${text.slice(0, end)}$${text.slice(end)}`;
  }
}

/** Whether an inline formula of the candidate lost its opening or closing `$`. */
function unclosedInline(source, expected, candidate, actual) {
  const missing = missingFormulas(expected, actual);
  const numeric = missing.some((tex) => /^\d/.test(tex));
  const loose = (text, { stray }) => stray.filter((i) => numeric || !priceAt(text, i)).length;
  if (loose(candidate, actual) > loose(source, expected)) return true;
  const known = new Set(inlineTex(expected));
  return missing.length > 0 && inlineTex(actual).some((tex) => !known.has(tex) && ENDS_IN_PROSE.test(tex));
}

/** Canonicalize display numbers without changing code, prose, or inline math. */
export function normalizeMath(value, parsed = inspectMath(value)) {
  let text = String(value ?? '');
  for (const s of parsed.spans.slice().reverse()) {
    if (!s.display || (!s.normalized && !s.suffix)) continue;
    const next = s.suffix ? s.end + (/^[ \t]*/.exec(text.slice(s.end))[0].length) : s.end;
    const replacement = s.normalized ? `$$${s.tex}$$` : text.slice(s.start, s.end);
    text = text.slice(0, s.start) + replacement + (s.suffix ? '\n\n' : '') + text.slice(next);
  }
  return text;
}

const MATH_CMD_RE = /\\(?:[A-Za-z]+|[^A-Za-z\s])/g;
const commandsOf = (spans) => {
  const out = new Set();
  for (const s of spans) for (const m of s.tex.matchAll(MATH_CMD_RE)) out.add(m[0]);
  return out;
};

/** Validate one Stage-1 block's math structure (and KaTeX syntax when validateTex is supplied). */
export function stageOneMathError(value, { validateTex = null } = {}) {
  const parsed = inspectMath(value);
  if (parsed.error) return parsed.error;
  if (typeof validateTex === 'function') {
    for (const s of parsed.spans) {
      const err = validateTex(s.tex, s.display);
      if (err && !/No such environment:/i.test(err)) return 'katex_error';
    }
  }
  return '';
}

/**
 * Validate translated math against its English source: structural delimiters/syntax must hold,
 * display-math count must match, no inline formula may lose a delimiter, and inline math must not
 * introduce broken TeX or invented commands.
 */
export function mathStructureError(source, candidate, { validateTex = null } = {}) {
  const expected = inspectMath(source);
  const actual = inspectMath(candidate);
  if (actual.error) return actual.error;
  if (unclosedInline(String(source ?? ''), expected, String(candidate ?? ''), actual)) return 'unclosed_inline_math';
  const srcDisp = expected.spans.filter((s) => s.display);
  const dstDisp = actual.spans.filter((s) => s.display);
  if (!expected.error && srcDisp.length !== dstDisp.length) return 'display_math_count';
  const srcInline = new Set(expected.spans.filter((s) => !s.display).map((s) => s.tex));
  const srcCmds = commandsOf(expected.spans);
  for (const s of actual.spans) {
    if (s.display) continue;
    if (typeof validateTex === 'function') {
      if (!srcInline.has(s.tex) && validateTex(s.tex, false)) return 'katex_error';
    } else {
      for (const cmd of commandsOf([s])) {
        if (!srcCmds.has(cmd) && !SAFE_MATH_CMDS.has(cmd)) return 'math_command';
      }
    }
  }
  return '';
}

function numish(c) {
  const s = String(c || '').trim();
  if (!s) return null;
  if (/^(n\.?\s?r\.?|n\/?a|[-–—])$/i.test(s)) return true;
  if (!/\d/.test(s)) return false;
  return /^[-+\d.,eE]*$/.test(s.replace(NUM_STRIP, ''));
}

function groupStarts(rows, width) {
  const first = rows.map((r) => String(r[0] || '').trim());
  if (first.some(Boolean) && first.some((x) => !x)) {
    const at = first.map((x, i) => (x && i ? i : -1)).filter((i) => i > 0);
    const lens = [0].concat(at).map((s, k, a) => (a[k + 1] || rows.length) - s);
    if (at.length && lens.filter((n) => n >= 2).length >= 2) return at;
  }
  for (let j = 0; j < width; j++) {
    const col = rows.map((r) => String(r[j] || '').trim());
    if (col.some((x) => !x)) continue;
    const runs = [];
    col.forEach((v, i) => {
      if (i && v === col[i - 1]) runs[runs.length - 1].n++;
      else runs.push({ v, at: i, n: 1 });
    });
    if (runs.length < 2 || runs.filter((r) => r.n >= 2).length < 2) continue;
    if (new Set(runs.map((r) => r.v)).size !== runs.length) continue;
    return runs.slice(1).map((r) => r.at);
  }
  return [];
}

function isDivider(line) {
  return /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(line) && line.includes('-');
}

const lineOf = (state, n) => state.src.slice(state.bMarks[n] + state.tShift[n], state.eMarks[n]);

function mathInlineRule(state, silent) {
  if (state.src.charCodeAt(state.pos) !== 0x24) return false;
  const end = mathClose(state.src, state.pos);
  if (end < 0) return false;
  if (!silent) {
    const token = state.push('tp_math', '', 0);
    token.content = state.src.slice(state.pos + 1, end);
    token.meta = { raw: state.src.slice(state.pos, end + 1) };
  }
  state.pos = end + 1;
  return true;
}

function mathBlockRule(state, start, end, silent) {
  if (state.sCount[start] - state.blkIndent >= 4) return false;
  const math = readDisplay((n) => lineOf(state, n), start, end);
  if (!math) return false;
  if (silent) return true;
  const t = state.push('tp_mathblock', '', 0);
  t.content = math.tex;
  t.meta = { raw: math.raw, invalid: Boolean(math.error) };
  t.map = [start, math.next];
  if (math.suffix) {
    state.push('paragraph_open', 'p', 1);
    const inline = state.push('inline', '', 0);
    inline.content = math.suffix;
    inline.children = [];
    state.push('paragraph_close', 'p', -1);
  }
  state.line = math.next;
  return true;
}

function figcapRule(state, start, end, silent) {
  const first = lineOf(state, start).trim();
  if (!FIGMARK.test(first)) return false;
  if (silent) return true;
  const buf = [];
  const same = first.replace(FIGMARK, '').trim();
  let next = start + 1;
  if (same) buf.push(same);
  else {
    while (next < end) {
      const l = lineOf(state, next);
      if (!l.trim() || BLOCK_START.test(l) || LIST_START.test(l)) break;
      buf.push(l.trim());
      next++;
    }
  }
  state.push('tp_figcap_open', 'div', 1).map = [start, next];
  const inl = state.push('inline', '', 0);
  inl.content = buf.join(' ');
  inl.map = [start, next];
  inl.children = [];
  state.push('tp_figcap_close', 'div', -1);
  state.line = next;
  return true;
}

function tableRule(state, start, end, silent) {
  if (start + 1 >= end) return false;
  const first = lineOf(state, start);
  if (!/^\s*\|/.test(first) || !isDivider(lineOf(state, start + 1))) return false;
  if (silent) return true;
  const lines = [first, lineOf(state, start + 1)];
  let next = start + 2;
  while (next < end && /^\s*\|/.test(lineOf(state, next))) lines.push(lineOf(state, next++));
  const t = state.push('tp_table', '', 0);
  t.meta = { lines };
  t.map = [start, next];
  state.line = next;
  return true;
}

function latexInlineRule(state, silent) {
  if (!state.env || !state.env.latexDelims) return false;
  const { src, pos } = state;
  if (src.charCodeAt(pos) !== 0x5c) return false;
  const ch = src[pos + 1];
  let right = '';
  let display = false;
  if (ch === '(') right = '\\)';
  else if (ch === '[') { right = '\\]'; display = true; } else return false;
  const close = src.indexOf(right, pos + 2);
  if (close < 0 || close - pos > 16384) return false;
  const inner = src.slice(pos + 2, close);
  if (!inner.trim()) return false;
  if (!silent) {
    const token = state.push(display ? 'tp_math_d_inline' : 'tp_math', '', 0);
    token.content = inner.trim();
    token.meta = { raw: src.slice(pos, close + 2) };
  }
  state.pos = close + 2;
  return true;
}

function latexBlockRule(state, start, end, silent) {
  if (!state.env || !state.env.latexDelims) return false;
  const first = lineOf(state, start).trim();
  let closeTok;
  let dropDelim = false;
  if (first.startsWith('\\[')) {
    closeTok = '\\]';
    dropDelim = true;
  } else {
    const em = LATEX_ENV_RE.exec(first);
    if (!em) return false;
    closeTok = `\\end{${em[1]}}`;
  }
  if (silent) return true;
  const buf = [];
  let s = dropDelim ? first.slice(2) : first;
  let next = start + 1;
  if (s.includes(closeTok)) {
    if (dropDelim) s = s.slice(0, s.lastIndexOf(closeTok));
    if (s.trim()) buf.push(s);
  } else {
    if (s.trim()) buf.push(s);
    while (next < end) {
      const l = lineOf(state, next);
      next++;
      const lt = l.trim();
      if (lt.includes(closeTok)) {
        const piece = dropDelim ? lt.slice(0, lt.lastIndexOf(closeTok)) : lt;
        if (piece.trim()) buf.push(piece);
        break;
      }
      buf.push(l);
    }
  }
  const t = state.push('tp_mathblock', '', 0);
  t.content = buf.join('\n').trim();
  t.meta = { raw: Array.from({ length: next - start }, (_, i) => lineOf(state, start + i)).join('\n') };
  t.map = [start, next];
  state.line = next;
  return true;
}

function wikiInlineRule(state, silent) {
  if (!state.env || !state.env.wiki) return false;
  const { src, pos } = state;
  let embed = false;
  let start;
  if (src.startsWith('![[', pos)) { embed = true; start = pos + 3; } else if (src.startsWith('[[', pos)) start = pos + 2;
  else return false;
  const close = src.indexOf(']]', start);
  if (close < 0 || close - start > 300) return false;
  const raw = src.slice(start, close);
  if (!raw.trim() || raw.includes('\n')) return false;
  if (!silent) {
    const bar = raw.indexOf('|');
    const target = (bar >= 0 ? raw.slice(0, bar) : raw).trim();
    const alias = (bar >= 0 ? raw.slice(bar + 1) : raw).trim();
    state.push(embed ? 'tp_wiki_embed' : 'tp_wikilink', '', 0).meta = { target, alias };
  }
  state.pos = close + 2;
  return true;
}

const CJK = /[\u2e80-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]/;

/**
 * CommonMark finds the ends of emphasis by the spaces between words. Chinese has none, so `**重点：**后文`
 * or `*“词”*的` would show their asterisks. Next to a CJK character only a space keeps a mark closed.
 */
function allowCjkEmphasis(md) {
  const Base = md.inline?.State;
  if (typeof Base?.prototype?.scanDelims !== 'function') return;
  md.inline.State = class extends Base {
    scanDelims(start, canSplitWord) {
      const run = super.scanDelims(start, canSplitWord);
      if (!canSplitWord || (run.can_open && run.can_close)) return run;
      const before = start > 0 ? this.src[start - 1] : ' ';
      const after = start + run.length < this.posMax ? this.src[start + run.length] : ' ';
      if (!CJK.test(before) && !CJK.test(after)) return run;
      return { ...run, can_open: !/\s/.test(after), can_close: !/\s/.test(before) };
    }
  };
}

/** Install the math, LaTeX, figure-caption, table and wiki-link rules on a markdown-it instance. */
export function installMarkdownRules(md, { figures = false } = {}) {
  allowCjkEmphasis(md);
  const interrupt = { alt: ['paragraph', 'reference', 'blockquote', 'list'] };
  md.block.ruler.before('fence', 'tp_mathblock', mathBlockRule, interrupt);
  md.block.ruler.before('fence', 'tp_latexblock', latexBlockRule, interrupt);
  if (figures) md.block.ruler.before('fence', 'tp_figcap', figcapRule, interrupt);
  md.block.ruler.before('fence', 'tp_table', tableRule, { alt: ['paragraph', 'reference'] });
  md.inline.ruler.before('escape', 'tp_math', mathInlineRule);
  md.inline.ruler.before('escape', 'tp_latex_inline', latexInlineRule);
  md.inline.ruler.before('link', 'tp_wikilink', wikiInlineRule);
  return md;
}

/**
 * Split one pipe-table row into cells. `|` separates cells only outside inline math (and outside
 * `\(...\)` when LaTeX delimiters are enabled); `\|` outside math is a literal pipe.
 */
export function splitTableRow(line, { latexDelims = false } = {}) {
  let s = String(line ?? '').trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const out = [];
  let cur = '';
  for (let i = 0; i < s.length; i++) {
    if (s[i] === '\\' && s[i + 1] === '|') { cur += '|'; i++; continue; }
    if (latexDelims && s[i] === '\\' && s[i + 1] === '(') {
      const close = s.indexOf('\\)', i + 2);
      if (close > i + 1 && close - i < 400) { cur += s.slice(i, close + 2); i = close + 1; continue; }
    }
    const end = mathClose(s, i);
    if (end > 0) { cur += s.slice(i, end + 1); i = end; continue; }
    if (s[i] === '|') { out.push(cur.trim()); cur = ''; continue; }
    cur += s[i];
  }
  out.push(cur.trim());
  return out;
}

const CELL_ARG = '\\s*\\{((?:[^{}]|\\{[^{}]*\\})*)\\}';
const MULTICOLUMN = new RegExp(`^\\\\multicolumn\\s*\\{\\s*(\\d{1,2})\\s*\\}${CELL_ARG}\\s*\\{([\\s\\S]*)\\}$`);
const MULTIROW = new RegExp(`^\\\\multirow\\s*(?:\\[[^\\]]*\\])?${CELL_ARG}${CELL_ARG}\\s*\\{([\\s\\S]*)\\}$`);
const ROW_RULE = /^(?:\\(?:(?:top|mid|bottom)rule|hline)(?![A-Za-z])|\\(?:cmidrule|cline)\s*(?:\([^)]*\))?\s*\{[^{}]*\}|\s)+/;
const STYLE_MARK = { textbf: '**', emph: '*', textit: '*', textsl: '*', texttt: '`' };
const TEXT_STYLE = /\\(textbf|emph|textit|textsl|texttt|textsc|textrm|textsf|textnormal|underline)\s*\{([^{}]*)\}/g;
const DASHES = { '---': '\u2014', '--': '\u2013' };

/** Read the LaTeX that Markdown has no form for (a spanning cell, text style, a dash) from one cell. */
function tableCell(raw) {
  let text = String(raw ?? '').trim();
  let span = 1;
  let align = '';
  const multi = MULTICOLUMN.exec(text);
  if (multi) {
    span = Math.max(1, Number(multi[1]));
    align = /c/.test(multi[2]) ? 'tp-c' : /r/.test(multi[2]) ? 'tp-num' : '';
    text = multi[3].trim();
  }
  const rows = MULTIROW.exec(text);
  if (rows) text = rows[3].trim();
  if (text.includes('\\') && !/[`$]/.test(text)) {
    for (let last = ''; last !== text;) { // Inside out: a style may wrap another one.
      last = text;
      text = text.replace(TEXT_STYLE, (_, name, inner) => `${STYLE_MARK[name] ?? ''}${inner}${STYLE_MARK[name] ?? ''}`);
    }
  }
  return { text: DASHES[text] ?? text, span, align };
}

/** One row as cells by column; `null` marks a column covered by the spanning cell before it. */
function tableColumns(raw, limit = Infinity) {
  const out = [];
  for (let j = 0; j < raw.length; j++) {
    const cell = tableCell(raw[j]);
    cell.span = Math.max(1, Math.min(cell.span, limit - out.length));
    out.push(cell);
    for (let k = 1; k < cell.span; k++) {
      if (j + 1 < raw.length && raw[j + 1] === '') j++;
      out.push(null);
    }
  }
  return out;
}

/** Body rows without the rule rows between them, and the rows that a printed rule stands above. */
function tableBody(rows) {
  const body = [];
  const ruled = new Set();
  for (const row of rows) {
    const filled = row.filter(Boolean);
    const rule = filled.length > 0 && (filled.every((c) => !c.replace(ROW_RULE, ''))
      || (row.length > 1 && filled.length === row.length && filled.every((c) => /^:?-{3,}:?$/.test(c))));
    const lead = !rule && ROW_RULE.test(row[0]) && row[0].trimStart().startsWith('\\');
    if ((rule || lead) && body.length) ruled.add(body.length);
    if (!rule) body.push(lead ? [row[0].replace(ROW_RULE, ''), ...row.slice(1)] : row);
  }
  ruled.delete(body.length);
  return { body, ruled };
}

const isRuleRow = (line) => splitTableRow(line).filter(Boolean).every((c) => !c.replace(ROW_RULE, ''));

/**
 * Give every pipe table its `| --- |` line: without one under the first row Markdown reads the rows as
 * prose. A page transcription may leave it out, or write a printed rule (`| \\midrule |`) in its place.
 */
export function divideTables(markdown) {
  const lines = String(markdown ?? '').split('\n');
  const out = [];
  let fence = '';
  for (let i = 0; i < lines.length;) {
    const mark = FENCE_MARK.exec(lines[i])?.[1];
    if (mark && (!fence || (mark[0] === fence[0] && mark.length >= fence.length))) fence = fence ? '' : mark;
    let end = i;
    while (!fence && end < lines.length && /^\s*\|.*\|\s*$/.test(lines[end])) end++;
    if (end === i) { out.push(lines[i++]); continue; }
    let run = lines.slice(i, end);
    i = end;
    const first = run.findIndex((line) => !isRuleRow(line));
    const width = Math.max(...run.map((line) => splitTableRow(line).length));
    if (first >= 0 && width > 1 && run.length - first > 1 && !isDivider(run[first]) && !isDivider(run[first + 1])) {
      run = [run[first], `|${' --- |'.repeat(width)}`, ...run.slice(first + 1)];
    }
    out.push(...run);
  }
  return out.join('\n');
}

/** Rewrite the LaTeX cells of pipe tables as plain Markdown, for files read outside the workspace. */
export function plainTables(markdown) {
  const out = [];
  for (const line of String(markdown ?? '').split('\n')) {
    if (!/^\s*\|/.test(line) || !/\\(?:multi(?:column|row)|(?:top|mid|bottom|cmid)rule|hline|cline)/.test(line)) { out.push(line); continue; }
    const { body } = tableBody([splitTableRow(line)]);
    if (!body.length) continue;
    const cells = tableColumns(body[0]).map((c) => (c ? c.text : ''));
    out.push(`| ${cells.map((c) => c.split(/(\$[^$]*\$)/).map((p, i) => (i % 2 ? p : p.replace(/\|/g, '\\|'))).join('')).join(' | ')} |`);
  }
  return out.join('\n');
}

/** Whether the first body row only names columns: no row label, and names or round percentages in the rest. */
function isSubHeader(row, width) {
  if (!row || row.length !== width || row[0]?.text !== '') return false;
  const names = row.slice(1).filter((c) => c?.text).map((c) => c.text.replace(/\\[A-Za-z]+/g, ''));
  return names.filter((name) => /\p{L}/u.test(name)).length > 0 && names.length > 1
    && names.every((name) => /\p{L}/u.test(name) || /^\**\d+\s*\\?%\**$/.test(name));
}

/**
 * Plan a pipe table: pad every row to one width (a short header is padded on the left when the
 * first body column is a row-group label), pick per-column alignment classes, and find group rows.
 * Cells are `{text, span, align}` by column, with `null` where a spanning cell covers the column.
 */
export function planTable(lines, { latexDelims = false } = {}) {
  const split = (line) => splitTableRow(line, { latexDelims });
  const { body, ruled } = tableBody(lines.slice(2).map(split));
  const rawHead = split(lines[0]);
  const longest = Math.max(0, ...body.map((r) => r.length));
  while (longest && rawHead.length > longest && !rawHead.at(-1)) rawHead.pop();
  const limit = Math.max(rawHead.length, longest);
  const hcells = tableColumns(rawHead, limit);
  const rows = body.map((r) => tableColumns(r, limit));
  const width = Math.max(hcells.length, ...rows.map((r) => r.length));
  const pad = (n) => Array.from({ length: Math.max(0, n) }, () => ({ text: '', span: 1, align: '' }));
  // A second header line: the blanks beside a title in the first one are columns that title stands over.
  if (isSubHeader(rows[0], width)) {
    // A short line lost blanks: after the row label when it has one, else behind its last title.
    hcells.splice(hcells[0]?.text ? 1 : hcells.length, 0, ...pad(width - hcells.length));
    for (let j = 1, title = null; j < hcells.length; j++) {
      const cell = hcells[j];
      if (cell?.text) title = cell.span === 1 ? j : null;
      else if (cell && title !== null && rows[0][j]?.text) {
        hcells[title].span++;
        hcells[title].align = 'tp-c';
        hcells[j] = null;
      } else if (cell) title = null;
    }
  }
  const groupCol = rows.some((r) => r.length === width && !r[0].text);
  const head = hcells.length < width && groupCol
    ? pad(width - hcells.length).concat(hcells)
    : hcells.concat(pad(width - hcells.length));
  const seps = split(lines[1] || '');
  const colClasses = Array.from({ length: width }, (_, j) => {
    const s = (seps[j] || '').trim();
    if (/^:-+:$/.test(s)) return 'tp-c';
    if (/^-+:$/.test(s)) return 'tp-num';
    const votes = rows.map((r) => (r[j]?.span === 1 ? numish(r[j].text) : null)).filter((v) => v !== null);
    const yes = votes.filter(Boolean).length;
    return yes >= 2 && yes >= votes.length * 0.6 ? 'tp-num' : '';
  });
  const groupRows = ruled.size ? ruled : new Set(groupStarts(rows.map((r) => r.map((c) => c?.text ?? '')), width));
  return { head, rows: rows.map((r) => r.concat(pad(width - r.length))), width, colClasses, groupRows };
}
