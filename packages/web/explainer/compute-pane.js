// Compute pane: parse input for display/routing only; all computation and audit stay on the server.
import { T } from './strings.js';
import { computeRoutes, resultDetail } from './wire.js';

const C = T.compute;
const FORM_RELATIONS = ['==', '<=', '>=', '<', '>', 'antiderivative'];
const DOMAINS = ['unknown', 'real', 'positive', 'nonnegative', 'integer', 'natural', 'complex',
  'matrix', 'symmetric_matrix', 'invertible_matrix', 'matrix_complex', 'hermitian'];
const DOMAIN_ALIAS = Object.freeze({ matrix_real: 'matrix', symmetric: 'symmetric_matrix', invertible: 'invertible_matrix' });
const WIRE_DOMAIN = Object.freeze({ matrix: 'matrix_real', symmetric_matrix: 'symmetric', invertible_matrix: 'invertible' });
const ARTIFACT_ENGINES = [['python', 'Python'], ['sage', 'SageMath'], ['lean', 'Lean 4']];
const RUN_ENGINES = Object.freeze({ sympy: 'SymPy', scipy: 'SciPy', sage: 'SageMath', lean4: 'Lean 4', python: 'Python' });
const MATRIX_PRESETS = [[C.matrixSymmetric, '2 1; 1 2'], [C.matrixSingular, '1 2; 2 4'], [C.matrix3, '2 1 0; 1 2 1; 0 1 2']];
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

export function mountComputePane({ api, kit, md, notify, copy, onImage, onSendToExplain, timers = globalThis }) {
  const element = kit.el('section', 'cp');
  element.setAttribute('data-role', 'compute-pane');
  const bar = kit.el('div', 'cp-bar');
  const modeRow = kit.el('div', 'cp-modes');
  const status = kit.el('div', 'cp-status');
  status.setAttribute('aria-label', C.statusLabel);
  status.setAttribute('role', 'status');
  const body = kit.el('div', 'cp-scroll');
  const content = kit.el('div', 'cp-content');
  body.appendChild(content);
  bar.append(modeRow, status);
  element.append(bar, body);
  let disposed = false;
  const activeRequests = new Map();
  const listeners = [];
  const panels = new Map();
  let mode;

  const role = (node, name) => { node.setAttribute('data-role', `compute-${name}`); return node; };
  const button = (label, action, callback, title = '') => {
    const node = kit.button(label, 'ctl-sm', title, callback);
    node.setAttribute('data-action', `compute-${action}`);
    return node;
  };
  const row = () => kit.el('div', 'cp-row');
  const grid = () => kit.el('div', 'cp-grid');
  const card = (name) => role(kit.el('section', 'cp-card'), name);
  const heading = (label) => kit.el('h3', 'cp-heading', label);
  const message = (text, tone = '') => kit.el('div', `cp-message${tone ? ` ${tone}` : ''}`, text);
  const actions = (...items) => { const box = row(); box.append(...items); return box; };
  const resultSlot = (name) => {
    const node = role(kit.el('div', 'cp-output'), name);
    node.setAttribute('aria-live', 'polite');
    return node;
  };
  function input(name, value = '', placeholder = '', type = 'text') {
    const node = role(kit.el('input', 'ws-input ctl-sm'), name);
    node.type = type;
    node.value = value;
    node.placeholder = placeholder;
    return node;
  }
  function editor(name, placeholder = '', value = '', rows = 4) {
    const node = role(kit.el('textarea', 'ex-note-edit cp-editor'), name);
    node.rows = rows;
    node.value = value;
    node.placeholder = placeholder;
    node.spellcheck = false;
    return node;
  }
  function select(name, choices, value = choices[0]?.[0]) {
    const node = role(kit.el('select', 'ws-input ctl-sm'), name);
    node.append(...choices.map(([val, label]) => kit.option(val, label)));
    node.value = value;
    return node;
  }
  function field(label, node) {
    const wrapper = kit.el('label', 'cp-field');
    wrapper.append(kit.el('span', '', label), node);
    return wrapper;
  }
  function checkbox(name, label, checked = false) {
    const node = role(kit.el('input'), name);
    node.type = 'checkbox';
    node.checked = checked;
    const wrapper = kit.el('label', 'cp-check');
    wrapper.append(node, kit.doc.createTextNode(label));
    return { node, wrapper };
  }
  function details(label, name, onOpen) {
    const node = role(kit.el('details', 'cp-card cp-fold'), name);
    node.appendChild(kit.el('summary', '', label));
    const inner = kit.el('div', 'cp-output');
    node.appendChild(inner);
    if (onOpen) node.addEventListener('toggle', () => { if (node.open) onOpen(inner); });
    return { node, inner };
  }
  function pill(label, tone = '', title = '') {
    const span = kit.el('span', `cp-pill${tone ? ` ${tone}` : ''}`, label);
    if (title) span.title = title;
    return span;
  }
  function showValue(parent, label, value) {
    if (!hasValue(value)) return;
    const line = kit.el('div', 'cp-value');
    line.append(kit.el('span', 'cp-key', label), kit.el('pre', '', display(value)));
    parent.appendChild(line);
  }
  function renderLatex(parent, value, withCopy = true) {
    if (typeof value !== 'string' || !value.trim()) return;
    const tex = value.trim().replace(/^\$\$([\s\S]*)\$\$$/, '$1');
    const formula = kit.el('div', 'ex-md cp-math');
    // A math value cannot terminate the display-math wrapper and introduce Markdown content.
    if (tex.includes('$$')) formula.textContent = value;
    else md.render(formula, `$$${tex}$$`);
    parent.appendChild(formula);
    if (withCopy && copy) parent.appendChild(button(C.copyLatex, 'copy-latex', () => void copy(value)));
  }
  function diagnostics(parent, notes) {
    if (!hasValue(notes) || (Array.isArray(notes) && !notes.length)) return;
    const group = role(kit.el('div', 'cp-diagnostics'), 'diagnostics');
    for (const note of Array.isArray(notes) ? notes : [notes]) {
      const severity = note?.severity;
      const tone = severity === 'error' || severity === 1 ? 'is-bad' : severity === 'warning' || severity === 2 ? 'is-warn' : '';
      const node = kit.el('div', `cp-diagnostic ${tone}`);
      if (tone) node.setAttribute('role', 'alert');
      const label = [own(C.severities, severity), note?.code].filter(Boolean).join(' · ');
      if (label) node.appendChild(kit.el('strong', '', label));
      node.appendChild(kit.el('div', '', display(note?.message ?? note)));
      if (note?.suggestion) node.appendChild(kit.el('div', 'cp-message', note.suggestion));
      group.appendChild(node);
    }
    parent.appendChild(group);
  }
  function receiptButton(id) {
    const node = button(`${C.receipt}: ${id}`, 'copy-receipt', () => void copy?.(id), C.copyReceipt);
    node.classList.add('cp-receipt');
    return node;
  }
  function explainButton(context) {
    return button(C.explain, 'send-explain', () => onSendToExplain?.(formatExplainHandoff(context())));
  }

  function cancel(key) {
    activeRequests.get(key)?.abort();
    activeRequests.delete(key);
  }
  async function request(key, path, { payload, timeoutMs, slot, failure = C.error, render, onError }) {
    if (disposed) return;
    cancel(key);
    const flight = new AbortController();
    activeRequests.set(key, flight);
    slot?.setAttribute('aria-busy', 'true');
    const options = { signal: flight.signal, ...(timeoutMs ? { timeoutMs } : {}) };
    let res;
    try {
      res = payload === undefined ? await api.getJson(path, { ...options, cache: 'no-store' })
        : await api.postJson(path, payload, options);
    } catch (error) {
      res = { ok: false, error: error?.message };
    }
    if (disposed || activeRequests.get(key) !== flight) return;
    activeRequests.delete(key);
    slot?.removeAttribute('aria-busy');
    if (!res?.data || typeof res.data !== 'object') {
      const reason = resultDetail(res, res?.data?.error || res?.error || failure);
      onError?.();
      if (slot) slot.replaceChildren(message(reason, 'is-bad'));
      else notify?.(reason, 'alert');
      return;
    }
    if (!res.ok) {
      const reason = resultDetail(res, res?.data?.error || res?.error || failure);
      onError?.();
      if (slot) slot.replaceChildren(message(reason, 'is-bad'));
      else notify?.(reason, 'alert');
      // Structured negative verification results still carry diagnostics and witness data.
      if (!res.data.agreement && !res.data.diagnostics && !res.data.verification) return;
    }
    return render(res.data);
  }

  function refreshStatus() {
    return request('status', computeRoutes.status, { failure: C.unavailable, onError: paintStatus, render: (data) => {
      if (data.ok === true) paintStatus(data);
      else { paintStatus(); notify?.(data.error || C.unavailable, 'alert'); }
    } });
  }
  function paintStatus(data = {}) {
    const engines = [
      ['SymPy', data.python?.available, data.python?.sympy],
      ['Sage+FriCAS', data.sage?.available === true && data.sage?.fricas_available === false ? 'partial' : data.sage?.available,
        [data.sage?.fricas_available === false && C.fricasUnavailable, data.sage?.running === true && C.runningEngine].filter(Boolean).join(' · ')],
      ['Lean 4', data.lean?.available, [data.lean?.version, data.lean?.has_mathlib === false && C.mathlibUnavailable].filter(Boolean).join(' · ')],
    ];
    status.replaceChildren(...engines.map(([label, availability, detail]) => {
      const state = availability === true ? C.available : availability === false ? C.unavailable
        : availability === 'partial' ? C.fricasUnavailable : C.unknownStatus;
      const node = pill(label, availability === true ? 'is-good' : availability === undefined ? '' : 'is-warn',
        [...new Set([state, detail].filter(Boolean))].join(' · '));
      node.setAttribute('aria-label', `${label}: ${state}`);
      return node;
    }));
  }

  function showComputeResult(out, result, { input: source, fixAssumption, includeExplain = true } = {}) {
    const box = card('result');
    const verdict = own(C.verdicts, result.agreement);
    const tone = ['proved', 'agreed'].includes(result.agreement) ? 'is-good' : ['failed', 'refuted'].includes(result.agreement)
      ? 'is-bad' : result.agreement === 'disagreed' ? 'is-warn' : '';
    const top = row();
    top.appendChild(heading(C.result));
    if (verdict) top.appendChild(role(pill(verdict, tone), 'verdict'));
    if (result.receipt_id) top.appendChild(receiptButton(result.receipt_id));
    box.appendChild(top);
    if (result.error) box.appendChild(message(display(result.error), 'is-bad'));
    diagnostics(box, result.diagnostics);
    for (const witness of asArray(result.counterexamples)) {
      const block = role(kit.el('section', 'cp-witness'), 'counterexample');
      block.appendChild(heading(C.witness));
      for (const [label, value] of witnessFields(witness)) showValue(block, label, value);
      if (fixAssumption && asArray(result.diagnostics).some((note) => note.code === 'branch_cut_assumption')) {
        for (const name of Object.keys(witness.assignment ?? {})) {
          const domain = asArray(result.assumptions).find((x) => x.name === name)?.domain;
          if (['positive', 'complex', 'matrix', 'matrix_real', 'matrix_complex', 'symmetric', 'symmetric_matrix', 'invertible', 'invertible_matrix', 'hermitian'].includes(domain)) continue;
          block.appendChild(button(C.setPositive(name), 'fix-assumption', () => fixAssumption(name, 'positive')));
        }
      }
      box.appendChild(block);
    }
    renderLatex(box, result.latex);
    showValue(box, C.normalized, result.normalized);
    const runs = grid();
    for (const run of asArray(result.runs)) {
      const engine = run.engine;
      const variant = result.kind === 'matrix' && (engine === 'sympy' ? C.exact : engine === 'scipy' ? C.numeric : '');
      const section = role(kit.el('section', 'cp-run'), 'run');
      const runHead = row();
      runHead.appendChild(heading([own(RUN_ENGINES, engine) ?? engine, variant, run.engine_version].filter(Boolean).join(' · ')));
      if (typeof run.ok === 'boolean') runHead.appendChild(pill(run.ok ? C.runOk : C.runError, run.ok ? 'is-good' : 'is-bad'));
      if (hasValue(run.elapsed_ms)) runHead.appendChild(message(C.elapsed(run.elapsed_ms)));
      section.appendChild(runHead);
      if (result.kind === 'matrix' && run.details) {
        for (const [name, label] of Object.entries(C.matrixFields)) {
          const value = run.details[name] ?? (name === 'det' ? run.details.determinant : name === 'pinv' ? run.details.pseudoinverse : undefined);
          if (name === 'pinv' && hasValue(value)) section.appendChild(message(C.pinvWarning, 'is-warn'));
          showValue(section, label, name === 'shape' && Array.isArray(value) ? value.join(' × ') : value);
        }
      }
      if (run.latex !== result.latex) renderLatex(section, run.latex);
      if (run.result !== result.normalized) showValue(section, C.result, run.result);
      showValue(section, 'stdout', run.stdout);
      showValue(section, T.errorWord, run.error);
      runs.appendChild(section);
    }
    if (runs.children.length) box.appendChild(runs);
    asArray(result.artifact_urls).forEach((url, i) => {
      if (typeof url !== 'string' || !url.startsWith('/api/compute/output/')) return;
      const parsed = new URL(url, 'https://compute.invalid');
      if (parsed.origin !== 'https://compute.invalid' || !parsed.pathname.startsWith('/api/compute/output/')) return;
      const alt = C.plot(i + 1);
      const zoom = button('', 'zoom-plot', () => onImage?.(url, alt), alt);
      zoom.classList.add('cp-plot');
      zoom.setAttribute('aria-label', alt);
      const image = kit.el('img');
      image.src = url;
      image.alt = alt;
      image.loading = 'lazy';
      zoom.appendChild(image);
      box.appendChild(zoom);
    });
    if (includeExplain) box.appendChild(explainButton(() => ({ input: source, result })));
    out.replaceChildren(box);
  }

  function runCompute(out, path, payload, source, options = {}) {
    out.replaceChildren(message(C.running));
    return request(out, path, { payload, timeoutMs: options.timeoutMs ?? 60_000, slot: out,
      render: (result) => {
        options.onResult?.(result);
        showComputeResult(out, result, { input: source, ...options });
      } });
  }

  function verificationPane() {
    const form = card('verification');
    const draft = editor('quick-draft', C.quickPlaceholder);
    const relation = select('relation', [['', C.auto], ...FORM_RELATIONS.map((val) => [val, val === 'antiderivative' ? C.antiderivative : val])]);
    const kind = select('kind', [['', C.auto], ...Object.entries(C.kinds)]);
    const variable = input('variable', '', 'x');
    const rhs = input('rhs');
    const rhsField = field(C.rhs, rhs);
    const crossCheck = checkbox('cross-check-sage', C.crossCheck);
    crossCheck.wrapper.title = C.crossCheckHint;
    const options = grid();
    options.append(field(C.relation, relation), field(C.kind, kind), field(C.variable, variable), rhsField, crossCheck.wrapper);
    const audit = card('audit');
    const auditBody = resultSlot('audit-preview');
    const assumptionsRow = row();
    audit.append(heading(C.audit), auditBody, assumptionsRow);
    const out = resultSlot('quick-output');
    const overrides = new Map();
    const selectors = new Map();
    let auditTimer = null;
    let auditResult = null;
    let verified = false;
    let latestResult = null;
    let resultInput = '';
    let currentDraft = [draft.value, rhs.value];

    function clearAuditTimer() {
      if (auditTimer !== null) timers.clearTimeout(auditTimer);
      auditTimer = null;
    }
    listeners.push(clearAuditTimer);

    function readClaim() {
      const source = String(draft.value ?? '');
      const quick = parseQuickDraft(source);
      const right = String(rhs.value ?? '').trim();
      const lhs = quick.lhs;
      const rhsText = right || quick.rhs;
      const rel = relation.value || (kind.value === 'antiderivative' ? 'antiderivative' : quick.relation) || '==';
      const assumptionValues = Array.from(overrides, ([name, domain]) => ({ name, domain: own(WIRE_DOMAIN, domain) ?? domain }));
      const inferredKind = rel === 'antiderivative' ? 'antiderivative' : rel !== '==' ? 'inequality' : 'identity';
      const isMath = !isCode(source.trim());
      return { source, isMath, body: { lhs, rhs: rhsText, relation: rel, assumptions: assumptionValues,
        kind: kind.value || inferredKind, variable: String(variable.value ?? '').trim(), cross_check_sage: crossCheck.node.checked,
        sage_algorithm: 'fricas' } };
    }
    function describeClaim(body) {
      return [body.lhs, body.relation, body.rhs].join(' ');
    }
    function paintAssumptions(items) {
      const names = new Set();
      for (const item of asArray(items)) {
        if (!item.name || names.has(item.name)) continue;
        names.add(item.name);
        const domain = overrides.get(item.name) ?? own(DOMAIN_ALIAS, item.domain) ?? item.domain;
        let entry = selectors.get(item.name);
        if (!entry) {
          const choices = (DOMAINS.includes(domain) || !domain ? DOMAINS : [...DOMAINS, domain]).map((d) => [d, d]);
          const node = select('assumption', choices, domain || 'unknown');
          node.setAttribute('data-symbol', item.name);
          const wrapper = kit.el('label', 'cp-assumption');
          const label = kit.el('span', '', item.name);
          wrapper.append(label, node);
          entry = { label, node, wrapper };
          selectors.set(item.name, entry);
          assumptionsRow.appendChild(wrapper);
          node.addEventListener('change', () => updateAssumption(item.name, node.value));
        }
        entry.label.textContent = `${item.name}:`;
        entry.wrapper.title = item.inferred && !overrides.has(item.name) ? C.inferred : C.assumptions;
        entry.node.value = domain || 'unknown';
      }
      for (const [name, entry] of selectors) if (!names.has(name)) {
        entry.wrapper.remove();
        selectors.delete(name);
      }
    }
    function runAudit() {
      clearAuditTimer();
      const { isMath, body: { lhs, rhs: right, relation: rel, assumptions } } = readClaim();
      if (!lhs || !isMath) return;
      return request(audit, computeRoutes.inspect, { slot: auditBody, failure: C.auditFailed,
        payload: { expr: lhs, rhs: right, relation: rel, assumptions }, render: (result) => {
          auditResult = result;
          auditBody.replaceChildren();
          renderLatex(auditBody, result.latex);
          showValue(auditBody, C.normalized, result.normalized);
          diagnostics(auditBody, result.diagnostics);
          if (result.error) auditBody.appendChild(message(display(result.error), 'is-bad'));
          else if (result.ok === true && !asArray(result.diagnostics).length) auditBody.appendChild(message(C.auditClear));
          paintAssumptions(result.assumptions);
        } });
    }
    function queueAudit(immediate = false) {
      clearAuditTimer();
      cancel(audit);
      auditBody.removeAttribute('aria-busy');
      auditResult = null;
      const { isMath, body: { lhs } } = readClaim();
      audit.hidden = !lhs;
      if (!lhs || !isMath) {
        auditBody.replaceChildren(...(!isMath && lhs ? [message(C.codeNotInspected)] : []));
        paintAssumptions([]);
        return;
      }
      auditBody.replaceChildren(message(C.auditing));
      if (immediate) void runAudit();
      else auditTimer = timers.setTimeout(runAudit, 300);
    }
    function updateAssumption(name, domain) {
      overrides.set(name, domain);
      queueAudit(true);
      if (verified) void submitVerify();
    }
    function changed() {
      const nextDraft = [draft.value, rhs.value];
      if (nextDraft.some((value, i) => value !== currentDraft[i])) {
        currentDraft = nextDraft;
        overrides.clear();
        paintAssumptions([]);
      }
      verified = false;
      latestResult = null;
      resultInput = '';
      cancel(out);
      out.removeAttribute('aria-busy');
      out.replaceChildren();
      queueAudit();
    }
    function submitVerify() {
      const { isMath, body } = readClaim();
      if (!isMath || !body.lhs || !body.rhs) { notify?.(C.relationRequired, 'alert'); return; }
      verified = true;
      latestResult = null;
      resultInput = describeClaim(body);
      return runCompute(out, computeRoutes.verify, body, resultInput, {
        fixAssumption: updateAssumption, onResult: (result) => { latestResult = result; }, includeExplain: false,
      });
    }
    function submitEval() {
      const code = String(draft.value ?? '');
      if (!code.trim()) { notify?.(C.inputRequired, 'alert'); return; }
      verified = false;
      latestResult = null;
      resultInput = code;
      return runCompute(out, computeRoutes.eval, { code, inputs: {}, timeout_s: 20, save_plots: true }, code,
        { onResult: (result) => { latestResult = result; }, includeExplain: false });
    }
    const send = explainButton(() => {
      const { source, body } = readClaim();
      return { input: resultInput || (body.rhs ? describeClaim(body) : source), result: latestResult ?? auditResult,
        ...(latestResult?.assumptions?.length ? {} : { assumptions: auditResult?.assumptions?.length ? auditResult.assumptions : body.assumptions }),
        diagnostics: [...new Map([...asArray(auditResult?.diagnostics), ...asArray(latestResult?.diagnostics)]
          .map((item) => [JSON.stringify(item), item])).values()],
      };
    });
    audit.hidden = true;
    rhsField.hidden = true;
    function changeClaim() {
      rhsField.hidden = !relation.value && !kind.value;
      changed();
    }
    for (const node of [draft, rhs]) node.addEventListener('input', changed);
    for (const node of [relation, kind]) node.addEventListener('change', changeClaim);
    variable.addEventListener('input', changed);
    crossCheck.node.addEventListener('change', changed);
    const verify = button(C.verify, 'verify', () => void submitVerify());
    verify.classList.add('cp-primary');
    form.append(field(C.quick, draft), options, audit, actions(verify, button(C.evaluate, 'eval', () => void submitEval()), send), out);
    return form;
  }

  function matrixPane() {
    const form = card('matrix');
    const matrix = editor('matrix-text', C.matrixPlaceholder);
    const out = resultSlot('matrix-output');
    const presets = row();
    for (const [label, value] of MATRIX_PRESETS) presets.appendChild(button(label, 'matrix-preset', () => {
      matrix.value = value;
      matrix.focus?.();
    }));
    function submit() {
      let data;
      try { data = parseMatrixText(matrix.value); }
      catch { notify?.(C.matrixInvalid, 'alert'); return; }
      void runCompute(out, computeRoutes.matrix, { matrix: data }, String(matrix.value ?? ''));
    }
    form.append(field(C.matrixInput, matrix), presets, actions(button(C.matrixRun, 'matrix-run', submit)), out);
    return form;
  }

  function renderLean(out, result, isGoal, source) {
    const box = card(isGoal ? 'lean-goal-result' : 'lean-result');
    const head = row();
    const custom = asArray(result.custom_axioms);
    const verified = result.verified === true && !custom.length && !(result.sorry_count > 0);
    head.appendChild(heading(isGoal ? C.leanGoals : 'Lean 4'));
    if (!isGoal) head.appendChild(pill(verified ? C.leanVerified : C.leanNotVerified, verified ? 'is-good' : 'is-warn'));
    if (result.status) head.appendChild(pill(result.status));
    if (result.version) head.appendChild(message(result.version));
    if (hasValue(result.elapsed_ms)) head.appendChild(message(C.elapsed(result.elapsed_ms)));
    if (result.receipt_id) head.appendChild(receiptButton(result.receipt_id));
    box.appendChild(head);
    if (!isGoal) {
      if (hasValue(result.sorry_count)) box.appendChild(message(C.leanSorry(result.sorry_count), result.sorry_count ? 'is-warn' : ''));
      showValue(box, C.leanAxioms, asArray(result.axioms).join('\n'));
      if (custom.length) box.appendChild(message(`${C.leanCustomAxioms}: ${custom.join(', ')}`, 'is-warn'));
    } else {
      for (const goal of asArray(result.goals)) box.appendChild(kit.el('pre', 'cp-goal', display(goal)));
      if (result.ok === true && !asArray(result.goals).length) box.appendChild(message(C.leanNoGoals));
      showValue(box, C.leanTermGoal, result.term_goal);
    }
    diagnostics(box, result.diagnostics);
    if (result.error) box.appendChild(message(display(result.error), 'is-bad'));
    box.appendChild(explainButton(() => ({ input: source, result: { ...result,
      agreement: isGoal ? undefined : verified ? 'proved' : 'failed',
      runs: [{ engine: 'Lean 4', engine_version: result.version, elapsed_ms: result.elapsed_ms,
        ok: isGoal ? result.ok : verified, error: result.error,
        result: isGoal ? [display(result.goals), result.term_goal].filter(Boolean).join('\n') : result.status }],
    } })));
    out.replaceChildren(box);
  }

  function casPane() {
    const form = card('cas');
    const sage = kit.el('div', 'cp-output');
    const lean = kit.el('div', 'cp-output');
    const sageCode = editor('sage-code', '', '', 6);
    const preparse = checkbox('sage-preparse', C.sagePreparse, true);
    const sageOut = resultSlot('sage-output');
    const leanCode = editor('lean-code', '', '', 8);
    const goal = input('lean-goal-note');
    const leanOut = resultSlot('lean-output');
    const goalOut = resultSlot('lean-goal-output');
    const sageTab = button('SageMath (+FriCAS)', 'engine-sage', () => setEngine(false));
    const leanTab = button('Lean 4', 'engine-lean', () => setEngine(true));
    function setEngine(useLean) {
      lean.hidden = !useLean;
      sage.hidden = useLean;
      leanTab.setAttribute('aria-pressed', String(useLean));
      sageTab.setAttribute('aria-pressed', String(!useLean));
    }
    function submitSage() {
      const code = String(sageCode.value ?? '');
      if (!code.trim()) { notify?.(C.inputRequired, 'alert'); return; }
      void runCompute(sageOut, computeRoutes.sage, { code, preparse: preparse.node.checked, inputs: {} }, code);
    }
    function submitLean(isGoal) {
      const code = String(leanCode.value ?? '');
      if (!code.trim()) { notify?.(C.inputRequired, 'alert'); return; }
      const slot = isGoal ? goalOut : leanOut;
      const payload = isGoal ? { code, ...cursorLineCol(code, leanCode.selectionStart) } : { code, goal: String(goal.value ?? '').trim() };
      slot.replaceChildren(message(C.running));
      void request(slot, isGoal ? computeRoutes.leanGoal : computeRoutes.leanVerify, {
        payload, timeoutMs: isGoal ? 45_000 : 175_000, slot,
        render: (result) => renderLean(slot, result, isGoal, code),
      });
    }
    sage.append(field(C.sageCode, sageCode), actions(preparse.wrapper, button(C.sageRun, 'sage-run', submitSage)), sageOut);
    lean.append(field(C.leanCode, leanCode), field(C.leanGoalInput, goal),
      actions(button(C.leanVerify, 'lean-verify', () => submitLean(false)), button(C.leanGoal, 'lean-goal', () => submitLean(true))), leanOut, goalOut);
    form.append(actions(sageTab, leanTab), sage, lean);
    setEngine(false);
    return form;
  }

  function artifactBadge(record) {
    const verdict = record?.latest_verification ?? record?.verification_history?.[0];
    const status = verdict?.status ?? (typeof verdict === 'string' ? verdict : undefined);
    const passed = typeof verdict?.passed === 'boolean' ? verdict.passed : typeof record?.last_verified_ok === 'boolean'
      ? record.last_verified_ok : status === 'passed' ? true : status === 'failed' ? false : undefined;
    return pill(passed === true ? C.passed : passed === false ? C.notPassed : C.notChecked,
      passed === true ? 'is-good' : passed === false ? 'is-bad' : '', verdict?.summary ?? record?.last_verified_summary);
  }

  function libraryPane() {
    const section = kit.el('section', 'cp-output');
    const filters = card('library-filters');
    const search = input('library-search', '', '', 'search');
    const category = input('library-category');
    const engine = select('library-engine', [['', C.anyEngine], ...ARTIFACT_ENGINES]);
    const tag = input('library-tag');
    const fields = grid();
    fields.append(field(C.search, search), field(C.category, category), field(C.engine, engine), field(C.tag, tag));
    const list = resultSlot('artifacts');
    const inputDrafts = new Map();
    filters.append(fields, actions(button(C.refresh, 'library-refresh', () => void refresh())));
    for (const node of [search, category, tag]) node.addEventListener('keydown', (evt) => { if (evt.key === 'Enter') void refresh(); });
    engine.addEventListener('change', () => void refresh());

    function refresh() {
      const query = new URLSearchParams({ q: search.value.trim(), category: category.value.trim(), engine: engine.value, tag: tag.value.trim(), limit: '20' });
      return request(list, `${computeRoutes.library}?${query}`, { slot: list, render: (data) => {
        if (data.ok === false) { list.replaceChildren(message(data.error || T.loadFailed, 'is-bad')); return; }
        const items = asArray(data.artifacts);
        const cards = grid();
        for (const artifact of items) if (artifact?.id || artifact?.artifact_id) cards.appendChild(artifactCard(artifact));
        list.replaceChildren(message(items.length ? C.artifactCount(data.count ?? items.length) : C.libraryEmpty), cards);
      } });
    }
    function parseJson(node, validate, hint) {
      try {
        const value = JSON.parse(node.value);
        if (validate(value)) return value;
      } catch { /* Use the same localized diagnostic for syntax and shape errors. */ }
      notify?.(hint, 'alert');
      node.focus?.();
      return null;
    }
    const isObject = (data) => data !== null && typeof data === 'object' && !Array.isArray(data);
    function artifactCard(artifact) {
      const spec = artifact.spec ?? artifact;
      const id = artifact.id ?? artifact.artifact_id;
      const box = card('artifact');
      box.setAttribute('data-artifact-id', id);
      const header = row();
      let badge = artifactBadge(artifact);
      const replaceBadge = (record) => {
        const next = artifactBadge(record);
        badge.replaceWith(next);
        badge = next;
      };
      header.append(heading(spec.title || id), badge);
      box.append(header, message([spec.category, spec.engine, ...asArray(spec.tags)].filter(Boolean).join(' · ')));
      if (spec.summary) box.appendChild(message(spec.summary));
      renderLatex(box, spec.math_spec);
      const inputs = editor('artifact-inputs', '', inputDrafts.get(id) ?? '{}', 2);
      inputs.addEventListener('input', () => inputDrafts.set(id, inputs.value));
      const out = resultSlot('artifact-output');
      const rerunOut = resultSlot('artifact-verification');
      const full = details(C.artifactDetails, 'artifact-details', (slot) => {
        void request(slot, `${computeRoutes.libraryItem}${encodeURIComponent(id)}`, { slot, render: (record) => {
          slot.replaceChildren();
          if (record.ok === false) { slot.appendChild(message(record.error || T.loadFailed, 'is-bad')); return; }
          replaceBadge(record);
          showValue(slot, C.entrypoint, record.spec?.entrypoint);
          showValue(slot, C.artifactCode, record.spec?.code);
          showValue(slot, C.cases, record.spec?.cases);
          showValue(slot, C.diagnostics, record.latest_verification ?? record.verification_history?.[0]);
        } });
      });
      const call = button(C.call, 'library-call', () => {
        const data = parseJson(inputs, isObject, C.invalidObject);
        if (data) void runCompute(out, computeRoutes.libraryCall, { artifact_id: id, inputs: data }, { artifact_id: id, inputs: data });
      });
      const rerun = button(C.rerun, 'library-verify', () => {
        rerunOut.replaceChildren(message(C.running));
        void request(rerunOut, computeRoutes.libraryVerify, { payload: { artifact_id: id }, timeoutMs: 175_000, slot: rerunOut,
          render: (data) => {
            rerunOut.replaceChildren();
            const report = asArray(data.results).find((x) => (x.id ?? x.artifact_id) === id);
            if (report && typeof report.passed === 'boolean') replaceBadge({ latest_verification: report });
            if (data.error) rerunOut.appendChild(message(data.error, 'is-bad'));
            else showValue(rerunOut, report?.passed === true ? C.passed : C.notPassed, report?.summary || data.checked);
            if (report?.details) showValue(rerunOut, C.diagnostics, report.details);
          } });
      });
      box.append(field(C.inputs, inputs), actions(call, rerun), out, rerunOut, full.node);
      return box;
    }

    const reg = details(C.register, 'registration');
    const id = input('register-artifact-id');
    const title = input('register-title');
    const regCategory = input('register-category', 'general');
    const regEngine = select('register-engine', ARTIFACT_ENGINES);
    const entry = input('register-entrypoint', 'run');
    const tags = input('register-tags');
    const summary = input('register-summary');
    const math = editor('register-math-spec', '', '', 2);
    const code = editor('register-code');
    const cases = editor('register-cases', '', '[]', 3);
    const proof = editor('register-lean-code');
    const regOut = resultSlot('register-output');
    const regFields = grid();
    regFields.append(field(C.artifactId, id), field(C.title, title), field(C.category, regCategory), field(C.engine, regEngine),
      field(C.entrypoint, entry), field(C.tags, tags), field(C.summary, summary), field(C.mathSpec, math),
      field(C.artifactCode, code), field(C.cases, cases), field(C.leanProof, proof));
    const register = button(C.registerAction, 'library-register', () => {
      if (register.disabled) return;
      if (![id, title, code].every((node) => node.value.trim())) { notify?.(C.registrationRequired, 'alert'); return; }
      const examples = parseJson(cases, (data) => Array.isArray(data) && data.every(isObject), C.invalidCases);
      if (!examples) return;
      if (!examples.length && !proof.value.trim() && regEngine.value !== 'lean') { notify?.(C.registrationEvidence, 'alert'); return; }
      const payload = { artifact_id: id.value.trim(), title: title.value.trim(), category: regCategory.value.trim(),
        summary: summary.value.trim(), math_spec: math.value.trim(), engine: regEngine.value, entrypoint: entry.value.trim(),
        code: code.value, cases: examples, lean_code: proof.value, tags: tags.value.split(/[,，]/).map((x) => x.trim()).filter(Boolean),
        require_verified: true };
      register.disabled = true;
      regOut.replaceChildren(message(C.running));
      void request(regOut, computeRoutes.libraryRegister, { payload, timeoutMs: 175_000, slot: regOut, render: (data) => {
        const done = data.ok === true && data.registered === true;
        const state = done ? C.registered : data.error || C.registrationFailed;
        regOut.replaceChildren(message(state, done ? 'is-good' : 'is-bad'));
        showValue(regOut, C.diagnostics, data.verification?.summary ?? data.verification);
        if (done) void refresh();
      } }).finally(() => { register.disabled = false; });
    });
    reg.inner.append(regFields, actions(register), regOut);

    const recent = details(C.receipts, 'receipts', (slot) => {
      const receiptList = resultSlot('receipt-list');
      const receiptInfo = resultSlot('receipt-details');
      slot.replaceChildren(receiptList, receiptInfo);
      void request(recent.node, `${computeRoutes.receipts}?limit=20`, { slot: receiptList, render: (data) => {
        const entries = asArray(data.receipts);
        if (data.ok === false) { receiptList.replaceChildren(message(data.error || T.loadFailed, 'is-bad')); return; }
        if (!entries.length) { receiptList.replaceChildren(message(C.receiptsEmpty)); return; }
        const items = row();
        for (const entry of entries) {
          const id = entry.receipt_id ?? entry.id;
          if (!id) continue;
          items.appendChild(button([id, entry.kind].filter(Boolean).join(' · '), 'receipt-open', () => {
            receiptInfo.replaceChildren(message(T.loading));
            void request(receiptInfo, `${computeRoutes.receiptItem}${encodeURIComponent(id)}`, { slot: receiptInfo, render: ({ receipt, error }) => {
              receiptInfo.replaceChildren();
              if (!receipt) { receiptInfo.appendChild(message(error || C.receiptMissing, 'is-bad')); return; }
              const record = card('receipt-record');
              record.append(heading(C.receiptDetails), actions(receiptButton(receipt.receipt_id ?? id),
                button(T.copy, 'copy-receipt-detail', () => void copy?.(display(receipt)))));
              showValue(record, C.handoffInput, receipt.request);
              if (receipt.result) {
                const out = resultSlot('receipt-result');
                showComputeResult(out, receipt.result, { input: receipt.request });
                record.appendChild(out);
              } else showValue(record, C.receipt, receipt);
              receiptInfo.appendChild(record);
            } });
          }));
        }
        receiptList.replaceChildren(items);
      } });
    });
    section.append(filters, list, reg.node, recent.node);
    return { section, refresh };
  }

  function setMode(next) {
    if (disposed) return;
    if (mode) panels.get(mode).scrollTop = body.scrollTop;
    mode = next;
    for (const [name, panel] of panels) {
      const active = next === name;
      panel.tab.setAttribute('aria-pressed', String(active));
      if (active && !panel.element) {
        const built = panel.build();
        panel.element = built.section ?? built;
        panel.activate = built.refresh;
        content.appendChild(panel.element);
      }
      if (panel.element) panel.element.hidden = !active;
    }
    body.scrollTop = panels.get(next).scrollTop ?? 0;
    const current = panels.get(next);
    if (!current.activated) {
      current.activated = true;
      void current.activate?.();
    }
  }
  for (const [name, build] of Object.entries({ verify: verificationPane, matrix: matrixPane, cas: casPane, library: libraryPane })) {
    const tab = button(C.modes[name], `mode-${name}`, () => setMode(name));
    modeRow.appendChild(tab);
    panels.set(name, { tab, build });
  }
  paintStatus();
  setMode('verify');
  return {
    element,
    refreshStatus,
    dispose() {
      disposed = true;
      for (const cleanup of listeners) cleanup();
      for (const flight of activeRequests.values()) flight.abort();
      activeRequests.clear();
      element.remove();
    },
  };
}
