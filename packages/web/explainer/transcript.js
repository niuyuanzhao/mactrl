// Native Claude Code transcript-turn renderer (shared between live stream blocks, stored assistant
// blocks, expanded source conversation context and inline subagent trees) plus Lean 4 check blocks.
import { T } from './strings.js';
import { describeRequest, mountComputeJobRow, renderComputePod, tryParseComputeToolResult } from './compute-pods.js';
import { computeRoutes, createComputeJobs, explainRoutes, firstLine, normalizeNativeBlocks, resultDetail, stripAnsi } from './wire.js';

const LEAN_FENCE_RE = /```lean4?\s*\n([\s\S]*?)```/g;

function toolHint(name, input) {
  if (name === 'Bash' && input.command) return firstLine(input.command, 80);
  if (String(name).startsWith('mcp__compute__')) return describeRequest(input);
  if (input.file_path) return String(input.file_path).split('/').slice(-2).join('/');
  if (input.pattern) return String(input.pattern);
  if (input.description) return String(input.description);
  if (input.url) return String(input.url);
  if (input.query) return String(input.query);
  return firstLine(Object.values(input).map((v) => (typeof v === 'string' ? v : '')).join(' '), 60);
}

export function mountLazyDetails(details, buildFn) {
  let built = false;
  const ensure = () => {
    if (built || !details.open) return;
    built = true;
    buildFn();
  };
  if (details.open) ensure();
  details.addEventListener('toggle', ensure);
}

export function createTranscriptRenderer({ api, kit, md, onImage, onNotice, onEventPatched, compute = {}, computeJobs = null }) {
  const ownsJobs = !computeJobs;
  computeJobs ??= createComputeJobs({ api });
  const leanRuns = new Map();
  const computeCalls = new Map();
  const pod = (result, extra) => renderComputePod({ kit, md, onImage, ...compute, ...extra, result });
  const sourceCache = new Map();
  const subagentCache = new Map();

  function renderEditDiff(oldStr, newStr) {
    const box = kit.el('div', 'ex-tool-diff');
    for (const line of String(oldStr || '').split('\n').slice(0, 80)) box.appendChild(kit.el('span', 'ex-diff-del', `- ${line}`));
    for (const line of String(newStr || '').split('\n').slice(0, 80)) box.appendChild(kit.el('span', 'ex-diff-add', `+ ${line}`));
    return box;
  }

  function renderImage(url, alt = '') {
    const img = kit.el('img', 'ex-tr-img');
    img.loading = 'lazy';
    img.src = url;
    img.alt = alt;
    img.addEventListener('click', () => onImage?.(url, alt));
    return img;
  }

  function renderToolResult(res) {
    const text = stripAnsi(res.text || '');
    const lines = text.split('\n').filter((line) => line.trim()).length;
    const det = kit.el('details', `cc-sub-d${res.is_error ? ' bad' : ''}`);
    const head = res.is_error ? T.toolError(firstLine(text, 80)) : (firstLine(text, 80) || T.noOutput);
    det.appendChild(kit.el('summary', 'cc-sub', `⎿ ${head}${lines > 1 ? T.moreLines(lines - 1) : ''}`));
    if (text) det.appendChild(kit.el('pre', 'cc-out', text));
    for (const imgObj of res.images || []) {
      if (imgObj?.url) det.appendChild(renderImage(imgObj.url));
    }
    return det;
  }

  function renderSubagent(sid, info) {
    const aid = info.agent_id;
    const det = kit.el('details', 'cc-sub-d cc-agent');
    det.appendChild(kit.el('summary', 'cc-sub', `⎿ ${T.subagentLabel(info.description || info.model || String(aid).slice(0, 10))}`));
    const body = kit.el('div', 'cc-ctx');
    det.appendChild(body);
    const paint = () => {
      body.replaceChildren();
      const entry = subagentCache.get(aid);
      if (!entry || entry.loading) {
        body.appendChild(kit.el('div', 'cc-dimline', T.loading));
        return;
      }
      if (entry.error) {
        body.appendChild(kit.el('div', 'cc-dimline', entry.error));
        return;
      }
      const turns = entry.data?.paired_turns || entry.data?.turns || [];
      if (!turns.length) {
        body.appendChild(kit.el('div', 'cc-dimline', T.noContent));
        return;
      }
      for (const turn of turns) body.appendChild(renderTurn(turn, sid, false));
    };
    if (subagentCache.get(aid)?.data) paint();
    det.addEventListener('toggle', async () => {
      if (!det.open) return;
      const existing = subagentCache.get(aid);
      if (existing && (existing.data || existing.loading)) {
        paint();
        return;
      }
      subagentCache.set(aid, { loading: true });
      paint();
      const params = new URLSearchParams({ sid: String(sid || ''), agent_id: String(aid || ''), limit: '40' });
      const res = await api.getJson(`${explainRoutes.transcriptTurns}?${params.toString()}`, { cache: 'no-store' });
      subagentCache.set(aid, res.ok && res.data ? { loading: false, data: res.data } : { loading: false, error: resultDetail(res, T.loadFailed) });
      paint();
    });
    return det;
  }

  function renderTurn(turn, sid, hit) {
    const wrap = kit.el('div', `cc-tturn${hit ? ' cc-hit' : ''}`);
    const blocks = normalizeNativeBlocks(turn.blocks);
    if (turn.role === 'user') {
      for (const block of blocks) {
        if (block.type === 'text' && block.text) {
          const row = kit.el('div', 'cc-prompt');
          row.append(kit.el('span', 'cc-g', '›'), kit.el('div', 'cc-ptext', block.text));
          wrap.appendChild(row);
        } else if (block.type === 'image' || block.type === 'tool_result' || block.type === 'subagent_ref') {
          wrap.append(...renderBlock(block, sid));
        }
      }
    } else {
      for (const block of blocks) wrap.append(...renderBlock(block, sid));
    }
    return wrap;
  }

  function renderBlock(block, sid) {
    if (block?.type === 'text' && block.text) {
      const nodes = [];
      const renderText = (text) => {
        if (!text.trim()) return;
        const row = kit.el('div', 'cc-body');
        row.appendChild(kit.el('span', 'cc-dot', '⏺'));
        const body = kit.el('div', 'ex-md');
        md.render(body, text);
        row.appendChild(body);
        nodes.push(row);
      };
      const fence = /^ {0,3}```compute-graph[ \t]*\r?\n([\s\S]*?)\r?\n {0,3}```[ \t]*$/gm;
      let offset = 0;
      for (const match of block.text.matchAll(fence)) {
        let graph;
        try { graph = JSON.parse(match[1]); } catch { continue; }
        if (!Array.isArray(graph?.curves)) continue;
        renderText(block.text.slice(offset, match.index));
        nodes.push(pod({ kind: 'graph', graph }));
        offset = match.index + match[0].length;
      }
      renderText(block.text.slice(offset));
      return nodes;
    }
    if (block?.type === 'thinking' && block.text) {
      const det = kit.el('details', 'cc-step-d');
      det.appendChild(kit.el('summary', 'cc-step', T.thinkingLabel));
      mountLazyDetails(det, () => {
        const body = kit.el('div', 'ex-md cc-indent');
        md.render(body, block.text);
        det.appendChild(body);
      });
      return [det];
    }
    if (block?.type === 'image' && block.url) return [renderImage(block.url)];
    if (block?.type === 'tool_use') {
      const input = block.input && typeof block.input === 'object' ? block.input : {};
      const name = block.name || 'tool';
      if (String(name).startsWith('mcp__compute__') && block.id) {
        computeCalls.set(block.id, { name, input });
        if (computeCalls.size > 1000) computeCalls.delete(computeCalls.keys().next().value);
      }
      const row = kit.el('div', 'cc-tool');
      row.appendChild(kit.el('span', `cc-dot${block.result?.is_error ? ' bad' : ''}`, '⏺'));
      const call = kit.el('span', 'cc-call');
      call.append(kit.el('strong', '', name), kit.el('span', 'cc-args', `(${toolHint(name, input)})`));
      row.appendChild(call);
      const nodes = [row];
      if (name === 'Edit' && (input.old_string !== undefined || input.new_string !== undefined)) {
        const det = kit.el('details', 'cc-sub-d');
        det.appendChild(kit.el('summary', 'cc-sub', `⎿ ${T.editLines(String(input.new_string || '').split('\n').length)}`));
        det.appendChild(renderEditDiff(input.old_string, input.new_string));
        nodes.push(det);
      } else if (block.result) {
        const result = tryParseComputeToolResult(name, block.result);
        nodes.push(result ? pod(result, { input, tool: name.split('__').at(-1) }) : renderToolResult(block.result));
      }
      if (block.subagent?.agent_id) nodes.push(renderSubagent(sid, block.subagent));
      return nodes;
    }
    if (block?.type === 'tool_result') {
      const call = computeCalls.get(block.tool_use_id) || { name: block.name || block.tool_name, input: block.input };
      const result = tryParseComputeToolResult(call.name, block);
      return [result ? pod(result, { input: call.input, tool: call.name.split('__').at(-1) }) : renderToolResult(block)];
    }
    if (block?.type === 'subagent_ref' && block.agent_id) return [renderSubagent(sid, block)];
    return [];
  }

  async function fetchSourceContext(ev, entry, onChange) {
    const params = new URLSearchParams({ sid: ev.source_sid, around: ev.turn_uuid, limit: String(entry.limit || 6) });
    if (ev.source_agent_id) params.set('agent_id', ev.source_agent_id);
    const res = await api.getJson(`${explainRoutes.transcriptTurns}?${params.toString()}`, { cache: 'no-store' });
    entry.loading = false;
    if (res.ok && res.data) {
      entry.data = res.data;
      entry.error = '';
    } else {
      entry.error = resultDetail(res, T.sourceContextUnavailable);
    }
    onChange?.();
  }

  async function toggleSourceContext(ev, onChange) {
    const entry = sourceCache.get(ev.id) || { open: false, loading: false, data: null, error: '', limit: 6 };
    sourceCache.set(ev.id, entry);
    entry.open = !entry.open;
    onChange?.();
    if (entry.open && !entry.data && !entry.loading) {
      entry.loading = true;
      onChange?.();
      await fetchSourceContext(ev, entry, onChange);
    }
  }

  function sourceContextFingerprint(eventId) {
    const st = sourceCache.get(eventId);
    if (!st) return '';
    const count = (st.data?.paired_turns || st.data?.turns || []).length;
    return `${st.open ? 1 : 0}:${st.loading ? 1 : 0}:${st.error}:${st.limit}:${count}`;
  }

  function isSourceContextOpen(eventId) {
    return Boolean(sourceCache.get(eventId)?.open);
  }

  function renderSourceContext(ev, onChange) {
    const entry = sourceCache.get(ev.id);
    if (!entry || !entry.open) return null;
    const box = kit.el('div', 'cc-ctx');
    if (entry.loading) {
      box.appendChild(kit.el('div', 'cc-dimline', T.loadingSourceContext));
      return box;
    }
    if (entry.error) {
      box.appendChild(kit.el('div', 'cc-dimline', entry.error));
      return box;
    }
    const turns = entry.data?.paired_turns || entry.data?.turns || [];
    if (!turns.length) {
      box.appendChild(kit.el('div', 'cc-dimline', T.noContent));
      return box;
    }
    const title = entry.data?.session?.title || ev.source_title || '';
    if (title) box.appendChild(kit.el('div', 'cc-ctx-hd', title));
    for (const turn of turns) {
      const hit = turn.uuid === ev.turn_uuid || (turn.merged_uuids || []).includes(ev.turn_uuid);
      box.appendChild(renderTurn(turn, ev.source_sid, hit));
    }
    if ((entry.limit || 6) < 16) {
      box.appendChild(kit.button(T.showMoreTurns, 'ctl-xs cc-link', T.expandContextRange, async () => {
        entry.limit = 16;
        entry.data = null;
        entry.loading = true;
        onChange?.();
        await fetchSourceContext(ev, entry, onChange);
      }));
    }
    return box;
  }

  function leanStatusDisplay(lc) {
    const rounds = Array.isArray(lc.attempts) && lc.attempts.length > 1 ? T.leanRounds(lc.attempts.length) : '';
    switch (lc.status) {
      case 'verified': return [T.leanVerified(lc.elapsed_ms || 0, rounds), 'ok'];
      case 'partial_sorry': return [T.leanPartialSorry(lc.sorry_count || 1, rounds), 'warn'];
      case 'custom_axioms': return [T.leanCustomAxioms((lc.custom_axioms || []).join(', ')), 'warn'];
      case 'failed': return [T.leanFailed(rounds), 'bad'];
      case 'unavailable': return [lc.needs_mathlib ? T.leanNoMathlib : T.leanNoToolchain, ''];
      case 'timeout': return [T.leanTimeout, ''];
      case 'unchecked': return [T.leanUnchecked, 'warn'];
      default: return [T.leanUnknown(lc.status || '未知'), 'warn'];
    }
  }

  function renderLeanChecks(parent, ev) {
    const codes = [];
    LEAN_FENCE_RE.lastIndex = 0;
    let match;
    while ((match = LEAN_FENCE_RE.exec(ev.text || '')) !== null) {
      if (match[1]?.trim()) codes.push(match[1].trim());
    }
    if (codes.length && (!Array.isArray(ev.lean_checks) || !ev.lean_checks.length)) {
      const row = kit.el('div', 'cc-sub ex-lean-verify');
      row.appendChild(kit.el('span', 'cc-g', '⎿'));
      const progress = mountComputeJobRow({ kit, onCancel: computeJobs.cancel, onNotice });
      progress.element.hidden = true;
      const verifyBtn = kit.button(T.leanVerifyAction, 'ctl-xs cc-link', T.leanVerifyTitle, async () => {
        if (leanRuns.has(ev.id)) return;
        const run = { job: null, views: new Map([[row, paint]]) };
        leanRuns.set(ev.id, run);
        paint(run);
        try {
          const res = await computeJobs.run(computeRoutes.leanVerify, { code: codes[0] }, (job) => {
            run.job = job;
            for (const [element, update] of run.views) {
              if (element.isConnected === false) run.views.delete(element);
              else update(run);
            }
          });
          if (!res) return;
          const data = res.data;
          if (['canceled', 'cancelled'].includes(data?.job_status)) onNotice?.(T.compute.jobCancelled, 'info');
          else if (res.ok && typeof data?.status === 'string' && data.status !== data.job_status) {
            onEventPatched?.(ev.id, { lean_checks: [{ ...data, code: codes[0] }] });
          } else if (res.ok && data?.verified === true) {
            onEventPatched?.(ev.id, { lean_checks: [{ ...data, status: 'verified', code: codes[0] }] });
          } else onNotice?.(resultDetail(res, data?.error || T.leanVerifyFailed), 'alert');
        } finally {
          leanRuns.delete(ev.id);
          for (const update of run.views.values()) update(null);
        }
      });
      function paint(run) {
        verifyBtn.disabled = Boolean(run);
        verifyBtn.textContent = run ? T.leanVerifyPending : T.leanVerifyAction;
        verifyBtn.hidden = Boolean(run?.job);
        progress.element.hidden = !run?.job;
        if (run?.job) progress.update(run.job, computeJobs.isCancelling(run.job.job_id));
      }
      const run = leanRuns.get(ev.id);
      if (run) { run.views.set(row, paint); paint(run); }
      verifyBtn.setAttribute('data-action', 'lean-verify');
      row.append(verifyBtn, progress.element);
      parent.appendChild(row);
    }
    for (const lc of ev.lean_checks || []) {
      const [label, tone] = leanStatusDisplay(lc);
      const det = kit.el('details', `cc-sub-d${tone ? ` ${tone}` : ''}`);
      det.appendChild(kit.el('summary', 'cc-sub', `⎿ ${label}`));
      const inner = kit.el('div', 'cc-indent');
      if (lc.error) inner.appendChild(kit.el('div', 'cc-dimline', lc.error));
      if (lc.diagnostics) inner.appendChild(kit.el('pre', 'ex-lean-diag', lc.diagnostics));
      if (lc.code) inner.appendChild(kit.el('pre', 'ex-lean-code', lc.code));
      det.appendChild(inner);
      parent.appendChild(det);
    }
  }

  return {
    renderTurn, renderBlock, toggleSourceContext, sourceContextFingerprint, isSourceContextOpen, renderSourceContext, renderLeanChecks, dispose() { if (ownsJobs) computeJobs.dispose(); },
  };
}
