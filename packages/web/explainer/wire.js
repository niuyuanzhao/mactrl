// Explainer wire protocol: route table, request-body builders and pure helpers shared by the
// controller, the stream view and the knowledge-base browser. No DOM access, no network I/O.
import { T } from './strings.js';

export const MAIN_EID = 'main';
export const COMPUTE_EID = 'compute';
export const PAGE_SIZE = 30;
export const MAX_CONTEXT_REFS = 12;
const MAX_QUOTE_CHARS = 1000;
const MAX_ATTACHED_FILE_CHARS = 60000;
const MAX_PREVIEW_REL_CHARS = 4096;

export const explainRoutes = Object.freeze({
  ask: '/api/explain/ask',
  job: '/api/explain/job',
  jobCancel: '/api/explain/job/cancel',
  session: '/api/explain/session',
  watch: '/api/explain/watch',
  watchSocket: '/ws/explain',
  config: '/api/explain/config',
  turnRetry: '/api/explain/turn/retry',
  turnAttempt: '/api/explain/turn/attempt',
  stopTask: '/api/explain/runtime/stop-task',
  notePreview: '/api/explain/note/preview',
  noteVersion: '/api/explain/note/version',
  noteApprove: '/api/explain/note/approve',
  noteDismiss: '/api/explain/note/dismiss',
  remediate: '/api/explain/remediate',
  remediateFold: '/api/explain/remediate/fold',
  eventDelete: '/api/explain/event/delete',
  eventContext: '/api/explain/event/context',
  contextPicker: '/api/explain/context-picker',
  previewResolve: '/api/explain/preview/resolve',
  explainAsset: '/api/explain/asset/',
  transcriptTurns: '/api/transcript/turns',
  kbNotes: '/api/kb/notes',
  kbNoteUpdate: '/api/kb/note/update',
  kbNoteDelete: '/api/kb/note/delete',
  kbGraph: '/api/kb/graph',
  kbMemory: '/api/kb/manual/memory',
  kbNote: '/api/kb/manual/note',
  kbContext: '/api/kb/manual/context',
  kbProfileRemove: '/api/kb/profile/remove',
  kbAsset: '/api/kb/asset/',
  leanVerify: '/api/lean/verify',
});

export const computeRoutes = Object.freeze({
  status: '/api/compute/status',
  jobs: '/api/compute/jobs',
  watch: '/api/compute/watch',
  inspect: '/api/compute/inspect',
  quick: '/api/compute/quick',
  eval: '/api/compute/eval',
  verify: '/api/compute/verify',
  matrix: '/api/compute/matrix',
  sage: '/api/compute/sage',
  julia: '/api/compute/julia',
  octave: '/api/compute/octave',
  leanVerify: '/api/compute/lean/verify',
  leanGoal: '/api/compute/lean/goal',
  library: '/api/compute/library',
  libraryItem: '/api/compute/library/',
  libraryRegister: '/api/compute/library/register',
  libraryCall: '/api/compute/library/call',
  libraryVerify: '/api/compute/library/verify',
  receipts: '/api/compute/receipts',
  receiptItem: '/api/compute/receipts/',
});

// Legacy watch messages arrive as unnamed `data:` frames carrying `type`; some servers frame the
// same payloads as named SSE events. The controller listens for every name below.
/** Read the job record from submit, wait/cancel, or SSE payloads. */
export function computeJobRecord(data) {
  const job = data?.job ?? data;
  return typeof job?.job_id === 'string' && job.job_id && typeof job.job_status === 'string' ? job : null;
}

export function isComputeJobActive(job) {
  return ['queued', 'running', 'cancelling', 'canceling'].includes(job?.job_status);
}

/** Unwrap a terminal job without losing its lifecycle or diagnostics. */
export function computeJobResult(job) {
  if (job?.result && typeof job.result === 'object') {
    return { ...job, ...job.result, job_id: job.job_id, job_status: job.job_status, running: false };
  }
  return job;
}

/** Shared status, cancellation and long-polling transport for Compute and Explainer. */
export function createComputeJobs({ api, watchFactory, timers = globalThis } = {}) {
  const jobs = new Map(), listeners = new Set(), terminal = new Map(), cancels = new Map();
  const lifetime = new AbortController();
  let status = {}, engines = {}, source, started = false, revision = 0, clock, statusFlight, statusOk = false;
  const signal = lifetime.signal;
  const snapshot = () => ({ status, engines, statusOk, jobs: Array.from(jobs.values()).reverse() });
  const publish = () => {
    if (signal.aborted) return;
    if (clock === undefined && [...jobs.values()].some(isComputeJobActive)) {
      clock = timers.setTimeout(() => { clock = undefined; publish(); }, 1000);
    } else if (clock !== undefined && ![...jobs.values()].some(isComputeJobActive)) {
      timers.clearTimeout(clock); clock = undefined;
    }
    const state = snapshot();
    for (const fn of listeners) fn(state);
  };
  function remember(data) {
    const job = computeJobRecord(data);
    if (!job) return null;
    const id = job.job_id, previous = jobs.get(id);
    // A wait or cancel reply may arrive after the terminal SSE frame. Never revive its row.
    if (isComputeJobActive(job) && terminal.has(id)) return terminal.get(id);
    if (isComputeJobActive(previous) && isComputeJobActive(job) && previous.updated_at > job.updated_at) return previous;
    const next = { ...previous, ...job, elapsed_ms: job.elapsed_ms ?? job.health?.elapsed_ms ?? previous?.elapsed_ms,
      observedAt: Date.now() };
    if (previous?.cancellable === false && previous?.cancel_reason && isComputeJobActive(next)) next.cancellable = false;
    if (!isComputeJobActive(next)) {
      terminal.set(id, next);
      if (terminal.size > 100) terminal.delete(terminal.keys().next().value);
    }
    jobs.delete(id); jobs.set(id, next);
    let n = 0;
    for (const record of [...jobs.values()].reverse()) if (!isComputeJobActive(record) && ++n > 12) jobs.delete(record.job_id);
    return next;
  }
  async function get(url) {
    try { return await api.getJson(url, { signal, cache: 'no-store' }); }
    catch (error) { return { ok: false, error: error?.message }; }
  }
  async function post(url, body, timeoutMs, requestSignal = signal) {
    try { return await api.postJson(url, body, { signal: requestSignal, timeoutMs }); }
    catch (error) { return { ok: false, error: error?.message }; }
  }
  function refresh() {
    if (statusFlight || signal.aborted) return statusFlight;
    const before = revision;
    statusFlight = get(computeRoutes.status).then((res) => {
      if (signal.aborted) return;
      statusOk = res.ok && res.data?.ok !== false;
      if (statusOk) {
        status = res.data || {};
        if (before === revision) {
          const runtime = Object.fromEntries(Object.entries(status).flatMap(([key, value]) => value?.runtime ? [[key === 'lean' ? 'lean4' : key, value.runtime]] : []));
          engines = { ...engines, ...runtime, ...status.engines };
          for (const job of status.active_jobs ?? []) remember(job);
        }
      }
      publish();
    }).finally(() => { statusFlight = undefined; });
    return statusFlight;
  }
  function start() {
    if (started || signal.aborted) return;
    started = true;
    void refresh();
    void get(`${computeRoutes.jobs}?status=all&limit=12`).then((res) => {
      if (signal.aborted || !res.ok) return;
      for (const job of [...(res.data?.jobs ?? [])].reverse()) if (!jobs.has(job.job_id)) remember(job);
      publish();
    });
    if (typeof watchFactory !== 'function') return;
    try { source = watchFactory(computeRoutes.watch); } catch { return; }
    const watch = source;
    for (const kind of ['compute_snapshot', 'watch_sync', 'resync', 'compute_job', 'compute_engine']) {
      watch.addEventListener(kind, (event) => {
        if (watch !== source || signal.aborted) return;
        let data;
        try { data = JSON.parse(event.data); } catch { return; }
        if (!data || typeof data !== 'object') return;
        revision++;
        if (kind !== 'compute_job' && kind !== 'compute_engine') {
          const active = data.active_jobs ?? [];
          const ids = new Set(active.map((job) => job.job_id));
          for (const job of jobs.values()) if (isComputeJobActive(job) && !ids.has(job.job_id)) jobs.delete(job.job_id);
          engines = data.engines || {};
          for (const job of active) remember(job);
        } else if (kind === 'compute_job') remember(data);
        else if (typeof data.engine === 'string' && data.runtime) engines = { ...engines, [data.engine]: data.runtime };
        publish();
      });
    }
    watch.addEventListener('error', () => { if (watch === source) void refresh(); });
  }
  function subscribe(fn) {
    listeners.add(fn); fn(snapshot());
    return () => listeners.delete(fn);
  }
  const jobUrl = (id, action) => `${computeRoutes.jobs}/${encodeURIComponent(id)}/${action}`;
  function cancel(id) {
    if (!cancels.has(id)) {
      const pending = post(jobUrl(id, 'cancel'), { reason: T.compute.cancelReason }, 15_000).then((res) => {
        if (signal.aborted) return res;
        if (res.ok) remember(res.data);
        return res;
      }).finally(() => { cancels.delete(id); publish(); });
      cancels.set(id, pending); publish();
    }
    return cancels.get(id);
  }
  async function run(url, body, onProgress) {
    const res = await post(url, { ...body, wait_s: 12 }, 25_000);
    if (signal.aborted) return null;
    let job = computeJobRecord(res.data);
    if (!job || !isComputeJobActive(job)) return res;
    job = remember(job);
    const id = job.job_id;
    let current = job, waiter;
    const off = subscribe(() => {
      current = terminal.get(id) ?? jobs.get(id) ?? current;
      if (isComputeJobActive(current)) onProgress?.(current);
      else waiter?.abort();
    });
    const abortWaiter = () => waiter?.abort();
    signal.addEventListener('abort', abortWaiter, { once: true });
    publish();
    try {
      while (isComputeJobActive(current) && !signal.aborted) {
        waiter = new AbortController();
        const reply = await post(jobUrl(id, 'wait'), { wait_s: 20, tail_chars: 4000 }, 30_000, waiter.signal);
        waiter = null;
        if (signal.aborted) return null;
        const received = computeJobRecord(reply.data);
        if (received?.job_id !== id) {
          if (!isComputeJobActive(current)) break;
          return { ...reply, ok: false };
        }
        current = remember(received);
        publish();
      }
      return signal.aborted ? null : { ok: true, data: computeJobResult(current) };
    } finally { off(); signal.removeEventListener('abort', abortWaiter); }
  }
  function suspend() { source?.close(); source = undefined; started = false; }
  return { start, suspend, refresh, subscribe, cancel, run,
    isCancelling: (id) => cancels.has(id), dispose() {
      lifetime.abort(); suspend(); listeners.clear();
      if (clock !== undefined) timers.clearTimeout(clock);
    } };
}

export const explainMessageTypes = Object.freeze([
  'explain_handoff', 'explain_update', 'explain_context', 'explain_job', 'explain_progress',
  'explain_runtime_status', 'explain_live_delta', 'explain_context_warning', 'explain_stream_refresh',
  'explain_config', 'explain_note_draft', 'explain_remediation_draft',
  'explain_note_approved', 'explain_note_updated', 'explain_event_deleted',
  'explain_peer_reply_arrived', 'explain_peer_followup_done', 'explain_compact',
]);

// Legacy knowledge-graph category value for Graphiti entity nodes (wire data, not UI text).
export const GRAPHITI_ENTITY_CATEGORY = 'Graphiti \u5b9e\u4f53';

const terminalJobStatuses = Object.freeze(['completed', 'failed', 'canceled']);

// Source labels of selection surfaces that never carry a preview file reference.
export const selectionSourceLabels = Object.freeze({
  screenBox: T.labelScreenBox,
  explainerBox: T.labelExplainerBox,
  terminalBox: T.labelTerminalBox,
  terminalSelection: T.labelTerminalSelection,
  transcriptSelection: T.labelTranscriptSelection,
  knowledgeSelection: T.labelKnowledgeSelection,
  explainerSelection: T.labelExplainerSelection,
});
const nonPreviewLabels = new Set(Object.values(selectionSourceLabels));

function text(value) {
  return typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value);
}

function list(value) {
  return Array.isArray(value) ? value : [];
}

export function isTerminalJobStatus(status) {
  return terminalJobStatuses.includes(status);
}

export function sessionUrl({ eid = MAIN_EID, limit = PAGE_SIZE, offset, q, around } = {}) {
  const params = new URLSearchParams({ eid: text(eid).trim() || MAIN_EID, limit: String(limit || PAGE_SIZE) });
  if (Number.isInteger(offset)) params.set('offset', String(offset));
  if (q) params.set('q', q);
  if (around) params.set('around', around);
  return `${explainRoutes.session}?${params.toString()}`;
}

export function isValidPreviewRel(rel) {
  return typeof rel === 'string' && rel.length > 0 && rel.length <= MAX_PREVIEW_REL_CHARS
    && !rel.startsWith('/') && !rel.startsWith('~') && !rel.includes('\0')
    && !rel.split('/').includes('..');
}

// Normalize an external selection hand-off (terminal, preview, transcript, box capture).
// A preview reference survives only for a valid workspace-relative file on a pure preview surface.
export function sanitizeExplainContext(ctx, { noAutoSend = false } = {}) {
  const src = ctx && typeof ctx === 'object' && !Array.isArray(ctx) ? ctx : {};
  const out = { ...src };
  if (noAutoSend) delete out.autoSend;
  delete out.iframe_path;
  const ref = out.preview_ref;
  const validRef = Boolean(ref) && typeof ref === 'object' && ref.kind === 'workspace_file' && isValidPreviewRel(ref.rel_path);
  const surface = typeof out.surface === 'string' ? out.surface : '';
  const nonPreviewSurface = Boolean(out.mixed_surface || out.source_sid || out.source_agent_id || out.turn_uuid
    || (surface && surface !== 'preview') || nonPreviewLabels.has(out.source_label));
  if (!validRef || nonPreviewSurface) delete out.preview_ref;
  else out.preview_ref = { kind: 'workspace_file', rel_path: ref.rel_path };
  delete out.mixed_surface;
  delete out.surface;
  for (const key of ['selected_text', 'quoted_claim', 'source_label', 'source_sid', 'source_agent_id', 'turn_uuid', 'question']) {
    if (key in out && typeof out[key] !== 'string') delete out[key];
  }
  if ('images' in out) {
    out.images = list(out.images).filter((img) => img && typeof img.data === 'string' && img.data.startsWith('data:image/'))
      .map((img) => ({ data: img.data, media_type: text(img.media_type) || 'image/png' }));
  }
  return out;
}

export function normalizeDirRef(raw) {
  const str = text(raw);
  if (str.includes('\0')) return null;
  const trimmed = str.trim();
  if (!trimmed || trimmed.startsWith('/')) return null;
  const rawParts = trimmed.split('/');
  if (rawParts.some((part) => part === '..')) return null;
  const parts = rawParts.filter((part) => part && part !== '.');
  return { kind: 'dir', rel_path: parts.length ? parts.join('/') : '.', label: parts.length ? parts[parts.length - 1] : '.' };
}

export function serializeContextRefs(refs) {
  const out = [];
  for (const item of list(refs)) {
    if (!item || typeof item !== 'object') continue;
    if (item.kind === 'session' && typeof item.sid === 'string' && item.sid.trim()) {
      out.push({ kind: 'session', sid: item.sid.trim(), title: text(item.title).trim() });
    } else if (item.kind === 'dir' && typeof item.rel_path === 'string' && item.rel_path.trim()) {
      out.push({ kind: 'dir', rel_path: item.rel_path.trim(), label: text(item.label).trim() });
    }
    if (out.length >= MAX_CONTEXT_REFS) break;
  }
  return out;
}

export function contextRefLabels(refs) {
  const out = [];
  for (const ref of list(refs)) {
    if (!ref || typeof ref !== 'object') continue;
    if (ref.kind === 'session') {
      const name = text(ref.title || (ref.sid ? text(ref.sid).slice(0, 8) : '')).trim();
      if (name) out.push(T.contextSessionLabel(name));
    } else if (ref.kind === 'dir') {
      const name = text(ref.rel_path || ref.label).trim();
      if (name) out.push(T.contextDirLabel(name));
    }
  }
  return out;
}

export function pendingContextIsEmpty(ctx) {
  if (!ctx) return true;
  return !list(ctx.images).length && !list(ctx.files).length && !list(ctx.previewImages).length
    && !list(ctx.context_refs).length && !ctx.preview_ref && !ctx.selected_text && !ctx.quoted_claim && !ctx.source_label;
}

// Build the exact legacy /api/explain/ask body. Text attachments are merged into selected_text;
// the explicit quote (peer_quote) excludes them.
export function buildAskBody(rawText, ctxIn, { eid = MAIN_EID, compactOnly = false, priorContext = '' } = {}) {
  const question = text(rawText).trim();
  const ctx = compactOnly ? {} : (ctxIn || {});
  const previewRef = ctx.preview_ref && typeof ctx.preview_ref === 'object' ? ctx.preview_ref : null;
  const quote = Array.from(text(ctx.quoted_claim || ctx.selected_text)).slice(0, MAX_QUOTE_CHARS).join('');
  let selected = text(ctx.selected_text);
  for (const file of list(ctx.files)) {
    selected += `${selected ? '\n\n' : ''}[${T.attachmentPrefix} ${text(file.name)}]\n${text(file.text).slice(0, MAX_ATTACHED_FILE_CHARS)}`;
  }
  const contextRefs = compactOnly ? [] : serializeContextRefs(ctx.context_refs);
  const images = [...list(ctx.images), ...list(ctx.previewImages)];
  if (!question && !selected && !ctx.quoted_claim && !images.length) {
    return { ok: false, hasContextRefs: contextRefs.length > 0 };
  }
  const files = list(ctx.files);
  const body = {
    question,
    eid,
    source_sid: text(ctx.source_sid),
    source_agent_id: text(ctx.source_agent_id),
    turn_uuid: text(ctx.turn_uuid),
    quoted_claim: text(ctx.quoted_claim),
    selected_text: selected,
    source_label: text(ctx.source_label) || files.map((file) => text(file.name)).join(', '),
    images,
    context_refs: contextRefs,
  };
  if (previewRef) {
    body.preview_ref = previewRef;
    if (ctx.previewLookup && ctx.previewLookup.sid !== undefined) body.preview_candidate_sid = ctx.previewLookup.sid;
  }
  body.peer_quote = quote;
  const prior = compactOnly ? '' : text(priorContext).trim();
  if (prior) body.prior_context = prior;
  body.trigger_source = 'webui';
  body.background = true;
  return { ok: true, body };
}

// The server owns failed-turn grouping (failed_turn_id); live events carry job_state/reply_to_event_id.
export function failedTurnKey(ev) {
  if (!ev || typeof ev !== 'object') return '';
  if (ev.role === 'user') return ev.failed_turn_id || (ev.job_state === 'failed' && ev.id) || '';
  if (ev.role === 'system_error') return ev.failed_turn_id || ev.reply_to_event_id || ev.id || '';
  if (ev.role === 'assistant' && ev.failed_turn_id) return ev.failed_turn_id;
  return '';
}

export function explainAssetUrl(ref) {
  return explainRoutes.explainAsset + encodeURIComponent(text(ref));
}

export function kbAssetUrl(ref) {
  return explainRoutes.kbAsset + encodeURIComponent(text(ref).replace(/^Assets\//i, ''));
}

export function normalizeNativeBlocks(blocks) {
  return list(blocks).map((block) => {
    if (!block || typeof block !== 'object') return block;
    if (block.type === 'thinking' && !block.text && block.thinking) return { ...block, text: block.thinking };
    if (block.type === 'image' && !block.url && block.asset) return { ...block, url: explainAssetUrl(block.asset) };
    if (block.type === 'tool_result' && !block.text && typeof block.content === 'string') return { ...block, text: block.content };
    return block;
  });
}

// Human-readable failure text: the server's `detail`, else the transport error, else the fallback.
export function resultDetail(result, fallback) {
  const detail = result?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (result && (result.kind === 'network' || result.kind === 'auth') && result.error) return result.error;
  return fallback;
}

export function stripAnsi(value) {
  return text(value).replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, '');
}

export function firstLine(value, max = 90) {
  const line = stripAnsi(value).split('\n').find((part) => part.trim()) || '';
  return line.length > max ? `${line.slice(0, max)}…` : line;
}

export function formatTokens(count) {
  const value = Number(count) || 0;
  if (value <= 0) return '0';
  if (value >= 10000) return `${Math.round(value / 1000)}K`;
  if (value >= 1000) return `${(value / 1000).toFixed(1).replace(/\.0$/, '')}K`;
  return String(value);
}

export function relativeTime(ts, nowMs = Date.now()) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '';
  const secs = Math.max(0, nowMs / 1000 - n);
  if (secs < 3600) return T.minutesAgo(Math.max(1, Math.floor(secs / 60)));
  if (secs < 86400) return T.hoursAgo(Math.floor(secs / 3600));
  if (secs < 2592000) return T.daysAgo(Math.floor(secs / 86400));
  return new Date(n * 1000).toISOString().slice(0, 10);
}

// FNV-1a fingerprint used as a render cache key; never a security boundary.
export function hashText(value) {
  const str = text(value);
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return `${str.length}:${h >>> 0}`;
}
