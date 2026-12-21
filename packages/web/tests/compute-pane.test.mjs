import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { cursorLineCol, formatExplainHandoff, parseMatrixText, parseQuickDraft } from '../explainer/compute-pane.js';
import { mountExplainer } from '../views/explainer-view.js';
import { createDetachedExplainerShell } from '../entries/detached-explainer-entry.js';
import { createFakeDocument, createFakeEventSource, createFakeTimers, findAll, jsonResponse, tick } from './helpers/fake-dom.mjs';

function recordingApi(routes = {}) {
  const requests = [];
  const api = createApiClient({ fetchImpl: async (path, init) => {
    const body = init.body ? JSON.parse(init.body) : null;
    const method = init.method ?? 'GET';
    const url = new URL(path, 'https://workspace.test');
    requests.push({ path, method, body });
    const handler = routes[`${method} ${url.pathname}`];
    if (typeof handler === 'function') return handler({ body, url });
    if (handler) return jsonResponse(handler);
    if (url.pathname === '/api/explain/session') return jsonResponse({ events: [], total: 0, offset: 0, has_more_before: false });
    if (url.pathname === '/api/explain/job') return jsonResponse({ jobs: [] });
    if (url.pathname === '/api/explain/config') return jsonResponse({ model_alias: 'opus', main_effort: 'high' });
    return jsonResponse({ error: 'Unexpected endpoint' }, 404);
  } });
  return {
    api, requests,
    calls: (method, path) => requests.filter((r) => r.method === method && r.path.split('?')[0] === path),
  };
}

function fixture(t, routes = {}, width = 390) {
  const doc = createFakeDocument();
  const panel = doc.createElement('section');
  panel.clientWidth = width;
  doc.body.appendChild(panel);
  const timers = createFakeTimers();
  const writes = [];
  const rendered = [];
  const win = { ...timers, requestAnimationFrame: (fn) => timers.setTimeout(fn, 16), cancelAnimationFrame: timers.clearTimeout,
    matchMedia: () => ({ matches: width <= 820 }),
    navigator: { clipboard: { async writeText(value) { writes.push(value); } } } };
  const markdownDom = { toNodes(source) {
    rendered.push(source);
    return doc.createTextNode(source);
  } };
  const net = recordingApi({
    'GET /api/compute/status': { ok: true, python: { available: true, sympy: '1.14' },
      sage: { available: true, fricas_available: false, running: false }, lean: { available: false } },
    ...routes,
  });
  const explainer = mountExplainer({ container: panel, api: net.api, document: doc, window: win, markdownDom,
    watchFactory: createFakeEventSource });
  t.after(() => explainer.dispose());
  const find = (attr, name, root = panel) => root.querySelector(`[data-${attr}="${name}"]`);
  const required = (attr, name, root) => {
    const node = find(attr, name, root);
    assert.ok(node, `Missing data-${attr}="${name}"`);
    return node;
  };
  const act = (name, root) => required('action', name, root).click();
  const role = (name, root) => required('role', `compute-${name}`, root);
  const set = (name, value, event = 'input', root = panel) => {
    const node = role(name, root);
    node.value = value;
    node.dispatch(event);
    return node;
  };
  return { ...net, doc, panel, timers, writes, rendered, explainer, find, act, role, set,
    compute() { act('explainer-tab-compute'); }, mode(name) { act(`compute-mode-${name}`); } };
}

const emptyResult = { ok: true, normalized: '', latex: '', assumptions: [], diagnostics: [], counterexamples: [], runs: [], artifacts: [] };
const branch = { severity: 'warning', code: 'branch_cut_assumption', message: 'Square root is the principal branch.', suggestion: 'Specify a positive real input.' };
const refuted = { ...emptyResult, kind: 'inequality', agreement: 'refuted', normalized: 'Abs(x) <= x', latex: '|x| \\le x',
  diagnostics: [branch], assumptions: [{ name: 'x', domain: 'unknown', inferred: true }], receipt_id: 'r-branch-021',
  counterexamples: [{ assignment: { x: -2 }, lhs_value: 2, rhs_value: -2, residual: 4, domain_note: 'real sample' }],
  runs: [{ engine: 'sympy', engine_version: '1.14', ok: true, elapsed_ms: 0, result: 'counterexample', stdout: 'done' }] };

function inspect({ body }) {
  return jsonResponse({ ok: true, expr: body.expr, rhs: body.rhs, relation: body.relation, normalized: 'Abs(x) <= x', latex: '|x| \\le x',
    assumptions: body.assumptions.length ? body.assumptions : [{ name: 'x', domain: 'unknown', inferred: true }], diagnostics: [branch] });
}

function verifyPayload(assumptions = []) {
  return { lhs: 'sqrt(x^2)', rhs: 'x', relation: '<=', assumptions, kind: 'inequality', variable: '', cross_check_sage: false, sage_algorithm: 'fricas' };
}

test('quick draft splits only top-level comparisons and does not rewrite source', () => {
  assert.deepEqual(parseQuickDraft('exp(A + B) = exp(A) * exp(B)'), { mode: 'verify', lhs: 'exp(A + B)', rhs: 'exp(A) * exp(B)', relation: '==' });
  assert.deepEqual(parseQuickDraft('sqrt(x^2) <= x'), { mode: 'verify', lhs: 'sqrt(x^2)', rhs: 'x', relation: '<=' });
  for (const op of ['==', '>=', '<', '>']) assert.equal(parseQuickDraft(`x ${op} y`).relation, op);
  assert.equal(parseQuickDraft('F(x, a=2) = G(x)').lhs, 'F(x, a=2)');
  assert.equal(parseQuickDraft("f'(x) = g(x)").lhs, "f'(x)");
  for (const code of ['x + 1', 'x < y < z', 'f(a=2)', 'import sympy', 'def f(x): return x',
    'a = 1; a + 2', 'a = 1\na+2', 'result = 1', 'items[0] = 2', 'acc += 1', 'f("a=b")', 'x := 2', 'x===y']) {
    assert.equal(parseQuickDraft(code).mode, 'eval', code);
  }
});

test('matrix clipboard accepts JSON, delimiter grids and pmatrix without losing exact strings', () => {
  assert.deepEqual(parseMatrixText('[[1,"1/2"],[3,4]]'), [[1, '1/2'], [3, 4]]);
  assert.deepEqual(parseMatrixText('1 2; 3 4'), [['1', '2'], ['3', '4']]);
  assert.deepEqual(parseMatrixText('1, 2\n3, 4'), [['1', '2'], ['3', '4']]);
  assert.deepEqual(parseMatrixText(String.raw`\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}`), [['1', '2'], ['3', '4']]);
  for (const invalid of ['', '[1,2]', '[[1],[2,3]]', '[[true]]', '1,,2']) assert.throws(() => parseMatrixText(invalid));
});

test('Lean cursor uses zero-based UTF-16 offsets', () => {
  assert.deepEqual(cursorLineCol('a\r\nα𝑥b\nfoo', 6), { line: 1, character: 3 });
  assert.deepEqual(cursorLineCol('import Mathlib\nexample', 15), { line: 1, character: 0 });
  assert.deepEqual(cursorLineCol('a\nbb', 900), { line: 1, character: 2 });
  assert.deepEqual(cursorLineCol('a\nbb', -4), { line: 0, character: 0 });
});

test('handoff includes the claim, assumptions, diagnostic, witness, engine and receipt', () => {
  const text = formatExplainHandoff({ lhs: 'sqrt(x^2)', rhs: 'x', relation: '<=', result: refuted });
  for (const fragment of ['sqrt(x^2) <= x', 'x: unknown', 'branch_cut_assumption', branch.suggestion, 'x = -2', 'real sample', 'sympy', '1.14', 'done', 'receipt_id', 'r-branch-021']) {
    assert.ok(text.includes(fragment), fragment);
  }
  assert.match(formatExplainHandoff({ input: '```\npayload\n```' }), /````\n```\npayload\n```\n````/);
});

test('Explainer mounts Compute lazily between chat and Knowledge, restoring chat state and mobile controls', async (t) => {
  const f = fixture(t, { 'GET /api/kb/notes': { notes: [] } });
  await f.explainer.activate();
  const { view, controller, scroller } = f.explainer;
  const { header, promptInput, stream } = view.elements;
  const tabs = header.children.filter((node) => node.dataset.action?.startsWith('explainer-tab-'));
  assert.deepEqual(tabs.map((node) => node.textContent), ['讲解', '计算', '知识库']);
  assert.equal(f.find('role', 'compute-pane'), null);
  assert.equal(f.calls('GET', '/api/compute/status').length, 0);
  const route = f.find('action', 'route-menu');
  const peer = f.find('action', 'peer-inquiry');
  assert.equal(route.parentNode, header);
  assert.equal(peer.parentNode, header);
  assert.equal(route.hidden, false);
  controller.setDraft('unfinished chat draft');
  stream.scrollHeight = 900;
  stream.scrollTop = 152;
  stream.dispatch('wheel', { deltaY: -60 });
  assert.equal(scroller.state.mode, 'reading');
  f.compute();
  await tick();
  assert.equal(view.tab, 'compute');
  assert.equal(tabs[1].getAttribute('aria-pressed'), 'true');
  assert.equal(route.hidden, true);
  assert.equal(peer.hidden, true);
  assert.equal(f.calls('GET', '/api/compute/status').length, 1);
  const compute = f.role('pane');
  const statuses = findAll(compute, (node) => node.classList?.contains('cp-pill'));
  assert.deepEqual(statuses.map((node) => node.textContent), ['SymPy', 'Sage+FriCAS', 'Lean 4']);
  assert.deepEqual(statuses.map((node) => node.getAttribute('aria-label')), ['SymPy: 可用', 'Sage+FriCAS: FriCAS 不可用', 'Lean 4: 不可用']);
  f.set('quick-draft', 'kept in Compute');
  f.act('explainer-tab-kb');
  await tick();
  assert.equal(view.tab, 'kb');
  assert.ok(f.find('role', 'kb-browser'));
  assert.equal(f.calls('GET', '/api/kb/notes').length, 1);
  stream.scrollTop = 0;
  f.act('explainer-tab-chat');
  f.timers.advance(32);
  assert.equal(view.tab, 'chat');
  assert.equal(route.hidden, false);
  assert.equal(peer.hidden, false);
  assert.equal(promptInput.value, 'unfinished chat draft');
  assert.equal(stream.scrollTop, 152);
  f.compute();
  await tick();
  assert.equal(f.role('pane'), compute);
  assert.equal(f.role('quick-draft').value, 'kept in Compute');
  assert.equal(f.calls('GET', '/api/compute/status').length, 2);
});

test('detached Explainer uses the same lazy Compute tab and keeps the dock control', async (t) => {
  const doc = createFakeDocument();
  const panel = doc.register('explainer-panel', 'section', { clientWidth: 390 });
  const { api, calls } = recordingApi({ 'GET /api/compute/status': { ok: true } });
  const win = { ...createFakeTimers(), location: { search: '?win=explain' } };
  const shell = await createDetachedExplainerShell({ document: doc, window: win, api, capabilities: { bundles: ['explainer'] },
    watchFactory: createFakeEventSource, loadRenderers: false });
  t.after(() => shell.dispose());
  assert.equal(doc.body.classList.contains('win-explain'), true);
  const dock = panel.querySelector('#exdock');
  assert.ok(dock);
  assert.equal(calls('GET', '/api/compute/status').length, 0);
  panel.querySelector('[data-action="explainer-tab-compute"]').click();
  await tick();
  assert.equal(shell.explainer.view.tab, 'compute');
  assert.equal(calls('GET', '/api/compute/status').length, 1);
  assert.equal(dock.hidden, false);
});

test('debounced audit shows assumptions and diagnostics; refutation hands off to chat with the receipt', async (t) => {
  const f = fixture(t, { 'POST /api/compute/inspect': inspect, 'POST /api/compute/verify': refuted });
  f.compute();
  f.set('quick-draft', 'sqrt(y^2) <= y');
  f.timers.advance(250);
  f.set('quick-draft', 'sqrt(x^2) <= x');
  f.timers.advance(299);
  assert.equal(f.calls('POST', '/api/compute/inspect').length, 0);
  f.timers.advance(1);
  await tick();
  const audit = f.role('audit');
  assert.match(audit.textContent, /branch_cut_assumption/);
  assert.ok(audit.textContent.includes(branch.suggestion));
  assert.deepEqual(f.calls('POST', '/api/compute/inspect')[0].body, { expr: 'sqrt(x^2)', rhs: 'x', relation: '<=', assumptions: [] });
  assert.ok(f.rendered.includes('$$|x| \\le x$$'));
  const assumption = f.role('assumption', audit);
  assert.equal(assumption.getAttribute('data-symbol'), 'x');
  assert.equal(assumption.value, 'unknown');
  f.act('compute-verify');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/verify')[0].body, verifyPayload());
  assert.equal(f.role('verdict').textContent, '已反驳 · 有反例');
  const witness = f.role('counterexample');
  assert.match(witness.textContent, /x = -2/);
  assert.match(witness.textContent, /real sample/);
  assert.ok(f.find('action', 'compute-fix-assumption', witness));
  f.act('compute-copy-receipt');
  await tick();
  assert.deepEqual(f.writes, ['r-branch-021']);
  f.set('assumption', 'positive', 'change', audit);
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/inspect').at(-1).body.assumptions, [{ name: 'x', domain: 'positive' }]);
  assert.deepEqual(f.calls('POST', '/api/compute/verify').at(-1).body, verifyPayload([{ name: 'x', domain: 'positive' }]));
  f.act('compute-send-explain');
  assert.equal(f.explainer.view.tab, 'chat');
  const prompt = f.explainer.view.elements.promptInput;
  assert.equal(f.doc.activeElement, prompt);
  for (const evidence of ['sqrt(x^2) <= x', 'x = -2', 'r-branch-021']) assert.ok(prompt.value.includes(evidence), evidence);
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0, 'handoff is a draft, not a submission');
});

test('stale inspection replies are not painted after a new draft', async (t) => {
  let release;
  const f = fixture(t, { 'POST /api/compute/inspect': ({ body }) => body.expr === 'first'
    ? new Promise((resolve) => { release = resolve; }) : jsonResponse({ ok: true, normalized: body.expr }) });
  f.compute();
  f.set('quick-draft', 'first');
  f.timers.advance(300);
  await tick();
  assert.equal(typeof release, 'function');
  f.set('quick-draft', 'second');
  f.timers.advance(300);
  await tick();
  release(jsonResponse({ ok: true, normalized: 'late content' }));
  await tick();
  assert.match(f.role('audit').textContent, /second/);
  assert.doesNotMatch(f.role('audit').textContent, /late content/);
});

test('Python preserves code, uses shared plot zoom and rejects URLs outside compute output', async (t) => {
  const path = '/api/compute/output/example.png';
  const f = fixture(t, { 'POST /api/compute/eval': { ...emptyResult, kind: 'eval', agreement: 'single_engine', receipt_id: 'r-eval',
    artifact_urls: [path, 'https://example.test/plot.png', '/api/compute/output/../../explain/asset/x'] } });
  f.compute();
  const code = 'def f(x):\n    return x ^ 2\nresult = f(3)';
  f.set('quick-draft', code);
  f.timers.advance(300);
  assert.equal(f.calls('POST', '/api/compute/inspect').length, 0);
  f.act('compute-eval');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/eval')[0].body, { code, inputs: {}, timeout_s: 20, save_plots: true });
  assert.equal(f.role('result').querySelectorAll('img').length, 1);
  f.act('compute-zoom-plot');
  assert.equal(f.panel.querySelector('.ex-imgov img').src, path);
});

test('matrix prints exact and numeric fields and submits only rectangular matrices', async (t) => {
  const f = fixture(t, { 'POST /api/compute/matrix': { ...emptyResult, kind: 'matrix', agreement: 'agreed',
    runs: [{ engine: 'sympy', ok: true, details: { shape: [2, 2], rank: 1, det: '0', trace: '5', eigenvalues: { 0: 1, 5: 1 } } },
      { engine: 'scipy', ok: true, details: { condition_number: 'infinity', pinv: [[0.04, 0.08], [0.08, 0.16]] } }] } });
  f.compute();
  f.mode('matrix');
  f.set('matrix-text', '1; 2 3');
  f.act('compute-matrix-run');
  assert.equal(f.calls('POST', '/api/compute/matrix').length, 0);
  f.set('matrix-text', '[[1,2],[2,4]]');
  f.act('compute-matrix-run');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/matrix')[0].body, { matrix: [[1, 2], [2, 4]] });
  for (const field of ['SymPy', 'SciPy', '形状', '秩', '行列式', '迹', '特征值', '条件数', '伪逆', '0.16']) assert.ok(f.role('result').textContent.includes(field), field);
});

test('Sage run preserves preparse and Lean compile/goal send distinct exact bodies', async (t) => {
  const f = fixture(t, {
    'POST /api/compute/sage': { ...emptyResult, kind: 'sage', agreement: 'single_engine', latex: '4', receipt_id: 'r-sage', runs: [{ engine: 'sage', ok: true, stdout: 'sage stdout' }] },
    'POST /api/compute/lean/verify': { verified: false, status: 'custom_axioms', version: '4.14', elapsed_ms: 42,
      axioms: ['foo'], custom_axioms: ['foo'], sorry_count: 1, diagnostics: 'compile diagnostic', receipt_id: 'r-lean' },
    'POST /api/compute/lean/goal': { ok: true, goals: ['n : Nat\n⊢ n = n'], term_goal: 'n = n', diagnostics: [{ severity: 2, message: 'LSP diagnostic' }] },
  });
  f.compute();
  f.mode('cas');
  f.set('sage-code', '2^2');
  assert.equal(f.role('sage-preparse').checked, true);
  f.act('compute-sage-run');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/sage')[0].body, { code: '2^2', preparse: true, inputs: {} });
  assert.match(f.role('sage-output').textContent, /sage stdout.*r-sage|r-sage.*sage stdout/);
  f.act('compute-engine-lean');
  const code = 'example (n : Nat) : n = n := by\n  rfl\n';
  const leanCode = f.set('lean-code', code);
  f.set('lean-goal-note', 'reflexivity');
  leanCode.selectionStart = code.indexOf('rfl') + 1;
  f.act('compute-lean-verify');
  f.act('compute-lean-goal');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/lean/verify')[0].body, { code, goal: 'reflexivity' });
  assert.deepEqual(f.calls('POST', '/api/compute/lean/goal')[0].body, { code, line: 1, character: 3 });
  const compiled = f.role('lean-result');
  for (const evidence of ['1 个 sorry', '自定义公理', 'compile diagnostic', 'r-lean']) assert.ok(compiled.textContent.includes(evidence));
  assert.doesNotMatch(compiled.textContent, /Lean 已证/);
  assert.match(f.role('lean-goal-result').textContent, /⊢ n = n/);
  assert.match(f.role('lean-goal-result').textContent, /LSP diagnostic/);
});

test('artifact library uses filters, invokes and registers with exact JSON, and inspects a receipt', async (t) => {
  const artifact = { id: 'example-square', title: 'Square', category: 'algebra', engine: 'python', math_spec: 'x^2', latest_verification: { passed: true } };
  const f = fixture(t, {
    'GET /api/compute/library': { ok: true, count: 1, artifacts: [artifact] },
    'GET /api/compute/library/example-square': { id: 'example-square', spec: { ...artifact, entrypoint: 'run', code: 'def run(x): return x*x' }, latest_verification: { passed: true } },
    'POST /api/compute/library/call': { ...emptyResult, kind: 'library_call', agreement: 'single_engine', normalized: '9', receipt_id: 'r-library' },
    'POST /api/compute/library/verify': { ok: false, checked: 1, results: [{ id: artifact.id, passed: false, summary: '0/1 cases passed' }] },
    'POST /api/compute/library/register': { ok: true, registered: true, artifact, verification: { passed: true, summary: '1/1 cases passed' } },
    'GET /api/compute/receipts': { ok: true, receipts: [{ receipt_id: 'r-library', kind: 'library_call' }] },
    'GET /api/compute/receipts/r-library': { ok: true, receipt: { receipt_id: 'r-library', request: { x: 3 }, result: { ...emptyResult, kind: 'library_call', agreement: 'single_engine', normalized: '9' } } },
  });
  f.compute();
  assert.equal(f.calls('GET', '/api/compute/library').length, 0);
  f.mode('library');
  await tick();
  f.set('library-search', 'square & 矩阵');
  f.set('library-category', 'algebra');
  f.set('library-engine', 'python', 'change');
  f.set('library-tag', 'core');
  f.act('compute-library-refresh');
  await tick();
  const { searchParams } = new URL(f.calls('GET', '/api/compute/library').at(-1).path, 'https://workspace.test');
  assert.deepEqual(Object.fromEntries(searchParams), { q: 'square & 矩阵', category: 'algebra', engine: 'python', tag: 'core', limit: '20' });
  const card = f.role('artifact');
  assert.match(card.textContent, /Square.*验证通过/);
  assert.ok(f.rendered.includes('$$x^2$$'));
  const details = f.role('artifact-details', card);
  details.open = true;
  details.dispatch('toggle');
  await tick();
  assert.match(details.textContent, /def run/);
  f.set('artifact-inputs', '[]');
  f.act('compute-library-call', card);
  assert.equal(f.calls('POST', '/api/compute/library/call').length, 0);
  f.set('artifact-inputs', '{"x":3}');
  f.act('compute-library-call', card);
  f.act('compute-library-verify', card);
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/library/call')[0].body, { artifact_id: artifact.id, inputs: { x: 3 } });
  assert.deepEqual(f.calls('POST', '/api/compute/library/verify')[0].body, { artifact_id: artifact.id });
  assert.match(card.textContent, /验证失败/);
  assert.match(f.role('artifact-output').textContent, /r-library/);
  const reg = f.role('registration');
  reg.open = true;
  f.set('register-artifact-id', 'square-v2');
  f.set('register-title', 'Square v2');
  const code = 'def run(x): return x*x';
  f.set('register-code', code);
  f.set('register-math-spec', 'x^2');
  f.set('register-tags', 'algebra, math');
  f.set('register-cases', '[{"inputs":{"x":3},"expected":9}]');
  f.act('compute-library-register');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/library/register')[0].body, { artifact_id: 'square-v2', title: 'Square v2',
    category: 'general', summary: '', math_spec: 'x^2', engine: 'python', entrypoint: 'run', code,
    cases: [{ inputs: { x: 3 }, expected: 9 }], lean_code: '', tags: ['algebra', 'math'], require_verified: true });
  assert.match(f.role('register-output').textContent, /制品已注册/);
  const recent = f.role('receipts');
  recent.open = true;
  recent.dispatch('toggle');
  await tick();
  assert.equal(f.calls('GET', '/api/compute/receipts')[0].path, '/api/compute/receipts?limit=20');
  f.act('compute-receipt-open');
  await tick();
  assert.equal(f.calls('GET', '/api/compute/receipts/r-library').length, 1);
  assert.match(f.role('receipt-record').textContent, /"x": 3/);
  f.act('compute-copy-receipt-detail');
  await tick();
  assert.equal(JSON.parse(f.writes.at(-1)).receipt_id, 'r-library');
});

test('compute-pane uses no HTML assignment; suspicious backend diagnostics stay text', async (t) => {
  const source = readFileSync(new URL('../explainer/compute-pane.js', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /\binnerHTML\b/);
  const untrusted = '<img src=x onerror="alert(1)">';
  const f = fixture(t, { 'POST /api/compute/verify': { ...refuted, diagnostics: [{ severity: 'error', code: 'unparsed_syntax', message: untrusted }] } });
  f.compute();
  f.set('quick-draft', 'sqrt(x^2) <= x');
  f.act('compute-verify');
  await tick();
  const result = f.role('result');
  assert.ok(result.textContent.includes(untrusted));
  assert.equal(result.querySelector('img'), null);
  assert.equal(findAll(result, (node) => node.innerHTMLWrites > 0).length, 0);
});
