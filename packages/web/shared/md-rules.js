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
  if (first[0] && first.some((x) => !x)) {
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

/** Install the math, LaTeX, figure-caption, table and wiki-link rules on a markdown-it instance. */
export function installMarkdownRules(md, { figures = false } = {}) {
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

/**
 * Plan a pipe table: pad every row to one width (a short header is padded on the left when the
 * first body column is a row-group label), pick per-column alignment classes, and find group rows.
 */
export function planTable(lines, { latexDelims = false } = {}) {
  const split = (line) => splitTableRow(line, { latexDelims });
  const hcells = split(lines[0]);
  const rows = lines.slice(2).map(split);
  const width = Math.max(hcells.length, ...rows.map((r) => r.length));
  const pad = (n) => Array(Math.max(0, n)).fill('');
  const groupCol = rows.some((r) => r.length === width && !r[0]);
  const head = hcells.length < width && groupCol
    ? pad(width - hcells.length).concat(hcells)
    : hcells.concat(pad(width - hcells.length));
  const seps = split(lines[1] || '');
  const colClasses = Array.from({ length: width }, (_, j) => {
    const s = (seps[j] || '').trim();
    if (/^:-+:$/.test(s)) return 'tp-c';
    if (/^-+:$/.test(s)) return 'tp-num';
    const votes = rows.map((r) => numish(r[j])).filter((v) => v !== null);
    const yes = votes.filter(Boolean).length;
    return yes >= 2 && yes >= votes.length * 0.6 ? 'tp-num' : '';
  });
  return { head, rows, width, colClasses, groupRows: new Set(groupStarts(rows, width)) };
}
