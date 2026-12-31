// Shared Explain + Compute session surface helpers: turn projection, live block patching,
// status/warning/stop dock, and keyed DOM reconciliation over shared/ui.js::reconcileKeyed.
import { reconcileKeyed } from '../shared/ui.js';
import { T } from './strings.js';
import { formatTokens, isComputeJobActive, normalizeNativeBlocks, stripAnsi } from './wire.js';
import { mountComputeJobRow } from './compute-pods.js';

/** Project session events into ordered turn cells keyed by canonical turn_id, reply_to_event_id or event id. */
export function projectSessionPage(events) {
  const byKey = new Map(), byEvent = new Map(), sequence = [];
  for (const ev of Array.isArray(events) ? events : []) {
    if (ev?.role === 'compaction_boundary') {
      if (ev.id) sequence.push({ key: ev.id, ts: Number(ev.ts) || 0, boundary: ev });
      continue;
    }
    const key = ev && (ev.turn_id || byEvent.get(ev.reply_to_event_id) || ev.id);
    if (!key) continue;
    let item = byKey.get(key);
    if (!item) { item = { key, ts: Number(ev.ts) || 0 }; byKey.set(key, item); sequence.push(item); }
    if (ev.id) byEvent.set(ev.id, key);
    if (ev.role === 'user') { item.user = ev; item.ts = Number(ev.ts) || item.ts; }
    else if (isUnfinishedAnswer(ev)) continue;
    else if (ev.role === 'assistant' || ev.role === 'system_error') item.answer = ev;
    else item.note = ev;
  }
  return { byKey, sequence };
}

/** Render a decorative, non-interactive session boundary for both Chat and Compute. */
export function renderCompactDivider(kit, event) {
  const divider = kit.el('div', 'ex-compact-divider');
  divider.dataset.evId = event.id;
  divider.appendChild(kit.el('span', '', T.compacted));
  return divider;
}

/** Tell whether an answer is still being written; the live surface shows it, not the stored event. */
export function isUnfinishedAnswer(ev) {
  return ev?.role === 'assistant' && ev.status === 'running';
}

/**
 * List the versions of a turn worth choosing: the shown one and every other that was answered.
 * `numbers` holds the server's version numbers, `at` the place of the shown one, and `later` names
 * the versions with later turns of their own, for example "第 1 版后面还有 3 轮".
 */
export function turnVersions(ev) {
  const shown = Number(ev?.active_version) || 1;
  const known = Array.isArray(ev?.attempts_meta) && ev.attempts_meta.length ? ev.attempts_meta
    : Array.from({ length: Number(ev?.attempts_count) || 1 }, (_, i) => ({ version_num: i + 1, status: 'done' }));
  const listed = known.filter((attempt) => attempt.version_num === shown || attempt.status === 'done');
  return {
    numbers: listed.map((attempt) => attempt.version_num),
    at: listed.findIndex((attempt) => attempt.version_num === shown),
    later: listed.map((attempt, i) => (attempt.later_turns > 0 && attempt.version_num !== shown ? T.laterTurns(i + 1, attempt.later_turns) : ''))
      .filter(Boolean).join(' · '),
  };
}

/** Mount a shared bottom status/stop/warning dock with an expandable activity tray. */
export function mountSessionDock({ kit, commands, layout = 'chat' }) {
  const compact = layout === 'compute';
  const dock = kit.el('div', compact ? 'ex-status-dock cp-status-dock' : 'ex-status-dock idle');
  if (compact) { dock.setAttribute('data-role', 'compute-status-dock'); dock.hidden = true; }
  const bar = kit.el('div', 'ex-status-bar'), phase = kit.el('span', 'ex-status-phase', compact ? '' : T.ready);
  const detail = kit.el('span', 'ex-status-detail'), elapsed = kit.el('span', 'ex-status-meta');
  const tokens = compact ? null : kit.el('span', 'ex-status-meta');
  const runtime = kit.el('div', 'ex-status-runtime');
  runtime.setAttribute('role', 'status');
  runtime.append(...[kit.el('span', 'ex-pulse'), phase, detail, elapsed, tokens].filter(Boolean));
  const drawer = kit.el('div', 'ex-status-drawer');
  const actRows = kit.el('div', 'ex-status-rows'), jobRows = kit.el('div', 'ex-status-rows');
  const actions = kit.el('div', 'ex-status-actions');
  let drawerOpen = false, lastState = null, jobs = [];
  const toggle = () => { drawerOpen = !drawerOpen; if (lastState) render(lastState); };
  const detailsBtn = kit.button(T.details, 'ctl-xs', T.detailsTitle, toggle);
  const agentsBtn = kit.button('', 'ctl-xs', T.detailsTitle, toggle);
  const jobsBtn = kit.button('', 'ctl-xs', T.compute.jobHistory, toggle);
  agentsBtn.setAttribute('data-action', 'subagent-tray');
  jobsBtn.setAttribute('data-action', 'compute-job-tray');
  const stopBtn = kit.button(T.stop, compact ? 'cp-chip' : 'ctl-xs is-alert ex-status-stop', T.stopTurnTitle, () => void commands.interrupt());
  stopBtn.setAttribute('data-action', compact ? 'compute-stop' : 'explainer-stop');
  actions.append(detailsBtn, agentsBtn, jobsBtn, stopBtn);
  bar.append(runtime, actions);
  drawer.append(actRows, jobRows);
  dock.append(bar, drawer);

  const warnBar = kit.el('div', 'ex-ctx-warn is-alert'), warnText = kit.el(compact ? 'span' : 'div', 'ex-ctx-warn-text');
  const warnClose = kit.button('×', compact ? 'cp-chip' : 'ctl-xs', T.dismissWarning, () => commands.dismissWarning());
  if (compact) warnClose.setAttribute('data-action', 'compute-dismiss-warning');
  else warnBar.setAttribute('role', 'alert');
  warnBar.hidden = true; warnBar.append(warnText, warnClose);

  const jobViews = new WeakMap();
  const actViews = new WeakMap();
  function createActivity() {
    const row = kit.el('div'), main = kit.el('div', 'ex-act-row-main');
    const mark = kit.el('span', 'st'), text = kit.el('span', 'txt'), time = kit.el('span', 'tm');
    const tail = kit.el('pre', 'ex-act-tail');
    const nodes = { mark, text, time, tail };
    const stop = kit.button(T.stopSubagent, 'ctl-xs', T.stopSubagentTitle, () => {
      if (nodes.taskId) void commands.stopTask?.(nodes.taskId);
    });
    stop.setAttribute('data-action', 'stop-subagent');
    main.append(mark, text, time, stop); row.append(main, tail);
    actViews.set(row, { ...nodes, stop, setTask: (id) => { nodes.taskId = id; } });
    return row;
  }
  function render(state) {
    lastState = state;
    const rt = state.runtime || {}, job = state.activeJob, acts = Array.isArray(rt.activities) ? rt.activities.filter(Boolean) : [];
    const busy = Boolean(rt.busy || job || (compact && state.submitting));
    const waiting = Boolean(rt.waiting_peer);
    const nAgents = acts.filter((act) => act.kind === 'subagent').length;
    const activeJobs = jobs.filter(isComputeJobActive).length;
    const hasRows = Boolean(acts.length || jobs.length);
    dock.className = `ex-status-dock${compact ? ' cp-status-dock' : ''} ${waiting ? 'waiting-peer' : busy ? 'busy' : 'idle'}`;
    dock.hidden = compact && !busy && !hasRows;
    runtime.hidden = compact && !busy;
    phase.textContent = rt.phase_label || (job?.stage ? T.jobStage(job.stage) : busy ? T.thinking : T.ready);
    const act = compact ? acts.findLast((x) => x.status === 'running') || state.workers?.at(-1) : null;
    detail.textContent = act ? [act.label, act.detail].filter(Boolean).join(' · ') : rt.phase_detail || (compact ? '' :
      [rt.claude_version ? T.claudeVersion(rt.claude_version) : '', rt.model_alias ? `${rt.model_alias} · ${rt.effort || ''}` : ''].filter(Boolean).join(' · '));
    elapsed.textContent = busy && rt.elapsed_s != null ? `${rt.elapsed_s}s` : '';
    if (tokens) {
      tokens.textContent = rt.context_tokens ? T.contextMeter(formatTokens(rt.context_tokens)) : '';
      tokens.title = rt.context_tokens ? T.contextMeterTitle : '';
    }
    stopBtn.hidden = !busy;
    stopBtn.disabled = Boolean(state.submitting || (job && (!job.cancellable || state.cancelling?.includes(job.job_id))));
    stopBtn.textContent = waiting ? T.stopWaiting : T.stop;
    detailsBtn.hidden = !acts.some((act) => act.kind !== 'subagent');
    detailsBtn.textContent = drawerOpen ? T.collapseDetails : T.details;
    agentsBtn.hidden = !nAgents; agentsBtn.textContent = nAgents ? T.subagents(nAgents) : '';
    jobsBtn.hidden = !jobs.length; jobsBtn.textContent = activeJobs ? T.compute.jobActive(activeJobs) : T.compute.jobHistory;
    for (const btn of [detailsBtn, agentsBtn, jobsBtn]) btn.setAttribute('aria-expanded', String(drawerOpen && hasRows));
    drawer.classList.toggle('open', drawerOpen && hasRows);
    if (drawerOpen) {
      reconcileKeyed(actRows, acts.map((act, i) => ({ id: act.task_id || act.tool_use_id || `${i}:${act.label || ''}`, act })), {
        create: createActivity,
        patch(row, { act }) {
          const v = actViews.get(row), status = act.status || 'running';
          row.className = `ex-act-row ${status}`;
          v.mark.textContent = status === 'done' ? '✓' : status === 'error' ? '✗' : status === 'waiting' ? '…' : '✻';
          const stateLabel = Object.hasOwn(T.activityState, status) ? T.activityState[status] : status;
          v.text.textContent = [...new Set([act.label, act.role || act.subagent_type, act.detail, act.last_tool, stateLabel].filter(Boolean))].join(' · ');
          v.time.textContent = act.elapsed_s != null ? `${act.elapsed_s}s` : '';
          const output = stripAnsi(act.output_tail).slice(-4000);
          v.tail.hidden = !output;
          if (v.tail.textContent !== output) v.tail.textContent = output;
          v.setTask(act.task_id);
          v.stop.hidden = !(commands.stopTask && act.kind === 'subagent' && act.task_id && status === 'running');
        },
      });
      reconcileKeyed(jobRows, jobs.map((job) => ({ id: job.job_id, job })), {
        create() {
          const row = mountComputeJobRow({ kit, onCancel: commands.cancelCompute, cancelLabel: T.stop, onNotice: commands.notify });
          jobViews.set(row.element, row);
          return row.element;
        },
        patch(row, { job }) { jobViews.get(row).update(job, commands.isCancellingCompute?.(job.job_id)); },
      });
    }
    warnBar.hidden = !state.contextWarning; warnText.textContent = state.contextWarning || '';
  }
  return { dock, warnBar, stopBtn, render, setComputeJobs(records) { jobs = records; if (lastState) render(lastState); } };
}

/** Mount a keyed live-block surface with identity fencing (host, turnId, eid) and per-block teardown. */
export function mountTurnSurface({ renderBlock, normalize = true }) {
  let cache = [], turnKey = '', eidKey, hostEl = null;
  function clear() {
    for (const e of cache) { for (const fn of e.cleanups) fn(); for (const n of e.nodes) n.remove(); }
    cache = []; turnKey = ''; eidKey = undefined; hostEl = null;
  }
  function renderLive({ host, eid, turnId, blocks: rawBlocks }) {
    const blocks = normalize ? normalizeNativeBlocks(rawBlocks) : (Array.isArray(rawBlocks) ? rawBlocks : []);
    const nextTurn = blocks.length ? (turnId || '') : '';
    const reset = host !== hostEl || nextTurn !== turnKey || eid !== eidKey || blocks.length < cache.length;
    if (reset) { clear(); hostEl = host; }
    if (!host || !blocks.length) { if (host && reset) host.replaceChildren(); return { active: false, turnId: '' }; }
    const next = blocks.map((block, i) => {
      const fp = JSON.stringify(block), prev = reset ? null : cache[i];
      if (prev && prev.fp === fp) return prev;
      const cleanups = [];
      return { fp, nodes: renderBlock(block, { eid, registerCleanup: (fn) => cleanups.push(fn) }), cleanups };
    });
    if (reset) host.replaceChildren();
    let anchor = null;
    for (let i = next.length - 1; i >= 0; i--) {
      const entry = next[i], prev = reset ? null : cache[i];
      if (entry !== prev) {
        for (const fn of prev?.cleanups ?? []) fn();
        for (const node of prev?.nodes ?? []) node.remove();
        for (const node of entry.nodes) host.insertBefore(node, anchor);
      }
      if (entry.nodes.length) anchor = entry.nodes[0];
    }
    cache = next; turnKey = nextTurn; eidKey = eid;
    return { active: true, turnId: nextTurn };
  }
  return { renderLive, clear };
}
