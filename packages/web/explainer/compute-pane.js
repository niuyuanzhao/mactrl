// Compute notebook: hybrid composer, unified calculation tape, and executable artifact drawer.
import { T } from './strings.js';
import { explainerIcons } from './dom.js';
import { createComputeJobs, computeRoutes, explainRoutes, explainAssetUrl, resultDetail } from './wire.js';
import { createComposer } from './composer.js';
import { createContextPicker } from './context-picker.js';
import { createTranscriptRenderer } from './transcript.js';
import { mountSessionDock, mountTurnSurface, projectSessionPage, renderCompactDivider, turnVersions } from './surface.js';
import { computeRuntimeText, describeRequest, mountComputeJobRow, renderComputePod, renderMath } from './compute-pods.js';
import { compileSafeMathFn } from './graph-canvas.js';
import { resolveStaticAssetUrl } from '../shared/render.js';
import { reconcileKeyed } from '../shared/ui.js';

const C = T.compute;
const asArray = (x) => Array.isArray(x) ? x : [];
const display = (x) => typeof x === 'object' && x !== null ? JSON.stringify(x, null, 2) : String(x ?? '');
const hasValue = (x) => x !== undefined && x !== null && x !== '';
const own = (obj, key) => Object.hasOwn(obj, key) ? obj[key] : undefined;

function isCode(text) {
  return /[\r\n;]/.test(text) || /^(?:(?:async\s+)?(?:def|for|with)\s|(?:import|from|class|if|while|return|raise|assert|del|pass|yield)\b|#)/.test(text)
    || /^(?:result\s*=(?!=)|[\w.\[\]]+\s*(?:[+*\-/%&|^]=|:=)|[\w.\[\]]+\s*:\s*[^=]+=(?!=)|[\w]+(?:\.[\w]+|\[[^\]]+\])+\s*=(?!=))/.test(text);
}

// Only a single top-level comparison is a quick claim. Never rewrite source (notably ^).
export function parseQuickDraft(text) {
  const source = String(text ?? '').trim();
  const evaluate = { mode: 'eval', lhs: source, rhs: '', relation: '' };
  // A bare `x = 2` is ambiguous; prefer the claim shortcut. The Eval button always uses the raw input.
  if (!source || isCode(source)) return evaluate;
  const nesting = [];
  const opening = { ')': '(', ']': '[', '}': '{' };
  let quote = '';
  let comparison = null;
  for (let i = 0; i < source.length; i++) {
    const char = source[i];
    if (quote) {
      if (char === '\\') i++;
      else if (char === quote) quote = '';
      continue;
    }
    if (char === '"' || (char === "'" && !/[\w']/.test(source[i - 1] || ''))) quote = char;
    else if ('([{'.includes(char)) nesting.push(char);
    else if (opening[char]) {
      if (nesting.pop() !== opening[char]) return evaluate;
    } else if (!nesting.length && '=<>!'.includes(char)) {
      const token = source.slice(i).match(/^(?:==|<=|>=|!=|=|<|>)/)?.[0];
      if (!token) continue;
      if (token === '!=' || comparison || '=<>'.includes(source[i + token.length] || ' ')) return evaluate;
      comparison = [i, token];
      i += token.length - 1;
    }
  }
  if (quote || nesting.length || !comparison) return evaluate;
  const [index, token] = comparison;
  const lhs = source.slice(0, index).trim();
  const rhs = source.slice(index + token.length).trim();
  if (!lhs || !rhs) return evaluate;
  return { mode: 'verify', lhs, rhs, relation: token === '=' ? '==' : token };
}

// A pasted matrix is JSON or a delimiter grid (including the pmatrix clipboard wrapper).
// Coercion is deliberately left to the engine so exact fractions and expression strings survive.
export function parseMatrixText(text) {
  const source = String(text ?? '').trim();
  let matrix;
  if (source.startsWith('[')) matrix = JSON.parse(source);
  else {
    const latex = source.match(/^\\begin\{([pbBvV]?matrix)\}([\s\S]*?)\\end\{\1\}$/);
    if (!latex && /^\\(?:begin|end)\b/.test(source)) throw new TypeError(C.matrixInvalid);
    const rows = latex ? latex[2].trim().split(/\\\\/) : source.split(/[;\r\n]+/);
    matrix = rows.map((row) => row.trim().split(latex ? /\s*&\s*/ : row.includes(',') ? /\s*,\s*/ : /\s+/));
  }
  const width = matrix?.[0]?.length;
  if (!Array.isArray(matrix) || !width || matrix.some((row) => !Array.isArray(row) || row.length !== width
    || row.some((cell) => typeof cell === 'string' ? !cell.trim() : typeof cell !== 'number' || !Number.isFinite(cell)))) {
    throw new TypeError(C.matrixInvalid);
  }
  return matrix;
}

// DOM selection offsets and Lean LSP character offsets count UTF-16 code units.
export function cursorLineCol(text, selectionStart) {
  const source = String(text ?? '');
  const offset = Math.min(source.length, Math.max(0, Math.trunc(Number(selectionStart)) || 0));
  const lines = source.slice(0, offset).split(/\r\n|\r|\n/);
  return { line: lines.length - 1, character: lines.at(-1).length };
}

const assignmentText = (values) => Object.entries(values ?? {}).map(([name, value]) => `${name} = ${display(value)}`).join('\n');
function witnessFields(witness) {
  return [[C.assignment, assignmentText(witness.assignment)], [C.lhs, witness.lhs_value ?? witness.lhs],
    [C.rhsValue, witness.rhs_value ?? witness.rhs], [C.residual, witness.residual ?? witness.difference],
    [C.domainNote, witness.domain_note || witness.note || witness.domain]];
}

// A closed fence longer than any sequence in the payload keeps literal source and diagnostics intact.
function markdownLiteral(value) {
  const text = display(value);
  const length = (text.match(/`+/g) ?? []).reduce((max, run) => Math.max(max, run.length + 1), 3);
  const fence = '`'.repeat(length);
  return `${fence}\n${text}\n${fence}`;
}

export function formatExplainHandoff(context = {}) {
  const result = context.result ?? context;
  const { lhs, rhs, relation } = context;
  const input = context.claim ?? context.input ?? context.code ?? (lhs ? [lhs, relation, rhs].filter(Boolean).join(' ') : result.normalized);
  const chunks = [C.handoffTitle];
  const block = (label, value) => { if (hasValue(value)) chunks.push(`**${label}**\n\n${markdownLiteral(value)}`); };
  block(C.handoffInput, input);
  if (result.agreement) block(C.result, own(C.verdicts, result.agreement) ?? result.agreement);
  const assumptions = context.assumptions ?? result.assumptions;
  block(C.assumptions, Array.isArray(assumptions)
    ? assumptions.map(({ name, domain, inferred }) => `${name}: ${domain}${inferred ? ` (${C.inferred})` : ''}`).join('\n') : assumptions);
  const diagnostics = context.diagnostics ?? result.diagnostics;
  block(C.diagnostics, Array.isArray(diagnostics) ? diagnostics.map((x) => typeof x === 'string' ? x
    : [x.severity, x.code, x.message, x.suggestion].filter(Boolean).join(' · ')).join('\n') : diagnostics);
  for (const witness of asArray(context.counterexamples ?? result.counterexamples)) {
    block(C.witness, witnessFields(witness).filter(([, value]) => hasValue(value)).map(([label, value]) => `${label}: ${display(value)}`).join('\n'));
  }
  block(C.handoffRuns, asArray(context.runs ?? result.runs).map((run) => {
    const header = [run.engine, run.engine_version, run.ok === true ? C.runOk : run.ok === false ? C.runError : '',
      hasValue(run.elapsed_ms) ? C.elapsed(run.elapsed_ms) : ''].filter(Boolean).join(' · ');
    return [header, run.result, run.error, run.stdout].filter(hasValue).map(display).join('\n');
  }).join('\n\n'));
  block(`${C.receipt} (receipt_id)`, context.receipt_id ?? result.receipt_id);
  return chunks.join('\n\n');
}

export function composeComputeMessage(latex, prose) {
  const tex = String(latex ?? '').trim(), question = String(prose ?? '').trim();
  if (/^\/compact(?:\s|$)/.test(question)) return question;
  if (!tex) return question;
  const formula = /^\$\$$/m.test(tex) ? markdownLiteral(tex) : `$$\n${tex}\n$$`;
  return `${formula}\n\n${question || C.formulaOnly}`;
}

const _BARE_LATEX_RE = /^\\(?:begin\{|int\b|sum\b|prod\b|lim\b|frac\b|dfrac\b|sqrt\b)/;

export function parseMixedMathSpans(raw) {
  const text = String(raw ?? '');
  if (!text) return [];
  const spans = [];
  let cursor = 0, i = 0;
  const pushText = (end) => {
    if (end > cursor) spans.push({ type: 'text', value: text.slice(cursor, end), start: cursor, end });
  };
  while (i < text.length) {
    if (text[i] === '\\' && text[i + 1] === '$') { i += 2; continue; }
    if (text[i] === '$' && text[i + 1] === '$') {
      let end = text.indexOf('$$', i + 2);
      while (end > 0 && text[end - 1] === '\\') end = text.indexOf('$$', end + 2);
      if (end > i + 2) {
        const inner = text.slice(i + 2, end).trim();
        if (inner) {
          pushText(i);
          spans.push({ type: 'math', value: inner, display: true, start: i, end: end + 2 });
          cursor = i = end + 2;
          continue;
        }
      }
      i += 2;
      continue;
    }
    if (text[i] === '$' && text[i + 1] && !/\s/.test(text[i + 1])) {
      let j = i + 1, found = -1;
      while (j < text.length) {
        if (text[j] === '\\' && j + 1 < text.length) { j += 2; continue; }
        if (text[j] === '\n' && text[j + 1] === '\n') break;
        if (text[j] === '$') {
          if (text[j + 1] !== '$' && !/\s/.test(text[j - 1]) && !/\d/.test(text[j + 1] || '')) found = j;
          break;
        }
        j += 1;
      }
      if (found > i + 1) {
        const inner = text.slice(i + 1, found).trim();
        if (inner) {
          pushText(i);
          spans.push({ type: 'math', value: inner, display: false, start: i, end: found + 1 });
          cursor = i = found + 1;
          continue;
        }
      }
    }
    i += 1;
  }
  if (spans.length) {
    pushText(text.length);
    return spans;
  }
  const trimmed = text.trim();
  if (trimmed && !/[\u4e00-\u9fff]/.test(trimmed) && _BARE_LATEX_RE.test(trimmed)) {
    return [{ type: 'math', value: trimmed, display: true, start: 0, end: text.length, bare: true }];
  }
  return [{ type: 'text', value: text, start: 0, end: text.length }];
}

export function insertMathIntoDraft(draft, start, end, latex, { editSpan = null } = {}) {
  const source = String(draft ?? ''), tex = String(latex ?? '').trim();
  const safeStart = Math.max(0, Math.min(source.length, Number.isFinite(start) ? start : source.length));
  const safeEnd = Math.max(safeStart, Math.min(source.length, Number.isFinite(end) ? end : safeStart));
  if (!tex) return { value: source, cursor: safeStart };
  if (editSpan && Number.isInteger(editSpan.start) && Number.isInteger(editSpan.end)
    && editSpan.start >= 0 && editSpan.end <= source.length && editSpan.start <= editSpan.end) {
    const isBlock = editSpan.display || /\\begin\{|\n/.test(tex);
    const wrapped = editSpan.bare ? tex : isBlock ? `$$\n${tex}\n$$` : `$${tex}$`;
    const value = source.slice(0, editSpan.start) + wrapped + source.slice(editSpan.end);
    return { value, cursor: editSpan.start + wrapped.length };
  }
  const before = source.slice(0, safeStart), after = source.slice(safeEnd);
  const isBlock = /\\begin\{|\\int\b|\\sum\b|\\prod\b|\n/.test(tex);
  let inserted;
  if (isBlock) {
    const pre = before && !before.endsWith('\n') ? '\n' : '';
    const post = after && !after.startsWith('\n') ? '\n' : '';
    inserted = `${pre}$$\n${tex}\n$$${post}`;
  } else {
    const pre = before && !/[\s(\[{（【]$/.test(before) ? ' ' : '';
    const post = after && !/^[\s)\]}）】,.，。！？;；:]/.test(after) ? ' ' : '';
    inserted = `${pre}$${tex}$${post}`;
  }
  return { value: before + inserted + after, cursor: before.length + inserted.length };
}

function extractPureFormula(raw) {
  const trimmed = String(raw ?? '').trim();
  if (!trimmed || /^\/compact(?:\s|$)/.test(trimmed)) return '';
  const spans = parseMixedMathSpans(trimmed);
  const maths = spans.filter((s) => s.type === 'math');
  const nonEmptyText = spans.some((s) => s.type === 'text' && s.value.trim());
  if (maths.length === 1 && !nonEmptyText) return maths[0].value;
  if (maths.length > 0) return '';
  if (/[\u4e00-\u9fff]/.test(trimmed)) return '';
  if (trimmed.includes('\n') && !trimmed.startsWith('\\begin{')) return '';
  if (/^[0-9A-Za-z_\\()[\]{}+\-*/^=<>.,\s|!]+$/.test(trimmed) && /[0-9=+\-*/^\\<>]/.test(trimmed)) return trimmed;
  return '';
}

function summarizeQuickRun(item) {
  const res = item?.output;
  if (!res || typeof res !== 'object') return '';
  const input = typeof item.input === 'string' ? item.input : item.tex || item.prose || '';
  const parts = [`[Local compute ${item.tool || 'quick'}]`, input && `input: ${input}`];
  if (res.agreement) parts.push(`agreement: ${res.agreement}`);
  if (res.exact_result || res.normalized) parts.push(`result: ${res.exact_result || res.normalized}`);
  if (res.numeric_approx) parts.push(`numeric: ${res.numeric_approx}`);
  const ce = asArray(res.counterexamples)[0];
  if (ce?.assignment) parts.push(`counterexample: ${JSON.stringify(ce.assignment)}`);
  if (res.receipt_id) parts.push(`receipt_id: ${res.receipt_id}`);
  return parts.filter(Boolean).join(' | ');
}

function splitMessage(value) {
  const text = String(value ?? '');
  const formula = /^(\$\$|`{3,})\n([\s\S]*?)\n\1\n\n([\s\S]*)$/.exec(text);
  return formula ? { math: formula[2], prose: formula[3] === C.formulaOnly ? '' : formula[3] } : { math: '', prose: text };
}

const MATRIX = (rows, cols, env = 'bmatrix') => `\\begin{${env}}${Array.from({ length: rows }, () => Array(cols).fill('#?').join('&')).join('\\\\')}\\end{${env}}`;
const NAV = [['←', 'moveToPreviousChar', '光标左移'], ['→', 'moveToNextChar', '光标右移'], ['⌫', 'deleteBackward', '退格'], ['C', 'clearAll', '清空公式']];
const FUNC_CALL = (name) => [name, `\\${name}\\left(#?\\right)`];
const OP_CALL = (name, args = '#?', label = `${name}( )`) => [label, `\\operatorname{${name}}\\left(${args}\\right)`, 'op'];
const KEYS = {
  calc: [
    [['x'], ['y'], ['z'], ['a/b', '\\frac{#@}{#?}'], ['x²', '#@^2'], ['xⁿ', '#@^{#?}'],
      ['xₙ', '#@_{#?}'], ['√', '\\sqrt{#0}'], ['ⁿ√', '\\sqrt[#?]{#0}'],
      ['|x|', '\\left|#0\\right|'], ['( )', '\\left(#0\\right)'], ['[ ]', '\\left[#0\\right]'],
      ['π', '\\pi'], ['e'], [',', ',']],
    [['7'], ['8'], ['9'], ['÷', '\\div', 'op'],
      ['4'], ['5'], ['6'], ['×', '\\cdot', 'op'],
      ['1'], ['2'], ['3'], ['−', '-', 'op'],
      ['0'], ['.'], ['='], ['+', '+', 'op'],
      ['<', '<'], ['≤', '\\le'], ['≥', '\\ge'], ['>', '>']],
  ],
  func: [[
    ['∫', '\\int #?\\,dx', 'op'], ['∫ₐᵇ', '\\int_{#?}^{#?} #?\\,dx', 'op'],
    ['d/dx', '\\frac{d}{dx}\\left(#?\\right)', 'op'], ['d²/dx²', '\\frac{d^2}{dx^2}\\left(#?\\right)', 'op'],
    ['∂/∂x', '\\frac{\\partial}{\\partial x}', 'op'],
    ['∑', '\\sum_{#?=#?}^{#?}', 'op'], ['∏', '\\prod_{#?=#?}^{#?}', 'op'],
    ['lim', '\\lim_{x \\to #?}', 'op'], ['∇', '\\nabla', 'op'], ['|ₐᵇ', '\\Big|_{#?}^{#?}', 'op'],
    ...['sin', 'cos', 'tan', 'ln', 'exp'].map(FUNC_CALL),
    ['asin', '\\arcsin\\left(#?\\right)'], ['acos', '\\arccos\\left(#?\\right)'], ['atan', '\\arctan\\left(#?\\right)'],
    FUNC_CALL('sinh'), FUNC_CALL('cosh'),
    ['logₐ', '\\log_{#?}\\left(#?\\right)'], ['C(n,k)', '\\binom{#?}{#?}'], ['n!', '!'],
    ['分段', '\\begin{cases}#? & #?\\\\#? & #?\\end{cases}'], ['∞', '\\infty'],
  ]],
  matrix: [[
    ['2×2', MATRIX(2, 2), 'accent'], ['3×3', MATRIX(3, 3), 'accent'], ['2×3', MATRIX(2, 3)],
    ['列向量', MATRIX(3, 1)], ['( )矩阵', MATRIX(2, 2, 'pmatrix')],
    ['+行', null, 'op', 'addRowAfter'], ['+列', null, 'op', 'addColumnAfter'],
    ['−行', null, '', 'removeRow'], ['−列', null, '', 'removeColumn'],
    ['下格 ⇥', null, '', 'moveToNextPlaceholder'],
    ['det', '\\det\\left(#?\\right)'], ['tr', '\\operatorname{tr}\\left(#?\\right)'],
    ['A⁻¹', '#@^{-1}'], ['Aᵀ', '#@^{\\top}'], ['Aᴴ', '#@^{\\mathsf{H}}'],
    ['‖·‖', '\\left\\|#?\\right\\|'], ['⟨·,·⟩', '\\left\\langle #?, #? \\right\\rangle'],
    ['⊗', '\\otimes'], ['⊕', '\\oplus'], ['vec', '\\vec{#0}'],
    ['x̂', '\\hat{#0}'], ['x̄', '\\bar{#0}'], ['x̃', '\\tilde{#0}'],
    ['Iₙ', 'I_n'], ['diag', '\\operatorname{diag}\\left(#?\\right)'],
  ]],
  cas: [[
    OP_CALL('solve', '#?, x'), OP_CALL('factor'), OP_CALL('expand'), OP_CALL('simplify'),
    OP_CALL('series', '#?, x, 0, 6'), OP_CALL('diff', '#?, x'), OP_CALL('integrate', '#?, x'), OP_CALL('limit', '#?, x, 0'),
    OP_CALL('rref'), OP_CALL('det'), OP_CALL('inv'), OP_CALL('eig'),
    OP_CALL('plot'), OP_CALL('plot', '#?, #?', 'plot(f,g)'), ['{ }', '\\left\\{#0\\right\\}'], [',', ','],
  ]],
  greek: [[
    ['α', '\\alpha'], ['β', '\\beta'], ['γ', '\\gamma'], ['δ', '\\delta'], ['ε', '\\varepsilon'], ['ζ', '\\zeta'], ['η', '\\eta'],
    ['θ', '\\theta'], ['ι', '\\iota'], ['κ', '\\kappa'], ['λ', '\\lambda'], ['μ', '\\mu'], ['ν', '\\nu'], ['ξ', '\\xi'],
    ['π', '\\pi'], ['ρ', '\\rho'], ['σ', '\\sigma'], ['τ', '\\tau'], ['φ', '\\varphi'], ['χ', '\\chi'], ['ψ', '\\psi'],
    ['ω', '\\omega'], ['ϵ', '\\epsilon'], ['ϕ', '\\phi'], ['ϑ', '\\vartheta'], ['Γ', '\\Gamma'], ['Δ', '\\Delta'], ['Θ', '\\Theta'],
    ['Λ', '\\Lambda'], ['Ξ', '\\Xi'], ['Π', '\\Pi'], ['Σ', '\\Sigma'], ['Φ', '\\Phi'], ['Ψ', '\\Psi'], ['Ω', '\\Omega'],
  ]],
  sym: [[
    ['≠', '\\neq'], ['≈', '\\approx'], ['≡', '\\equiv'], ['≃', '\\simeq'], ['≅', '\\cong'], ['±', '\\pm'], ['⊢', '\\vdash'],
    ['≪', '\\ll'], ['≫', '\\gg'], ['→', '\\to'], ['←', '\\leftarrow'], ['↦', '\\mapsto'], ['⇒', '\\implies'], ['⇔', '\\iff'],
    ['∀', '\\forall'], ['∃', '\\exists'], ['∧', '\\land'], ['∨', '\\lor'], ['¬', '\\lnot'], ['⊤', '\\top'], ['⊥', '\\bot'],
    ['∈', '\\in'], ['∉', '\\notin'], ['⊆', '\\subseteq'], ['∖', '\\setminus'], ['∪', '\\cup'], ['∩', '\\cap'], ['∅', '\\emptyset'],
    ['ℝ', '\\mathbb{R}'], ['ℂ', '\\mathbb{C}'], ['ℤ', '\\mathbb{Z}'], ['ℕ', '\\mathbb{N}'], ['ℚ', '\\mathbb{Q}'], ['𝔼', '\\mathbb{E}'], ['ℙ', '\\mathbb{P}'],
  ]],
};
const KEY_COLS = { calc: [3, 4], func: [5], matrix: [5], cas: [4], greek: [7], sym: [7] };

export function mountComputePane({ api, controller, kit, md, notify, copy, onImage, onSendToExplain, onHealth, onDrawerChange,
  window: win = kit.doc.defaultView, narrow = false, timers = globalThis, computeJobs = null } = {}) {
  const ownsJobs = !computeJobs;
  computeJobs ??= createComputeJobs({ api, timers, watchFactory: typeof win?.EventSource === 'function' ? (url) => new win.EventSource(url) : undefined });
  const element = kit.el('section', 'cp');
  const role = (node, name) => { node.setAttribute('data-role', `compute-${name}`); return node; };
  const button = (label, action, callback, title = '', cls = 'cp-chip') => {
    const node = kit.button(label, cls, title, callback);
    node.setAttribute('data-action', `compute-${action}`);
    return node;
  };
  role(element, 'pane');
  const tape = role(kit.el('div', 'cp-tape'), 'tape');
  tape.setAttribute('role', 'log');
  tape.setAttribute('aria-label', '计算记录');
  const cells = kit.el('div', 'cp-cells');
  const earlier = button('↑ 更早的计算', 'earlier', () => void controller.loadOlder());
  const empty = kit.el('p', 'cp-empty', C.empty);
  const sessionDock = mountSessionDock({
    kit,
    layout: 'compute',
    commands: {
      interrupt: () => controller.interrupt(),
      stopTask: (taskId) => controller.stopTask(taskId),
      cancelCompute: computeJobs.cancel, isCancellingCompute: computeJobs.isCancelling, notify,
      dismissWarning: () => controller.dismissContextWarning(),
    },
  });
  const { dock, warnBar: warning } = sessionDock;
  const composerDock = kit.el('section', 'cp-composer');
  const strip = role(kit.el('div', 'cp-math-hint'), 'instant-strip');
  const inspectText = kit.el('span', 'cp-instant-text');
  strip.append(inspectText);
  const picker = createContextPicker({ api, controller, kit });

  const mathRow = kit.el('div', 'cp-math-row');
  const fieldSlot = kit.el('div', 'cp-field-slot');
  const fallback = role(kit.el('input', 'cp-math-input'), 'math-fallback');
  fallback.type = 'text'; fallback.placeholder = C.mathPlaceholder; fallback.autocomplete = 'off'; fallback.spellcheck = false;
  fallback.setAttribute('aria-label', C.mathLabel);
  let field = fallback;
  fieldSlot.appendChild(fallback);
  const insertMathBtn = button(C.insertMath, 'insert-math', () => commitMathIntoProse(), C.insertMathTitle, 'ctl-sm cp-primary-btn');
  const fast = button(C.fast, 'fast-eval', () => void fastCurrent(false), C.fastTitle, 'ctl-sm');
  const keypadToggle = button(C.keypad, 'keypad-toggle', () => setKeypad(keypad.hidden), C.keypadTitle, 'ctl-sm');
  const closeMathBtn = button('×', 'math-close', () => setMathDock(false, { focusProse: true }), T.close, 'ctl-sm');
  for (const ctl of [insertMathBtn, fast, keypadToggle, closeMathBtn]) ctl.addEventListener('mousedown', (event) => event.preventDefault());
  mathRow.append(kit.el('span', 'cp-fx', 'ƒ(x)'), fieldSlot, insertMathBtn, fast, keypadToggle, closeMathBtn);

  const mixedPreview = role(kit.el('div', 'cp-mixed-preview'), 'mixed-preview');
  mixedPreview.hidden = true;
  const prose = role(kit.el('textarea', 'ex-input cp-prose-input'), 'nl-input');
  prose.rows = 2;
  prose.placeholder = C.promptPlaceholder;
  prose.setAttribute('aria-label', C.promptLabel);
  const mathToggle = button(C.mathToggle, 'math-toggle', () => setMathDock(mathDock.hidden, { withKeypad: true }), C.mathToggleTitle, 'ctl-sm');
  mathToggle.addEventListener('mousedown', (event) => event.preventDefault());
  // Reuse Explain's composer frame through its explicit input/controls adapter (no DOM surgery).
  const composer = createComposer({
    controller, kit, picker, window: win,
    input: { textarea: prose, nodes: [mixedPreview, prose] },
    controls: {
      routeAction: 'compute-route-menu',
      attachAction: 'compute-attach',
      attachIcon: explainerIcons.paperclip,
      pasteAction: 'compute-paste',
      pickerAction: 'compute-context-picker',
      showPeer: false, showMeter: false, showCompact: false,
      extraBeforeGrow: [mathToggle],
      sendAction: 'compute-send',
      sendLabel: C.send,
    },
    onInsertText() {
      editingSpan = null;
      syncInsertLabel();
      paintMixedPreview();
      syncDraft();
      updatePreview();
    },
    prepareDraft(state) {
      const draft = visibleInput();
      const question = editingSpan && draft.tex
        ? insertMathIntoDraft(prose.value, prose.value.length, prose.value.length, draft.tex, { editSpan: editingSpan }).value.trim()
        : composeComputeMessage(draft.tex, draft.prose);
      if (!question && !state.pending) { notify?.(C.inputRequired, 'alert'); return null; }
      const compactOnly = draft.prose === '/compact';
      const priorContext = compactOnly || !unseenQuick.length ? '' : unseenQuick.slice(-4).join('\n');
      return { question, compactOnly, priorContext };
    },
    onAccepted({ compactOnly }) {
      if (compactOnly) { controller.setDraft(''); return; }
      unseenQuick.length = 0;
      editingSpan = null;
      syncInsertLabel();
      field.value = '';
      prose.value = '';
      paintMixedPreview();
      setMathDock(false);
      updatePreview();
    },
  });

  const keypad = role(kit.el('div', 'cp-keypad'), 'keypad');
  const keyTabs = kit.el('div', 'cp-key-tabs');
  const navKeys = kit.el('div', 'cp-nav-keys');
  for (const [label, cmd, title] of NAV) {
    const key = button(label, 'key-cmd', () => command(cmd), title, 'cp-key cp-nav-key');
    key.setAttribute('data-cmd', cmd);
    key.setAttribute('aria-label', title);
    key.addEventListener('mousedown', (event) => event.preventDefault());
    navKeys.appendChild(key);
  }
  const grid = kit.el('div');
  const tabButtons = new Map();
  const keyTabBar = kit.el('div', 'cp-key-tabbar');
  for (const [name, label] of Object.entries(C.keypadTabs)) {
    const btn = button(label, 'keypad-tab', () => showKeyTab(name), '', 'cp-key-tab');
    btn.setAttribute('data-kp', name);
    btn.addEventListener('mousedown', (event) => event.preventDefault());
    tabButtons.set(name, btn);
    keyTabBar.appendChild(btn);
  }
  keyTabs.append(keyTabBar, navKeys);
  keypad.append(keyTabs, grid);
  const mathDock = role(kit.el('div', 'cp-math-dock'), 'math-dock');
  mathDock.hidden = true;
  mathDock.append(mathRow, strip, keypad);
  composerDock.append(composer.element, mathDock);
  tape.append(earlier, empty, cells);
  const engineBar = role(kit.el('div', 'cp-engine-bar'), 'engines');
  engineBar.setAttribute('aria-label', C.engines);
  engineBar.hidden = true;
  element.append(engineBar, tape, dock, warning, composerDock);

  let disposed = false, previewTimer, drawerTimer, lastDraft = '', lastMath = '', localSeq = 0, lastNotice = 0;
  let watchFrame = null, liveBox = null, liveHostRow = null, drawerTab = 'receipts', editingSpan = null, cellCollection = null;
  const local = [], unseenQuick = [], rows = new Map(), requests = new Map();
  let lastByKey = new Map();
  const liveSurface = mountTurnSurface({
    normalize: false,
    renderBlock: (block, { registerCleanup }) => {
      const part = kit.el('div', 'cp-live-block');
      renderCleanups = { push: registerCleanup };
      try { part.append(...transcript.renderBlock(block, '')); } finally { renderCleanups = null; }
      return [part];
    },
  });
  const mathText = () => String(field.value ?? '').trim();
  const activeFormula = () => mathText() || extractPureFormula(prose.value);
  const podOptions = { kit, md, window: win, copy, onImage, onReverify: reverify,
    onLean: requestLean,
    onExplain: (context) => onSendToExplain?.(formatExplainHandoff(context)) };
  let renderCleanups = null;
  const transcript = createTranscriptRenderer({ api, kit, md, onImage, computeJobs,
    onNotice: notify, onEventPatched: (id, patch) => controller.patchEvent(id, patch),
    compute: { ...podOptions, registerCleanup: (fn) => renderCleanups?.push(fn) } });
  const clean = (fns = []) => { for (const fn of fns) fn(); };

  function setKeypad(open) {
    keypad.hidden = !open;
    keypadToggle.setAttribute('aria-expanded', String(open));
    keypadToggle.classList.toggle('is-active', open);
  }
  function syncInsertLabel() {
    insertMathBtn.textContent = editingSpan ? C.updateMath : C.insertMath;
    insertMathBtn.title = editingSpan ? C.updateMathTitle : C.insertMathTitle;
  }
  function setMathDock(open, { withKeypad = false, focusProse = false } = {}) {
    mathDock.hidden = !open;
    mathToggle.setAttribute('aria-expanded', String(open));
    mathToggle.classList.toggle('is-active', open);
    if (open) {
      if (withKeypad) setKeypad(true);
      field.focus?.();
    } else {
      editingSpan = null;
      syncInsertLabel();
      if (focusProse) prose.focus?.();
    }
    updatePreview();
  }
  function renderMixedNodes(container, text, { interactive = false } = {}) {
    const spans = parseMixedMathSpans(text);
    const hasMath = spans.some((s) => s.type === 'math');
    container.replaceChildren();
    if (!hasMath) return false;
    spans.forEach((span, idx) => {
      if (span.type === 'text') {
        if (span.value) container.appendChild(kit.doc.createTextNode(span.value));
        return;
      }
      if (interactive) {
        const chip = kit.button('', `cp-inline-math${span.display ? ' is-block' : ''}`, C.editMathHint, () => {
          editingSpan = { start: span.start, end: span.end, display: span.display, bare: Boolean(span.bare) };
          syncInsertLabel();
          field.value = span.value;
          setMathDock(true, { withKeypad: true });
          if (span.value.includes('\\begin{')) showKeyTab('matrix');
          mathChanged();
        });
        chip.setAttribute('data-action', 'compute-edit-math-span');
        chip.setAttribute('data-span-index', String(idx));
        renderMath(chip, span.value, span.display, { md, katex: win?.katex });
        container.appendChild(chip);
      } else {
        const box = kit.el(span.display ? 'div' : 'span', span.display ? 'cp-cell-math' : 'cp-cell-inline-math');
        renderMath(box, span.value, span.display, { md, katex: win?.katex });
        container.appendChild(box);
      }
    });
    return true;
  }
  function paintMixedPreview() {
    const hasMath = renderMixedNodes(mixedPreview, prose.value, { interactive: true });
    mixedPreview.hidden = !hasMath;
  }
  function commitMathIntoProse() {
    const tex = mathText();
    if (!tex) { setMathDock(false, { focusProse: true }); return; }
    const start = prose.selectionStart ?? prose.value.length;
    const end = prose.selectionEnd ?? start;
    const next = insertMathIntoDraft(prose.value, start, end, tex, { editSpan: editingSpan });
    prose.value = next.value;
    prose.setSelectionRange?.(next.cursor, next.cursor);
    editingSpan = null;
    syncInsertLabel();
    field.value = '';
    paintMixedPreview();
    syncDraft();
    setMathDock(false, { focusProse: true });
  }
  function showKeyTab(name) {
    for (const [key, btn] of tabButtons) btn.setAttribute('aria-pressed', String(key === name));
    grid.className = name === 'calc' ? 'cp-key-split' : '';
    const cols = KEY_COLS[name] || [5];
    grid.replaceChildren(...KEYS[name].map((group, i) => {
      const block = kit.el('div', `cp-key-grid cols-${cols[i] || 5}`);
      for (const [label, tex = label, tone = /^[0-9.]$/.test(label) ? 'num' : '', cmd] of group) {
        const key = button(label, cmd ? 'key-cmd' : 'key', () => cmd ? command(cmd) : insert(tex), '', `cp-key ${tone}`);
        key.setAttribute(cmd ? 'data-cmd' : 'data-ins', cmd || tex);
        key.addEventListener('mousedown', (event) => event.preventDefault());
        block.appendChild(key);
      }
      return block;
    }));
  }
  function editFallback(tex) {
    const value = String(field.value ?? ''), start = field.selectionStart ?? value.length, end = field.selectionEnd ?? start;
    const selected = value.slice(start, end);
    const insertText = tex.replace(/#[@0]/g, selected);
    const mark = insertText.indexOf('#?');
    const replacement = insertText.replaceAll('#?', '');
    field.value = value.slice(0, start) + replacement + value.slice(end);
    const cursor = start + (mark < 0 ? replacement.length : mark);
    field.setSelectionRange?.(cursor, cursor);
  }
  function insert(tex) {
    field.focus?.();
    if (typeof field.insert === 'function') field.insert(tex, { insertionMode: 'replaceSelection', selectionMode: 'placeholder', format: 'latex' });
    else editFallback(tex);
    mathChanged();
  }
  function command(cmd) {
    field.focus?.();
    if (cmd === 'clearAll') field.value = '';
    else if (typeof field.executeCommand === 'function') field.executeCommand(cmd);
    else {
      const value = String(field.value ?? ''), start = field.selectionStart ?? value.length, end = field.selectionEnd ?? start;
      if (cmd === 'deleteBackward') {
        const at = end > start ? start : Math.max(0, start - 1);
        field.value = value.slice(0, at) + value.slice(end);
        field.setSelectionRange?.(at, at);
      } else if (cmd === 'moveToNextChar' || cmd === 'moveToPreviousChar') {
        const at = Math.max(0, Math.min(value.length, start + (cmd === 'moveToNextChar' ? 1 : -1)));
        field.setSelectionRange?.(at, at);
      }
    }
    mathChanged();
  }
  const enterProse = (e) => {
    if (e.key !== 'Enter' || e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    void submit();
  };
  const enterMath = (e) => {
    if (e.key !== 'Enter' || e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    if (editingSpan || String(prose.value ?? '').trim()) commitMathIntoProse();
    else void submit();
  };
  function wireMath(fieldNode) {
    fieldNode.addEventListener('input', mathChanged);
    fieldNode.addEventListener('keydown', enterMath);
  }
  wireMath(fallback);
  prose.addEventListener('keydown', enterProse);
  prose.addEventListener('input', () => {
    editingSpan = null;
    syncInsertLabel();
    paintMixedPreview();
    syncDraft();
    updatePreview();
  });
  const registry = win?.customElements ?? kit.doc.defaultView?.customElements;
  if (registry) {
    const url = resolveStaticAssetUrl('/static/vendor/dist/mathlive.min.mjs', win);
    const load = registry.get('math-field') ? Promise.resolve({}) : import(url);
    void load.then(({ MathfieldElement = registry.get('math-field') }) => {
      if (disposed || !MathfieldElement || !registry.get('math-field')) return;
      MathfieldElement.fontsDirectory = resolveStaticAssetUrl('/static/vendor/dist/fonts', win);
      MathfieldElement.soundsDirectory = null;
      const mf = role(kit.el('math-field', 'cp-math-input'), 'math-field');
      mf.setAttribute('aria-label', C.mathLabel);
      mf.setAttribute('placeholder', '\\text{' + C.mathPlaceholder + '}');
      mf.mathVirtualKeyboardPolicy = 'manual'; mf.smartFence = true; mf.smartSuperscript = true;
      const active = kit.doc.activeElement === fallback;
      mf.value = fallback.value;
      field = mf;
      wireMath(mf);
      fieldSlot.replaceChildren(mf);
      if (active) mf.focus?.();
    }).catch(() => { /* The visible text input is already usable. */ });
  }

  function abort(key) {
    requests.get(key)?.abort();
    requests.delete(key);
  }
  async function request(key, url, body, timeoutMs) {
    abort(key);
    if (disposed) return null;
    const flight = new AbortController();
    requests.set(key, flight);
    const opts = { signal: flight.signal, ...(timeoutMs ? { timeoutMs } : {}) };
    let res;
    try {
      res = body === undefined ? await api.getJson(url, { ...opts, cache: 'no-store' }) : await api.postJson(url, body, opts);
    } catch (error) { res = { ok: false, error: error?.message }; }
    if (disposed || requests.get(key) !== flight) return null;
    requests.delete(key);
    return res;
  }
  const err = (res, label = C.error) => resultDetail(res, res?.data?.error || res?.error || label);

  function updatePreview() {
    const tex = activeFormula();
    if (tex === lastMath && !strip.hidden && tex) return;
    lastMath = tex;
    if (previewTimer !== undefined) timers.clearTimeout(previewTimer);
    previewTimer = undefined;
    abort('inspect');
    strip.hidden = !tex;
    if (!tex) return;
    inspectText.textContent = C.preview;
    inspectText.classList.remove('warn');
    previewTimer = timers.setTimeout(async () => {
      previewTimer = undefined;
      const res = await request('inspect', computeRoutes.inspect, { expr: tex, rhs: '', relation: '==', assumptions: [] });
      if (!res) return;
      const result = res.data || {};
      const note = asArray(result.diagnostics).find((item) => ['error', 'warning'].includes(item?.severity));
      inspectText.classList.toggle('warn', Boolean(note) || !res.ok || result.ok === false);
      const preview = note?.message || (!res.ok || result.ok === false ? err(res, C.previewError) : '');
      inspectText.textContent = '';
      if (preview) inspectText.textContent = preview;
      else if (result.preview_value !== undefined && result.preview_value !== '') inspectText.textContent = String(result.preview_value);
      else {
        const kind = result.preview_kind || result.kind;
        let numeric;
        if (['expression', 'eval'].includes(kind) && !asArray(result.assumptions).length) {
          try { numeric = compileSafeMathFn(result.normalized)(NaN); } catch { /* Unsupported in the grapher grammar. */ }
        }
        if (own(C.previewKinds, kind)) inspectText.textContent = C.previewKinds[kind];
        else if (Number.isFinite(numeric)) inspectText.textContent = `= ${Number(numeric.toPrecision(12))}`;
        else if (result.latex) renderMath(inspectText, result.latex, false, { md, katex: win?.katex });
        else inspectText.textContent = result.normalized || C.previewReady;
      }
      inspectText.title = inspectText.textContent;
    }, 300);
  }
  function syncDraft() {
    lastDraft = composeComputeMessage(mathText(), prose.value);
    controller.setDraft(lastDraft, { silent: true });
  }
  function mathChanged() {
    syncDraft();
    updatePreview();
  }
  function prefill(tex, text) {
    if (tex !== undefined) {
      field.value = tex;
      if (tex) setMathDock(true, { withKeypad: false });
    }
    controller.setDraft(composeComputeMessage(mathText(), text));
    paintMixedPreview();
    updatePreview();
    prose.focus?.();
  }
  const visibleInput = () => ({ tex: mathText(), prose: String(prose.value ?? '').trim() });
  const submit = () => composer.submit();
  function inputLatex(input, result) {
    if (typeof input === 'string' && input.trim()) return input.trim();
    if (input?.lhs && input?.rhs && ['=', '==', '<', '<=', '>', '>='].includes(input.relation ?? '==')) {
      return `${input.lhs} ${input.relation ?? '=='} ${input.rhs}`;
    }
    return input?.latex || input?.ascii || input?.expr || result?.input_latex || '';
  }
  function requestLean(context) {
    const draft = visibleInput(), state = controller.state;
    const formula = inputLatex(context.input, context.result);
    if (composer.sendBlocked(state)) {
      notify?.(C.finishTurnFirst, 'alert');
      return;
    }
    if (draft.prose || state.pending || (draft.tex && draft.tex !== formula)) {
      notify?.(C.keepDraft, 'alert');
      return;
    }
    const assumptions = asArray(context.result.assumptions).filter((a) => a?.name && a.domain && a.domain !== 'unknown')
      .map((a) => C.assume(a.name, a.domain)).join('；');
    const prompt = [C.leanPrompt, assumptions && C.assumptions + '：' + assumptions,
      !formula && formatExplainHandoff(context)].filter(Boolean).join('\n\n');
    prefill(formula, prompt);
    void submit();
  }
  function reverify({ input, result }, name, domain) {
    const tex = inputLatex(input, result);
    const assumptions = asArray(result.assumptions).filter((a) => typeof a?.name === 'string' && a.name !== name)
      .map(({ name: symbol, domain: value }) => ({ name: symbol, domain: value }));
    if (domain !== 'unknown') assumptions.push({ name, domain });
    if (tex) void runQuick(tex, assumptions, false, domain === 'positive' ? C.setPositive(name) : C.assume(name, domain));
    else if (input?.lhs && input?.rhs) {
      const draft = { ...input, assumptions };
      void runLocal(computeRoutes.verify, draft, { prose: [draft.lhs, draft.relation, draft.rhs].filter(Boolean).join(' '), input: draft, tool: 'compute_verify' });
    }
  }
  function runQuick(tex, assumptions = [], preferGraph = false, label = '') {
    return runLocal(computeRoutes.quick, { latex: tex, ascii: '', assumptions },
      { tex, prose: label, input: tex, tool: preferGraph ? 'plot' : 'quick', preferGraph });
  }
  function fastCurrent(drawing) {
    const tex = activeFormula();
    if (!tex) return;
    return runQuick(tex, [], drawing);
  }
  async function runLocal(url, payload, cell) {
    const item = { ...cell, key: `local:${++localSeq}`, ts: Date.now() / 1000, output: null };
    local.push(item);
    paintTape(controller.state, { stick: true });
    const res = await computeJobs.run(url, payload, (job) => {
      if (disposed) return;
      item.job = job;
      paintTape(controller.state);
    });
    if (!res || disposed) return;
    item.job = null;
    item.output = res.data?.kind || res.data?.agreement || res.data?.diagnostics || res.data?.job_status ? res.data
      : { ok: false, agreement: 'failed', error: err(res) };
    const summary = summarizeQuickRun(item);
    if (summary) unseenQuick.push(summary);
    paintTape(controller.state);
  }

  function cellPair(key) {
    const pair = kit.el('div', 'cp-pair');
    pair.setAttribute('data-compute-cell', key);
    const input = kit.el('div', 'cp-cell-in'), output = kit.el('div', 'cp-cell-out');
    const inIndex = kit.el('span', 'cp-cell-idx'), outIndex = kit.el('span', 'cp-cell-idx');
    const inBody = kit.el('div', 'cp-cell-input'), outBody = kit.el('div', 'cp-cell-output');
    input.append(inIndex, inBody); output.append(outIndex, outBody); pair.append(input, output);
    return { pair, input, output, inBody, outBody, inIndex, outIndex, cleanups: [] };
  }
  function paintInput(item, entry) {
    const bare = item.user ? splitMessage(item.user.text) : { math: item.tex, prose: item.prose };
    entry.inBody.replaceChildren();
    if (bare.prose) {
      const proseBox = kit.el('div', 'cp-cell-prose');
      if (!renderMixedNodes(proseBox, bare.prose, { interactive: false })) proseBox.textContent = bare.prose;
      entry.inBody.appendChild(proseBox);
    }
    if (bare.math) {
      const math = kit.el('div', 'cp-cell-math');
      renderMath(math, bare.math, false, { md, katex: win?.katex });
      entry.inBody.appendChild(math);
    }
    const ev = item.user;
    if (ev?.quoted) entry.inBody.appendChild(kit.el('blockquote', 'cc-quote', String(ev.quoted).slice(0, 800)));
    for (const asset of asArray(ev?.assets)) {
      const url = typeof asset === 'string' ? explainAssetUrl(asset) : asset?.asset ? explainAssetUrl(asset.asset) : asset?.url;
      if (typeof url !== 'string' || !url.startsWith(explainRoutes.explainAsset)) continue;
      const image = kit.el('img', 'cp-cell-attachment');
      image.src = url; image.alt = asset?.filename || T.imageOnly; image.loading = 'lazy';
      image.addEventListener('click', () => onImage?.(url, image.alt));
      entry.inBody.appendChild(image);
    }
    entry.input.hidden = !entry.inBody.children.length;
  }
  function historyControls(answer, busy) {
    if (!answer?.id || answer.role !== 'assistant') return null;
    const footer = kit.el('div', 'cp-turn-actions');
    const turnId = answer.turn_id || answer.reply_to_event_id || answer.id;
    const retry = button(T.retrySame, 'retry', () => void controller.retryTurn(turnId), T.retrySameTitle);
    retry.setAttribute('data-cp-turn-control', '');
    retry.disabled = busy;
    footer.appendChild(retry);
    const { numbers, at, later } = turnVersions(answer);
    if (numbers.length > 1) {
      const prev = button('‹', 'attempt-prev', () => void controller.switchAttempt(turnId, numbers[at - 1]), T.previousVersion);
      const next = button('›', 'attempt-next', () => void controller.switchAttempt(turnId, numbers[at + 1]), T.nextVersion);
      for (const [control, boundary] of [[prev, at <= 0], [next, at >= numbers.length - 1]]) {
        control.setAttribute('data-cp-turn-control', '');
        if (boundary) control.setAttribute('data-cp-turn-boundary', '');
        control.disabled = busy || boundary;
      }
      footer.append(prev, kit.el('span', '', `${at + 1} / ${numbers.length}`), next);
      if (later) footer.appendChild(kit.el('span', 'cp-later-turns', later));
    }
    if (answer.context_excludable) {
      footer.appendChild(button(answer.context_excluded ? T.contextRestore : T.contextExclude, 'turn-context',
        () => void controller.setContextExcluded(answer.id, !answer.context_excluded)));
    }
    if (answer.status === 'failed' || answer.failed_turn_id) {
      const fold = kit.el('details', 'cp-delete-check');
      fold.append(kit.el('summary', '', T.delete), button(T.confirm, 'turn-delete',
        () => void controller.deleteFailedTurn(answer.id), T.deleteFailedConfirm));
      footer.appendChild(fold);
    }
    return footer;
  }
  function paintOutput(item, row, busy) {
    clean(row.cleanups);
    row.cleanups = [];
    row.outBody.replaceChildren();
    row.jobView = null;
    renderCleanups = row.cleanups;
    try {
      if (item.output) row.outBody.appendChild(renderComputePod({ ...podOptions, result: item.output, input: item.input,
        tool: item.tool, preferGraph: item.preferGraph, registerCleanup: (fn) => row.cleanups.push(fn) }));
      else if (item.job) {
        row.jobView = mountComputeJobRow({ kit, onCancel: computeJobs.cancel, onNotice: notify });
        row.outBody.appendChild(row.jobView.element);
      } else if (item.tool) row.outBody.appendChild(kit.el('div', 'cp-pending', C.running));
      else if (item.answer) {
        const ev = item.answer;
        const content = () => {
          const nodes = [];
          const blocks = asArray(ev.blocks);
          if (blocks.length || (ev.text && !ev.error_text)) nodes.push(transcript.renderTurn({ role: 'assistant',
            blocks: blocks.length ? blocks : [{ type: 'text', text: ev.text }] }, ev.source_sid, false));
          if (ev.error_text) nodes.push(kit.el('div', 'cp-warning bad', ev.error_text));
          return nodes;
        };
        if (ev.context_excluded) {
          const fold = kit.el('details', 'cp-excluded');
          fold.append(kit.el('summary', '', T.excludedPair), ...content());
          row.outBody.appendChild(fold);
        } else row.outBody.append(...content());
        transcript.renderLeanChecks(row.outBody, ev);
        const controls = historyControls(ev, busy);
        if (controls) row.outBody.appendChild(controls);
      } else if (item.note) row.outBody.appendChild(kit.el('p', 'cp-pod-text', item.note.text || item.note.summary || ''));
    } finally { renderCleanups = null; }
    row.output.hidden = !row.outBody.children.length;
  }
  function paintLive(blocks, turnId, row, eid) {
    if (!row || !blocks.length) {
      liveSurface.clear();
      liveBox?.remove(); liveBox = null;
      if (liveHostRow) { liveHostRow.output.hidden = !liveHostRow.outBody.children.length; liveHostRow = null; }
      return;
    }
    if (liveHostRow && liveHostRow !== row) {
      liveSurface.clear(); liveBox?.remove(); liveBox = null;
      liveHostRow.output.hidden = !liveHostRow.outBody.children.length;
    }
    if (!liveBox) { liveBox = kit.el('div', 'cp-live'); row.outBody.appendChild(liveBox); }
    else if (!liveBox.parentNode) row.outBody.appendChild(liveBox);
    liveHostRow = row; row.output.hidden = false;
    liveSurface.renderLive({ host: liveBox, eid, turnId, blocks });
  }
  function paintLiveOnly(state) {
    const oldHeight = tape.scrollHeight || 0, oldTop = tape.scrollTop || 0;
    const stick = oldHeight - oldTop - (tape.clientHeight || 0) < 80;
    const blocks = asArray(state.liveBlocks);
    const liveKey = state.liveTurnId || state.runtime?.active_turn_id || [...rows.keys()].at(-1) || 'live';
    const existing = rows.get(liveKey);
    if (blocks.length && !existing) { paintTape(state); return; }
    const liveRow = blocks.length && !lastByKey.get(liveKey)?.answer ? existing : null;
    paintLive(liveRow ? blocks : [], liveKey, liveRow, state.eid);
    if (stick) tape.scrollTop = tape.scrollHeight;
  }
  function paintTape(state, change = {}) {
    const oldHeight = tape.scrollHeight || 0, oldTop = tape.scrollTop || 0;
    const stick = change.stick === true || change.stick === 'bottom' || oldHeight - oldTop - (tape.clientHeight || 0) < 80;
    const { byKey, sequence } = projectSessionPage(state.events);
    lastByKey = byKey;
    const blocks = asArray(state.liveBlocks);
    const liveKey = state.liveTurnId || state.runtime?.active_turn_id || [...byKey.keys()].at(-1) || 'live';
    if (blocks.length && !byKey.has(liveKey)) sequence.push({ key: liveKey, ts: Date.now() / 1000 });
    const all = [...sequence, ...local].sort((a, b) => a.ts - b.ts);
    const busy = Boolean(state.activeJob || state.runtime?.busy || state.submitting);
    let turnNumber = Math.floor((state.offset || 0) / 2);
    cellCollection = reconcileKeyed(cells, all.map((item) => ({ id: item.key, item, number: item.boundary ? null : ++turnNumber })), {
      create: ({ id, item }) => {
        if (item.boundary) return renderCompactDivider(kit, item.boundary);
        const row = cellPair(id); rows.set(id, row); return row.pair;
      },
      patch(_node, { id, item, number }) {
        if (item.boundary) return;
        const row = rows.get(id);
        row.inIndex.textContent = `In[${number}]`; row.outIndex.textContent = `Out[${number}]`;
        const input = JSON.stringify(item.user || [item.tex, item.prose]);
        if (row.inputKey !== input) { row.inputKey = input; paintInput(item, row); }
        const output = item.tool ? item.output || item.job?.job_id || null : JSON.stringify([item.answer, item.note]);
        if (row.outputKey !== output) { row.outputKey = output; paintOutput(item, row, busy); }
        if (item.job) row.jobView?.update(item.job, computeJobs.isCancelling(item.job.job_id));
        if (row.busy !== busy) {
          row.busy = busy;
          for (const ctl of row.outBody.querySelectorAll('[data-cp-turn-control]')) ctl.disabled = busy || ctl.hasAttribute('data-cp-turn-boundary');
        }
      },
      remove: (_node, { id }) => { const row = rows.get(id); if (row) clean(row.cleanups); rows.delete(id); },
    });
    const liveRow = blocks.length && !byKey.get(liveKey)?.answer ? rows.get(liveKey) : null;
    paintLive(liveRow ? blocks : [], liveKey, liveRow, state.eid);
    earlier.hidden = !state.hasMoreBefore; empty.hidden = all.length > 0;
    if (change.prepend) tape.scrollTop = oldTop + (tape.scrollHeight || 0) - oldHeight;
    else if (stick) tape.scrollTop = tape.scrollHeight;
  }
  function render(state) {
    if (disposed) return;
    const kind = state.change?.kind;
    if (state.draft !== lastDraft) {
      lastDraft = state.draft;
      const recovered = splitMessage(state.draft);
      prose.value = recovered.prose;
      if (recovered.math) { field.value = recovered.math; }
      paintMixedPreview();
      updatePreview();
    }
    if (state.notice && state.notice.seq !== lastNotice) {
      lastNotice = state.notice.seq;
      notify?.(state.notice.text, state.notice.tone);
    }
    composer.render(state);
    sessionDock.render(state);
    if (kind === 'live' && typeof win?.requestAnimationFrame === 'function') {
      if (watchFrame === null) watchFrame = win.requestAnimationFrame(() => {
        watchFrame = null;
        if (!disposed) paintLiveOnly(controller.state);
      });
    } else if (kind === 'live') {
      paintLiveOnly(state);
    } else if (!['config', 'notice', 'warning', 'watch', 'workers'].includes(kind)) paintTape(state, state.change);
  }

  const backdrop = role(kit.el('div', 'cp-drawer-backdrop'), 'library-drawer');
  backdrop.hidden = true;
  const drawer = kit.el('aside', 'cp-drawer');
  drawer.setAttribute('role', 'dialog');
  drawer.setAttribute('aria-label', C.records);
  const closeDrawer = button('×', 'library-close', () => setDrawer(false, { focus: true }), T.close);
  const drawerHead = kit.el('div', 'cp-drawer-head');
  drawerHead.append(kit.el('h2', '', C.records), closeDrawer);
  const drawerTabs = kit.el('div', 'cp-drawer-tabs');
  const artifacts = button(C.library, 'library-artifacts', () => selectDrawer('library'));
  const receipts = button(C.receipts, 'library-receipts', () => selectDrawer('receipts'));
  drawerTabs.append(receipts, artifacts);
  drawerTabs.hidden = true;   // shown once a program has been saved
  const searchWrap = kit.el('div', 'cp-drawer-search');
  const search = role(kit.el('input', 'ws-input cp-search'), 'library-search');
  search.type = 'search'; search.placeholder = C.librarySearch; search.setAttribute('aria-label', C.librarySearch);
  searchWrap.appendChild(search);
  const list = role(kit.el('div', 'cp-drawer-list'), 'library-list');
  const drawerFoot = kit.el('div', 'cp-drawer-foot');
  drawerFoot.append(button(C.register, 'ask-register', () => {
    setDrawer(false); prefill(undefined, C.registerPrompt);
  }, '', 'cp-chip primary'));
  drawer.append(drawerHead, drawerTabs, searchWrap, list, drawerFoot);
  backdrop.appendChild(drawer); element.appendChild(backdrop);
  const inputsById = new Map();
  let drawerCleanups = [];
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) setDrawer(false, { focus: true }); });
  backdrop.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.stopPropagation?.(); setDrawer(false, { focus: true }); } });
  search.addEventListener('input', () => {
    if (drawerTimer !== undefined) timers.clearTimeout(drawerTimer);
    abort('drawer');
    drawerTimer = timers.setTimeout(() => { drawerTimer = undefined; void refreshDrawer(); }, 180);
  });
  search.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    if (drawerTimer !== undefined) timers.clearTimeout(drawerTimer);
    drawerTimer = undefined;
    void refreshDrawer();
  });
  function selectDrawer(which, focus = false) {
    drawerTab = which;
    artifacts.setAttribute('aria-pressed', String(which === 'library'));
    receipts.setAttribute('aria-pressed', String(which === 'receipts'));
    searchWrap.hidden = which !== 'library';
    if (focus) (which === 'library' ? search : receipts).focus?.();
    void refreshDrawer();
  }
  function setDrawer(open, { focus = false } = {}) {
    if (backdrop.hidden === !open) return;
    backdrop.hidden = !open;
    tape.inert = composerDock.inert = open;
    onDrawerChange?.(open, focus);
    if (open) selectDrawer(drawerTab, true);
    else {
      if (drawerTimer !== undefined) timers.clearTimeout(drawerTimer);
      drawerTimer = undefined;
      abort('drawer');
      abort('receipt');
      clean(drawerCleanups); drawerCleanups = [];
      list.replaceChildren();
    }
  }
  function renderArtifact(artifact) {
    const spec = artifact.spec || artifact, id = artifact.id || artifact.artifact_id || spec.id;
    if (typeof id !== 'string' || !id) return null;
    const card = role(kit.el('article', 'cp-artifact'), 'artifact');
    card.setAttribute('data-artifact-id', id);
    const title = kit.el('div', 'cp-artifact-title'), status = artifact.latest_verification || asArray(artifact.verification_history)[0];
    const passed = typeof status?.passed === 'boolean' ? status.passed : artifact.last_verified_ok;
    const badge = kit.el('span', `cp-badge ${passed === true ? 'good' : passed === false ? 'bad' : 'info'}`,
      passed === true ? C.passed : passed === false ? C.notPassed : C.notChecked);
    badge.title = status?.summary || artifact.last_verified_summary || '';
    title.append(kit.el('strong', '', spec.title || id), badge);
    card.appendChild(title);
    if (spec.math_spec) {
      const math = kit.el('div', 'cp-artifact-math');
      renderMath(math, spec.math_spec, true, { md, katex: win?.katex });
      card.appendChild(math);
    }
    const meta = [spec.category, spec.engine, ...asArray(spec.tags)].filter(Boolean).join(' · ');
    if (meta) card.appendChild(kit.el('div', 'cp-artifact-meta', meta));
    if (spec.summary) card.appendChild(kit.el('div', 'cp-artifact-summary', spec.summary));
    const actions = kit.el('div', 'cp-pod-actions');
    const inputs = role(kit.el('textarea', 'ws-input ex-note-edit cp-artifact-inputs'), 'artifact-inputs');
    inputs.rows = 2; inputs.value = inputsById.get(id) || '{}'; inputs.setAttribute('aria-label', C.inputs);
    inputs.addEventListener('input', () => inputsById.set(id, inputs.value));
    const inputBox = kit.el('div', 'cp-artifact-form'); inputBox.hidden = true;
    const toggle = button(C.libraryCall, 'library-call', () => {
      inputBox.hidden = !inputBox.hidden;
      toggle.setAttribute('aria-expanded', String(!inputBox.hidden));
      if (!inputBox.hidden) inputs.focus?.();
    });
    toggle.setAttribute('aria-expanded', 'false');
    const run = button(C.libraryRun, 'library-run', () => {
      let parsed;
      try { parsed = JSON.parse(inputs.value); } catch { /* Show the localized error below. */ }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) { notify?.(C.invalidObject, 'alert'); inputs.focus?.(); return; }
      setDrawer(false, { focus: true });
      void runLocal(computeRoutes.libraryCall, { artifact_id: id, inputs: parsed },
        { tex: spec.math_spec, prose: `${spec.title || id} · ${C.libraryCall}`, input: { artifact_id: id, inputs: parsed }, tool: 'library_call' });
    });
    inputBox.append(inputs, run);
    actions.append(button(C.libraryInsert, 'library-insert', () => {
      setDrawer(false); prefill(spec.math_spec || undefined, C.libraryHint(id));
    }, '', 'cp-chip primary'), toggle);
    card.append(actions, inputBox);
    return card;
  }
  async function openReceipt(id) {
    const res = await request('receipt', `${computeRoutes.receiptItem}${encodeURIComponent(id)}`);
    if (!res || backdrop.hidden || drawerTab !== 'receipts') return;
    clean(drawerCleanups); drawerCleanups = [];
    const receipt = res.data?.receipt;
    const back = button(T.back, 'receipt-back', () => void refreshDrawer());
    if (!receipt) { list.replaceChildren(back, kit.el('div', 'cp-warning bad', err(res, C.receiptMissing))); return; }
    const pod = renderComputePod({ ...podOptions, input: receipt.request, result: { ...receipt.result, receipt_id: receipt.receipt_id || id },
      tool: receipt.kind, registerCleanup: (fn) => drawerCleanups.push(fn) });
    list.replaceChildren(back, pod);
  }
  async function refreshDrawer() {
    if (backdrop.hidden) return;
    clean(drawerCleanups); drawerCleanups = [];
    const searching = drawerTab === 'library';
    list.replaceChildren(kit.el('p', 'cp-empty', T.loading));
    abort('receipt');
    const url = searching ? `${computeRoutes.library}?${new URLSearchParams({ q: search.value.trim(), limit: '20' })}` : `${computeRoutes.receipts}?limit=20`;
    const res = await request('drawer', url);
    if (!res) return;
    if (!res.ok || res.data?.ok === false) { list.replaceChildren(kit.el('p', 'cp-warning bad', err(res, T.loadFailed))); return; }
    const nodes = searching ? asArray(res.data?.artifacts).map(renderArtifact).filter(Boolean) : asArray(res.data?.receipts).flatMap((item) => {
      const id = item.receipt_id || item.id;
      if (typeof id !== 'string') return [];
      const made = Number(item.created_at) ? new Date(item.created_at * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
      return [button([made, describeRequest(item.request) || item.kind || id].filter(Boolean).join(' · '), 'receipt-open', () => void openReceipt(id), id, 'cp-chip cp-record')];
    });
    list.replaceChildren(...(nodes.length ? nodes : [kit.el('p', 'cp-empty', searching ? C.libraryEmpty : C.receiptsEmpty)]));
  }
  function refreshStatus() {
    computeJobs.start();
    return computeJobs.refresh();
  }
  function paintEngineStatus({ status: data, engines: runtimes, statusOk, jobs }) {
    const py = data.python || {}, sage = data.sage || {}, lean = data.lean || {};
    sessionDock.setComputeJobs(jobs);
    drawerTabs.hidden = !(data.library?.artifact_count > 0);
    const engines = [[`SymPy ${py.sympy || ''}`.trim(), py.available], [`SageMath ${sage.version || ''}`.trim(), sage.available],
      [`Lean 4 ${lean.version || ''}`.trim(), lean.available]];
    if (Object.hasOwn(data, 'julia') || Object.hasOwn(runtimes, 'julia')) {
      const { available, binary, provisioned, version } = data.julia || {};
      const unprovisioned = (available === true || Boolean(binary)) && provisioned === false;
      engines.push([[C.julia, version].filter(Boolean).join(' '), unprovisioned ? false : available, unprovisioned ? C.environmentNotReady : '']);
    }
    if (Object.hasOwn(data, 'octave') || Object.hasOwn(runtimes, 'octave')) {
      const { available, version } = data.octave || {};
      engines.push([[C.octave, version].filter(Boolean).join(' '), available]);
    }
    const ready = engines.filter(([, ok]) => ok === true).length;
    const tone = !statusOk || data.ok === false || !ready ? 'bad' : ready === engines.length && sage.fricas_available !== false && lean.has_mathlib !== false ? 'good' : 'warn';
    const tooltip = engines.map(([name, ok, note]) => `${name}：${note || (ok === true ? C.available : ok === false ? C.unavailable : C.unknownStatus)}`);
    if (sage.fricas_available === false) tooltip.push(C.fricasUnavailable);
    if (lean.has_mathlib === false) tooltip.push(C.mathlibUnavailable);
    if (sage.fricas_version) tooltip.push(`FriCAS ${sage.fricas_version}`);
    onHealth?.({ tone, title: tooltip.join(' · ') });
    const badges = Object.entries(runtimes).map(([engine, runtime]) => {
      const job = jobs.find((entry) => entry.job_id === runtime.active_job_id);
      const meta = computeRuntimeText({ engine, ...runtime, job_status: job?.job_status, observedAt: job?.observedAt,
        elapsed_ms: job?.elapsed_ms ?? (runtime.active_job_id ? runtime.elapsed_ms : undefined), health: job?.health ?? runtime });
      const badge = kit.el('span', 'cp-engine-badge', [meta.name, meta.state, meta.elapsed,
        runtime.queue_depth > 0 ? C.queue(runtime.queue_depth) : '', meta.health, meta.stall].filter(Boolean).join(' · '));
      badge.setAttribute('data-engine', engine);
      const tooltip = [runtime.stall_reason, runtime.output_tail?.slice(-4000)].filter(Boolean).join('\n');
      if (tooltip) badge.title = tooltip;
      return badge;
    });
    engineBar.replaceChildren(...badges);
    engineBar.hidden = !badges.length;
  }
  showKeyTab('calc');
  setKeypad(false);
  setMathDock(false);
  paintMixedPreview();
  updatePreview();
  render(controller.state);
  const unsubscribeJobs = computeJobs.subscribe(paintEngineStatus);
  return {
    element, controller, refreshStatus, render, setDrawer, toggleDrawer: () => setDrawer(backdrop.hidden),
    closeMenus: composer.closeMenus, ingestFiles: composer.ingestFiles,
    pasteFromClipboard: composer.pasteFromClipboard,
    appendDraft(text) { composer.insertText(text); },
    setDraft(text) { controller.setDraft(text); prose.focus?.(); },
    dispose() {
      disposed = true;
      unsubscribeJobs();
      transcript.dispose();
      if (ownsJobs) computeJobs.dispose();
      if (previewTimer !== undefined) timers.clearTimeout(previewTimer);
      if (drawerTimer !== undefined) timers.clearTimeout(drawerTimer);
      if (watchFrame !== null) win?.cancelAnimationFrame?.(watchFrame);
      for (const request of requests.values()) request.abort();
      requests.clear();
      clean(drawerCleanups);
      cellCollection?.dispose();
      liveSurface.clear();
      element.remove();
    },
  };
}
