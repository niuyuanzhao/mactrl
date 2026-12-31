import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { composeComputeMessage, cursorLineCol, formatExplainHandoff, insertMathIntoDraft, parseMatrixText, parseMixedMathSpans, parseQuickDraft } from '../explainer/compute-pane.js';
import { compileSafeMathFn, renderGraphCanvas } from '../explainer/graph-canvas.js';
import { describeRequest, renderComputePod, tryParseComputeToolResult } from '../explainer/compute-pods.js';
import { createExplainerController } from '../explainer/panel.js';
import { createDomKit } from '../explainer/dom.js';
import { createTranscriptRenderer } from '../explainer/transcript.js';
import { computeRoutes, explainRoutes } from '../explainer/wire.js';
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

function fixture(t, routes = {}, width = 390, options = {}) {
  const doc = createFakeDocument();
  const panel = doc.createElement('section');
  panel.clientWidth = width;
  doc.body.appendChild(panel);
  const timers = createFakeTimers();
  const writes = [];
  const rendered = [], mathRendered = [], watch = [];
  const win = { ...timers, requestAnimationFrame: (fn) => timers.setTimeout(fn, 16), cancelAnimationFrame: timers.clearTimeout,
    matchMedia: () => ({ matches: width <= 820 }),
    navigator: { clipboard: { async writeText(value) { writes.push(value); } } },
    katex: { render(tex, element, options) { mathRendered.push({ tex, ...options });
      const math = doc.createElement('span'); math.className = 'katex'; math.textContent = tex; element.appendChild(math); } },
    ...options };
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
    watchFactory(path) { const source = createFakeEventSource(path); watch.push(source); return source; } });
  explainer.view.elements.computePane.clientWidth = width;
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
  return { ...net, doc, panel, timers, writes, rendered, mathRendered, explainer, find, act, role, set, watch,
    compute() { act('explainer-tab-compute'); } };
}

const emptyResult = { ok: true, normalized: '', latex: '', assumptions: [], diagnostics: [], counterexamples: [], runs: [], artifacts: [] };
const branch = { severity: 'warning', code: 'branch_cut_assumption', message: 'Square root is the principal branch.', suggestion: 'Specify a positive real input.' };
const refuted = { ...emptyResult, kind: 'inequality', agreement: 'refuted', normalized: 'Abs(x) <= x', latex: '|x| \\le x',
  diagnostics: [branch], assumptions: [{ name: 'x', domain: 'unknown', inferred: true }], receipt_id: 'r-branch-021',
  counterexamples: [{ assignment: { x: -2 }, lhs_value: 2, rhs_value: -2, residual: 4, domain_note: 'real sample' }],
  runs: [{ engine: 'sympy', engine_version: '1.14', ok: true, elapsed_ms: 0, result: 'counterexample', stdout: 'done' }] };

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

test('safe grapher parses operator precedence, right-associative powers, constants and whitelisted functions', () => {
  const cases = [['2+3*x', 2, 8], ['-2^2 + 2^-2 + 2^3^2', 0, 508.25], ['(x+1)**2 / .5', 2, 18],
    ['abs(-4)+sqrt(x)+sin(pi/2)+cos(2*pi)+tan(0)', 9, 9],
    ['asin(1)+acos(0)+atan(1)', 0, Math.PI * 1.25], ['sinh(0)+cosh(0)+tanh(0)', 0, 1],
    ['exp(0)+ln(e)+log(e)+floor(2.8)+ceil(-.8)+sign(-9)+2e-2', 0, 4.02]];
  for (const [expr, x, expected] of cases) assert.ok(Math.abs(compileSafeMathFn(expr)(x) - expected) < 1e-10, expr);
  assert.ok(Number.isNaN(compileSafeMathFn('sqrt(x)')(-1)));
  for (const expr of ['', 'y', 'constructor', 'Infinity', 'x.constructor', 'sin[x]', 'x = 1', '1; alert(1)', 'Math.sin(x)',
    'globalThis', 'x=>x', 'x/*comment*/', 'x,1', '`x`', 'sin(x,1)', 'x+x)', '1e1000', 'x'.repeat(1025)]) {
    assert.throws(() => compileSafeMathFn(expr), SyntaxError, expr);
  }
});

function graphFixture({ registerCleanup, matches = false } = {}) {
  const doc = createFakeDocument(), kit = createDomKit(doc);
  const frames = new Map(), animations = new Map(), objects = [];
  let mounted, observer, id = 0, draws = 0, freed = 0;
  const board = {
    suspendUpdate() {}, unsuspendUpdate() { this.update(); },
    getBoundingBox() { return [-5, 4, 5, -4]; },
    on(_type, callback) { this.updated = callback; },
    update() { draws++; this.updated?.(); },
    stopAllAnimation() { animations.clear(); },
    create(type, parents, style) {
      objects.push({ type, parents, style });
      if (type === 'point') return { moveAlong(frame) { animations.set(this, frame); } };
      if (type === 'view3d') return this;
      if (type !== 'htmlslider') return {};
      const row = kit.el('div'), form = kit.el('form'), range = kit.el('input'), value = kit.el('input'), label = kit.el('span');
      const numericInput = (element, type) => {
        element.type = type;
        Object.defineProperty(element, 'valueAsNumber', {
          get() { return this.value === '' ? NaN : Number(this.value); }, set(v) { this.value = String(v); },
        });
        return element;
      };
      Object.assign(numericInput(range, 'range'), { min: parents[1][0], max: parents[1][2], value: String(parents[1][1]), step: style.step });
      numericInput(value, 'text');
      form.append(range, label, value); row.appendChild(form);
      return { rendNode: row, rendNodeForm: form, rendNodeRange: range, rendNodeOut: value, rendNodeLabel: label };
    },
  };
  const win = {
    JXG: { JSXGraph: { initBoard: (_el, options) => { mounted = options; return board; }, freeBoard: () => freed++ } },
    matchMedia: () => ({ matches }),
    requestAnimationFrame: (fn) => { frames.set(++id, fn); return id; },
    cancelAnimationFrame: (frameId) => frames.delete(frameId),
    MutationObserver: class {
      constructor(callback) { observer = callback; }
      observe() {}
      disconnect() { observer = null; }
    },
  };
  async function mount(graph, fenced = false) {
    let host;
    if (fenced) {
      const transcript = createTranscriptRenderer({ kit, md: { render: (el, text) => { el.textContent = text; } },
        compute: { window: win, registerCleanup } });
      const [pod] = transcript.renderBlock({ type: 'text', text: '```compute-graph\n' + JSON.stringify(graph) + '\n```' });
      doc.body.appendChild(pod);
      host = pod.querySelector('[data-role="compute-graph"]');
    } else {
      host = renderGraphCanvas({ kit, graph, window: win, registerCleanup });
      if (host) doc.body.appendChild(host);
    }
    await Promise.resolve();
    return host;
  }
  return { doc, board, objects, frames, animations, mount, mounted: () => mounted, draws: () => draws, freed: () => freed,
    notifyMutation: () => observer?.(), flushFrame() { for (const [key, frame] of frames) { frames.delete(key); frame(); } } };
}

const graphRows = (host) => host.querySelectorAll('.cp-graph-param');
const graphParam = (name, fields) => ({ name, min: 0, max: 4, value: 1, step: 0.1, ...fields });

test('legacy graph forwards bounds, curve values, shade and witness to the library without parameter controls', async () => {
  const f = graphFixture();
  const host = await f.mount({ ...sampleGraph, shadeFromX: 0 }, true);
  assert.deepEqual(f.mounted().boundingBox, [-4, 4, 4, -3]);
  assert.equal(f.mounted().showNavigation, false);
  assert.equal(graphRows(host).length, 0);
  const curves = f.objects.filter(({ type }) => type === 'curve');
  assert.deepEqual(curves.map(({ parents }) => parents[1](-2)), [2, -2]);
  assert.deepEqual(curves.map(({ style }) => style.strokeColor), ['#20b568', '#648bef']);
  assert.ok(f.objects.some(({ type, parents }) => type === 'polygon' && parents[0][0]() === 0));
  assert.deepEqual(f.objects.filter(({ type }) => type === 'point').map(({ parents }) => parents), [[-2, 2], [-2, -2]]);
});

test('fenced plot drops invalid parameters and shares one frame and updated samples across native controls', async () => {
  const f = graphFixture();
  const host = await f.mount({ curves: [{ expr: 'sin(a*pi/2)*x+b' }, { expr: 'x+unknown' }], params: [
    null, graphParam('x'), graphParam('tan'), graphParam('pi'), graphParam('e'), graphParam('img.src'),
    graphParam('bad', { max: -4 }), graphParam('badObject', { max: { valueOf: 0, toString: 0 } }),
    graphParam('unknown', { value: '1' }), graphParam('zero', { step: 0 }),
    graphParam('a'), graphParam('a', { value: 2 }), graphParam('b'), ...['c', 'd', 'e1', 'f', 'extra'].map((name) => graphParam(name)),
  ] }, true);
  const rows = graphRows(host);
  assert.deepEqual(rows.map((row) => row.querySelector('span').textContent), ['a', 'b', 'c', 'd', 'e1', 'f']);
  const curves = f.objects.filter(({ type }) => type === 'curve');
  assert.equal(curves.length, 1);
  const fn = curves[0].parents[1];
  assert.equal(fn(5), 6);
  const details = host.querySelector('.cp-graph-coordinates');
  details.open = true;
  details.dispatch('toggle');
  const [a, b] = rows.map((row) => row.querySelector('input'));
  a.value = '3'; b.value = '2';
  for (const input of [a, b]) input.parentNode.dispatch('input', { target: input });
  assert.equal(f.frames.size, 1);
  assert.equal(f.draws(), 1);
  f.flushFrame();
  assert.equal(f.draws(), 2);
  assert.equal(fn(5), -3);
  assert.deepEqual(details.querySelectorAll('td').map((cell) => cell.textContent), ['-5', '7', '0', '2', '5', '-3']);
  const direct = rows[1].querySelectorAll('input')[1];
  direct.value = '4'; direct.dispatch('blur'); f.flushFrame();
  assert.equal(fn(5), -1);
});

test('implicit, parametric, vector and surface elements receive safe numeric callbacks', async () => {
  const f = graphFixture();
  await f.mount({ curves: [{ type: 'implicit', expr: 'x^2+y^2-4' }, { type: 'parametric', x: 'cos(t)', y: 'sin(t)' },
    { type: 'vector', dx: '-y', dy: 'x' }, { type: 'implicit', expr: 'y.constructor' }] });
  const [implicit, parametric, vector] = f.objects;
  assert.deepEqual(f.objects.map(({ type }) => type), ['implicitcurve', 'curve', 'vectorfield']);
  assert.equal(implicit.parents[0](0, 2), 0);
  assert.equal(parametric.parents[1](Math.PI / 2), 1);
  assert.deepEqual(vector.parents[0].map((fn) => fn(2, 3)), [-3, 2]);
  const s = graphFixture();
  await s.mount({ curves: [{ type: 'surface', expr: 'x*y' }], zMin: -2, zMax: 7 });
  assert.deepEqual(s.objects[0].parents[2][2], [-2, 7]);
  assert.equal(s.objects[1].parents[0](2, 3), 6);
});

test('graph playback stops when hidden, removed or cleaned up and honors reduced motion', async () => {
  const graph = { params: [graphParam('a')], curves: [{ expr: 'a*x' }] };
  for (const exit of ['hidden', 'removed', 'cleanup', 'reduce']) {
    const disposers = [];
    const f = graphFixture({ matches: exit === 'reduce', registerCleanup: (fn) => disposers.push(fn) });
    const host = await f.mount(graph), [row] = graphRows(host);
    const play = row.querySelector('button');
    play.click();
    if (exit !== 'reduce') {
      assert.equal(f.animations.size, 1);
      const [advance] = f.animations.values();
      advance(1500);
      assert.equal(row.querySelector('input').value, '3');
      advance(3000);
      assert.equal(row.querySelector('input').value, '3');
    }
    if (exit === 'hidden') { f.doc.visibilityState = 'hidden'; f.doc.dispatch('visibilitychange'); }
    if (exit === 'removed') { host.remove(); f.notifyMutation(); }
    if (exit === 'cleanup') disposers[0]();
    assert.equal(f.animations.size, 0, exit);
    assert.equal(f.frames.size, 0, exit);
    assert.equal(play.getAttribute('aria-label'), '播放 a');
    assert.equal(f.freed(), Number(['removed', 'cleanup'].includes(exit)));
  }
});

test('hybrid question preserves LaTeX/prose, keeps /compact native and accepts either field', () => {
  assert.equal(composeComputeMessage('  ', ' 请画图 '), '请画图');
  assert.equal(composeComputeMessage('', ''), '');
  assert.equal(composeComputeMessage('x', '/compact'), '/compact');
  assert.equal(composeComputeMessage(String.raw`\frac12`, '用 SymPy'), '$$\n\\frac12\n$$\n\n用 SymPy');
  assert.match(composeComputeMessage('x^2'), /\$\$\nx\^2\n\$\$.*请计算/s);
});

const emit = (src, type, data) => src.emit('message', { data: JSON.stringify({ type, ...data }) });
const sampleGraph = { xMin: -4, xMax: 4, yMin: -3, yMax: 4, curves: [
  { label: '|x|', short: 'f', expr: 'abs(x)', color: '#20b568' }, { label: 'x', short: 'g', expr: 'x', color: '#648bef', dash: [6, 4] },
], witness: { x: -2, y1: 2, y2: -2 } };

test('main and compute controllers isolate named/unnamed SSE events while sharing config and transport resync', async (t) => {
  const { api, calls } = recordingApi();
  const transport = [];
  const watchFactory = (path) => { const src = createFakeEventSource(path); transport.push(src); return src; };
  const timers = createFakeTimers();
  const main = createExplainerController({ api, watchFactory, timers });
  const compute = createExplainerController({ api, watchFactory, timers, eid: 'compute' });
  t.after(() => { main.close(); compute.close(); });
  await Promise.all([main.refresh(), compute.refresh()]);
  assert.deepEqual(calls('GET', '/api/explain/session').map((call) => new URLSearchParams(call.path.split('?')[1]).get('eid')).sort(), ['compute', 'main']);
  for (const source of transport) {
    source.emit('open');
    emit(source, 'explain_update', { new_event: { id: 'm' } });
    emit(source, 'explain_update', { eid: 'compute', new_event: { id: 'c' } });
    emit(source, 'explain_runtime_status', { eid: 'main', status: { busy: true, phase_label: 'main-phase' } });
    emit(source, 'explain_runtime_status', { eid: 'compute', status: { busy: true, phase_label: 'compute-phase' } });
    source.emit('explain_live_delta', { data: JSON.stringify({ eid: 'compute', blocks: [{ text: 'compute-delta' }] }) });
    emit(source, 'explain_live_delta', { blocks: [{ text: 'main-delta' }] });
    emit(source, 'explain_context_warning', { eid: 'compute', message: 'compute-warning' });
    emit(source, 'explain_context_warning', { message: 'main-warning' });
    emit(source, 'explain_job', { eid: 'compute', job_id: 'cj', status: 'running' });
    emit(source, 'explain_job', { eid: 'main', job_id: 'mj', status: 'running' });
    emit(source, 'explain_progress', { eid: 'compute', job_id: 'cj', workers: [{ label: 'compute-worker' }] });
    emit(source, 'explain_progress', { eid: 'main', job_id: 'mj', workers: [{ label: 'main-worker' }] });
    emit(source, 'explain_context', { eid: 'compute', context_turn_id: 'c', event_ids: ['c'], excluded: true });
    emit(source, 'explain_config', { eid: 'compute', main_effort: 'xhigh' });
  }
  for (const [ctrl, label, ev] of [[main, 'main', 'm'], [compute, 'compute', 'c']]) {
    const s = ctrl.state;
    assert.deepEqual(s.events.map((item) => item.id), [ev]);
    assert.equal(s.events[0].context_excluded, ev === 'c' ? true : undefined);
    assert.equal(s.runtime.phase_label, `${label}-phase`);
    assert.equal(s.liveBlocks[0].text, `${label}-delta`);
    assert.equal(s.contextWarning, `${label}-warning`);
    assert.deepEqual(s.workers.map((item) => item.label), [`${label}-worker`]);
    assert.deepEqual(s.jobs.map((item) => item.eid), [label]);
    assert.equal(s.config.main_effort, 'xhigh');
  }
  for (const source of transport) {
    emit(source, 'explain_event_deleted', { eid: 'compute' });
    emit(source, 'explain_compact', { eid: 'compute' });
    emit(source, 'explain_stream_refresh', { eid: 'compute', reason: 'watch_sync' });
  }
  await tick();
  const sessionEids = () => calls('GET', '/api/explain/session').map((call) => new URLSearchParams(call.path.split('?')[1]).get('eid'));
  assert.deepEqual(sessionEids(), ['main', 'compute', 'compute', 'compute', 'compute']);
  for (const source of transport) emit(source, 'explain_stream_refresh', { reason: 'watch_sync' });
  await tick();
  assert.deepEqual(sessionEids().slice(-2), ['main', 'compute']);
});

test('Compute mounts lazily between Explain and Knowledge, offers only header artifact toggle and keeps both drafts', async (t) => {
  const f = fixture(t, { 'GET /api/kb/notes': { notes: [] } });
  await f.explainer.setVisible(true);
  const { view, controller, scroller } = f.explainer;
  const { header, promptInput, stream } = view.elements;
  assert.deepEqual(header.children.filter((node) => node.dataset.action?.startsWith('explainer-tab-')).map((node) => node.textContent), ['讲解', '计算', '知识库']);
  assert.equal(view.computeController, null);
  assert.equal(view.elements.libraryBtn.hidden, true);
  assert.equal(f.calls('GET', '/api/compute/status').length, 1, 'chat dock reads compute state');
  assert.equal(f.watch.length, 2);
  const route = f.find('action', 'route-menu');
  const peer = f.find('action', 'peer-inquiry');
  assert.equal(route.parentNode, header);
  controller.setDraft('unfinished Explain');
  stream.scrollHeight = 900;
  stream.scrollTop = 152;
  stream.dispatch('wheel', { deltaY: -60 });
  assert.equal(scroller.state.mode, 'reading');
  f.compute();
  await tick();
  assert.equal(view.tab, 'compute');
  assert.equal(view.computeController.state.eid, 'compute');
  assert.equal(f.watch.filter(({ url }) => url.startsWith('/api/explain/watch')).length, 1, 'the two conversations share one Explain watch');
  assert.equal(f.watch.filter(({ url }) => url === '/api/compute/watch').length, 1);
  assert.equal(f.calls('GET', '/api/explain/session').filter((call) => call.path.includes('eid=compute')).length, 1);
  assert.equal(route.hidden, false);
  assert.equal(peer.hidden, true);
  assert.equal(view.elements.libraryBtn.hidden, false);
  assert.equal(view.elements.libraryBtn.querySelector('.cp-engine-dot').getAttribute('data-health'), 'warn');
  assert.match(view.elements.libraryBtn.title, /SymPy 1\.14.*SageMath.*Lean 4.*FriCAS/);
  assert.equal(f.panel.querySelector('[data-action^="compute-mode-"]'), null);
  assert.equal(f.panel.querySelector('[data-action="compute-quick-plot"]'), null);
  assert.equal(f.role('instant-strip').hidden, true);
  assert.equal(f.role('math-fallback').tagName, 'INPUT');
  f.set('math-fallback', 'x^2');
  f.set('nl-input', 'unfinished Compute');
  f.act('explainer-tab-kb');
  assert.equal(route.hidden, true);
  assert.equal(view.elements.libraryBtn.hidden, true);
  assert.ok(f.find('role', 'kb-browser'));
  stream.scrollTop = 0;
  f.act('explainer-tab-chat');
  f.timers.advance(32);
  assert.equal(promptInput.value, 'unfinished Explain');
  assert.equal(stream.scrollTop, 152);
  f.compute();
  assert.equal(f.role('math-fallback').value, 'x^2');
  assert.equal(f.role('nl-input').value, 'unfinished Compute');
  assert.equal(f.watch.length, 2);
});

test('async compute shows live health and output in both docks, cancels, and ignores a stale wait reply', async (t) => {
  let finishWait;
  const job = { job_id: 'cjob_test', running: true, job_status: 'running', engine: 'python', operation: 'quick_compute',
    phase: 'evaluate', elapsed_ms: 1200, cancellable: true, output_tail: 'starting', updated_at: 1 };
  const canceled = { ...job, job_status: 'canceled', running: false, phase: 'canceled', cancellable: false, updated_at: 3 };
  const f = fixture(t, {
    'POST /api/compute/quick': () => jsonResponse(job, 202),
    'POST /api/compute/jobs/cjob_test/wait': () => new Promise((resolve) => { finishWait = resolve; }),
    'POST /api/compute/jobs/cjob_test/cancel': { ok: true, job: canceled },
  });
  await f.explainer.setVisible(true);
  f.compute();
  f.set('math-fallback', '2+2');
  f.act('compute-fast-eval');
  await tick();
  const tape = f.role('tape'), cell = tape.querySelector('[data-job-id="cjob_test"]');
  assert.ok(cell);
  assert.match(cell.textContent, /evaluate.*1 s/s);
  assert.deepEqual(f.calls('POST', '/api/compute/jobs/cjob_test/wait')[0].body, { wait_s: 20, tail_chars: 4000 });
  const feed = f.watch.find(({ url }) => url === '/api/compute/watch');
  const health = { alive: true, pid: 93, cpu_pct: 90, rss_mb: 31, elapsed_ms: 60_000, quiet_ms: 60_000, stall_signal: 'high_cpu_no_output' };
  const live = { ...job, health, elapsed_ms: 60_000, output_tail: '<b>progress</b>', updated_at: 2 };
  const docs = f.explainer.view.elements;
  const fold = cell.querySelector('details');
  fold.open = true;
  feed.emit('compute_job', { data: JSON.stringify({ job: live, ok: true }) });
  feed.emit('compute_engine', { data: JSON.stringify({ engine: 'python', runtime: { state: 'busy', active_job_id: job.job_id, phase: job.phase, queue_depth: 1, ...health } }) });
  assert.equal(tape.querySelector('[data-job-id="cjob_test"]'), cell);
  assert.equal(fold.open, true);
  assert.equal(fold.querySelector('pre').textContent, '<b>progress</b>');
  assert.equal(fold.querySelector('b'), null);
  assert.match(f.role('engines').textContent, /PID 93.*CPU 90%.*高 CPU 无输出/s);
  const chatTray = docs.statusDock.querySelector('[data-action="compute-job-tray"]');
  const computeTray = f.role('status-dock').querySelector('[data-action="compute-job-tray"]');
  assert.equal(chatTray.textContent, '1 个后台计算');
  assert.equal(computeTray.textContent, '1 个后台计算');
  chatTray.click(); computeTray.click();
  assert.match(docs.statusDock.querySelector('.ex-status-drawer.open').textContent, /RSS 31 MB/);
  const halt = f.role('status-dock').querySelector('[data-action="compute-job-cancel"]');
  assert.equal(halt.textContent, '停止');
  halt.click();
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/jobs/cjob_test/cancel')[0].body, { reason: '用户在工作台停止任务' });
  finishWait(jsonResponse({ ok: true, job: live }));
  await tick();
  assert.match(tape.textContent, /已取消/);
  assert.equal(chatTray.textContent, '后台计算');
  assert.equal(f.calls('POST', '/api/compute/jobs/cjob_test/wait').length, 1);
});

test('Explainer Lean compilation polls until verified, then replaces the live row', async (t) => {
  let finish;
  const code = 'example : 1 = 1 := rfl';
  const job = { job_id: 'lean_test', job_status: 'running', engine: 'lean4', operation: 'lean_verify', elapsed_ms: 250, phase: 'compile' };
  const f = fixture(t, {
    'GET /api/explain/session': { events: [{ id: 'a', role: 'assistant', text: '```lean\n' + code + '\n```' }], total: 1 },
    'POST /api/compute/lean/verify': () => jsonResponse(job, 202),
    'POST /api/compute/jobs/lean_test/wait': () => new Promise((resolve) => { finish = resolve; }),
  });
  await f.explainer.setVisible(true);
  f.act('lean-verify');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/lean/verify')[0].body, { code, wait_s: 12 });
  const stream = f.explainer.view.elements.stream;
  const row = stream.querySelector('[data-job-id="lean_test"]');
  assert.match(row.textContent, /compile.*2\d\d ms/s);
  assert.equal(row.querySelector('[data-action="compute-job-cancel"]').textContent, '取消');
  finish(jsonResponse({ job: { ...job, job_status: 'completed', result: { status: 'verified', verified: true, elapsed_ms: 400 } } }));
  await tick();
  assert.match(stream.textContent, /Lean 4：通过/);
  assert.equal(stream.querySelector('[data-job-id="lean_test"]'), null);
});

test('subagent tray shows per-agent telemetry and stops only the selected task in both layouts', async (t) => {
  const f = fixture(t, { [`POST ${explainRoutes.stopTask}`]: { ok: true } });
  await f.explainer.setVisible(true);
  f.compute();
  const feed = f.watch.find(({ url }) => url.startsWith('/api/explain/watch'));
  for (const [eid, dock] of [['main', f.explainer.view.elements.statusDock], ['compute', f.role('status-dock')]]) {
    emit(feed, 'explain_runtime_status', { eid, status: { busy: true, activities: [{ kind: 'subagent', task_id: `${eid}-task`,
      label: 'Reviewer', detail: 'checking tests', last_tool: 'Read', output_tail: 'last output', status: 'running', elapsed_s: 8 }] } });
    const tray = dock.querySelector('[data-action="subagent-tray"]');
    assert.equal(tray.textContent, '1 个子 Agent');
    tray.click();
    const drawer = dock.querySelector('.ex-status-drawer.open');
    assert.match(drawer.textContent, /Reviewer.*checking tests.*Read.*8s.*last output/s);
    drawer.querySelector('[data-action="stop-subagent"]').click();
  }
  await tick();
  assert.deepEqual(f.calls('POST', explainRoutes.stopTask).map(({ body }) => body), [
    { eid: 'main', task_id: 'main-task' }, { eid: 'compute', task_id: 'compute-task' },
  ]);
});

test('compute MCP job results render a running job or final result instead of an empty pod', () => {
  const kit = createDomKit(createFakeDocument());
  const active = { job_id: 'cjob', job_status: 'running', engine: 'python', phase: 'work', output_tail: 'partial' };
  const first = tryParseComputeToolResult('mcp__compute__compute_eval', { text: JSON.stringify(active) });
  assert.match(renderComputePod({ kit, result: first }).textContent, /运行中.*work.*partial/s);
  const final = tryParseComputeToolResult('mcp__compute__compute_job_wait', { job: { ...active, job_status: 'completed',
    operation: 'compute_eval', result: { ok: true, kind: 'eval', normalized: '42' } } });
  assert.match(renderComputePod({ kit, result: final }).textContent, /42/);
});

test('compute routes expose Julia and Octave script endpoints', () => {
  assert.equal(computeRoutes.julia, '/api/compute/julia');
  assert.equal(computeRoutes.octave, '/api/compute/octave');
});

test('engine health remains green and hides Julia and Octave when the backend omits them', async (t) => {
  const f = fixture(t, { 'GET /api/compute/status': { ok: true, python: { available: true, sympy: '1.14' },
    sage: { available: true }, lean: { available: true } } });
  f.compute();
  await tick();
  const { libraryBtn } = f.explainer.view.elements;
  assert.equal(libraryBtn.querySelector('.cp-engine-dot').getAttribute('data-health'), 'good');
  assert.equal(libraryBtn.title, 'SymPy 1.14：可用 · SageMath：可用 · Lean 4：可用');
});

test('engine health reports Julia and Octave readiness, including incomplete Julia setup', async (t) => {
  const status = { ok: true, python: { available: true }, sage: { available: true }, lean: { available: true } };
  const f = fixture(t, { 'GET /api/compute/status': () => jsonResponse(status) });
  const julia = { available: true, provisioned: true, binary: '/opt/bin/julia', version: '1.12' };
  const octave = { available: true, version: '10.1' };
  const cases = [
    [julia, octave, 'good', /Julia 1\.12：可用 · Octave 10\.1：可用/],
    [{ available: false, provisioned: false, binary: null }, octave, 'warn', /Julia：不可用 · Octave 10\.1：可用/],
    [{ ...julia, available: false, provisioned: false }, octave, 'warn', /Julia 1\.12：运行环境未配置 · Octave 10\.1：可用/],
    [{ ...julia, provisioned: false }, octave, 'warn', /Julia 1\.12：运行环境未配置 · Octave 10\.1：可用/],
    [julia, { available: false }, 'warn', /Julia 1\.12：可用 · Octave：不可用/],
  ];
  for (const [juliaStatus, octaveStatus, tone, title] of cases) {
    Object.assign(status, { julia: juliaStatus, octave: octaveStatus });
    f.compute();
    await tick();
    const { libraryBtn } = f.explainer.view.elements;
    assert.equal(libraryBtn.querySelector('.cp-engine-dot').getAttribute('data-health'), tone);
    assert.match(libraryBtn.title, title);
    f.act('explainer-tab-chat');
  }
});

test('detached Explainer uses the same lazy Compute tab and keeps the dock control', async (t) => {
  const doc = createFakeDocument();
  const panel = doc.register('explainer-panel', 'section', { clientWidth: 390 });
  const { api, calls } = recordingApi({ 'GET /api/compute/status': { ok: true } });
  const win = { ...createFakeTimers(), location: { search: '?win=explain' } };
  const watches = [];
  const shell = await createDetachedExplainerShell({ document: doc, window: win, api, capabilities: { bundles: ['explainer'] },
    watchFactory: (path) => { const src = createFakeEventSource(path); watches.push(src); return src; }, loadRenderers: false });
  t.after(() => shell.dispose());
  assert.equal(doc.body.classList.contains('win-explain'), true);
  assert.ok(panel.querySelector('#exdock'));
  panel.querySelector('[data-action="explainer-tab-compute"]').click();
  await tick();
  assert.equal(shell.explainer.view.tab, 'compute');
  assert.equal(calls('GET', '/api/compute/status').length, 1);
  assert.equal(panel.querySelector('#exdock').hidden, false);
  assert.equal(watches.length, 2);
  await shell.retireWindow();
  assert.equal(watches[0].closed, true);
  assert.equal(shell.explainer.view.computeController.state.watchStatus, 'idle');
});

test('debounced preview ignores stale results; quick verify renders a graph/witness, repairs domain and hands off only a draft', async (t) => {
  let release;
  const f = fixture(t, {
    'POST /api/compute/inspect': ({ body }) => body.expr === 'first' ? new Promise((resolve) => { release = resolve; })
      : jsonResponse({ ok: true, preview_kind: 'claim', diagnostics: [branch] }),
    'POST /api/compute/quick': ({ body }) => jsonResponse(body.assumptions.length
      ? { ...refuted, agreement: 'agreed', counterexamples: [], assumptions: body.assumptions, graph: sampleGraph }
      : { ...refuted, graph: sampleGraph, artifact_urls: ['/api/compute/output/ok.png', 'https://test.invalid/evil.png', '/api/compute/output/../evil.png'] }),
  });
  f.compute();
  f.set('math-fallback', 'first');
  f.timers.advance(299);
  assert.equal(f.calls('POST', '/api/compute/inspect').length, 0);
  f.timers.advance(1);
  await tick();
  assert.equal(typeof release, 'function');
  const tex = String.raw`\sqrt{x^2} \le x`;
  f.set('math-fallback', tex);
  f.timers.advance(300);
  await tick();
  release(jsonResponse({ ok: true, preview_value: 'late reply' }));
  await tick();
  assert.equal(f.role('instant-strip').hidden, false);
  assert.match(f.role('instant-strip').textContent, /principal branch/);
  assert.doesNotMatch(f.role('instant-strip').textContent, /late reply/);
  assert.deepEqual(f.calls('POST', '/api/compute/inspect').at(-1).body, { expr: tex, rhs: '', relation: '==', assumptions: [] });
  f.act('compute-fast-eval');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/quick')[0].body, { latex: tex, ascii: '', assumptions: [], wait_s: 12 });
  assert.match(f.role('tape').textContent, /In\[1\].*Out\[1\]/s);
  assert.equal(f.role('verdict').textContent, '已反驳 · 有反例');
  assert.match(f.role('counterexample').textContent, /x = -2.*左侧2.*右侧-2.*残差4/);
  assert.ok(f.role('graph').querySelector('.cp-graph-plot'));
  assert.equal(f.role('graph').querySelector('.cp-graph-params'), null);
  assert.equal(f.role('result').querySelectorAll('img').length, 1);
  f.act('compute-zoom-plot');
  assert.equal(f.panel.querySelector('.ex-imgov img').src, '/api/compute/output/ok.png');
  f.act('compute-fix-assumption');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/quick').at(-1).body.assumptions, [{ name: 'x', domain: 'positive' }]);
  assert.match(f.role('tape').textContent, /In\[2\].*Out\[2\].*多引擎一致/s);
  f.act('compute-copy-receipt');
  await tick();
  assert.deepEqual(f.writes, ['r-branch-021']);
  f.act('compute-send-explain');
  assert.equal(f.explainer.view.tab, 'chat');
  for (const piece of [tex, 'x = -2', 'r-branch-021']) assert.ok(f.explainer.view.elements.promptInput.value.includes(piece));
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
});

test('matrix quick result uses KaTeX KPIs and tiles, and keypad inserts, switches, types, clears', async (t) => {
  const inverse = String.raw`\begin{bmatrix}\frac23&-\frac13\\-\frac13&\frac23\end{bmatrix}`;
  const f = fixture(t, { 'POST /api/compute/quick': { ...emptyResult, kind: 'matrix', agreement: 'agreed',
    normalized: 'Matrix([[2, 1], [1, 2]])', matrix_summary: {
      shape: [2, 2], rank: 2, det_latex: '3', trace_latex: '4', cond: 3,
      eigvals_latex: ['3', '1'], inverse_latex: inverse,
    }, runs: [{ engine: 'sympy', ok: true, result: 'Matrix([[2, 1], [1, 2]])' }] } }, 900);
  f.compute();
  const keypad = f.role('keypad');
  assert.equal(keypad.hidden, true);
  f.act('compute-keypad-toggle');
  assert.equal(keypad.hidden, false);
  assert.equal(keypad.querySelectorAll('[data-action="compute-key"]').length, 35);
  assert.deepEqual(keypad.querySelectorAll('[data-kp]').map((n) => n.dataset.kp), ['calc', 'func', 'matrix', 'cas', 'greek', 'sym']);
  keypad.querySelector('[data-kp="matrix"]').click();
  assert.equal(keypad.querySelector('[data-kp="matrix"]').getAttribute('aria-pressed'), 'true');
  keypad.querySelector('[data-action="compute-key"]').click();
  assert.equal(f.role('math-fallback').value, String.raw`\begin{bmatrix}&\\&\end{bmatrix}`);
  keypad.querySelector('[data-cmd="clearAll"]').click();
  keypad.querySelector('[data-kp="calc"]').click();
  for (const key of ['7', '+', '2']) keypad.querySelector(`[data-ins="${key}"]`).click();
  assert.equal(f.role('math-fallback').value, '7+2');
  keypad.querySelector('[data-cmd="clearAll"]').click();
  assert.equal(f.role('instant-strip').hidden, true);
  f.set('math-fallback', String.raw`\begin{bmatrix}2&1\\1&2\end{bmatrix}`);
  f.act('compute-fast-eval');
  await tick();
  const pod = f.role('result');
  assert.match(f.role('matrix-summary').textContent, /维度2 × 2秩2行列式3迹4条件数 κ₂3/);
  assert.ok(pod.querySelectorAll('.katex').length >= 4);
  assert.ok(f.mathRendered.some((item) => item.tex === inverse && item.displayMode && item.trust === false));
  assert.doesNotMatch(pod.textContent, /Matrix\(\[|matrix_summary|"rank"/);
});

test('Claude Compute turn uses native submit, attachments/context, live tool pods and stop dock', async (t) => {
  const f = fixture(t, {
    'POST /api/explain/ask': { job: { eid: 'compute', job_id: 'job1', status: 'running', stage: 'running', cancellable: true } },
    'POST /api/explain/job/cancel': { job: { eid: 'compute', job_id: 'job1', status: 'canceled' } },
    'GET /api/explain/context-picker': { sessions: [] },
  });
  f.compute();
  await tick();
  const ctrl = f.explainer.view.computeController;
  const [src] = f.watch;
  src.emit('open');
  f.act('compute-context-picker', f.role('pane'));
  const dir = f.role('pane').querySelector('[data-role="context-dir"]');
  dir.value = 'examples';
  f.act('context-add-dir', f.role('pane'));
  ctrl.addTextFile({ name: 'matrix.txt', text: '2 1; 1 2' });
  const latex = String.raw`\sqrt{x^2}=x`, prose = '这个式子什么时候成立？';
  f.set('math-fallback', latex);
  const nl = f.set('nl-input', prose);
  nl.dispatch('keydown', { key: 'Enter', isComposing: true });
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
  nl.dispatch('keydown', { key: 'Enter' });
  await tick();
  const body = f.calls('POST', '/api/explain/ask')[0].body;
  assert.equal(body.eid, 'compute');
  assert.equal(body.question, composeComputeMessage(latex, prose));
  assert.match(body.selected_text, /matrix.txt/);
  assert.deepEqual(body.context_refs, [{ kind: 'dir', rel_path: 'examples', label: 'examples' }]);
  assert.equal(f.role('status-dock').hidden, false);
  const eid = 'compute', turnId = 'tx';
  emit(src, 'explain_update', { eid, new_event: { id: 'tx:u', turn_id: turnId, role: 'user', text: body.question, ts: 1 } });
  const toolBlocks = [{ type: 'tool_use', id: 'tool1', name: 'mcp__compute__compute_verify', input: { lhs: 'sqrt(x^2)', rhs: 'x' } },
    { type: 'tool_result', tool_use_id: 'tool1', text: JSON.stringify({ ...refuted, graph: sampleGraph }) }];
  emit(src, 'explain_runtime_status', { eid, status: { busy: true, phase_label: '调用工具', elapsed_s: 8, active_turn_id: turnId,
    activities: [{ label: 'compute_verify', status: 'running' }], live_blocks: toolBlocks } });
  f.timers.advance(16);
  assert.match(f.role('status-dock').textContent, /调用工具.*compute_verify.*8s.*停止/);
  assert.ok(f.role('graph'));
  assert.match(f.role('tape').textContent, /In\[1\].*Out\[1\].*已反驳/s);
  assert.doesNotMatch(f.role('tape').textContent, /"counterexamples"/);
  f.act('compute-stop');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/explain/job/cancel')[0].body, { job_id: 'job1' });
  emit(src, 'explain_runtime_status', { eid, status: { busy: false } });
  assert.equal(f.role('status-dock').hidden, true);
  emit(src, 'explain_update', { eid, new_event: { id: 'tx:a', turn_id: turnId, role: 'assistant', ts: 2,
    blocks: [{ type: 'text', text: '前言\n```compute-graph\n' + JSON.stringify(sampleGraph) + '\n```\n结论' }] } });
  assert.equal(f.role('tape').querySelectorAll('[data-role="compute-graph"]').length, 1);
  assert.match(f.role('tape').textContent, /前言.*结论/s);
  assert.doesNotMatch(f.role('tape').textContent, /"xMin"/);
});

test('native tool results handle inline, separate and structured results for all supported tools', () => {
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const renderer = createTranscriptRenderer({ kit, md: { render: (el, text) => { el.textContent = text; } } });
  for (const tool of ['compute_verify', 'compute_matrix', 'compute_eval', 'compute_sage', 'compute_julia', 'compute_octave', 'lean_verify', 'lean_goal', 'library_call']) {
    const name = `mcp__compute__${tool}`;
    assert.ok(tryParseComputeToolResult(name, { structuredContent: { ok: true } }));
    const nodes = renderer.renderBlock({ type: 'tool_use', name, result: { content: [{ type: 'text', text: JSON.stringify({ ok: true, normalized: '12' }) }] } });
    assert.equal(nodes[1].getAttribute('data-role'), 'compute-result');
  }
  assert.equal(tryParseComputeToolResult('Bash', { text: '{"ok": true}' }), null);
  assert.equal(tryParseComputeToolResult('mcp__compute__compute_matrix', { text: 'not JSON' }), null);
  const lean = renderer.renderBlock({ type: 'tool_use', name: 'mcp__compute__lean_verify', result: { text: JSON.stringify({
    ok: false, verified: true, custom_axioms: ['not_valid'], sorry_count: 1 }) } });
  assert.match(lean[1].textContent, /Lean 未核实.*1 个 sorry.*not_valid/);
});

test('Julia optimization cards distinguish optimal, local, infeasible and unfinished solves', () => {
  const kit = createDomKit(createFakeDocument());
  const fields = (solver, termination_status, objective_value, relative_gap, primal_status = null) =>
    ({ solver, termination_status, objective_value, relative_gap, primal_status });
  const optimization = [fields('HiGHS', 'OPTIMAL', 0, 0), fields('Ipopt', 'LOCALLY_SOLVED', 1.25, null),
    fields('HiGHS', 'INFEASIBLE', null, null, 'NO_SOLUTION'), fields('SCIP', 'TIME_LIMIT', 100, 0.05, 'FEASIBLE_POINT')];
  const renderer = createTranscriptRenderer({ kit, md: { render: (el, text) => { el.textContent = text; } } });
  const nodes = renderer.renderBlock({ type: 'tool_use', name: 'mcp__compute__compute_julia', input: { code: 'using JuMP' },
    result: { text: JSON.stringify({ ok: true, agreement: 'single_engine', receipt_id: 'r-julia',
      runs: [{ engine: 'julia', engine_version: '1.12', ok: true, details: { optimization } }] }) } });
  const pod = nodes[1], table = pod.querySelector('[data-role="compute-optimization"]');
  assert.equal(table.tagName, 'TABLE');
  assert.equal(table.getAttribute('aria-label'), '优化结果');
  assert.equal(table.style.width, '100%');
  assert.equal(table.style.tableLayout, 'fixed');
  assert.ok(table.classList.contains('cp-pod-text'), 'reuse the result card’s overflow wrapping');
  assert.deepEqual([...table.querySelectorAll('th')].map((cell) => cell.textContent), ['求解器', '终止状态', '目标值', '相对间隙']);
  assert.deepEqual([...table.querySelector('tbody').children].map((row) => [...row.children].map((cell) => cell.textContent)), [
    ['HiGHS', '最优解OPTIMAL', '0', '0'], ['Ipopt', '仅局部解LOCALLY_SOLVED', '1.25', '—'],
    ['HiGHS', '未求得解INFEASIBLE', '—', '—'], ['SCIP', '未求得最优解TIME_LIMIT', '100', '0.05'],
  ]);
  assert.deepEqual([...table.querySelectorAll('.cp-badge')].map((badge) => badge.className), ['cp-badge good', 'cp-badge warn', 'cp-badge bad', 'cp-badge bad']);
  assert.match(pod.textContent, /Julia · 1\.12.*```julia\nusing JuMP/s);
});

test('Octave results show the engine, MATLAB script and numeric output without an optimization table', () => {
  const kit = createDomKit(createFakeDocument());
  const renderer = createTranscriptRenderer({ kit, md: { render: (el, text) => { el.textContent = text; } } });
  const nodes = renderer.renderBlock({ type: 'tool_use', name: 'mcp__compute__compute_octave', input: { code: 'disp(2+2)' },
    result: { structuredContent: { ok: true, runs: [{ engine: 'octave', engine_version: '10.1', ok: true, stdout: '4\n' }] } } });
  assert.match(nodes[1].textContent, /Octave · 10\.1.*```matlab\ndisp\(2\+2\).*输出4/s);
  assert.equal(nodes[1].querySelector('[data-role="compute-optimization"]'), null);
});

test('a script card shows its code and what it printed, never a bare None', () => {
  const kit = createDomKit(createFakeDocument());
  const renderer = createTranscriptRenderer({ kit, md: { render: (el, text) => { el.textContent = text; } } });
  const show = (run, normalized = 'None') => renderer.renderBlock({ type: 'tool_use', name: 'mcp__compute__compute_eval',
    input: { code: 'n = 64\nprint(f"rank={n}")' }, result: { text: JSON.stringify({ ok: true, normalized, agreement: 'single_engine', runs: [run] }) } })[1].textContent;
  const printed = show({ engine: 'python', ok: true, result: 'None', stdout: 'rank=64\n' });
  assert.match(printed, /代码.*```python\nn = 64.*输出.*rank=64/s);
  assert.equal(printed.split('rank=64').length, 2, 'the output appears once');
  assert.doesNotMatch(printed, /None|单引擎/);
  assert.match(show({ engine: 'python', ok: true, result: 'None' }), /（无输出）/);
  assert.match(show({ engine: 'python', ok: true, result: '42' }, '42'), /42/);
});

test('words typed in the script are dimmed in its output, computed values are not', () => {
  const kit = createDomKit(createFakeDocument());
  const pod = (stdout, typed) => renderComputePod({ kit, result: { ok: true, normalized: 'None', agreement: 'single_engine',
    diagnostics: typed.only ? [{ severity: 'warning', code: 'nothing_computed', message: 'This run computed nothing' }] : [],
    runs: [{ engine: 'python', ok: true, result: 'None', stdout, details: { typed } }] }, input: { code: 'x' } });
  const find = (node, name, out = []) => { if (String(node.className || '').split(' ').includes(name)) out.push(node.textContent); for (const child of node.childNodes || []) find(child, name, out); return out; };
  const mixed = pod('𝔼 verified: 3/8 >= 1/4\n', { spans: [[0, 11], [16, 22]], only: false });
  assert.deepEqual(find(mixed, 'cp-typed'), ['𝔼 verified:', '>= 1/4']);
  assert.deepEqual(find(mixed, 'cp-printed'), ['𝔼 verified: 3/8 >= 1/4']);
  assert.match(mixed.textContent, /灰字为硬编码，白字由运行时得到/);
  const empty = pod('All verified\n', { spans: [[0, 12]], only: true });
  assert.match(empty.textContent, /无运行时计算/);
  assert.equal(find(empty, 'cp-warning').length, 1, 'said once');
  assert.doesNotMatch(pod('42\n', { spans: [], only: false }).textContent, /灰字|无运行时计算/);
  assert.deepEqual(find(pod('abc\n', { spans: [[2, 1], [0, 99], [1, 2]], only: false }), 'cp-typed'), ['b'], 'bad spans are skipped');
});

test('a script that argues instead of computing is shown as not checked, live and in the saved list', () => {
  const kit = createDomKit(createFakeDocument());
  const typed = { spans: [], only: false, computed: ['15/16', '3/8'], values: 2, unproven: 39 };
  const live = tryParseComputeToolResult('mcp__compute__compute_eval', { text: JSON.stringify({ ok: false, agreement: 'not_checked', error: 'Refused as a check: …', typed }) });
  const saved = { ok: false, agreement: 'not_checked', kind: 'eval', runs: [{ engine: 'python', ok: true, stdout: 'x', details: { typed } }],
    diagnostics: [{ severity: 'error', code: 'argued_in_prose', message: 'Refused as a check: …' }] };
  for (const result of [live, saved]) {
    const text = renderComputePod({ kit, result, input: { code: '# a <= b' } }).textContent;
    assert.match(text, /没有核对/);
    assert.match(text, /39 条推导仅为字面文本，实际计算仅 15\/16，3\/8/);
    assert.equal(text.split('Refused').length - 1, result === saved ? 1 : 0, 'the English note stays in the trace');
  }
  const many = { ...live, typed: { ...typed, computed: [], values: 12 } };
  assert.match(renderComputePod({ kit, result: many, input: { code: '#' } }).textContent, /实际计算仅 12 项/);
});

test('a computation in the list says what it was about', () => {
  assert.equal(describeRequest({ code: 'import numpy as np\n# rank of M_K\nn = 3' }), 'rank of M_K');
  assert.equal(describeRequest({ code: 'import sympy as sp\nx = sp.Symbol("x")' }), 'x = sp.Symbol("x")');
  assert.equal(describeRequest({ lhs: 'sqrt(x**2)', relation: '<=', rhs: 'x' }), 'sqrt(x**2) <= x');
  assert.equal(describeRequest({ matrix: [[2, 1], [1, 2]] }), '[[2,1],[1,2]]');
  assert.equal(describeRequest({ code: 'y'.repeat(200) }).length, 70);
  assert.equal(describeRequest(null), '');
});

test('records drawer opens recent computations; saved programs search, insert math and call with JSON', async (t) => {
  const artifact = { id: 'sum-squares', spec: { title: '平方和', engine: 'python', math_spec: 'x^2' }, latest_verification: { passed: true } };
  const output = { ...emptyResult, kind: 'library_call', normalized: '9', latex: '9', agreement: 'single_engine', receipt_id: 'rcpt_9' };
  const f = fixture(t, {
    'GET /api/compute/library': { ok: true, artifacts: [artifact] },
    'POST /api/compute/library/call': output,
    'GET /api/compute/receipts': { ok: true, receipts: [{ kind: 'library_call', receipt_id: 'rcpt_9' }] },
    'GET /api/compute/receipts/rcpt_9': { ok: true, receipt: { kind: 'library_call', receipt_id: 'rcpt_9', result: output } },
  });
  f.compute();
  assert.equal(f.calls('GET', '/api/compute/library').length, 0);
  f.act('compute-library-toggle');
  await tick();
  assert.equal(f.calls('GET', '/api/compute/library').length, 0);
  f.act('compute-library-artifacts');
  await tick();
  f.set('library-search', '平方 & x^2');
  f.timers.advance(180);
  await tick();
  const query = new URL(f.calls('GET', '/api/compute/library').at(-1).path, 'https://workspace.test').searchParams;
  assert.equal(query.get('q'), '平方 & x^2');
  assert.match(f.role('artifact').textContent, /平方和.*验证通过/);
  assert.ok(f.mathRendered.some(({ tex, displayMode }) => tex === 'x^2' && displayMode));
  f.act('compute-library-insert');
  assert.equal(f.role('library-drawer').hidden, true);
  assert.equal(f.role('math-fallback').value, 'x^2');
  assert.match(f.role('nl-input').value, /sum-squares/);
  f.act('compute-library-toggle');
  await tick();
  f.act('compute-library-call');
  f.set('artifact-inputs', '[]');
  f.act('compute-library-run');
  assert.equal(f.calls('POST', '/api/compute/library/call').length, 0);
  f.set('artifact-inputs', '{"n":3}');
  f.act('compute-library-run');
  await tick();
  assert.deepEqual(f.calls('POST', '/api/compute/library/call')[0].body, { artifact_id: 'sum-squares', inputs: { n: 3 }, wait_s: 12 });
  assert.match(f.role('tape').textContent, /Out\[1\].*rcpt_9/s);
  f.act('compute-library-toggle');
  await tick();
  f.act('compute-library-receipts');
  await tick();
  f.act('compute-receipt-open');
  await tick();
  assert.match(f.role('library-list').textContent, /rcpt_9/);
  f.act('compute-ask-register');
  assert.match(f.role('nl-input').value, /登记到计算代码库/);
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
});

test('native MathLive configuration, insert and commands work when custom element is available', async (t) => {
  class MathfieldElement {}
  const f = fixture(t, {}, 450, { customElements: { get: (name) => name === 'math-field' ? MathfieldElement : undefined } });
  f.compute();
  await tick();
  const mf = f.role('math-field');
  assert.equal(mf.tagName, 'MATH-FIELD');
  assert.equal(mf.smartFence, true);
  assert.equal(mf.smartSuperscript, true);
  assert.equal(mf.mathVirtualKeyboardPolicy, 'manual');
  assert.equal(MathfieldElement.fontsDirectory, '/static/vendor/dist/fonts');
  assert.equal(MathfieldElement.soundsDirectory, null);
  const calls = [];
  mf.insert = (...args) => calls.push(args);
  mf.executeCommand = (...args) => calls.push(args);
  f.act('compute-math-toggle');
  f.role('keypad').querySelector('[data-kp="matrix"]').click();
  f.role('keypad').querySelector('[data-action="compute-key"]').click();
  assert.equal(calls[0][0], String.raw`\begin{bmatrix}#?&#?\\#?&#?\end{bmatrix}`);
  assert.equal(calls[0][1].selectionMode, 'placeholder');
  f.role('keypad').querySelector('[data-cmd="addRowAfter"]').click();
  assert.deepEqual(calls[1], ['addRowAfter']);
});

test('Compute has no HTML assignment; diagnostic strings are text, not browser nodes', async (t) => {
  for (const path of ['../explainer/graph-canvas.js', '../explainer/compute-pods.js', '../explainer/compute-pane.js',
    '../explainer/transcript.js', '../views/explainer-view.js']) {
    assert.doesNotMatch(readFileSync(new URL(path, import.meta.url), 'utf8'), /\binnerHTML\b/, path);
  }
  const untrusted = '<img src=x onerror="alert(1)">';
  const f = fixture(t, { 'POST /api/compute/quick': { ...refuted, diagnostics: [{ severity: 'error', message: untrusted }] } });
  f.compute();
  f.set('math-fallback', 'x^2');
  f.act('compute-fast-eval');
  await tick();
  const pod = f.role('result');
  assert.ok(pod.textContent.includes(untrusted));
  assert.equal(pod.querySelector('img'), null);
  assert.equal(findAll(pod, (node) => node.innerHTMLWrites > 0).length, 0);
});

test('Lean action sends the original formula and assumptions without consuming another draft', async (t) => {
  const f = fixture(t, { 'POST /api/compute/quick': { ...refuted, assumptions: [{ name: 'x', domain: 'positive' }] },
    'POST /api/explain/ask': { job: { eid: 'compute', job_id: 'lean', status: 'running' } } });
  f.compute();
  const tex = String.raw`\sqrt{x^2}=x`;
  f.set('math-fallback', tex);
  f.act('compute-fast-eval');
  await tick();
  f.set('nl-input', '还没写完');
  f.act('compute-lean-proof');
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
  assert.equal(f.role('nl-input').value, '还没写完');
  f.set('nl-input', '');
  f.act('compute-lean-proof');
  await tick();
  const { eid, question } = f.calls('POST', '/api/explain/ask')[0].body;
  assert.equal(eid, 'compute');
  assert.ok(question.includes(tex));
  assert.match(question, /Lean 4.*x ∈ positive/s);
});

test('a rejected Compute request parks the old formula if new math-only input has already been entered', async (t) => {
  let reject;
  const f = fixture(t, { 'POST /api/explain/ask': () => new Promise((resolve) => { reject = resolve; }) });
  f.compute();
  f.set('math-fallback', 'x^2');
  f.act('compute-send');
  await tick();
  assert.equal(f.role('math-fallback').value, '');
  f.set('math-fallback', 'x^3');
  reject(jsonResponse({ detail: 'rejected' }, 409));
  await tick();
  assert.equal(f.role('math-fallback').value, 'x^3');
  assert.match(f.explainer.view.computeController.state.recovered[0].text, /x\^2/);
});

test('preview shows server numeric values, with a safe arithmetic fallback for older inspect responses', async (t) => {
  const f = fixture(t, { 'POST /api/compute/inspect': ({ body }) => jsonResponse(body.expr === '7+2'
    ? { ok: true, kind: 'eval', normalized: '2 + 7' }
    : { ok: true, preview_kind: 'expression', preview_value: '0' }) });
  f.compute();
  f.set('math-fallback', '7+2');
  f.timers.advance(300);
  await tick();
  assert.match(f.role('instant-strip').textContent, /= 9/);
  f.set('math-fallback', '1-1');
  f.timers.advance(300);
  await tick();
  assert.equal(f.role('instant-strip').textContent, '0');
});

test('parseMixedMathSpans and insertMathIntoDraft mix natural prose, inline math, display matrices and guard currency', () => {
  const mixed = '我觉得 $\\sqrt{x^2}=x$ 和\n$$\n\\begin{bmatrix}2&1\\\\1&2\\end{bmatrix}\n$$\n有关';
  const spans = parseMixedMathSpans(mixed);
  assert.deepEqual(spans.map((s) => [s.type, s.display ?? false]), [
    ['text', false], ['math', false], ['text', false], ['math', true], ['text', false],
  ]);
  assert.equal(spans[1].value, '\\sqrt{x^2}=x');
  assert.equal(spans[3].value, '\\begin{bmatrix}2&1\\\\1&2\\end{bmatrix}');
  const currency = parseMixedMathSpans('price is $5 and $10 or \\$x\\$');
  assert.equal(currency.every((s) => s.type === 'text'), true);
  const currencyThenMath = parseMixedMathSpans('cost $5 plus $x^2$');
  assert.deepEqual(currencyThenMath.map((s) => [s.type, s.value]), [['text', 'cost $5 plus '], ['math', 'x^2']]);

  const inline = insertMathIntoDraft('帮我算的值', 3, 3, 'x^2 + 1');
  assert.equal(inline.value, '帮我算 $x^2 + 1$ 的值');
  const mat = insertMathIntoDraft('检查矩阵', 4, 4, '\\begin{bmatrix}1&0\\\\0&1\\end{bmatrix}');
  assert.equal(mat.value, '检查矩阵\n$$\n\\begin{bmatrix}1&0\\\\0&1\\end{bmatrix}\n$$');
  const edited = insertMathIntoDraft(mixed, 0, 0, '|x| = x', { editSpan: spans[1] });
  assert.ok(edited.value.includes('$|x| = x$') && !edited.value.includes('\\sqrt{x^2}=x'));
});

test('conversation-first composer hides keypad by default on mobile, edits inline math spans and forwards quick-calc prior_context', async (t) => {
  const f = fixture(t, {
    'POST /api/compute/quick': { ...refuted, graph: sampleGraph },
    'POST /api/explain/ask': { job: { eid: 'compute', job_id: 'job2', status: 'running' } },
  }, 390);
  f.compute();
  await tick();
  // Conversation-first: both math dock and keypad start hidden even on 390px mobile.
  assert.equal(f.role('math-dock').hidden, true);
  assert.equal(f.role('keypad').hidden, true);
  assert.equal(f.role('mixed-preview').hidden, true);

  // Typing mixed Chinese + inline math renders live KaTeX preview inside the composer box.
  f.set('nl-input', '为什么 $\\sqrt{x^2}=x$ 不成立？');
  assert.equal(f.role('mixed-preview').hidden, false);
  assert.equal(f.role('instant-strip').hidden, true);
  const chip = f.role('mixed-preview').querySelector('[data-action="compute-edit-math-span"]');
  assert.ok(chip);
  chip.click();
  assert.equal(f.role('math-dock').hidden, false);
  assert.equal(f.role('math-fallback').value, '\\sqrt{x^2}=x');

  // Updating the clicked formula updates only that span in place and closes the dock.
  f.set('math-fallback', '\\sqrt{x^2} \\ge 0');
  f.act('compute-insert-math');
  assert.equal(f.role('math-dock').hidden, true);
  assert.equal(f.role('nl-input').value, '为什么 $\\sqrt{x^2} \\ge 0$ 不成立？');

  // Pure formula typed straight into the main box triggers quick-calc, and the next Claude turn inherits its prior_context.
  f.set('nl-input', '\\sqrt{x^2} = x');
  f.act('compute-fast-eval');
  await tick();
  assert.equal(f.calls('POST', '/api/compute/quick').length, 1);

  f.set('nl-input', '为什么刚才的反例会这样？帮我换 $x > 0$ 解释一下');
  f.act('compute-send');
  await tick();
  const askBody = f.calls('POST', '/api/explain/ask')[0].body;
  assert.equal(askBody.eid, 'compute');
  assert.match(askBody.prior_context, /r-branch-021/);
  assert.match(askBody.prior_context, /refuted/);

  // Sent mixed user turn renders KaTeX inside In[n] instead of raw literal $...$.
  const [src] = f.watch;
  src.emit('open');
  emit(src, 'explain_update', { eid: 'compute', new_event: { id: 'm1:u', turn_id: 'm1', role: 'user',
    text: '为什么 $x > 0$ 就成立？', ts: 99 } });
  const cell = f.panel.querySelector('[data-compute-cell="m1"]');
  assert.ok(cell.querySelector('.cp-cell-inline-math .katex'));
});

test('visibility uses the native Window receiver and retirement restarts one shared watch', async (t) => {
  const marker = Symbol('Window receiver');
  function validReceiver(receiver) {
    assert.equal(receiver?.[marker], true, 'native Window methods cannot use an extracted receiver');
    return f.timers;
  }
  const f = fixture(t, {}, 390, {
    [marker]: true,
    setTimeout(fn, ms) { return validReceiver(this).setTimeout(fn, ms); },
    clearTimeout(id) { validReceiver(this).clearTimeout(id); },
    requestAnimationFrame(fn) { return this.setTimeout(fn, 16); },
    cancelAnimationFrame(id) { this.clearTimeout(id); },
  });
  await f.explainer.setVisible(true);
  f.compute();
  await tick();
  const [old] = f.watch;
  old.emit('open');
  old.readyState = 0;
  old.emit('error');
  f.explainer.setVisible(false, { suspend: true });
  assert.equal(old.closed, true);
  assert.equal(f.explainer.view.computeController.state.watchStatus, 'idle');
  await f.explainer.setVisible(true);
  assert.equal(f.watch.length, 4, 'one conversation watch and one compute watch are restarted');
  assert.equal(f.watch[1].closed, true);
  emit(f.watch[2], 'explain_live_delta', { eid: 'compute', turn_id: 'resumed', blocks: [{ type: 'text', text: 'back' }] });
  assert.equal(f.explainer.view.computeController.state.liveTurnId, 'resumed');
});

test('Compute send gate updates on runtime frames without replacing focused composer or swallowing IME', async (t) => {
  const f = fixture(t, { 'POST /api/explain/ask': { ok: true } });
  await f.explainer.setVisible(true);
  f.compute();
  await tick();
  const [src] = f.watch;
  const prose = f.set('nl-input', 'read the formula');
  const send = f.find('action', 'compute-send');
  prose.focus();
  f.act('compute-route-menu');
  const menu = f.panel.querySelector('.ex-route-menu');
  emit(src, 'explain_runtime_status', { eid: 'compute', status: { busy: true } });
  assert.equal(send.disabled, true);
  prose.dispatch('keydown', { key: 'Enter' });
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
  emit(src, 'explain_runtime_status', { eid: 'compute', status: { busy: false } });
  assert.equal(send.disabled, false);
  assert.equal(f.panel.querySelector('.ex-route-menu'), menu);
  assert.equal(f.doc.activeElement, prose);
  const ime = prose.dispatch('keydown', { key: 'Enter', isComposing: true });
  const safariIme = prose.dispatch('keydown', { key: 'Enter', keyCode: 229 });
  assert.equal(ime.defaultPrevented, false);
  assert.equal(safariIme.defaultPrevented, false);
  assert.equal(f.calls('POST', '/api/explain/ask').length, 0);
  prose.dispatch('keydown', { key: 'Enter' });
  assert.equal(f.calls('POST', '/api/explain/ask').length, 1);
  assert.equal(f.calls('POST', '/api/explain/ask')[0].body.question, 'read the formula');
});

test('Compute history context and failed deletion mutate only on a positive acknowledgment', async (t) => {
  let accepted = false;
  const f = fixture(t, {
    'GET /api/explain/session': ({ url }) => jsonResponse({ events: url.searchParams.get('eid') === 'compute' ? [
      { id: 'a:u', turn_id: 'a', role: 'user', text: 'question', ts: 1 },
      { id: 'a:a', turn_id: 'a', role: 'assistant', text: 'answer', ts: 2, context_excludable: true, status: 'failed' },
    ] : [] }),
    'POST /api/explain/event/context': () => jsonResponse({ ok: accepted, eid: 'compute', context_turn_id: 'a', event_ids: ['a:u', 'a:a'], excluded: true }),
    'POST /api/explain/event/delete': () => jsonResponse({ ok: accepted, eid: 'compute', event_ids: ['a:u', 'a:a'] }),
  });
  f.compute();
  await tick();
  const cell = f.find('compute-cell', 'a');
  const deleteFold = cell.querySelector('details.cp-delete-check');
  assert.ok(deleteFold);
  f.act('compute-turn-context', cell);
  f.act('compute-turn-delete', deleteFold);
  await tick();
  assert.equal(f.find('compute-cell', 'a'), cell);
  assert.equal(cell.querySelector('details.cp-excluded'), null);
  assert.equal(cell.querySelector('details.cp-delete-check'), deleteFold);
  accepted = true;
  f.act('compute-turn-context', cell);
  await tick();
  assert.equal(f.find('compute-cell', 'a'), cell);
  assert.ok(cell.querySelector('details.cp-excluded'));
  f.act('compute-turn-delete', cell);
  await tick();
  assert.equal(f.find('compute-cell', 'a'), null);
  assert.deepEqual(f.calls('POST', '/api/explain/event/context')[0].body, { eid: 'compute', event_id: 'a:a', excluded: true });
  assert.deepEqual(f.calls('POST', '/api/explain/event/delete')[0].body, { eid: 'compute', event_id: 'a:a' });
});

test('Compute keeps historical and live compactions out of the numbered tape cells', async (t) => {
  const historical = { id: 'compact:historical', role: 'compaction_boundary', ts: 2 };
  const turn = (turn_id, ts) => ['user', 'assistant'].map((role) => ({ id: `${turn_id}:${role}`, turn_id, role, ts, text: role }));
  const f = fixture(t, {
    'GET /api/explain/session': ({ url }) => jsonResponse({ events: url.searchParams.get('eid') === 'compute'
      ? [...turn('first', 1), historical, ...turn('second', 2)] : [], total: 4 }),
  });
  await f.explainer.setVisible(true);
  f.compute();
  await tick();
  const tape = f.role('tape');
  const lines = () => [...tape.querySelector('.cp-cells').children];
  assert.deepEqual(lines().map((node) => node.getAttribute('data-compute-cell') || node.textContent), ['first', 'compacted', 'second']);
  assert.match(lines()[2].textContent, /In\[2\]/);
  const terminal = { id: 'compact:live', role: 'compaction_boundary', ts: 3 };
  const source = f.watch[0];
  source.emit('open');
  emit(source, 'explain_compact', { eid: 'main', boundary: terminal, after_turn: true });
  assert.equal(lines().length, 3, 'main frames do not affect the Compute tape');
  emit(source, 'explain_compact', { eid: 'compute', boundary: terminal, anchor_turn_id: 'second', after_turn: true });
  assert.deepEqual(lines().map((node) => node.getAttribute('data-compute-cell') || node.textContent),
    ['first', 'compacted', 'second', 'compacted']);
  assert.equal(tape.querySelectorAll('.ex-compact-divider button').length, 0);
});

test('Wave 4A1: Compute live delta RAF patches only the live turn without rebuilding history cells', async (t) => {
  const f = fixture(t);
  await f.explainer.setVisible(true);
  f.compute();
  await tick();
  const [src] = f.watch;
  assert.equal(f.watch.filter(({ url }) => url.startsWith('/api/explain/watch')).length, 1, 'single shared conversation watch');
  src.emit('open');
  emit(src, 'explain_update', { eid: 'compute', new_event: { id: 'h1:u', turn_id: 'h1', role: 'user', text: 'first question', ts: 1 } });
  emit(src, 'explain_update', { eid: 'compute', new_event: { id: 'h1:a', turn_id: 'h1', role: 'assistant', text: 'first answer', ts: 2 } });
  emit(src, 'explain_update', { eid: 'compute', new_event: { id: 'h2:u', turn_id: 'h2', role: 'user', text: 'live question', ts: 3 } });
  const histCell = f.panel.querySelector('[data-compute-cell="h1"]');
  const histOutNode = histCell.querySelector('.cp-cell-output');
  emit(src, 'explain_live_delta', { eid: 'compute', turn_id: 'h2', blocks: [{ type: 'text', text: 'streaming token 1' }] });
  f.timers.advance(16);
  emit(src, 'explain_live_delta', { eid: 'compute', turn_id: 'h2', blocks: [{ type: 'text', text: 'streaming token 1 + 2' }] });
  f.timers.advance(16);
  assert.equal(f.panel.querySelector('[data-compute-cell="h1"]'), histCell);
  assert.equal(f.panel.querySelector('[data-compute-cell="h1"] .cp-cell-output'), histOutNode);
  assert.match(f.panel.querySelector('[data-compute-cell="h2"]').textContent, /streaming token 1 \+ 2/);
});
