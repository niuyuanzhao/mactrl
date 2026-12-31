import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { test } from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createExplainerController, createExplainScroller } from '../explainer/panel.js';
import { T } from '../explainer/strings.js';
import {
  buildAskBody, contextRefLabels, failedTurnKey, normalizeDirRef, resultDetail, sanitizeExplainContext, serializeContextRefs,
  sessionUrl,
} from '../explainer/wire.js';
import { createDomKit } from '../explainer/dom.js';
import { buildGraphModel, mountKbGraph, stepForceLayout } from '../explainer/kb-graph.js';
import { buildFolderTree, mountKbBrowser } from '../explainer/kb-browser.js';
import { createMarkdownRenderer } from '../explainer/markdown.js';
import { createStreamView } from '../explainer/stream.js';
import { projectSessionPage, turnVersions } from '../explainer/surface.js';
import { createTranscriptRenderer } from '../explainer/transcript.js';
import { ensureExplainerStyles, mountExplainer, mountExplainerView } from '../views/explainer-view.js';
import { createFakeDocument, createFakeEventSource, createFakeTimers, findAll, jsonResponse, tick } from './helpers/fake-dom.mjs';

const settle = async (n = 4) => { for (let i = 0; i < n; i++) await tick(); };

function recordingApi(routes = {}) {
  const requests = [];
  const api = createApiClient({
    fetchImpl: async (path, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      const method = init?.method ?? 'GET';
      requests.push({ path, method, body });
      const route = String(path).split('?')[0];
      const handler = routes[`${method} ${route}`] ?? routes[route];
      if (typeof handler === 'function') return handler({ path, body, method });
      if (handler) return jsonResponse(handler);
      if (route === '/api/explain/session') return jsonResponse({ events: [], total: 0, offset: 0, has_more_before: false });
      if (route === '/api/explain/job') return jsonResponse({ jobs: [] });
      if (route === '/api/explain/config') return jsonResponse({ model_alias: 'opus', main_effort: 'high', peer_inquiry_enabled: false });
      return jsonResponse({});
    },
  });
  return { api, requests };
}

function watchRecorder() {
  const sources = [];
  return {
    sources,
    factory(url) {
      const src = createFakeEventSource(url);
      sources.push(src);
      return src;
    },
  };
}

const frame = (payload) => ({ data: JSON.stringify(payload) });
const job = (id, status, extra = {}) => ({ job_id: id, eid: 'main', kind: 'ask', status, stage: status, updated_at: extra.updated_at ?? 1, cancellable: status === 'running' || status === 'queued', ...extra });

function allNodes(root) {
  return findAll(root, () => true);
}

test('buildAskBody produces the exact legacy /api/explain/ask body with attachments and preview_ref', () => {
  const ctx = {
    selected_text: 'sel',
    quoted_claim: 'claim',
    source_label: '',
    files: [{ name: 'a.md', text: 'alpha' }, { name: 'b.txt', text: 'beta' }],
    images: [{ data: 'data:image/png;base64,AAA', media_type: 'image/png' }],
    previewImages: [{ data: 'data:image/png;base64,BBB', media_type: 'image/png' }],
    context_refs: [{ kind: 'session', sid: ' s1 ', title: ' T ' }, { kind: 'dir', rel_path: 'docs', label: 'docs' }, { kind: 'bogus' }],
    preview_ref: { kind: 'workspace_file', rel_path: 'paper.pdf' },
    previewLookup: { status: 'ready', sid: 'sid-9' },
    source_sid: '', source_agent_id: '', turn_uuid: '',
  };
  const built = buildAskBody('  Why?  ', ctx, { eid: 'main' });
  assert.equal(built.ok, true);
  assert.deepEqual(built.body, {
    question: 'Why?',
    eid: 'main',
    source_sid: '',
    source_agent_id: '',
    turn_uuid: '',
    quoted_claim: 'claim',
    selected_text: 'sel\n\n[附件 a.md]\nalpha\n\n[附件 b.txt]\nbeta',
    source_label: 'a.md, b.txt',
    images: [ctx.images[0], ctx.previewImages[0]],
    context_refs: [{ kind: 'session', sid: 's1', title: 'T' }, { kind: 'dir', rel_path: 'docs', label: 'docs' }],
    preview_ref: { kind: 'workspace_file', rel_path: 'paper.pdf' },
    preview_candidate_sid: 'sid-9',
    peer_quote: 'claim',
    trigger_source: 'webui',
    background: true,
  });
  // peer_quote is capped at 1000 code points and never includes the merged file text.
  const long = buildAskBody('q', { selected_text: '𝑥'.repeat(1200) }).body;
  assert.equal(Array.from(long.peer_quote).length, 1000);
  // Empty input is refused client-side; context refs alone are not a question.
  assert.deepEqual(buildAskBody('  ', { context_refs: [{ kind: 'dir', rel_path: 'x' }] }), { ok: false, hasContextRefs: true });
  // compactOnly ignores the pending context entirely.
  assert.deepEqual(buildAskBody('/compact', ctx, { compactOnly: true }).body.images, []);
});

test('wire helpers: session URL, dir refs, context labels, failed-turn keys and error detail', () => {
  assert.equal(sessionUrl({ eid: 'main', limit: 30, offset: 0, q: 'x y', around: 'e1' }), '/api/explain/session?eid=main&limit=30&offset=0&q=x+y&around=e1');
  assert.deepEqual(normalizeDirRef(' ./a//b/ '), { kind: 'dir', rel_path: 'a/b', label: 'b' });
  assert.equal(normalizeDirRef('../etc'), null);
  assert.equal(normalizeDirRef('/abs'), null);
  assert.deepEqual(normalizeDirRef('.'), { kind: 'dir', rel_path: '.', label: '.' });
  assert.equal(serializeContextRefs(Array.from({ length: 20 }, (_, i) => ({ kind: 'dir', rel_path: `d${i}` }))).length, 12);
  assert.deepEqual(contextRefLabels([{ kind: 'session', sid: 'abcdefghij' }, { kind: 'dir', rel_path: 'docs' }]), ['会话 abcdefgh', '目录 docs']);
  assert.equal(failedTurnKey({ role: 'user', job_state: 'failed', id: 'u1' }), 'u1');
  assert.equal(failedTurnKey({ role: 'system_error', reply_to_event_id: 'u1', id: 'e' }), 'u1');
  assert.equal(failedTurnKey({ role: 'assistant', id: 'a' }), '');
  assert.equal(resultDetail({ ok: false, kind: 'http', data: { error: 'bad_request', detail: 'question required' } }, 'x'), 'question required');
  assert.equal(resultDetail({ ok: false, kind: 'network', error: 'Request timed out.', data: null }, 'x'), 'Request timed out.');
  assert.equal(resultDetail({ ok: false, kind: 'http', data: { error: 'boom' } }, 'Fallback'), 'Fallback');
});

test('sanitizeExplainContext keeps preview_ref only for valid files on pure preview surfaces', () => {
  const ref = { kind: 'workspace_file', rel_path: 'docs/a.pdf', extra: 1 };
  assert.deepEqual(sanitizeExplainContext({ selected_text: 'x', preview_ref: ref, iframe_path: '/x', autoSend: true }, { noAutoSend: true }), {
    selected_text: 'x', preview_ref: { kind: 'workspace_file', rel_path: 'docs/a.pdf' },
  });
  for (const bad of ['../a', '/abs', '~/a', 'a\0b', '']) {
    assert.equal('preview_ref' in sanitizeExplainContext({ preview_ref: { kind: 'workspace_file', rel_path: bad } }), false, bad);
  }
  assert.equal('preview_ref' in sanitizeExplainContext({ preview_ref: ref, source_sid: 's' }), false);
  assert.equal('preview_ref' in sanitizeExplainContext({ preview_ref: ref, source_label: T.labelTerminalSelection }), false);
  assert.equal('preview_ref' in sanitizeExplainContext({ preview_ref: ref, mixed_surface: true }), false);
  assert.equal('preview_ref' in sanitizeExplainContext({ preview_ref: ref, surface: 'terminal' }), false);
  const clean = sanitizeExplainContext({ selected_text: 7, images: [{ data: 'javascript:alert(1)' }, { data: 'data:image/png;base64,QQ' }], surface: 'preview', preview_ref: ref });
  assert.equal('selected_text' in clean, false);
  assert.equal('surface' in clean, false);
  assert.deepEqual(clean.images, [{ data: 'data:image/png;base64,QQ', media_type: 'image/png' }]);
  assert.ok(clean.preview_ref);
});

test('controller.submitAsk posts the exact body, clears the composer, and recovers the draft on failure', async () => {
  let fail = true;
  let accepted = false;
  const { api, requests } = recordingApi({
    'POST /api/explain/ask': () => {
      if (fail) return jsonResponse({ error: 'bad_request', detail: 'question required' }, 400);
      accepted = true;
      return jsonResponse({ ok: true, job: job('job_1', 'running') });
    },
    '/api/explain/job': () => jsonResponse({ jobs: accepted ? [job('job_1', 'running')] : [] }),
  });
  const notices = [];
  const ctrl = createExplainerController({ api, connectOnInit: false, onStateChange: (s) => { if (s.change.kind === 'notice') notices.push(s.notice.text); } });
  ctrl.setDraft('What is spectral radius?');
  ctrl.addTextFile({ name: 'n.md', text: 'body' });
  const res = await ctrl.submitAsk('What is spectral radius?');
  assert.equal(res.ok, false);
  const ask = requests.find((r) => r.path === '/api/explain/ask');
  assert.equal(ask.method, 'POST');
  assert.equal(ask.body.question, 'What is spectral radius?');
  assert.equal(ask.body.selected_text, '[附件 n.md]\nbody');
  assert.equal(ask.body.trigger_source, 'webui');
  assert.equal(ask.body.background, true);
  // Failure restores the exact draft and attachments into the empty composer and surfaces the server detail.
  assert.equal(ctrl.state.draft, 'What is spectral radius?');
  assert.deepEqual(ctrl.state.pending.files, [{ name: 'n.md', text: 'body' }]);
  assert.deepEqual(notices, ['question required']);

  // A failure after the user typed something new keeps the new input and parks the old draft.
  fail = true;
  const pendingAsk = ctrl.submitAsk('old question');
  ctrl.setDraft('new text typed meanwhile');
  await pendingAsk;
  assert.equal(ctrl.state.draft, 'new text typed meanwhile');
  assert.equal(ctrl.state.recovered.length, 1);
  assert.equal(ctrl.state.recovered[0].text, 'old question');
  ctrl.setDraft('');
  assert.equal(ctrl.restoreRecoveredDraft(ctrl.state.recovered[0].id).ok, true);
  assert.equal(ctrl.state.draft, 'old question');

  // Success with a live watch absent reloads the session once and tracks the job.
  fail = false;
  const ok = await ctrl.submitAsk('old question');
  assert.equal(ok.ok, true);
  assert.equal(ctrl.state.draft, '');
  assert.equal(ctrl.state.activeJob.job_id, 'job_1');
  assert.ok(requests.some((r) => r.path.startsWith('/api/explain/session?')));
  ctrl.close();
});

test('controller recovers the submitted draft when the watched job fails or is canceled', async () => {
  const watch = watchRecorder();
  const { api } = recordingApi({ 'POST /api/explain/ask': { ok: true, job: job('job_7', 'running', { updated_at: 5 }) } });
  const ctrl = createExplainerController({ api, watchFactory: watch.factory });
  watch.sources[0].emit('open');
  ctrl.setDraft('Explain monads');
  await ctrl.submitAsk('Explain monads');
  assert.equal(ctrl.state.draft, '');
  watch.sources[0].emit('message', frame({ type: 'explain_job', ...job('job_7', 'failed', { updated_at: 6, error: 'upstream down' }) }));
  assert.equal(ctrl.state.draft, 'Explain monads');
  assert.equal(ctrl.state.notice.text, 'upstream down');
  assert.equal(ctrl.state.activeJob, null);
  ctrl.close();
});

test('watch deltas: new/updated/removed events, jobs, live blocks, named frames and watch_sync resync preserving the draft', async () => {
  const watch = watchRecorder();
  let sessionCalls = 0;
  const { api, requests } = recordingApi({
    '/api/explain/session': () => {
      sessionCalls++;
      return jsonResponse({ events: [{ id: 'u1', role: 'user', text: 'q1' }, { id: 'a1', role: 'assistant', text: 'a1', turn_id: 't1' }], total: 2, offset: 0 });
    },
  });
  const ctrl = createExplainerController({ api, watchFactory: watch.factory });
  await ctrl.refresh();
  assert.equal(ctrl.state.events.length, 2);
  ctrl.setDraft('unsent draft');
  const src = watch.sources[0];
  src.emit('open');
  src.emit('message', frame({ type: 'explain_update', eid: 'main', new_event: { id: 'u2', role: 'user', text: 'q2' } }));
  src.emit('message', frame({ type: 'explain_update', eid: 'main', new_event: { id: 'a2', role: 'assistant', text: 'a2', reply_to_event_id: 'u2' } }));
  assert.deepEqual(ctrl.state.events.map((e) => e.id), ['u1', 'a1', 'u2', 'a2']);
  assert.equal(ctrl.state.events[2].context_excludable, true);
  assert.equal(ctrl.state.events[2].context_turn_id, 'a2');
  // Duplicates are ignored; other streams are ignored.
  src.emit('message', frame({ type: 'explain_update', eid: 'main', new_event: { id: 'u2', role: 'user', text: 'dup' } }));
  src.emit('message', frame({ type: 'explain_update', eid: 'other', new_event: { id: 'x', role: 'user' } }));
  assert.equal(ctrl.state.events.length, 4);
  src.emit('message', frame({ type: 'explain_update', eid: 'main', updated_event: { id: 'a1', role: 'assistant', text: 'a1 edited' } }));
  assert.equal(ctrl.state.events[1].text, 'a1 edited');
  src.emit('message', frame({ type: 'explain_update', eid: 'main', removed_event_ids: ['u2', 'a2'] }));
  assert.deepEqual(ctrl.state.events.map((e) => e.id), ['u1', 'a1']);
  // Named SSE frames without `type` are normalized from the event name.
  src.emit('explain_job', { data: JSON.stringify(job('job_2', 'running')) });
  assert.equal(ctrl.state.activeJob.job_id, 'job_2');
  src.emit('message', frame({ type: 'explain_live_delta', eid: 'main', turn_id: 't9', blocks: [{ type: 'text', text: 'partial' }] }));
  assert.equal(ctrl.state.liveTurnId, 't9');
  assert.equal(ctrl.state.liveBlocks.length, 1);
  src.emit('explain_runtime_status', frame({ eid: 'main', status: { busy: true, live_blocks: [{ type: 'text', text: 'runtime snapshot' }] } }));
  assert.equal(ctrl.state.liveTurnId, 't9', 'watch status can omit the turn already given by a live delta');
  assert.equal(ctrl.state.liveBlocks[0].text, 'runtime snapshot');
  src.emit('explain_runtime_status', frame({ eid: 'main', status: { busy: true } }));
  assert.equal(ctrl.state.liveBlocks[0].text, 'runtime snapshot', 'status without blocks does not clear a busy turn');
  src.emit('explain_runtime_status', frame({ eid: 'main', status: { busy: false } }));
  assert.equal(ctrl.state.liveTurnId, '');
  assert.deepEqual(ctrl.state.liveBlocks, []);
  src.emit('message', frame({ type: 'explain_progress', eid: 'main', job_id: 'job_2', workers: [{ role: 'fact_check', status: 'running' }] }));
  assert.equal(ctrl.state.workers.length, 1);
  src.emit('message', frame({ type: 'explain_context_warning', eid: 'main', message: 'gap detected' }));
  assert.equal(ctrl.state.contextWarning, 'gap detected');
  src.emit('message', frame({ type: 'explain_stream_refresh', eid: 'main', reason: 'turn_started' }));
  assert.equal(ctrl.state.contextWarning, '');
  // watch_sync (legacy first frame) clears stale live blocks and reloads silently without a job poll.
  const before = sessionCalls;
  const jobCallsBefore = requests.filter((r) => r.path.startsWith('/api/explain/job?')).length;
  src.emit('message', frame({ type: 'explain_stream_refresh', reason: 'watch_sync' }));
  await settle();
  assert.equal(sessionCalls, before + 1);
  assert.equal(requests.filter((r) => r.path.startsWith('/api/explain/job?')).length, jobCallsBefore);
  assert.deepEqual(ctrl.state.liveBlocks, []);
  assert.equal(ctrl.state.draft, 'unsent draft');
  assert.equal(ctrl.state.change.stick, undefined);
  ctrl.close();
  src.emit('message', frame({ type: 'explain_update', eid: 'main', new_event: { id: 'late', role: 'user' } }));
  assert.equal(ctrl.state.events.some((e) => e.id === 'late'), false);
});

test('paintLive reuses unchanged block nodes, matches transcript markup, and resets at turn boundaries', () => {
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const rendered = [];
  const md = { render(el, text) { rendered.push(text); el.textContent = text; } };
  const transcript = createTranscriptRenderer({ kit, md });
  const state = { eid: 'main', hits: null, events: [], liveTurnId: 't1', liveBlocks: [
    { type: 'text', text: 'completed paragraph' },
    { type: 'thinking', thinking: 'normalized thinking' },
    { type: 'tool_use', name: 'Edit', input: { old_string: 'old', new_string: 'new' } },
    { type: 'text', text: 'partial' },
  ] };
  const stream = createStreamView({ controller: { state }, kit, md, transcript });
  stream.reconcile(state);
  stream.paintLive(state);
  const live = stream.inner.querySelector('.cc-live-turn');
  const wrap = live.firstChild;
  const [paragraph, thinking, tool, diff, tail] = wrap.children;
  const snapshot = (node) => [node.tagName, node.className, node.textContent, Array.from(node.children, snapshot)];
  assert.deepEqual(snapshot(wrap), snapshot(transcript.renderTurn({ role: 'assistant', blocks: state.liveBlocks }, state.eid)));
  thinking.open = true;
  thinking.dispatch('toggle');
  diff.open = true;
  const thinkingBody = thinking.lastChild;
  assert.equal(thinkingBody.textContent, 'normalized thinking');

  rendered.length = 0;
  state.liveBlocks = structuredClone(state.liveBlocks);
  state.liveBlocks.at(-1).text = 'partial response';
  stream.paintLive(state);
  assert.ok(live.firstChild === wrap, 'the live turn wrapper is persistent');
  [paragraph, thinking, tool, diff].forEach((node, index) => {
    assert.ok(wrap.children[index] === node, `unchanged prefix node ${index} stays mounted`);
  });
  assert.ok(thinking.open && diff.open);
  assert.equal(thinking.lastChild, thinkingBody);
  assert.notEqual(wrap.lastChild, tail);
  assert.match(wrap.lastChild.textContent, /partial response/);
  assert.deepEqual(rendered, ['partial response']);

  state.liveBlocks[2] = { type: 'unknown' };
  const updatedTail = wrap.lastChild;
  stream.paintLive(state);
  assert.equal(wrap.children.length, 3);
  assert.equal(wrap.lastChild, updatedTail, 'unchanged blocks after a replaced multi-node block stay mounted');
  assert.equal(tool.parentNode, null);
  assert.equal(diff.parentNode, null);

  state.liveBlocks = state.liveBlocks.slice(0, 2);
  stream.paintLive(state);
  assert.equal(wrap.children.length, 2);
  assert.notEqual(wrap.firstChild, paragraph, 'shrinking the snapshot resets the cache');
  const beforeTurnSwitch = wrap.firstChild;
  state.liveTurnId = 't2';
  stream.paintLive(state);
  assert.equal(live.getAttribute('data-live-turn-id'), 't2');
  assert.notEqual(wrap.firstChild, beforeTurnSwitch);

  const beforeEmpty = wrap.firstChild;
  const blocks = state.liveBlocks;
  state.liveBlocks = [];
  stream.paintLive(state);
  assert.ok(live.hidden);
  assert.equal(live.getAttribute('data-live-turn-id'), null);
  assert.equal(live.firstChild, null);
  assert.equal(wrap.firstChild, null);
  state.liveBlocks = blocks;
  stream.paintLive(state);
  assert.equal(live.hidden, false);
  assert.equal(live.firstChild, wrap);
  assert.notEqual(wrap.firstChild, beforeEmpty);
});

test('watch reconnects after a fatal close with capped backoff and polls jobs meanwhile', async () => {
  const watch = watchRecorder();
  const timers = [];
  const fakeTimers = {
    setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    clearTimeout() {},
  };
  const { api } = recordingApi();
  const ctrl = createExplainerController({ api, watchFactory: watch.factory, timers: fakeTimers });
  watch.sources[0].emit('open');
  assert.equal(ctrl.state.watchStatus, 'open');
  watch.sources[0].readyState = 2;
  watch.sources[0].emit('error');
  assert.equal(ctrl.state.watchStatus, 'closed');
  const reconnect = timers.find((t) => t.ms === 1000);
  assert.ok(reconnect, 'reconnect scheduled with the initial 1s backoff');
  reconnect.fn();
  assert.equal(watch.sources.length, 2);
  assert.equal(watch.sources[1].url, '/api/explain/watch');
  assert.equal(ctrl.connectWatch(), false);
  ctrl.close();
});

test('fallback jobs poll owns one delayed timer, renews after settlement, and stops on watch or hide', async (t) => {
  const watch = watchRecorder();
  const timers = createFakeTimers();
  const running = job('poll-job', 'running');
  const { api, requests } = recordingApi({ '/api/explain/job': { jobs: [running] } });
  const ctrl = createExplainerController({ api, watchFactory: watch.factory, timers });
  t.after(() => ctrl.close());
  const jobReads = () => requests.filter(({ path }) => path.startsWith('/api/explain/job?')).length;
  const [src] = watch.sources;
  src.emit('open');
  src.readyState = 0;
  src.emit('error');
  src.emit('message', frame({ type: 'explain_job', ...running }));
  assert.equal(timers.pendingCount, 1);
  timers.advance(1499);
  assert.equal(jobReads(), 0);
  timers.advance(1);
  await settle();
  assert.equal(jobReads(), 1);
  assert.equal(timers.pendingCount, 1);
  timers.advance(1500);
  await settle();
  assert.equal(jobReads(), 2);
  src.emit('open');
  assert.equal(timers.pendingCount, 0);
  src.emit('error');
  ctrl.suspend();
  timers.advance(3000);
  assert.equal(timers.pendingCount, 0);
  assert.equal(jobReads(), 2);
});

test('live context counts update the composer without replacing its open route menu', async () => {
  const watch = watchRecorder();
  const { api } = recordingApi();
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  let view;
  const ctrl = createExplainerController({ api, watchFactory: watch.factory, onStateChange: (s) => view?.render(s) });
  view = mountExplainerView({ container, controller: ctrl, document: doc, window: null });
  try {
    await ctrl.refresh();
    watch.sources[0].emit('open');
    container.querySelector('.ex-route-pill').click();
    const menu = container.querySelector('.ex-route-menu');
    const meter = container.querySelector('.ex-ctx-meter');
    assert.ok(menu);
    assert.equal(meter.textContent, T.contextMeterEmpty);
    const status = (tokens) => watch.sources[0].emit('message', frame({
      type: 'explain_runtime_status', eid: 'main', status: { context_tokens: tokens, context_limit: 850000 },
    }));
    status(123456);
    assert.equal(meter.textContent, T.contextMeter('123K'));
    status(0);
    assert.equal(meter.textContent, T.contextMeterEmpty);
    assert.equal(container.querySelector('.ex-route-menu'), menu);
  } finally {
    view.dispose();
    ctrl.close();
  }
});

test('paging prepends older history without duplicates and the view keeps the reading anchor', async () => {
  const pages = {
    full: { events: [{ id: 'e31', role: 'user', text: 'q31' }, { id: 'e32', role: 'assistant', text: 'a32', turn_id: 't32' }], total: 32, offset: 30, has_more_before: true },
    older: { events: [{ id: 'e1', role: 'user', text: 'q1' }, { id: 'e31', role: 'user', text: 'dup' }], total: 32, offset: 0, has_more_before: false },
  };
  const { api, requests } = recordingApi({
    '/api/explain/session': ({ path }) => jsonResponse(path.includes('offset=0') ? pages.older : pages.full),
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  let view;
  const ctrl = createExplainerController({ api, connectOnInit: false, onStateChange: (s) => view?.render(s) });
  view = mountExplainerView({ container, controller: ctrl, document: doc, window: null });
  await ctrl.refresh();
  const more = findAll(view.elements.stream, (n) => n.getAttribute?.('data-action') === 'load-older')[0];
  assert.ok(more);
  assert.equal(more.textContent, T.earlier(30));
  const answer = view.elements.stream.querySelector('[data-ev-id="e32"]');
  const retry = answer.querySelector('button');
  retry.focus();
  more.click();
  await settle();
  assert.ok(requests.some((r) => r.path === '/api/explain/session?eid=main&limit=30&offset=0'));
  assert.deepEqual(ctrl.state.events.map((e) => e.id), ['e1', 'e31', 'e32']);
  assert.equal(view.elements.stream.querySelector('[data-ev-id="e32"]'), answer);
  assert.equal(doc.activeElement, retry, 'prepend preserves focus in the retained row');
  ctrl.patchEvent('e32', { text: 'new version' });
  assert.notEqual(view.elements.stream.querySelector('[data-ev-id="e32"]'), answer);
  assert.match(view.elements.stream.querySelector('[data-ev-id="e32"]').textContent, /new version/);
  assert.equal(ctrl.state.hasMoreBefore, false);
  assert.equal(findAll(view.elements.stream, (n) => n.getAttribute?.('data-action') === 'load-older').length, 0);
  view.dispose();
  ctrl.close();
});

test('Chat renders paged and live compaction boundaries as actionless dividers', async (t) => {
  const watch = watchRecorder();
  const early = { id: 'compact:early', role: 'compaction_boundary', ts: 2 };
  const terminal = { id: 'compact:terminal', role: 'compaction_boundary', ts: 4 };
  const row = (turn_id, role, ts) => ({ id: `${turn_id}:${role}`, turn_id, role, ts, text: `${turn_id} ${role}` });
  const newest = [row('new', 'user', 3), row('new', 'assistant', 4)];
  let releasePage;
  let holdPage = false;
  const { api, requests } = recordingApi({
    '/api/explain/session': async ({ path }) => {
      if (holdPage) await new Promise((resolve) => { releasePage = resolve; });
      return jsonResponse(path.includes('offset=0')
        ? { events: [row('first', 'user', 1), row('first', 'assistant', 1), early, row('old', 'user', 2), row('old', 'assistant', 2)], offset: 0, total: 6 }
        : { events: newest, offset: 4, total: 6, has_more_before: true });
    },
    'POST /api/explain/ask': { job: job('manual-compact', 'running') },
  });
  const doc = createFakeDocument(), container = doc.createElement('div');
  doc.body.appendChild(container);
  let view;
  const ctrl = createExplainerController({ api, watchFactory: watch.factory, onStateChange: (s) => view?.render(s) });
  view = mountExplainerView({ container, controller: ctrl, document: doc, window: null });
  t.after(() => { view.dispose(); ctrl.close(); });
  await ctrl.refresh();
  await ctrl.loadOlder();
  const stream = view.elements.stream;
  const ids = () => [...stream.querySelectorAll('[data-ev-id]')].map((node) => node.dataset.evId);
  assert.deepEqual(ids(), ['first:user', 'first:assistant', early.id, 'old:user', 'old:assistant', 'new:user', 'new:assistant']);
  const [source] = watch.sources;
  source.emit('open');
  container.querySelector('.ex-compact-btn').click();
  await settle();
  assert.equal(requests.find((r) => r.method === 'POST' && r.path === '/api/explain/ask').body.question, '/compact');
  holdPage = true;
  source.emit('message', frame({ type: 'explain_stream_refresh', reason: 'turn_started' }));
  const sessionReads = () => requests.filter((r) => r.path.startsWith('/api/explain/session')).length;
  const readsBefore = sessionReads();
  const complete = { type: 'explain_compact', eid: 'main', boundary: terminal, anchor_turn_id: 'new', after_turn: true };
  source.emit('message', frame({ type: 'explain_runtime_status', status: { phase: 'compacting' } }));
  assert.equal(stream.querySelectorAll('.ex-compact-divider').length, 1, 'a start/status frame is not a completed compaction');
  source.emit('message', frame(complete));
  source.emit('message', frame(complete));
  assert.equal(ids().at(-1), terminal.id);
  assert.equal(sessionReads(), readsBefore, 'completion is rendered directly from the watch frame');
  const dividers = [...stream.querySelectorAll('.ex-compact-divider')];
  assert.deepEqual(dividers.map((node) => node.textContent), ['compacted', 'compacted']);
  for (const node of dividers) {
    assert.equal(node.querySelectorAll('button, details, [data-action]').length, 0);
    assert.equal(node.classList.contains('cc-turn'), false);
  }
  releasePage();
  await settle();
  assert.equal(stream.querySelectorAll('.ex-compact-divider').length, 1);
  assert.equal(ids().at(-1), terminal.id, 'an older in-flight page cannot erase the newly rendered divider');
});

test('scroller: following vs reading, anchor-preserving prepend, beforeHide/afterShow restore', () => {
  const vp = { scrollTop: 600, clientHeight: 400, scrollHeight: 1000 };
  let anchors = [{ id: 'a', top: -50, bottom: 10 }, { id: 'b', top: 10, bottom: 200 }];
  const frames = [];
  const ui = [];
  const scroller = createExplainScroller({
    measureViewport: () => ({ ...vp }),
    setScrollTop: (top) => { vp.scrollTop = top; },
    measureAnchors: () => anchors,
    onUiChange: (u) => ui.push(u),
    requestFrame: (fn) => frames.push(fn),
  });
  vp.scrollHeight = 1300;
  assert.equal(scroller.commitAfterRender(undefined), 900);
  assert.equal(scroller.mode, 'following');
  // An upward scroll beyond 24px enters reading; new content then never moves the reader.
  vp.scrollTop = 500;
  assert.equal(scroller.onUserScroll(), 'reading');
  vp.scrollHeight = 1600;
  assert.equal(scroller.commitAfterRender(undefined), null);
  assert.equal(scroller.noteNewContent(), null);
  assert.equal(vp.scrollTop, 500);
  assert.equal(ui.at(-1).hasNew, true);
  assert.equal(scroller.commitAfterRender('keep', 480), 480);
  // Prepend: anchor "a" moves down by 300px; scrollTop compensates by the same amount.
  vp.scrollTop = 500;
  scroller.prependKeepingAnchor(() => {
    vp.scrollHeight = 1900;
    anchors = [{ id: 'x', top: -300, bottom: -250 }, { id: 'a', top: 250, bottom: 310 }];
  });
  assert.equal(vp.scrollTop, 800);
  assert.equal(scroller.mode, 'reading');
  // Hide/show keeps the reading position via the anchor.
  anchors = [{ id: 'a', top: -50, bottom: 10 }];
  const snap = scroller.beforeHide();
  assert.deepEqual({ mode: snap.mode, anchorId: snap.anchorId, anchorOffset: snap.anchorOffset }, { mode: 'reading', anchorId: 'a', anchorOffset: -50 });
  anchors = [{ id: 'a', top: 150, bottom: 210 }];
  scroller.afterShow();
  assert.equal(frames.length, 1);
  frames.shift()();
  frames.shift()();
  assert.equal(vp.scrollTop, 1000);
  // Scrolling back near the bottom returns to following; wheel up enters reading again.
  vp.scrollTop = 1500;
  vp.scrollHeight = 1900;
  assert.equal(scroller.onUserScroll(), 'following');
  assert.equal(scroller.onWheel(-10), 'reading');
  assert.equal(scroller.scrollToBottom(), 1500);
  assert.equal(scroller.mode, 'following');
  assert.throws(() => createExplainScroller({ stickyThresholdPx: -1 }), TypeError);
  assert.throws(() => scroller.prependKeepingAnchor(5), TypeError);
});

test('cancel, retry, attempt switch and stop-task send the exact legacy requests', async () => {
  const { api, requests } = recordingApi({
    'POST /api/explain/job/cancel': { ok: true, job: job('job_c', 'canceled', { updated_at: 9 }) },
    'POST /api/explain/turn/retry': { ok: true, job: job('job_r', 'running', { updated_at: 10 }), context_warning: 'partial context' },
    'POST /api/explain/turn/attempt': { ok: true },
    'POST /api/explain/runtime/stop-task': { ok: true },
  });
  const watch = watchRecorder();
  const ctrl = createExplainerController({ api, watchFactory: watch.factory });
  watch.sources[0].emit('open');
  watch.sources[0].emit('message', frame({ type: 'explain_job', ...job('job_c', 'running', { updated_at: 2 }) }));
  await ctrl.cancelActiveJob('job_c');
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/job/cancel').body, { job_id: 'job_c' });
  assert.equal(ctrl.state.activeJob, null);
  await ctrl.saveConfig({ main_effort: 'high' });
  await ctrl.retryTurn('t1', 'with_current_model');
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/turn/retry').body, {
    eid: 'main', turn_id: 't1', mode: 'with_current_model', background: true, model_alias: 'opus', effort: 'high',
  });
  assert.equal(ctrl.state.contextWarning, 'partial context');
  // A running job blocks another retry client-side.
  assert.equal((await ctrl.retryTurn('t1')).reason, 'busy');
  watch.sources[0].emit('message', frame({ type: 'explain_job', ...job('job_r', 'completed', { updated_at: 11 }) }));
  await ctrl.switchAttempt('t1', 2);
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/turn/attempt').body, { eid: 'main', turn_id: 't1', version: 2 });
  assert.equal((await ctrl.switchAttempt('t1', 0)).kind, 'validation');
  await ctrl.interrupt();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/runtime/stop-task').body, { eid: 'main', task_id: '__interrupt__' });
  ctrl.close();
});

test('mountExplainer: activation loads legacy endpoints, the start button posts /api/explain/ask and a [data-turn-id] turn appears', async () => {
  const doc = createFakeDocument();
  const panel = doc.createElement('section');
  panel.id = 'explainer-panel';
  doc.body.appendChild(panel);
  const watch = watchRecorder();
  const { api, requests } = recordingApi({ 'POST /api/explain/ask': { ok: true, job: job('job_e2e', 'running') } });
  const explainer = mountExplainer({ container: panel, api, watchFactory: watch.factory, document: doc, window: null });
  assert.equal(findAll(doc.head, (n) => n.getAttribute?.('href') === '/static/explainer/explainer.css').length, 1);
  explainer.setVisible(false);
  assert.equal(watch.sources.length, 0, 'nothing connects before activation');
  const activated = explainer.setVisible(true);
  assert.equal(explainer.setVisible(true), activated, 'concurrent visibility reports share activation');
  await activated;
  await settle();
  assert.equal(watch.sources.filter((source) => source.url.startsWith('/api/explain/watch')).length, 1);
  explainer.setVisible(false);
  await explainer.setVisible(true);
  assert.equal(requests.filter((r) => r.path === '/api/explain/session?eid=main&limit=30').length, 1);
  assert.equal(watch.sources[0].closed, false, 'ordinary hide keeps the watch');
  assert.ok(requests.some((r) => r.path === '/api/explain/config'));
  assert.ok(requests.some((r) => r.path === '/api/explain/session?eid=main&limit=30'));
  assert.ok(requests.some((r) => r.path === '/api/explain/job?eid=main'));
  watch.sources[0].emit('open');
  const draft = panel.querySelector('[data-role="explainer-draft"]');
  const start = panel.querySelector('[data-action="explainer-start"]');
  draft.value = 'What is spectral radius?';
  draft.dispatch('input');
  start.click();
  await settle();
  assert.equal(requests.find((r) => r.path === '/api/explain/ask').body.question, 'What is spectral radius?');
  const turn = panel.querySelector('[data-turn-id]');
  assert.ok(turn, 'pending turn is addressable once the job is acknowledged');
  assert.equal(turn.getAttribute('data-turn-id'), 'job_e2e');
  assert.equal(draft.value, '');
  // The streamed answer replaces the pending marker with the assistant turn.
  watch.sources[0].emit('message', frame({ type: 'explain_update', eid: 'main', new_event: { id: 'job_e2e:assistant', role: 'assistant', text: 'ρ(A) = max |λ|', turn_id: 'turn-1' } }));
  watch.sources[0].emit('message', frame({ type: 'explain_job', ...job('job_e2e', 'completed', { updated_at: 2 }) }));
  assert.equal(panel.querySelector('[data-turn-id="turn-1"]')?.tagName, 'SECTION');
  assert.equal(findAll(panel, (n) => n.getAttribute?.('data-turn-id') === 'job_e2e').length, 0);
  // Second mount reuses the stylesheet link.
  ensureExplainerStyles(doc);
  assert.equal(findAll(doc.head, (n) => n.getAttribute?.('data-explainer-css') !== null).length, 1);
  explainer.dispose();
  assert.equal(watch.sources[0].closed, true);
});

test('sendContext merges a preview selection, resolves candidate sessions and auto-sends terminal selections', async () => {
  const { api, requests } = recordingApi({
    'POST /api/explain/preview/resolve': { complete: true, candidates: [{ sid: 's1', title: 'Paper session', reason: 'file_evidence', online: true, can_inquire: true }], recommended_sid: 's1' },
    'POST /api/explain/ask': { ok: true, job: job('job_s', 'running') },
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const explainer = mountExplainer({ container, api, watchFactory: watchRecorder().factory, document: doc, window: null });
  explainer.controller.addImage({ data: 'data:image/png;base64,PASTED', media_type: 'image/png' });
  const ok = explainer.sendContext({
    selected_text: 'lemma 3', quoted_claim: 'lemma 3', source_label: 'paper.pdf',
    preview_ref: { kind: 'workspace_file', rel_path: 'paper.pdf' }, images: [{ data: 'data:image/png;base64,BOX', media_type: 'image/png' }],
    iframe_path: '/secret', autoSend: true,
  }, { noAutoSend: true });
  assert.equal(ok, true);
  await settle();
  const pending = explainer.controller.state.pending;
  assert.deepEqual(pending.images.map((i) => i.data), ['data:image/png;base64,PASTED']);
  assert.deepEqual(pending.previewImages.map((i) => i.data), ['data:image/png;base64,BOX']);
  assert.equal(pending.iframe_path, undefined);
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/preview/resolve').body, { kind: 'workspace_file', rel_path: 'paper.pdf' });
  assert.equal(pending.previewLookup.status, 'ready');
  assert.equal(pending.previewLookup.sid, 's1');
  assert.equal(requests.some((r) => r.path === '/api/explain/ask'), false, 'noAutoSend suppresses auto-send');
  const select = findAll(container, (n) => n.tagName === 'SELECT')[0];
  assert.ok(select);
  explainer.controller.selectPreviewCandidate('');
  await explainer.controller.submitAsk('Explain');
  const body = requests.find((r) => r.path === '/api/explain/ask').body;
  assert.equal(body.preview_candidate_sid, '');
  assert.deepEqual(body.preview_ref, { kind: 'workspace_file', rel_path: 'paper.pdf' });
  assert.equal(body.images.length, 2);
  // A terminal selection drops preview_ref and auto-sends.
  explainer.sendContext({ selected_text: 'ls -la', source_label: T.labelTerminalSelection, source_sid: 'sid-t', preview_ref: { kind: 'workspace_file', rel_path: 'x' }, autoSend: true });
  await settle();
  explainer.controller.state.jobs.forEach(() => {});
  explainer.dispose();
});

test('note drafts: approve writes via /api/explain/note/approve and dismiss folds via /api/explain/note/dismiss', async () => {
  const draft = { title: 'Spectral radius', rel_path: 'Math/Spectral.md', content: '# Spectral', versions: [{ v: 1 }, { v: 2 }], active_v: 2 };
  const { api, requests } = recordingApi({
    '/api/explain/session': { events: [{ id: 'np1', role: 'note_proposal', text: 'Draft ready', draft }], total: 1, offset: 0 },
    'POST /api/explain/note/approve': { ok: true, note: { rel_path: 'Math/Spectral.md' }, updated_event: { id: 'np1', role: 'note_proposal', approved_rel: 'Math/Spectral.md', text: 'saved' } },
    'POST /api/explain/note/dismiss': { ok: true, updated_event: { id: 'np1', role: 'note_proposal', dismissed: true, skipped_draft: draft } },
    'POST /api/explain/note/version': { ok: true, updated_event: { id: 'np1', role: 'note_proposal', draft: { ...draft, active_v: 1 } } },
    '/api/kb/notes': { notes: [{ rel_path: 'Math/Spectral.md', title: 'Spectral' }] },
    '/api/kb/manual/note': { rel_path: 'Math/Spectral.md', title: 'Spectral', content: 'x', backlinks: [] },
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const explainer = mountExplainer({ container, api, watchFactory: watchRecorder().factory, document: doc, window: null });
  await explainer.setVisible(true);
  await settle();
  const versionBtn = findAll(container, (n) => n.getAttribute?.('data-version') === '1')[0];
  versionBtn.click();
  await settle();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/note/version').body, { eid: 'main', event_id: 'np1', version: 1 });
  const dismiss = container.querySelector('[data-action="note-dismiss"]');
  dismiss.click();
  await settle();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/note/dismiss').body, { eid: 'main', event_id: 'np1' });
  assert.equal(explainer.controller.state.events[0].dismissed, true);
  // The dismissed draft is folded; open it and approve with edited content.
  const fold = findAll(container, (n) => n.tagName === 'DETAILS' && n.classList.contains('ex-fold'))[0];
  fold.open = true;
  fold.dispatch('toggle');
  container.querySelector('[data-role="note-content"]').value = '# Edited';
  container.querySelector('[data-action="note-approve"]').click();
  await settle(6);
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/note/approve').body, { rel_path: 'Math/Spectral.md', content: '# Edited', eid: 'main', event_id: 'np1' });
  assert.equal(explainer.view.tab, 'kb');
  assert.ok(requests.some((r) => r.path === '/api/kb/manual/note?target=Math%2FSpectral.md'));
  explainer.dispose();
});

test('event actions: failed-turn delete requires confirmation and context exclusion applies the server result', async () => {
  const { api, requests } = recordingApi({
    '/api/explain/session': {
      events: [
        { id: 'u1', role: 'user', text: 'broken', job_state: 'failed', turn_id: 'tf' },
        { id: 'e1', role: 'system_error', text: 'upstream 500', reply_to_event_id: 'u1' },
        { id: 'u2', role: 'user', text: 'fine', context_excludable: true, context_turn_id: 'a2' },
        { id: 'a2', role: 'assistant', text: 'answer', context_excludable: true, context_turn_id: 'a2', turn_id: 't2' },
      ], total: 4, offset: 0,
    },
    'POST /api/explain/event/delete': { ok: true, eid: 'main', event_ids: ['u1', 'e1'], turn_id: 'u1' },
    'POST /api/explain/event/context': { ok: true, eid: 'main', event_ids: ['u2', 'a2'], context_turn_id: 'a2', excluded: true },
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const explainer = mountExplainer({ container, api, watchFactory: watchRecorder().factory, document: doc, window: null });
  await explainer.setVisible(true);
  await settle();
  const failed = container.querySelector('[data-failed-turn-id="u1"]');
  assert.equal(failed.getAttribute('data-turn-id'), 'tf');
  failed.querySelector('[data-action="delete-failed"]').click();
  await settle();
  container.querySelector('[data-action="confirm-no"]').click();
  await settle();
  assert.equal(requests.some((r) => r.path === '/api/explain/event/delete'), false, 'declined confirmation sends nothing');
  container.querySelector('[data-failed-turn-id="u1"] [data-action="delete-failed"]').click();
  await settle();
  container.querySelector('[data-action="confirm-yes"]').click();
  await settle();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/event/delete').body, { eid: 'main', event_id: 'tf' });
  assert.deepEqual(explainer.controller.state.events.map((e) => e.id), ['u2', 'a2']);
  container.querySelector('[data-action="context-exclude"]').click();
  await settle();
  assert.deepEqual(requests.find((r) => r.path === '/api/explain/event/context').body, { eid: 'main', event_id: 'a2', excluded: true });
  assert.ok(container.querySelector('[data-context-turn-id="a2"]'));
  explainer.dispose();
});

test('knowledge base: folder tree, reading view with properties and backlinks, and backlink navigation', async () => {
  const notes = [
    { rel_path: 'Math/Linear/Spectral.md', title: 'Spectral radius', tags: ['linalg'] },
    { rel_path: 'Math/Norms.md', title: 'Norms' },
    { rel_path: 'Inbox.md', title: 'Inbox' },
  ];
  const noteBodies = {
    'Math/Linear/Spectral.md': {
      rel_path: 'Math/Linear/Spectral.md', title: 'Spectral radius', tags: ['linalg'], category: 'Math', frontmatter: { created: '2026-01-01' },
      content: '---\ntitle: x\n---\nSee [[Norms]] and <img src=x onerror=alert(1)>', backlinks: [{ src_rel: 'Math/Norms.md', title: 'Norms' }],
    },
    'Math/Norms.md': { rel_path: 'Math/Norms.md', title: 'Norms', content: 'norms', backlinks: [] },
  };
  const { api, requests } = recordingApi({
    '/api/kb/notes': { notes, profile: null, profile_error: '' },
    '/api/kb/manual/note': ({ path }) => {
      const target = decodeURIComponent(path.split('target=')[1]);
      const body = noteBodies[target] ?? Object.values(noteBodies).find((n) => n.title === target);
      return body ? jsonResponse(body) : jsonResponse({ detail: 'missing' }, 404);
    },
  });
  const tree = buildFolderTree(notes);
  assert.deepEqual([...tree.dirs.keys()], ['Math']);
  assert.deepEqual([...tree.dirs.get('Math').dirs.keys()], ['Linear']);
  assert.equal(tree.files[0].rel_path, 'Inbox.md');
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const notices = [];
  const md = createMarkdownRenderer({ kit, window: null });
  const kb = mountKbBrowser({ api, kit, md, confirm: async () => true, notify: (t) => notices.push(t), ResizeObserver: null });
  doc.body.appendChild(kb.element);
  await kb.refreshNotes();
  const dirRow = kb.element.querySelector('[data-dir="Math"]');
  assert.ok(dirRow);
  assert.ok(kb.element.querySelector('[data-dir="Math/Linear"]'));
  dirRow.click();
  assert.equal(dirRow.getAttribute('aria-expanded'), 'false');
  kb.element.querySelector('[data-rel="Math/Linear/Spectral.md"]').click();
  await settle();
  const page = kb.element.querySelector('[data-note-rel="Math/Linear/Spectral.md"]');
  assert.ok(page);
  assert.equal(page.querySelector('.ob-title').textContent, 'Spectral radius');
  assert.match(page.querySelector('.ob-props').textContent, /#linalg/);
  assert.match(page.querySelector('.ob-props').textContent, /2026-01-01/);
  const content = page.querySelector('.ob-content');
  assert.doesNotMatch(content.textContent, /title: x/, 'frontmatter is stripped from the body');
  assert.equal(findAll(content, (n) => n.tagName === 'IMG').length, 0, 'raw HTML in a note never becomes an element');
  const wiki = content.querySelector('[data-wiki-target="Norms"]');
  assert.ok(wiki, 'wikilinks become navigation buttons');
  assert.match(page.querySelector('.ob-backlinks').textContent, /反向链接 1/);
  page.querySelector('[data-backlink="Math/Norms.md"]').click();
  await settle();
  assert.ok(kb.element.querySelector('[data-note-rel="Math/Norms.md"]'));
  assert.ok(requests.some((r) => r.path === '/api/kb/manual/note?target=Math%2FNorms.md'));
  // Editing saves through /api/kb/note/update with the old and new paths.
  kb.element.querySelector('[data-action="kb-edit"]').click();
  kb.element.querySelector('[data-role="kb-edit-path"]').value = 'Math/Norms2.md';
  kb.element.querySelector('[data-role="kb-edit-path"]').dispatch('input');
  kb.element.querySelector('[data-action="kb-save"]').click();
  await settle();
  assert.deepEqual(requests.find((r) => r.path === '/api/kb/note/update').body, { old_rel_path: 'Math/Norms.md', rel_path: 'Math/Norms2.md', content: 'norms' });
  assert.ok(notices.length >= 1);
  assert.equal(allNodes(kb.element).every((n) => (n.innerHTMLWrites ?? 0) === 0), true);
  kb.dispose();
});

test('knowledge graph renders SVG nodes and edges through createElementNS without innerHTML', async () => {
  const data = {
    nodes: [
      { id: 'Math/A.md', title: '<b>A</b>', degree: 2 },
      { id: 'Math/B.md', title: 'B', degree: 1 },
      { id: 'concept:x', title: 'X', node_type: 'concept', degree: 1 },
    ],
    edges: [{ source: 'Math/A.md', target: 'Math/B.md' }, { source: 'Math/A.md', target: 'concept:x' }, { source: 'Math/A.md', target: 'missing' }],
    graphiti_active: true, graphiti_queried: false,
  };
  const model = buildGraphModel(data);
  assert.equal(model.edges.length, 2);
  assert.equal(model.neighbors[0].size, 2);
  const before = model.nodes.map((n) => [n.x, n.y]);
  const alpha = stepForceLayout(model, 1, () => 0.5);
  assert.ok(alpha < 1);
  assert.notDeepEqual(model.nodes.map((n) => [n.x, n.y]), before);
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const box = doc.createElement('div');
  const frames = [];
  const opened = [];
  let profileOpened = 0;
  const graph = mountKbGraph({
    container: box, data, kit, currentId: 'Math/A.md', onOpenNote: (id) => opened.push(id), onOpenProfile: () => profileOpened++,
    requestFrame: (fn) => { frames.push(fn); return frames.length; }, cancelFrame: () => {}, ResizeObserver: null,
  });
  const svg = box.querySelector('svg');
  assert.ok(svg);
  assert.equal(findAll(svg, (n) => n.tagName === 'CIRCLE').length, 3);
  assert.equal(findAll(svg, (n) => n.tagName === 'LINE').length, 2);
  assert.equal(findAll(svg, (n) => n.tagName === 'TEXT')[0].textContent, '<b>A</b>');
  assert.equal(findAll(svg, (n) => n.tagName === 'B').length, 0);
  assert.match(box.querySelector('.ob-graph-note').textContent, /未查询/);
  frames.shift()();
  const nodeB = svg.querySelector('[data-node-id="Math/B.md"]');
  svg.dispatch('pointerdown', { target: nodeB, clientX: 0, clientY: 0, pointerId: 1 });
  svg.dispatch('pointerup', { target: nodeB });
  assert.deepEqual(opened, ['Math/B.md']);
  const concept = svg.querySelector('[data-node-id="concept:x"]');
  svg.dispatch('pointerdown', { target: concept, clientX: 0, clientY: 0, pointerId: 1 });
  svg.dispatch('pointerup', { target: concept });
  assert.equal(profileOpened, 1);
  assert.equal(allNodes(box).every((n) => (n.innerHTMLWrites ?? 0) === 0), true);
  graph.stop();
});

test('XSS negative controls: stream text, quotes, tool output and source labels stay text', async () => {
  const payload = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>';
  const { api } = recordingApi({
    '/api/explain/session': {
      events: [
        { id: 'u1', role: 'user', text: payload, quoted: payload, source_label: payload, turn_id: 't1' },
        { id: 'a1', role: 'assistant', turn_id: 't1', blocks: [{ type: 'text', text: payload }, { type: 'tool_use', name: payload, input: { command: payload }, result: { text: payload } }] },
        { id: 's1', role: 'system_note', text: payload },
      ], total: 3, offset: 0,
    },
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const explainer = mountExplainer({ container, api, watchFactory: watchRecorder().factory, document: doc, window: null });
  await explainer.setVisible(true);
  await settle();
  const stream = explainer.view.elements.stream;
  assert.match(stream.textContent, /<img src=x onerror=/);
  assert.equal(findAll(stream, (n) => n.tagName === 'IMG' || n.tagName === 'SCRIPT').length, 0);
  assert.equal(allNodes(container).every((n) => (n.innerHTMLWrites ?? 0) === 0), true);
  assert.equal(globalThis.__xss, undefined);
  explainer.dispose();
});

test('markdown adapter: sanitized renderer output becomes DOM without innerHTML and falls back to text', () => {
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const calls = [];
  const fake = { toNodes(src, opts) { calls.push(opts); const p = doc.createElement('p'); p.textContent = src; return p; } };
  const md = createMarkdownRenderer({ kit, markdownDom: fake, window: null });
  const box = doc.createElement('div');
  assert.equal(md.render(box, 'hello [[Target|alias]]', { wiki: () => () => {} }), true);
  assert.equal(calls[0].doc, true);
  assert.equal(calls[0].latexDelims, true);
  assert.equal(typeof calls[0].wiki, 'function');
  const plain = createMarkdownRenderer({ kit, window: null });
  const box2 = doc.createElement('div');
  assert.equal(plain.render(box2, '<b>x</b>\n\n[[Note]]', { wiki: (t) => () => t }), false);
  assert.equal(findAll(box2, (n) => n.tagName === 'B').length, 0);
  assert.ok(box2.querySelector('[data-wiki-target="Note"]'));
  assert.equal(allNodes(box2).every((n) => (n.innerHTMLWrites ?? 0) === 0), true);
});

test('composer: typing survives menu toggles and context picker refs reach the ask body', async () => {
  const { api, requests } = recordingApi({
    '/api/explain/context-picker': { ok: true, items: [{ sid: 'sess-1', title: 'Paper review', rel: 'papers', mtime: 0, live: true }] },
    'POST /api/explain/ask': { ok: true, job: job('job_c', 'running') },
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const watch = watchRecorder();
  const explainer = mountExplainer({ container, api, watchFactory: watch.factory, document: doc, window: null });
  await explainer.setVisible(true);
  await settle();
  watch.sources[0].emit('open');
  await settle();
  const draft = container.querySelector('[data-role="explainer-draft"]');
  draft.value = 'typed but not re-rendered';
  draft.dispatch('input');
  container.querySelector('[data-action="context-picker"]').click();
  await settle();
  assert.equal(draft.value, 'typed but not re-rendered', 'opening a menu never resets live input');
  assert.ok(requests.some((r) => r.path === '/api/explain/context-picker'));
  container.querySelector('[data-ctx-sid="sess-1"]').click();
  const dirInput = container.querySelector('[data-role="context-dir"]');
  dirInput.value = '../escape';
  container.querySelector('[data-action="context-add-dir"]').click();
  assert.equal(explainer.controller.state.notice.text, T.pickerInvalidPath);
  dirInput.value = 'notes/week1';
  container.querySelector('[data-action="context-add-dir"]').click();
  assert.deepEqual(explainer.controller.state.pending.context_refs.map((r) => r.kind), ['session', 'dir']);
  container.querySelector('[data-action="explainer-start"]').click();
  await settle();
  const ask = requests.find((r) => r.path === '/api/explain/ask').body;
  assert.equal(ask.question, 'typed but not re-rendered');
  assert.deepEqual(ask.context_refs, [
    { kind: 'session', sid: 'sess-1', title: 'Paper review' },
    { kind: 'dir', rel_path: 'notes/week1', label: 'week1' },
  ]);
  assert.equal(draft.value, '');
  explainer.dispose();
});

test('native remediation_draft proposals render, fold/unfold, snapshot command before confirm, while retired flat fields stay inert', async () => {
  const sessionEvents = [
    {
      id: 'native-proposals', role: 'assistant', text: 'Proposals payload answer',
      proposals: [
        {
          kind: 'remediation_draft', proposal_id: 'p1', status: 'pending', version: 2,
          payload: { target_sid: 'abcdef123456', summary: 'Fix race in worker', evidence: 'line 42', command: 'initial fix cmd' },
        },
        {
          kind: 'remediation_draft', proposal_id: 'p2', skipped: true, status: 'pending',
          payload: { target_sid: '999988887777', summary: 'Optional cleanup', command: 'cleanup cmd' },
        },
        {
          kind: 'remediation_draft', proposal_id: 'p3', status: 'sent', version: 1,
          payload: { target_sid: 'cd5646130000', summary: 'Already dispatched', command: 'dispatched cmd' },
        },
      ],
    },
    { id: 'user-held', role: 'user', text: 'Held question' },
    { id: 'held', role: 'assistant', held: true, verdict_reason: 'legacy held verdict', context_excludable: true },
    { id: 'user-excluded', role: 'user', text: 'Excluded held question', context_turn_id: 't1', context_excluded: true },
    { id: 'held-excluded', role: 'assistant', held: true, verdict_reason: 'legacy excluded verdict', context_turn_id: 't1', context_excludable: true, context_excluded: true },
  ];
  const { api, requests } = recordingApi({
    '/api/explain/session': () => jsonResponse({ events: sessionEvents, total: sessionEvents.length, offset: 0 }),
    '/api/explain/remediate/fold': ({ body }) => jsonResponse({ ok: true, action: body.action }),
    '/api/explain/remediate': () => jsonResponse({ ok: true, status: 'sent', result: { ok: true } }),
  });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const watch = watchRecorder();
  const explainer = mountExplainer({ container, api, watchFactory: watch.factory, document: doc, window: null });
  try {
    await explainer.setVisible(true);
    await settle();
    watch.sources[0].emit('open');
    await settle();
    const legacyEvent = {
      id: 'legacy-flat', role: 'assistant', text: 'Flat payload answer',
      verdict: 'source_error_suspected', verdict_reason: 'legacy flat verdict',
      remediation_draft: 'legacy flat command', remediation_active_v: 1,
      remediation_versions: [{ v: 1, command: 'legacy flat command' }, { v: 2, command: 'legacy revised command' }],
      inquiry: { status: 'draft', draft: 'legacy inquiry draft' },
      preview_review: { remediation: { draft: 'legacy preview draft' } },
    };
    watch.sources[0].emit('message', frame({ type: 'explain_update', eid: 'main', new_event: legacyEvent }));
    await settle();
    const flow = explainer.view.elements.stream;
    const flatTurn = flow.querySelector('[data-ev-id="legacy-flat"]');
    assert.match(flatTurn.textContent, /Flat payload answer/);
    assert.equal(findAll(flatTurn, (n) => n.tagName === 'TEXTAREA' || n.classList?.contains('ex-rem')
      || n.classList?.contains('ex-ver-bar') || n.getAttribute?.('data-action')?.startsWith('remediation-')).length, 0);
    assert.doesNotMatch(flatTurn.textContent, /legacy (?:flat|revised|inquiry|preview)|核查理由|整改草案/);

    const held = flow.querySelector('[data-ev-id="held"]');
    const excluded = flow.querySelector('[data-context-turn-id="t1"]');
    assert.match(held.querySelector('summary').textContent, /已弃用：Held question/);
    for (const turn of [held, excluded]) {
      const fold = turn.querySelector('details');
      fold.open = true;
      fold.dispatch('toggle');
    }
    assert.match(held.querySelector('.cc-ptext').textContent, /Held question/);
    assert.match(excluded.querySelector('.cc-excluded-content').textContent, /Excluded held question/);
    assert.ok(held.querySelector('[data-action="context-exclude"]'));
    assert.ok(excluded.querySelector('[data-action="context-restore"]'));
    assert.doesNotMatch(held.textContent, /legacy held verdict/);
    assert.doesNotMatch(excluded.textContent, /legacy excluded verdict/);

    // Native remediation_draft cards: pending (p1) + skipped/collapsed (p2) + sent read-only (p3).
    const propTurn = flow.querySelector('[data-ev-id="native-proposals"]');
    const p1Card = propTurn.querySelector('[data-proposal-id="p1"]');
    const p2Card = propTurn.querySelector('[data-proposal-id="p2"]');
    const p3Card = propTurn.querySelector('[data-proposal-id="p3"]');
    assert.ok(p1Card && p2Card && p3Card);
    assert.match(p1Card.textContent, /整改草案 · 待确认发送 · abcdef12/);
    assert.match(p1Card.textContent, /Fix race in worker/);
    assert.match(p1Card.textContent, /依据：line 42/);
    const ta = p1Card.querySelector('textarea');
    assert.equal(ta.value, 'initial fix cmd');
    assert.notEqual(ta.readOnly, true);
    const p3Ta = p3Card.querySelector('textarea.ex-rem-cmd');
    assert.equal(p3Ta.value, 'dispatched cmd');
    assert.equal(p3Ta.readOnly, true, 'sent remediation card textarea is read-only');
    assert.equal(p3Card.querySelector('[data-action="remediation-send"]'), null);

    // Skipped card toggles open and unskips via POST /api/explain/remediate/fold.
    const p2Head = p2Card.querySelector('[data-action="remediation-toggle"]');
    const p2Body = p2Card.querySelector('.cc-fold-body');
    assert.equal(p2Body.hidden, true);
    p2Head.click();
    assert.equal(p2Body.hidden, false);
    p2Card.querySelector('[data-action="remediation-unskip"]').click();
    await settle();
    assert.deepEqual(
      requests.filter((r) => r.path === '/api/explain/remediate/fold').map((r) => r.body),
      [{ eid: 'main', event_id: 'p2', action: 'unskip' }],
    );

    // Skip p1 -> posts action:'skip' to /api/explain/remediate/fold.
    p1Card.querySelector('[data-action="remediation-skip"]').click();
    await settle();
    assert.deepEqual(
      requests.filter((r) => r.path === '/api/explain/remediate/fold').at(-1).body,
      { eid: 'main', event_id: 'p1', action: 'skip' },
    );

    // Edit textarea, click send -> snapshots command before confirm; mutating textarea during confirm does not change posted command.
    ta.value = 'confirmed command v2';
    p1Card.querySelector('[data-action="remediation-send"]').click();
    await settle();
    assert.equal(requests.filter((r) => r.path === '/api/explain/remediate').length, 0, 'must wait for explicit confirmation');
    ta.value = 'late unconfirmed edit';
    const confirmYes = explainer.view.root.querySelector('[data-action="confirm-yes"]');
    assert.ok(confirmYes);
    confirmYes.click();
    await settle();
    const sentReqs = requests.filter((r) => r.path === '/api/explain/remediate');
    assert.equal(sentReqs.length, 1);
    assert.deepEqual(sentReqs[0].body, {
      action: 'send',
      eid: 'main',
      event_id: 'p1',
      target_sid: 'abcdef123456',
      version: 2,
      command: 'confirmed command v2',
    });

    assert.match(T.autoCompactTitle, /服务面板「策略」页/);
    assert.match(T.autoCompactNote, /服务面板「策略」页/);
  } finally {
    explainer.dispose();
  }
});

test('S-07: shared watch receives all backend-emitted named SSE events and updates controller', async () => {
  const sessionCalls = [];
  const { api } = recordingApi({
    '/api/explain/session': () => {
      sessionCalls.push(1);
      return jsonResponse({ events: [], total: 0, offset: 0 });
    },
  });
  const watch = watchRecorder();
  const ctrl = createExplainerController({
    api,
    watchFactory: watch.factory,
    connectOnInit: false,
  });
  ctrl.connectWatch();
  await ctrl.refresh();
  await settle();
  watch.sources[0].emit('open');
  await settle();
  const baseLoads = sessionCalls.length;

  watch.sources[0].emit('explain_config', frame({ main_route: 'reasoning', main_effort: 'high' }));
  assert.equal(ctrl.state.config?.main_route, 'reasoning');
  assert.equal(ctrl.state.config?.main_effort, 'high');

  watch.sources[0].emit('explain_note_draft', frame({ eid: 'main', event_id: 'n1', draft: { title: 'T' } }));
  await settle();
  assert.ok(sessionCalls.length > baseLoads, 'explain_note_draft triggers stream refresh');
  const afterNote = sessionCalls.length;

  watch.sources[0].emit('explain_remediation_draft', frame({ eid: 'main', proposal: { proposal_id: 'r1' } }));
  await settle();
  assert.ok(sessionCalls.length > afterNote, 'explain_remediation_draft triggers stream refresh');
  const afterRem = sessionCalls.length;

  watch.sources[0].emit('explain_event_deleted', frame({ eid: 'main', turn_id: 't1' }));
  await settle();
  assert.ok(sessionCalls.length > afterRem, 'explain_event_deleted triggers stream refresh');
  ctrl.close();
});

test('explainer modules use only catalog strings that exist and never touch innerHTML', () => {
  const dir = new URL('../explainer/', import.meta.url);
  const files = readdirSync(dir).filter((f) => f.endsWith('.js')).map((f) => new URL(f, dir));
  files.push(new URL('../views/explainer-view.js', import.meta.url));
  for (const file of files) {
    const src = readFileSync(file, 'utf8');
    assert.doesNotMatch(src, /\.(innerHTML|outerHTML)\s*=|insertAdjacentHTML|location\.reload/, String(file));
    for (const m of src.matchAll(/\bT\.([A-Za-z0-9_]+)/g)) assert.ok(m[1] in T, `${m[1]} missing (${file})`);
  }
  assert.ok(Object.isFrozen(T));
});

test('explainer.css styles body.win.win-explain popout controls and bounded popovers', () => {
  const css = readFileSync(new URL('../explainer/explainer.css', import.meta.url), 'utf8');
  assert.match(css, /body\.win\.win-explain\s+\.ex-bar\s*>\s*:is\(#exhide,\s*#expop\)\s*\{\s*display:\s*none\s*!important;/);
  assert.match(css, /body\.win\.win-explain\s+\.ex-bar\s*>\s*#exdock\s*\{\s*display:\s*inline-flex\s*!important;/);
  assert.match(css, /\.ex-cfg-pop\s*\{[^}]*overflow-y:\s*auto;/);
  assert.match(css, /\.ex-status-drawer\s*\{[^}]*overflow-y:\s*auto;/);
  const mobile = css.slice(css.indexOf(':where(:root.ws-touch-ui)'));
  assert.doesNotMatch(css, /@media\s*\(max-width:\s*820px\)/);
  assert.match(mobile, /\.ex-comp-bar\s*\{[^}]*--ctl-h:\s*var\(--ctl-md-h,\s*32px\)/);
  assert.match(mobile, /\.ex-comp-bar\s*>\s*\.ws-btn\s*\{[^}]*height:\s*var\(--ctl-md-h,\s*32px\)/);
  assert.match(mobile, /\.cc-link\.ws-btn,\s*(?:&\s*)?\.cc-link\s*\{[^}]*height:\s*var\(--ctl-sm-h,\s*26px\)/);
  assert.match(mobile, /\.ex-retry-split\s*\{[^}]*height:\s*var\(--ctl-sm-h,\s*26px\)/);
  assert.match(css, /\.cc-turn\s*\{[^}]*content-visibility:\s*auto;\s*contain-intrinsic-size:\s*auto\s+280px;/);
  assert.match(css, /\.cc-turn:is\(\.cc-live-turn,\s*\.cc-focus\),\s*\.cc-turn:has\(\.ex-retry-menu\)\s*\{\s*content-visibility:\s*visible;/);
});

test('initial activation absorbs in-flight watch_sync without duplicate session/config/job requests, while later resync still reloads', async () => {
  const watch = watchRecorder();
  const calls = [];
  let releaseSession;
  let releaseConfig;
  let releaseJobs;
  const sessionGate = new Promise((r) => { releaseSession = r; });
  const configGate = new Promise((r) => { releaseConfig = r; });
  const jobsGate = new Promise((r) => { releaseJobs = r; });
  let sessionCount = 0;

  const { api } = recordingApi({
    '/api/explain/session': async () => {
      sessionCount++;
      calls.push('session');
      if (sessionCount === 1) await sessionGate;
      return jsonResponse({ events: [{ id: `e${sessionCount}`, role: 'assistant', text: `ok-${sessionCount}` }], total: 1, offset: 0 });
    },
    '/api/explain/config': async () => {
      calls.push('config');
      if (calls.filter((c) => c === 'config').length === 1) await configGate;
      return jsonResponse({ model_alias: 'opus', main_effort: 'high', peer_inquiry_enabled: false });
    },
    '/api/explain/job': async () => {
      calls.push('job');
      if (calls.filter((c) => c === 'job').length === 1) await jobsGate;
      return jsonResponse({ jobs: [] });
    },
  });

  const ctrl = createExplainerController({ api, watchFactory: watch.factory, connectOnInit: false });
  ctrl.connectWatch();
  const pending = ctrl.refresh();
  // All three initial requests start in parallel before any of them settles.
  assert.deepEqual(calls.slice().sort(), ['config', 'job', 'session']);

  // Watch opens and sends initial watch_sync while refresh() is still in flight -> no duplicate fetch!
  watch.sources[0].emit('open');
  watch.sources[0].emit('message', frame({ type: 'explain_stream_refresh', reason: 'watch_sync', bus_epoch: 'ep-1' }));
  await settle();
  assert.equal(calls.filter((c) => c === 'session').length, 1);
  assert.equal(calls.filter((c) => c === 'config').length, 1);
  assert.equal(calls.filter((c) => c === 'job').length, 1);

  releaseSession();
  releaseConfig();
  releaseJobs();
  const initial = await pending;
  assert.equal(initial.ok, true);
  assert.equal(ctrl.state.events[0].text, 'ok-1');

  // Negative control: a watch_sync arriving AFTER initial load settles still reloads authoritatively.
  watch.sources[0].emit('message', frame({ type: 'explain_stream_refresh', reason: 'watch_sync', bus_epoch: 'ep-1' }));
  await settle();
  assert.equal(calls.filter((c) => c === 'session').length, 2);
  assert.equal(ctrl.state.events[0].text, 'ok-2');
  ctrl.close();

  // With absorbInitialWatchSync (used by mountExplainer().setVisible(true)), even a handshake watch_sync
  // arriving right after initial refresh() finishes is absorbed once; the next watch_sync reloads.
  const watch2 = watchRecorder();
  let s2 = 0;
  const { api: api2 } = recordingApi({
    '/api/explain/session': () => {
      s2++;
      return jsonResponse({ events: [{ id: `b${s2}`, role: 'assistant', text: `b-${s2}` }], total: 1, offset: 0 });
    },
  });
  const ctrl2 = createExplainerController({ api: api2, watchFactory: watch2.factory, connectOnInit: false });
  ctrl2.connectWatch();
  await ctrl2.refresh({ absorbInitialWatchSync: true });
  assert.equal(s2, 1);
  watch2.sources[0].emit('open');
  watch2.sources[0].emit('message', frame({ type: 'explain_stream_refresh', reason: 'watch_sync', bus_epoch: 'ep-2' }));
  await settle();
  assert.equal(s2, 1, 'first handshake watch_sync absorbed without redundant session reload');
  watch2.sources[0].emit('message', frame({ type: 'explain_stream_refresh', reason: 'watch_sync', bus_epoch: 'ep-2' }));
  await settle();
  assert.equal(s2, 2, 'subsequent watch_sync still reloads authoritatively');
  ctrl2.close();
});

test('mountExplainerView hoists route/peer controls into top .ex-bar whenever the pane width is < 640px on desktop and restores them when widened', () => {
  const doc = createFakeDocument();
  const panel = doc.createElement('section');
  panel.id = 'explainer-panel';
  panel.clientWidth = 414;
  doc.body.appendChild(panel);
  const roCallbacks = [];
  const win = {
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    addEventListener() {},
    removeEventListener() {},
    ResizeObserver: class {
      constructor(cb) { this.cb = cb; roCallbacks.push(cb); }
      observe() {}
      disconnect() {}
    },
  };
  const { api } = recordingApi();
  const explainer = mountExplainer({ container: panel, api, watchFactory: watchRecorder().factory, document: doc, window: win });
  const root = explainer.view.root;
  const header = explainer.view.elements.header;
  const compBar = panel.querySelector('.ex-comp-bar');
  const routePill = panel.querySelector('[data-action="route-menu"]');
  const peerToggle = panel.querySelector('[data-action="peer-inquiry"]');

  // Narrow desktop pane (414px, fine pointer, viewport > 820px): hoisted into top header.
  assert.equal(root.classList.contains('ex-mobile-top-controls'), true);
  assert.equal(routePill.parentNode, header);
  assert.equal(peerToggle.parentNode, header);
  assert.equal(routePill.hidden, false);

  // Switching to Knowledge tab hides hoisted chat controls in top header; returning restores them.
  explainer.view.switchTab('kb');
  assert.equal(routePill.hidden, true);
  assert.equal(peerToggle.hidden, true);
  explainer.view.switchTab('chat');
  assert.equal(routePill.hidden, false);
  assert.equal(peerToggle.hidden, false);

  // Dragging the desktop pane wide (>= 640px) returns controls to the bottom composer bar.
  panel.clientWidth = 720;
  root.clientWidth = 720;
  for (const cb of roCallbacks) cb();
  assert.equal(root.classList.contains('ex-mobile-top-controls'), false);
  assert.equal(routePill.parentNode, compBar);
  assert.equal(peerToggle.parentNode, compBar);

  // Shrinking back below 640px hoists them again.
  panel.clientWidth = 420;
  root.clientWidth = 420;
  for (const cb of roCallbacks) cb();
  assert.equal(root.classList.contains('ex-mobile-top-controls'), true);
  assert.equal(routePill.parentNode, header);
  assert.equal(peerToggle.parentNode, header);

  explainer.dispose();
});

test('a question being answered shows the live answer in its place, also when another question waits behind it', async () => {
  const event = (turn, role, extra = {}) => ({ id: `${turn}:${role}`, turn_id: turn, role, text: `${role} ${turn}`, status: 'done', ts: 1, ...extra });
  const events = [
    event('t1', 'user'), event('t1', 'assistant'),
    event('t2', 'user', { status: 'running' }), event('t2', 'assistant', { status: 'running', text: '' }),
    event('t3', 'user', { status: 'running' }), event('t3', 'assistant', { status: 'running', text: '' }),
  ];
  const { api } = recordingApi({ '/api/explain/session': { events, total: 6, offset: 0,
    runtime: { busy: true, active_turn_id: 't2', live_blocks: [{ type: 'text', text: 'writing' }] } } });
  const doc = createFakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  let view;
  const ctrl = createExplainerController({ api, connectOnInit: false, onStateChange: (s) => view?.render(s) });
  view = mountExplainerView({ container, controller: ctrl, document: doc, window: null });
  await ctrl.refresh();
  const inner = view.elements.stream.querySelector('.cc-flow-inner');
  const order = Array.from(inner.children).filter((n) => !n.hidden).map((n) => n.dataset.evId || n.getAttribute('data-live-turn-id') || '').filter(Boolean);
  assert.deepEqual(order, ['t1:user', 't1:assistant', 't2:user', 't2', 't3:user'], 'no empty answers, live answer under its own question');
  const cells = projectSessionPage(events);
  assert.equal(cells.byKey.get('t1').answer.id, 't1:assistant');
  assert.equal(cells.byKey.get('t2').answer, undefined);
  view.dispose();
  ctrl.close();
});

test('version controls skip versions without an answer and name the later turns each one keeps', () => {
  const ev = { active_version: 4, attempts_count: 4, attempts_meta: [
    { version_num: 1, status: 'done', later_turns: 3 }, { version_num: 2, status: 'canceled', later_turns: 0 },
    { version_num: 3, status: 'done', later_turns: 0 }, { version_num: 4, status: 'done', later_turns: 2 },
  ] };
  assert.deepEqual(turnVersions(ev), { numbers: [1, 3, 4], at: 2, later: T.laterTurns(1, 3) });
  assert.deepEqual(turnVersions({ ...ev, active_version: 1 }).later, T.laterTurns(3, 2), 'versions are named by their place, as the counter shows them');
  assert.deepEqual(turnVersions({ attempts_count: 2, active_version: 2 }).numbers, [1, 2]);
  assert.deepEqual(turnVersions({}).numbers, [1]);
});

test('zoomImage rejects unsafe URL schemes and enforces no-referrer on allowed images', async () => {
  const { createDomKit, zoomImage } = await import('../explainer/dom.js');
  const doc = createFakeDocument();
  const kit = createDomKit(doc);
  const host = doc.createElement('div');
  for (const bad of [
    'javascript:alert(1)',
    'data:image/svg+xml,<svg onload=alert(1)>',
    'data:text/html,<script>alert(1)</script>',
    '//evil.invalid/pic.png',
    'file:///etc/passwd',
    '',
  ]) {
    assert.equal(zoomImage(kit, host, bad, 'bad'), null, bad);
  }
  assert.equal(host.children.length, 0);

  const ok = zoomImage(kit, host, '/api/kb/asset/fig.png', 'Figure 1');
  assert.ok(ok);
  const img = ok.querySelector('img');
  assert.equal(img.src, '/api/kb/asset/fig.png');
  assert.equal(img.referrerPolicy, 'no-referrer');
  assert.equal(img.alt, 'Figure 1');
});
