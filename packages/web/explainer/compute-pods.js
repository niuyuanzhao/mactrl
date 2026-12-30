import { renderGraphCanvas } from './graph-canvas.js';
import { T } from './strings.js';
import { computeJobRecord, computeJobResult, isComputeJobActive, stripAnsi } from './wire.js';

const C = T.compute;
const tools = new Map(Object.entries({ compute_verify: 'identity', compute_matrix: 'matrix', compute_eval: 'eval',
  compute_sage: 'sage', compute_julia: 'julia', compute_octave: 'octave', lean_verify: 'lean_verify', lean_goal: 'lean_goal', library_call: 'library_call' }));
const array = (v) => Array.isArray(v) ? v : [];
const object = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const present = (v) => v !== '' && v !== null && v !== undefined;
const scalar = (v) => (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') ? String(v) : '';

export function renderMath(el, value, display = false, { md, katex = el.ownerDocument?.defaultView?.katex } = {}) {
  const tex = scalar(value).trim().replace(/^\$\$([\s\S]*)\$\$$|^\$([^$]*)\$$/, (_, a, b) => a ?? b);
  if (!tex) return;
  if (typeof katex?.render === 'function') {
    try { katex.render(tex, el, { displayMode: display, trust: false, throwOnError: true, maxExpand: 200, maxSize: 25 }); return; }
    catch { /* Literal fallback for an unsupported expression. */ }
  } else if (md && !/[\r\n$]/.test(tex)) {
    const delimiter = display ? '$$' : '$';
    md.render(el, `${delimiter}${tex}${delimiter}`);
    return;
  }
  el.textContent = tex;
}

// What a saved computation was about, in one line: its own comment or first statement, else the expression.
export function describeRequest(request) {
  if (!request || typeof request !== 'object') return '';
  const lines = typeof request.code === 'string' ? request.code.split('\n').map((line) => line.trim()).filter(Boolean) : [];
  const line = lines.find((text) => /^#\s*\S/.test(text))?.replace(/^#\s*/, '') || lines.find((text) => !/^(import|from)\s/.test(text));
  const claim = [request.lhs, request.lhs && request.relation, request.rhs].filter((part) => typeof part === 'string' && part).join(' ');
  const matrix = Array.isArray(request.matrix) ? JSON.stringify(request.matrix) : '';
  const text = line || claim || [request.ascii, request.expr, request.latex, request.artifact_id, matrix].find((part) => typeof part === 'string' && part) || '';
  return text.length > 70 ? `${text.slice(0, 69)}…` : text;
}

export function tryParseComputeToolResult(name, result) {
  const tool = String(name || '').match(/^mcp__compute__(\w+)$/)?.[1];
  if (!tools.has(tool) && tool !== 'compute_jobs' && !tool?.startsWith('compute_job_')) return null;
  function unpack(value, depth = 0) {
    if (depth > 5) return null;
    if (typeof value === 'string') {
      if (value.length > 200_000) return null;
      try { return unpack(JSON.parse(value.trim().replace(/^```(?:json)?\s*\n([\s\S]*?)\n```$/i, '$1')), depth + 1); }
      catch { return null; }
    }
    if (Array.isArray(value)) {
      for (const item of value.slice(0, 10)) {
        const parsed = unpack(item, depth + 1);
        if (parsed) return parsed;
      }
      return null;
    }
    if (!object(value)) return null;
    if (computeJobRecord(value) || Array.isArray(value.jobs)) return value;
    for (const field of ['structuredContent', 'structured_content', 'content', 'text', 'result']) {
      const parsed = unpack(value[field], depth + 1);
      if (parsed) return parsed;
    }
    return ['ok', 'agreement', 'matrix_summary', 'graph', 'receipt_id', 'verified', 'goals', 'error'].some((key) => Object.hasOwn(value, key)) ? value : null;
  }
  const parsed = unpack(result);
  if (!parsed) return null;
  if (Array.isArray(parsed.jobs)) return { ...parsed, kind: 'compute_jobs' };
  const job = computeJobRecord(parsed);
  if (job && isComputeJobActive(job)) return job;
  const value = job ? computeJobResult(job) : parsed;
  const action = job?.operation?.replace(/\//g, '_') || tool;
  const kind = ['lean_verify', 'lean_goal'].includes(action) ? action : value.kind || tools.get(action);
  return { ...value, kind };
}

function safePlotPath(value) {
  return typeof value === 'string' && /^\/api\/compute\/output\/[\w.-]+\.png$/i.test(value) ? value : '';
}

const engineNames = new Map(Object.entries({ sympy: 'SymPy', scipy: 'SciPy', mpmath: 'mpmath', sage: 'SageMath',
  julia: C.julia, octave: C.octave, lean4: 'Lean 4', lean: 'Lean 4', fricas: 'FriCAS', python: 'Python' }));
const jobDuration = (ms) => ms < 1000 ? C.elapsed(Math.max(0, Math.floor(ms))) : `${Math.floor(ms / 1000)} s`;
const labelFor = (labels, value) => Object.hasOwn(labels, value) ? labels[value] : scalar(value);

/** Project job/engine telemetry to terse, plain-text labels. */
export function computeRuntimeText(record, now = Date.now()) {
  const h = record.health ?? record;
  const phase = [record.cancellable === false && record.cancel_reason && isComputeJobActive(record) ? 'cancelling'
    : record.job_status ?? record.state, record.phase].filter(Boolean).map((x) => labelFor(C.jobStates, x));
  const advance = isComputeJobActive(record) && record.job_status !== 'queued' && Number.isFinite(record.observedAt)
    ? Math.max(0, now - record.observedAt) : 0;
  const ms = record.elapsed_ms ?? h.elapsed_ms;
  return {
    name: [engineNames.get(record.engine) || record.engine, labelFor(C.jobOperations, record.operation)].filter(Boolean).join(' · '),
    state: [...new Set(phase)].join(' · ') || C.jobUnknown,
    elapsed: Number.isFinite(ms) ? jobDuration(ms + advance) : '',
    health: [h.pid != null ? `PID ${h.pid}` : '', h.alive === true ? C.processAlive : h.pid != null && h.alive === false ? C.processExited : '',
      Number.isFinite(h.cpu_pct) ? `CPU ${h.cpu_pct}%` : '', Number.isFinite(h.rss_mb) ? `RSS ${h.rss_mb} MB` : '',
      Number.isFinite(h.quiet_ms) && isComputeJobActive(record) ? C.quietFor(jobDuration(h.quiet_ms + advance)) : ''].filter(Boolean).join(' · '),
    stall: h.stall_signal && h.stall_signal !== 'none' ? labelFor(C.stalled, h.stall_signal) : '',
  };
}

/** Render a stable job row; update does not close an open output fold or steal focus. */
export function mountComputeJobRow({ kit, onCancel, cancelLabel = T.cancel, onNotice } = {}) {
  const element = kit.el('div', 'cp-job-row');
  element.setAttribute('data-role', 'compute-job');
  const head = kit.el('div', 'cp-job-head'), label = kit.el('span', 'cp-job-label'), state = kit.el('span', 'cp-job-state');
  const elapsed = kit.el('span', 'ex-status-meta'), health = kit.el('div', 'cp-job-health'), stall = kit.el('span', 'cp-job-stall');
  const fold = kit.el('details', 'cp-job-tail'), tail = kit.el('pre');
  fold.append(kit.el('summary', '', C.jobOutput), tail);
  let record, cancelling = false;
  const stop = onCancel ? kit.button(cancelLabel, 'ctl-xs cp-job-stop', cancelLabel, async () => {
    if (!record || cancelling || !isComputeJobActive(record) || record.cancellable === false) return;
    cancelling = true; stop.disabled = true;
    try {
      const result = await onCancel(record.job_id);
      if (result?.ok === false) onNotice?.(result?.data?.detail || result.error || C.jobCancelFailed, 'alert');
    } catch { onNotice?.(C.jobCancelFailed, 'alert'); }
    finally { cancelling = false; if (record) update(record); }
  }) : null;
  if (stop) stop.setAttribute('data-action', 'compute-job-cancel');
  head.append(...[label, state, elapsed, stop].filter(Boolean));
  element.append(head, health, stall, fold);
  function update(next, pending = false) {
    record = next;
    const meta = computeRuntimeText(record);
    element.setAttribute('data-job-id', record.job_id);
    label.textContent = meta.name;
    label.title = record.job_id;
    state.textContent = meta.state;
    elapsed.textContent = meta.elapsed;
    health.textContent = meta.health; health.hidden = !meta.health;
    stall.textContent = meta.stall; stall.hidden = !meta.stall;
    stall.title = record.health?.stall_reason || '';
    const output = stripAnsi(record.output_tail).slice(-4000);
    fold.hidden = !output;
    if (tail.textContent !== output) tail.textContent = output;
    if (stop) {
      stop.hidden = !isComputeJobActive(record);
      stop.disabled = pending || cancelling || record.cancellable === false;
    }
  }
  return { element, update };
}

const engineText = (run) => [engineNames.get(run.engine) || run.engine, run.engine_version, present(run.elapsed_ms) ? C.elapsed(run.elapsed_ms) : ''].filter(Boolean).join(' · ');
const diagnosticText = (note) => typeof note === 'string' ? note : [note?.message, note?.suggestion].filter(Boolean).map(scalar).join(' · ');
const safeNumeric = (value) => {
  const text = scalar(value);
  return /^-?(?:\d+(?:\.\d+)?|\d+\/\d+)(?:e[+\-]?\d+)?$/i.test(text) ? text.replace(/^(-?\d+)\/(\d+)$/, '\\frac{$1}{$2}') : '';
};
function matrixTex(value) {
  // Legacy engines sometimes return an array for the pseudoinverse rather than TeX.
  if (!Array.isArray(value) || !value.length || !value.every((row) => Array.isArray(row) && row.length && row.every((v) => safeNumeric(v)))) return '';
  return `\\begin{bmatrix}${value.map((row) => row.map(safeNumeric).join('&')).join('\\\\')}\\end{bmatrix}`;
}
function cleanMath(value) {
  const text = scalar(value);
  return /\bMatrix\s*\(\s*\[|^\s*[{[]/.test(text) ? '' : text;
}
function matrixSummary(result, runs) {
  const exact = runs.find((run) => run.engine === 'sympy')?.details || {};
  const numeric = runs.find((run) => run.engine === 'scipy')?.details || {};
  return result.matrix_summary || exact.matrix_summary || {
    shape: exact.shape || numeric.shape, rank: exact.rank ?? numeric.rank,
    det_latex: safeNumeric(exact.det), trace_latex: safeNumeric(exact.trace), cond: numeric.condition_number,
    eigvals_latex: Object.keys(exact.eigenvalues || {}).map(safeNumeric).filter(Boolean),
    inverse_latex: matrixTex(exact.inverse), pinv_latex: matrixTex(numeric.pinv), is_symmetric: exact.symmetric,
    is_singular: exact.det === '0',
  };
}

export function renderComputePod({ kit, md, window: win, result = {}, input, tool, copy, onImage, onReverify,
  onLean, onExplain, registerCleanup, preferGraph = false } = {}) {
  if (result.kind === 'compute_jobs' || (result.job_status && (!result.kind || isComputeJobActive(result)))) {
    const box = kit.el('article', 'cp-pod');
    box.setAttribute('data-role', 'compute-result');
    const jobs = result.kind === 'compute_jobs' ? array(result.jobs) : [result];
    for (const job of jobs.map(computeJobRecord).filter(Boolean)) {
      const row = mountComputeJobRow({ kit }); row.update(job); box.appendChild(row.element);
    }
    if (!box.children.length) box.appendChild(kit.el('span', 'cp-empty', C.receiptsEmpty));
    return box;
  }
  const box = kit.el('article', 'cp-pod');
  box.setAttribute('data-role', 'compute-result');
  const head = kit.el('div', 'cp-pod-head'), body = kit.el('div', 'cp-pod-section');
  box.append(head, body);
  const runs = array(result.runs).filter(object);
  const optimization = runs.flatMap((run) => array(run.details?.optimization)).filter(object);
  const isMatrix = result.kind === 'matrix' || object(result.matrix_summary);
  const isLean = result.kind === 'lean_verify' || result.kind === 'lean_goal';
  const isClaim = ['identity', 'inequality', 'verify', 'ode'].includes(result.kind) || array(result.counterexamples).length > 0;
  const proven = result.verified === true && !array(result.custom_axioms).length && !(result.sorry_count > 0);
  const verdict = result.agreement || (result.ok === false || result.job_status === 'failed' ? 'failed' : '');
  const tone = ['agreed', 'proved'].includes(verdict) ? 'good' : ['failed', 'refuted'].includes(verdict) ? 'bad' : ['disagreed', 'not_checked'].includes(verdict) ? 'warn' : 'info';
  const label = ['canceled', 'cancelled'].includes(result.job_status) ? C.jobCancelled : result.kind === 'lean_verify' ? (proven ? C.leanVerified : C.leanNotVerified) : result.kind === 'lean_goal' ? C.leanGoals
    : result.kind === 'graph' ? C.graph : (Object.hasOwn(C.verdicts, verdict) ? C.verdicts[verdict] : C.result);
  const badge = kit.el('span', `cp-badge ${result.kind === 'lean_verify' && proven ? 'good' : tone}`, label);
  badge.setAttribute('data-role', 'compute-verdict');
  head.appendChild(badge);
  const context = { input, result, tool };
  const chip = (text, action, callback, className = '') => {
    const node = kit.button(text, `cp-chip ${className}`, '', callback);
    node.setAttribute('data-action', `compute-${action}`);
    return node;
  };
  const domains = ['unknown', 'real', 'positive', 'nonnegative', 'integer', 'natural', 'complex', 'matrix_real', 'symmetric', 'invertible', 'hermitian'];
  const assumptions = array(result.assumptions).filter((a) => typeof a?.name === 'string' && a.name);
  for (const { name, domain = 'unknown' } of assumptions) {
    if (isClaim && onReverify) {
      const field = kit.el('label', 'cp-assume');
      const select = kit.el('select', 'cp-assume-select');
      select.setAttribute('aria-label', `${C.assumptions}: ${name}`);
      select.setAttribute('data-role', 'compute-assumption');
      const choices = domains.includes(domain) ? domains : [...domains, domain];
      select.append(...choices.map((value) => kit.option(value, C.assume(name, value))));
      select.value = domain;
      select.addEventListener('change', () => onReverify(context, name, select.value));
      field.appendChild(select);
      head.appendChild(field);
    } else head.appendChild(kit.el('span', 'cp-assume', C.assume(name, domain)));
  }
  const meta = runs.map(engineText).filter(Boolean).join(' · ') || [result.version, present(result.elapsed_ms) ? C.elapsed(result.elapsed_ms) : ''].filter(Boolean).join(' · ');
  if (meta) head.appendChild(kit.el('span', 'cp-pod-meta', meta));
  const formula = (value, className = 'cp-hero-math', display = true, parent = body) => {
    if (!present(value)) return;
    const el = kit.el('div', className);
    renderMath(el, value, display, { md, katex: win?.katex });
    parent.appendChild(el);
  };
  const graph = renderGraphCanvas({ kit, graph: result.graph, window: win, registerCleanup });
  const script = object(input) ? scalar(input.code).trim() : '';
  const printed = isMatrix ? '' : runs.map((run) => scalar(run.stdout).trimEnd()).filter(Boolean).join('\n');
  // Words the script's author typed are dimmed, so a printed "verified" cannot pass for a computed result.
  const printedText = () => {
    const pre = kit.el('pre', 'cp-trace-text cp-printed');
    let typed = false;
    for (const run of runs) {
      const chars = Array.from(scalar(run.stdout).trimEnd());
      if (!chars.length) continue;
      if (pre.childNodes.length) pre.append('\n');
      let at = 0;
      for (const [start, end] of array(run.details?.typed?.spans)) {
        if (!(start >= at && end > start && end <= chars.length)) continue;
        pre.append(chars.slice(at, start).join(''), kit.el('span', 'cp-typed', chars.slice(start, end).join('')));
        [at, typed] = [end, true];
      }
      pre.append(chars.slice(at).join(''));
    }
    return { pre, typed };
  };
  const block = (label, el) => {
    const part = kit.el('div', 'cp-block');
    part.append(kit.el('span', 'cp-stat-label', label), el);
    body.appendChild(part);
  };
  if (script) {
    const source = kit.el('div', 'ex-md cp-code');
    source.setAttribute('data-role', 'compute-script');
    const fence = '`'.repeat(Math.max(3, ...(script.match(/`+/g) || []).map((ticks) => ticks.length + 1)));
    const engine = runs[0]?.engine || result.kind;
    const language = isLean ? 'lean' : engine === 'julia' ? 'julia' : engine === 'octave' ? 'matlab' : 'python';
    if (md) md.render(source, `${fence}${language}\n${script}\n${fence}`);
    else source.appendChild(kit.el('pre', '', script));
    const code = source.querySelector('pre code');
    if (code && !isLean) { // comments did not run either
      code.replaceChildren(...script.split(/^([ \t]*#.*)$/m).map((text, i) => i % 2 ? kit.el('span', 'cp-typed', text) : text));
    }
    block(C.script, source);
  }
  if (preferGraph && graph) body.appendChild(graph);
  if (verdict === 'not_checked') {
    const typed = object(result.typed) ? result.typed : object(runs[0]?.details?.typed) ? runs[0].details.typed : {};
    body.appendChild(kit.el('div', 'cp-warning', C.argued(scalar(typed.unproven), array(typed.computed).map(scalar).join('，'), scalar(typed.values))));
  } else if (result.error) body.appendChild(kit.el('div', 'cp-warning bad', scalar(result.error)));
  if (optimization.length) {
    const labels = C.optimization;
    const table = kit.el('table', 'cp-pod-text');
    table.setAttribute('data-role', 'compute-optimization');
    table.setAttribute('aria-label', labels.title);
    table.style.width = '100%';
    table.style.tableLayout = 'fixed';
    const thead = kit.el('thead'), headings = kit.el('tr'), tbody = kit.el('tbody');
    for (const key of ['solver', 'status', 'objective', 'gap']) {
      const th = kit.el('th', 'cp-stat-label', labels[key]);
      th.setAttribute('scope', 'col');
      headings.appendChild(th);
    }
    thead.appendChild(headings);
    for (const { solver, termination_status: status, primal_status: primal, objective_value: objective, relative_gap: gap } of optimization) {
      const row = kit.el('tr'), state = kit.el('td');
      const optimal = status === 'OPTIMAL', local = status === 'LOCALLY_SOLVED';
      const feasible = ['FEASIBLE_POINT', 'NEARLY_FEASIBLE_POINT'].includes(primal);
      const badgeText = optimal ? labels.optimal : local ? labels.local : feasible ? labels.unsolved : labels.noSolution;
      state.append(kit.el('span', `cp-badge ${optimal ? 'good' : local ? 'warn' : 'bad'}`, badgeText),
        kit.el('div', 'cp-stat-label', scalar(status) || labels.missing));
      row.append(kit.el('td', '', scalar(solver) || labels.missing), state,
        kit.el('td', 'cp-stat-value', scalar(objective) || labels.missing), kit.el('td', 'cp-stat-value', scalar(gap) || labels.missing));
      tbody.appendChild(row);
    }
    table.append(thead, tbody);
    block(labels.title, table);
  }
  if (isMatrix) {
    const m = matrixSummary(result, runs);
    const stats = kit.el('div', 'cp-stat-strip');
    stats.setAttribute('data-role', 'compute-matrix-summary');
    for (const [key, value, math] of [['shape', array(m.shape).join(' × ')], ['rank', m.rank], ['det', m.det_latex, true],
      ['trace', m.trace_latex, true], ['cond', m.cond === 'infinity' ? '∞' : m.cond]]) {
      if (!present(value)) continue;
      const stat = kit.el('div', 'cp-stat');
      stat.appendChild(kit.el('span', 'cp-stat-label', C.matrixFields[key]));
      if (math) formula(cleanMath(value), 'cp-stat-value', false, stat);
      else stat.appendChild(kit.el('span', 'cp-stat-value', scalar(value)));
      stats.appendChild(stat);
    }
    if (stats.children.length) body.appendChild(stats);
    const tiles = kit.el('div', 'cp-math-grid');
    const eigenvalues = Array.isArray(m.eigvals_latex) ? m.eigvals_latex.map(cleanMath).filter(Boolean).join('\\,,\\quad ') : cleanMath(m.eigvals_latex);
    for (const [key, value] of [['eigen', eigenvalues], ['inverse', cleanMath(m.inverse_latex)], ['pinv', cleanMath(m.pinv_latex)]]) {
      if (!value) continue;
      const tile = kit.el('div', 'cp-math-tile');
      tile.appendChild(kit.el('span', 'cp-stat-label', C.matrixFields[key]));
      formula(value, 'cp-tile-math', true, tile);
      if (key === 'pinv') tile.appendChild(kit.el('span', 'cp-warning', C.pinvWarning));
      tiles.appendChild(tile);
    }
    if (tiles.children.length) body.appendChild(tiles);
    else formula(cleanMath(result.result_latex || result.latex));
    if (m.is_singular || m.is_symmetric) body.appendChild(kit.el('span', 'cp-warning', [m.is_singular && C.singular, m.is_symmetric && C.symmetric].filter(Boolean).join(' · ')));
  } else if (!isLean) {
    if (printed) {
      const { pre, typed } = printedText();
      const only = runs.some((run) => run.details?.typed?.only);
      block(typed && !only ? `${C.printed} · ${C.typed}` : C.printed, pre);
      if (typed && only) body.appendChild(kit.el('div', 'cp-warning', C.typedOnly));
    }
    const tex = result.result_latex || result.latex;
    const plain = scalar(result.exact_result ?? result.normalized);
    // A script that prints its answer returns None: that is not a result.
    const nothing = plain === 'None' && Boolean(script || printed);
    if (tex) formula(tex);
    else if (plain && !nothing) body.appendChild(kit.el('div', 'cp-pod-text', plain));
    else if (nothing && !printed && !graph && !array(result.artifact_urls).length) body.appendChild(kit.el('div', 'cp-pod-text', T.noOutput));
    const approximation = result.numeric ?? result.numeric_approx;
    if (present(approximation)) body.appendChild(kit.el('span', 'cp-pod-meta cp-numeric', `≈ ${scalar(approximation)}`));
  }
  if (isLean) {
    const leanMeta = [result.status, present(result.sorry_count) ? C.leanSorry(result.sorry_count) : '',
      array(result.axioms).length ? `${C.leanAxioms}: ${result.axioms.map(scalar).join(', ')}` : '',
      array(result.custom_axioms).length ? `${C.leanCustomAxioms}: ${result.custom_axioms.map(scalar).join(', ')}` : ''].filter(Boolean);
    if (leanMeta.length) body.appendChild(kit.el('div', 'cp-pod-text', leanMeta.join(' · ')));
    for (const goal of array(result.goals)) if (scalar(goal)) body.appendChild(kit.el('pre', 'cp-trace-text', scalar(goal)));
    if (result.term_goal) body.appendChild(kit.el('pre', 'cp-trace-text', `${C.leanTermGoal}: ${scalar(result.term_goal)}`));
    if (result.kind === 'lean_goal' && !array(result.goals).length && !result.term_goal && result.ok) body.appendChild(kit.el('div', 'cp-pod-text', C.leanNoGoals));
  }
  if (!preferGraph && graph) body.appendChild(graph);
  if (!graph && (preferGraph || result.kind === 'graph')) body.appendChild(kit.el('p', 'cp-warning', C.noGraph));
  for (const witness of array(result.counterexamples).filter(object).slice(0, 6)) {
    const strip = kit.el('div', 'cp-witness');
    strip.setAttribute('data-role', 'compute-counterexample');
    const assign = Object.entries(witness.assignment || {}).map(([name, value]) => `${name} = ${scalar(value)}`).join(', ');
    for (const [key, value] of [[C.witness, assign], [C.lhs, witness.lhs_value ?? witness.lhs], [C.rhsValue, witness.rhs_value ?? witness.rhs],
      [C.residual, witness.residual ?? witness.difference], [C.domainNote, witness.domain_note || witness.note || witness.domain]]) {
      if (!present(value)) continue;
      const item = kit.el('span', 'cp-witness-item');
      item.append(kit.el('span', 'cp-stat-label', key), kit.el('strong', '', scalar(value)));
      strip.appendChild(item);
    }
    if (strip.children.length) body.appendChild(strip);
  }
  const diagnostics = Array.isArray(result.diagnostics) ? result.diagnostics : result.diagnostics ? [result.diagnostics] : [];
  const notice = diagnostics.find((item) => (item?.severity === 'error' || item?.severity === 'warning') && !['nothing_computed', 'argued_in_prose'].includes(item.code));
  if (notice) body.appendChild(kit.el('div', `cp-warning${notice.severity === 'error' ? ' bad' : ''}`, diagnosticText(notice)));
  array(result.artifact_urls).forEach((value, i) => {
    const path = safePlotPath(value);
    if (!path) return;
    const label = C.plot(i + 1), img = kit.el('img');
    img.src = path; img.alt = label; img.loading = 'lazy';
    const btn = chip('', 'zoom-plot', () => onImage?.(path, label), 'cp-plot');
    btn.setAttribute('aria-label', label); btn.appendChild(img); body.appendChild(btn);
  });
  const actions = kit.el('div', 'cp-pod-actions');
  if (isClaim) {
    const variable = Object.keys(array(result.counterexamples)[0]?.assignment || {})[0] || assumptions[0]?.name;
    const current = assumptions.find((a) => a.name === variable)?.domain;
    if (onReverify && variable && (!current || ['unknown', 'real', 'nonnegative', 'integer'].includes(current))) {
      actions.appendChild(chip(C.setPositive(variable), 'fix-assumption', () => onReverify(context, variable, 'positive'), 'primary'));
    }
    if (onLean) actions.appendChild(chip(C.leanProof, 'lean-proof', () => onLean(context)));
  }
  if (onExplain) actions.appendChild(chip(C.explain, 'send-explain', () => onExplain(context)));
  if (actions.children.length) body.appendChild(actions);

  const details = kit.el('details', 'cp-trace');
  const traceLines = [...diagnostics.map((d) => [d?.code, diagnosticText(d)].filter(Boolean).join(' · ')), ...runs.map((run) => [engineText(run),
    run.ok === false ? C.runError : C.runOk, run.error].filter(Boolean).map(scalar).join(' · '))].filter(Boolean);
  const receipt = scalar(result.receipt_id);
  if (receipt || traceLines.length || tool) {
    const foot = kit.el('footer', 'cp-pod-foot');
    details.append(kit.el('summary', '', [tool, C.trace].filter(Boolean).join(' · ')), kit.el('pre', 'cp-trace-text', traceLines.join('\n') || T.noOutput));
    foot.appendChild(details);
    if (receipt) {
      const tag = chip(receipt, 'copy-receipt', () => copy?.(receipt), 'cp-receipt');
      tag.title = C.copyReceipt;
      foot.appendChild(tag);
    }
    box.appendChild(foot);
  }
  if (!body.children.length) body.hidden = true;
  return box;
}
