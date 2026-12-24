// Shared Explain + Compute session surface helpers: turn projection, live block patching,
// status/warning/stop dock, and keyed DOM reconciliation over shared/ui.js::reconcileKeyed.
import { reconcileKeyed } from '../shared/ui.js';
import { T } from './strings.js';
import { formatTokens, normalizeNativeBlocks } from './wire.js';

/** Project session events into ordered turn cells keyed by canonical turn_id, reply_to_event_id or event id. */
export function projectSessionPage(events) {
  const byKey = new Map(), byEvent = new Map(), sequence = [];
  for (const ev of Array.isArray(events) ? events : []) {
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

/** Mount a shared status/stop/warning dock for either Chat (full) or Compute (compact busy-only). */
export function mountSessionDock({ kit, commands, layout = 'chat' }) {
  const compact = layout === 'compute';
  const dock = kit.el('div', compact ? 'ex-status-dock cp-status-dock' : 'ex-status-dock idle');
  dock.setAttribute('role', 'status');
  if (compact) { dock.setAttribute('data-role', 'compute-status-dock'); dock.hidden = true; }
  else dock.setAttribute('aria-live', 'polite');
  const bar = kit.el('div', 'ex-status-bar'), phase = kit.el('span', 'ex-status-phase', compact ? '' : T.ready);
  const detail = kit.el('span', 'ex-status-detail', ''), elapsed = kit.el('span', 'ex-status-meta', '');
  const tokens = compact ? null : kit.el('span', 'ex-status-meta', ''), drawer = compact ? null : kit.el('div', 'ex-status-drawer');
  let drawerOpen = false, lastState = null;
  const drawerBtn = compact ? null : kit.button(T.details, 'ctl-xs', T.detailsTitle, () => { drawerOpen = !drawerOpen; if (lastState) render(lastState); });
  if (drawerBtn) drawerBtn.hidden = true;
  const stopBtn = kit.button(T.stop, compact ? 'cp-chip' : 'ctl-xs is-alert ex-status-stop', T.stopTurnTitle, () => void commands.interrupt());
  stopBtn.setAttribute('data-action', compact ? 'compute-stop' : 'explainer-stop');
  if (!compact) stopBtn.hidden = true;
  bar.append(...[kit.el('span', 'ex-pulse'), phase, detail, elapsed, tokens, drawerBtn, stopBtn].filter(Boolean));
  dock.append(...(drawer ? [bar, drawer] : [bar]));

  const warnBar = kit.el('div', 'ex-ctx-warn is-alert'), warnText = kit.el(compact ? 'span' : 'div', 'ex-ctx-warn-text', '');
  const warnClose = kit.button('×', compact ? 'cp-chip' : 'ctl-xs', T.dismissWarning, () => commands.dismissWarning());
  if (compact) warnClose.setAttribute('data-action', 'compute-dismiss-warning');
  else warnBar.setAttribute('role', 'alert');
  warnBar.hidden = true; warnBar.append(warnText, warnClose);

  function render(state) {
    lastState = state;
    const rt = state.runtime || {}, job = state.activeJob, acts = Array.isArray(rt.activities) ? rt.activities : [];
    const busy = Boolean(rt.busy || job || (compact && state.submitting));
    if (compact) {
      dock.hidden = !busy; dock.classList.toggle('busy', busy);
      const act = acts.findLast((x) => x?.status === 'running') || (Array.isArray(state.workers) ? state.workers.at(-1) : null);
      phase.textContent = rt.phase_label || (job?.stage ? T.jobStage(job.stage) : T.thinking);
      detail.textContent = act ? [act.label, act.detail].filter(Boolean).join(' · ') : rt.phase_detail || '';
      elapsed.textContent = rt.elapsed_s != null ? `${rt.elapsed_s}s` : '';
      stopBtn.disabled = state.submitting || (Boolean(job) && (!job.cancellable || state.cancelling.includes(job.job_id)));
    } else {
      const waiting = Boolean(rt.waiting_peer);
      dock.className = `ex-status-dock ${waiting ? 'waiting-peer' : busy ? 'busy' : 'idle'}`;
      phase.textContent = rt.phase_label || (busy ? T.thinking : T.ready);
      detail.textContent = rt.phase_detail || [rt.claude_version ? T.claudeVersion(rt.claude_version) : '', rt.model_alias ? `${rt.model_alias} · ${rt.effort || ''}` : ''].filter(Boolean).join(' · ');
      elapsed.textContent = busy && rt.elapsed_s ? `${rt.elapsed_s}s` : '';
      tokens.textContent = rt.context_tokens ? T.contextMeter(formatTokens(rt.context_tokens)) : '';
      tokens.title = rt.context_tokens ? T.contextMeterTitle : '';
      drawerBtn.hidden = !acts.length; drawerBtn.textContent = drawerOpen ? T.collapseDetails : T.details;
      stopBtn.hidden = !busy; stopBtn.textContent = waiting ? T.stopWaiting : T.stop;
      drawer.classList.toggle('open', drawerOpen && acts.length > 0);
      if (drawerOpen) {
        reconcileKeyed(drawer, acts.map((act, i) => ({ id: act.task_id || `${i}:${act.label || ''}`, act })), {
          create: () => kit.el('div'),
          patch(row, { act }) {
            row.className = `ex-act-row ${act.status || 'running'}`;
            const g = act.status === 'done' ? '✓' : act.status === 'error' ? '✗' : act.status === 'waiting' ? '…' : '✻';
            row.replaceChildren(kit.el('span', 'st', g), kit.el('span', 'txt', `${act.label || ''}${act.detail ? ` · ${act.detail}` : ''}`), kit.el('span', 'tm', act.elapsed_s ? `${act.elapsed_s}s` : ''));
            if (act.kind === 'subagent' && act.task_id && act.status === 'running') {
              const b = kit.button(T.stopSubagent, 'ctl-xs', T.stopSubagentTitle, () => void commands.stopTask(act.task_id));
              b.setAttribute('data-action', 'stop-subagent'); row.appendChild(b);
            }
          },
        });
      } else drawer.replaceChildren();
    }
    warnBar.hidden = !state.contextWarning; warnText.textContent = state.contextWarning || '';
  }

  return { dock, warnBar, stopBtn, render };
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
