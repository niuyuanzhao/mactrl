// Continuous explain stream, drawn as a Claude Code long page: `›` questions, `⏺` answers, `⎿`
// steps/checks. Keyed reconciliation with content fingerprints reuses unchanged nodes, so live
// updates never rebuild the whole stream or disturb open folds.
import { T } from './strings.js';
import {
  contextRefLabels, explainAssetUrl, explainRoutes, failedTurnKey, firstLine, hashText, normalizeNativeBlocks,
  resultDetail,
} from './wire.js';
import { mountLazyDetails } from './transcript.js';

export function createStreamView({ controller, api = controller.api, kit, md, transcript, notes, confirm, openKbNote, copy, onImage, requestRender }) {
  const flow = kit.el('div', 'ex-flow ws-explainer-stream');
  flow.setAttribute('role', 'log');
  flow.setAttribute('aria-live', 'polite');
  flow.setAttribute('data-role', 'explainer-stream');
  const inner = kit.el('div', 'cc-flow-inner');
  const liveTurnEl = kit.el('section', 'cc-turn cc-live-turn');
  const liveTurnBody = transcript.renderTurn({ role: 'assistant', blocks: [] });
  let liveBlockCache = [];
  let liveEid;
  let liveTurnId = '';
  liveTurnEl.hidden = true;
  const workersEl = kit.el('div', 'cc-pending');
  workersEl.setAttribute('data-role', 'explainer-workers');
  flow.appendChild(inner);

  const nodeCache = new Map();
  const openExcluded = new Set();
  const openFailed = new Set();
  const deletingFailed = new Set();
  let renderMode = '';
  let retryMenuId = '';
  let current = controller.state;

  const rerender = () => requestRender?.();

  function focusClass(ids) {
    return current.focusEventId && ids.some((id) => id && id === current.focusEventId) ? ' cc-focus' : '';
  }

  function jobOf(ev) {
    return ev.job_id ? current.jobs.find((job) => job.job_id === ev.job_id) ?? null : null;
  }

  function userFingerprint(ev) {
    return [
      ev.id || '', focusClass([ev.id]), ev.updated_at || ev.ts || '', hashText(ev.text), hashText(ev.quoted),
      ev.assets?.length ? JSON.stringify(ev.assets) : '', ev.source_label || '', ev.source_sid || '', ev.source_title || '',
      ev.turn_uuid || '', JSON.stringify(ev.context_refs || []), transcript.sourceContextFingerprint(ev.id),
      ev.job_state || '', ev.job_id || '', jobOf(ev)?.status || '',
    ].join('|');
  }

  function eventFingerprint(ev, hasNewer) {
    const foc = focusClass([ev.id]);
    if (ev.role === 'topic_divider') return `td|${ev.id || ''}|${hashText(ev.text)}|${ev.source_label || ''}|${ev.source_title || ''}`;
    if (ev.role === 'compaction_boundary') return `cb|${ev.id || ''}|${ev.compacted_turns || 0}|${ev.pre_tokens || 0}|${hashText(ev.summary)}`;
    if (ev.role === 'user') return `u|${userFingerprint(ev)}`;
    if (ev.role === 'assistant') {
      const retryKey = ev.turn_id || ev.reply_to_event_id || ev.id || '';
      const proposal = ev.id ? current.inlineProposals[ev.id] : null;
      return [
        'a', ev.id || '', ev.turn_id || '', foc, ev.updated_at || ev.ts || '', ev.held ? 'H' : '',
        ev.context_excludable ? 'E' : '', ev.context_excluded ? 'X' : '', ev.attempts_count || 0, ev.active_version || 0,
        retryMenuId && retryMenuId === retryKey ? 'RM' : '', ev.status || '', hashText(ev.error_text),
        ev.blocks?.length ? hashText(JSON.stringify(ev.blocks)) : '',
        hashText(ev.text), hashText(ev.thinking), ev.model_alias || '', ev.effort || '', ev.model_used || '', ev.route_used || '',
        ev.approved_rel || '', ev.lean_checks?.length ? JSON.stringify(ev.lean_checks) : '', proposal ? JSON.stringify(proposal) : '',
        Array.isArray(ev.proposals) && ev.proposals.length ? hashText(JSON.stringify(ev.proposals)) : '',
        ev.id && current.inlineFolded[ev.id] ? '1' : '', hasNewer ? 'N' : '', current.activeJob ? 'J' : '',
      ].join('|');
    }
    if (ev.role === 'note_proposal') {
      return ['np', ev.id || '', foc, ev.updated_at || ev.ts || '', hashText(ev.text), ev.approved_rel || '', ev.skipped ? '1' : '',
        ev.dismissed ? '1' : '', hasNewer ? 'N' : '', ev.draft ? JSON.stringify(ev.draft) : '',
        ev.skipped_draft ? JSON.stringify(ev.skipped_draft) : '', ev.archived_versions ? JSON.stringify(ev.archived_versions) : ''].join('|');
    }
    return `sys|${ev.role}|${ev.id || ''}|${foc}|${hashText(ev.text)}`;
  }

  function renderUser(ev) {
    const turn = kit.el('section', `cc-turn cc-u${focusClass([ev.id])}`);
    if (ev.id) turn.dataset.evId = ev.id;
    if (ev.quoted) turn.appendChild(kit.el('blockquote', 'cc-quote', String(ev.quoted).slice(0, 800)));
    const row = kit.el('div', 'cc-prompt');
    row.append(kit.el('span', 'cc-g', '›'), kit.el('div', 'cc-ptext', ev.text || (ev.quoted ? T.checkThisPassage : T.imageOnly)));
    turn.appendChild(row);
    if (Array.isArray(ev.assets) && ev.assets.length) {
      const imgs = kit.el('div', 'ex-imgs');
      for (const asset of ev.assets) {
        const url = typeof asset === 'string' ? explainAssetUrl(asset) : (asset?.url || (asset?.asset ? explainAssetUrl(asset.asset) : ''));
        if (!url) continue;
        const img = kit.el('img');
        img.loading = 'lazy';
        img.src = url;
        img.addEventListener('click', () => onImage?.(url, asset?.filename || ''));
        imgs.appendChild(img);
      }
      if (imgs.childNodes.length) turn.appendChild(imgs);
    }
    // Only label the source this question brought in; a session title without source_sid is stale.
    const label = ev.source_label || (ev.source_sid && ev.source_title ? ev.source_title : '');
    if (label || (ev.source_sid && ev.turn_uuid)) {
      const meta = kit.el('div', 'cc-meta');
      if (label) meta.appendChild(kit.el('span', '', label));
      if (ev.source_sid && ev.turn_uuid) {
        const open = transcript.isSourceContextOpen(ev.id);
        const toggle = kit.button(open ? T.collapseSource : T.expandSource, 'ctl-xs cc-link', T.expandSourceTitle,
          () => void transcript.toggleSourceContext(ev, rerender));
        toggle.setAttribute('data-action', 'source-context');
        meta.appendChild(toggle);
      }
      turn.appendChild(meta);
      const ctxBox = transcript.renderSourceContext(ev, rerender);
      if (ctxBox) turn.appendChild(ctxBox);
    }
    const refLabels = contextRefLabels(ev.context_refs);
    if (refLabels.length) turn.appendChild(kit.el('div', 'cc-meta ex-ctx-meta', `${T.temporaryContext} · ${refLabels.join(' · ')}`));
    const job = jobOf(ev);
    if (ev.job_state === 'failed' || ev.failed_turn_id || (ev.job_state === 'pending' && job?.status === 'canceled')) {
      turn.appendChild(kit.el('div', 'cc-meta', job?.status === 'canceled' ? T.stoppedExcluded : T.unansweredExcluded));
    }
    return turn;
  }

  function renderExcludedPair(turnId, userEv, assistantEv) {
    const turn = kit.el('section', `cc-turn cc-excluded-turn${focusClass([userEv?.id, assistantEv?.id])}`);
    turn.dataset.contextTurnId = turnId;
    if (userEv?.id) turn.dataset.userEventId = userEv.id;
    if (assistantEv?.id) turn.dataset.assistantEventId = assistantEv.id;
    const det = kit.el('details', 'ex-fold');
    const summary = kit.el('summary');
    summary.title = T.excludedSummaryTitle;
    summary.appendChild(kit.el('span', '', T.excludedPair));
    const ts = userEv?.ts || assistantEv?.ts;
    if (Number.isFinite(ts) && ts > 0) summary.appendChild(kit.el('span', 'ex-dim', ` · ${new Date(ts * 1000).toLocaleString()}`));
    det.appendChild(summary);
    turn.appendChild(det);
    const controls = kit.el('div', 'cc-meta cc-excluded-actions');
    notes.renderContextControl(assistantEv || userEv, controls);
    turn.appendChild(controls);
    // The body is only built while open: no Markdown, images or transcript work for closed folds.
    const paint = () => {
      const existing = Array.from(det.children).find((c) => c.classList?.contains('cc-excluded-content'));
      if (!det.open) {
        existing?.remove();
        return;
      }
      if (existing) return;
      const content = kit.el('div', 'cc-excluded-content');
      det.appendChild(content);
      if (userEv) content.appendChild(renderUser(userEv));
      else if (assistantEv?.question) content.appendChild(kit.el('div', 'cc-ptext', assistantEv.question));
      if (assistantEv && !assistantEv.held) {
        content.appendChild(renderAssistant({ ...assistantEv, context_excluded: false, context_excludable: false }, { readOnly: true }));
      }
      if (!userEv || !assistantEv) content.appendChild(kit.el('div', 'cc-sub', T.partialPage));
    };
    det.open = openExcluded.has(turnId);
    paint();
    det.addEventListener('toggle', () => {
      if (det.open) openExcluded.add(turnId);
      else openExcluded.delete(turnId);
      paint();
    });
    return turn;
  }

  function renderHeldPair(userEv, heldEv) {
    const turn = kit.el('section', `cc-turn cc-held${focusClass([heldEv.id])}`);
    if (heldEv.id) turn.dataset.evId = heldEv.id;
    const det = kit.el('details', 'ex-fold');
    det.appendChild(kit.el('summary', '', T.heldSummary(firstLine(userEv?.text || heldEv.question || '', 40) || T.thisQuestion)));
    if (userEv) det.appendChild(renderUser(userEv));
    else if (heldEv.question) det.appendChild(kit.el('div', 'cc-ptext', heldEv.question));
    turn.appendChild(det);
    const meta = kit.el('div', 'cc-meta');
    notes.renderContextControl(heldEv, meta);
    if (meta.childNodes.length) turn.appendChild(meta);
    return turn;
  }

  function renderFailedTurn(key, userEv, errors) {
    const turn = kit.el('section', `cc-turn cc-failed${focusClass([userEv?.id, ...errors.map((x) => x.id)])}`);
    turn.dataset.failedTurnId = key;
    const turnId = userEv?.turn_id || errors[0]?.turn_id || '';
    if (turnId) turn.dataset.turnId = turnId;
    if (userEv?.id) turn.dataset.userEventId = userEv.id;
    if (errors[0]?.id) turn.dataset.evId = errors[0].id;
    const det = kit.el('details', 'ex-fold');
    const standalone = !userEv && errors.every((x) => x.id === key);
    det.appendChild(kit.el('summary', '', notes.failedSummary(userEv, errors, standalone)));
    mountLazyDetails(det, () => {
      if (userEv) det.appendChild(renderUser(userEv));
      else if (!standalone) det.appendChild(kit.el('div', 'cc-sub', T.partialPage));
      for (const err of errors) {
        const line = kit.el('div', 'cc-sub bad');
        line.appendChild(kit.el('span', 'cc-g', '⎿'));
        const body = kit.el('div', 'ex-md');
        md.render(body, err.error_text || err.text || T.requestFailed);
        line.appendChild(body);
        det.appendChild(line);
      }
    });
    det.open = openFailed.has(key);
    det.addEventListener('toggle', () => {
      if (det.open) openFailed.add(key);
      else openFailed.delete(key);
    });
    turn.appendChild(det);
    const meta = kit.el('div', 'cc-meta');
    const anchor = userEv?.turn_id || userEv?.id || errors[0]?.turn_id || errors[0]?.id || '';
    const retryTarget = userEv?.turn_id || errors[0]?.turn_id || userEv?.id || '';
    if (retryTarget) {
      const retry = kit.button(T.retrySame, 'ctl-xs cc-link', T.retrySameTitle, () => void controller.retryTurn(retryTarget, 'same_params'));
      retry.setAttribute('data-action', 'retry-turn');
      retry.disabled = Boolean(current.activeJob);
      meta.appendChild(retry);
    }
    const deleting = deletingFailed.has(key);
    const del = kit.button(deleting ? T.deleting : T.delete, 'ctl-xs cc-link', T.deleteFailedTitle, async () => {
      if (!anchor || deletingFailed.has(key)) return;
      deletingFailed.add(key);
      rerender();
      const res = await notes.deleteFailedTurn(anchor);
      deletingFailed.delete(key);
      if (res.ok) openFailed.delete(key);
      rerender();
    });
    del.setAttribute('data-action', 'delete-failed');
    del.disabled = !anchor || deleting;
    meta.appendChild(del);
    turn.appendChild(meta);
    return turn;
  }

  function renderRetryControls(ev, foot) {
    const targetId = ev.turn_id || ev.reply_to_event_id || ev.id || '';
    if (!targetId) return;
    const busy = Boolean(current.activeJob);
    const totalVersions = Number(ev.attempts_count || 0);
    const cur = Number(ev.active_version || 1);
    if (ev.turn_id && totalVersions > 1) {
      const nav = kit.el('span', 'ex-attempt-nav');
      nav.setAttribute('aria-label', T.attemptNavLabel);
      const prev = kit.button('‹', 'ctl-xs', T.previousVersion, () => void controller.switchAttempt(ev.turn_id, cur - 1));
      prev.setAttribute('data-action', 'attempt-prev');
      prev.disabled = cur <= 1 || busy;
      const next = kit.button('›', 'ctl-xs', T.nextVersion, () => void controller.switchAttempt(ev.turn_id, cur + 1));
      next.setAttribute('data-action', 'attempt-next');
      next.disabled = cur >= totalVersions || busy;
      nav.append(prev, kit.el('span', '', `${cur} / ${totalVersions}`), next);
      foot.appendChild(nav);
    }
    const wrap = kit.el('span', 'ex-retry-wrap');
    const split = kit.el('span', 'ex-retry-split');
    const main = kit.button(T.retrySame, 'ctl-xs', T.retrySameTitle, () => {
      retryMenuId = '';
      void controller.retryTurn(targetId, 'same_params');
    });
    main.setAttribute('data-action', 'retry-turn');
    main.disabled = busy;
    const caret = kit.button('▾', 'ctl-xs caret', T.retryMenuTitle, (event) => {
      event?.stopPropagation?.();
      retryMenuId = retryMenuId === targetId ? '' : targetId;
      rerender();
    });
    caret.setAttribute('data-action', 'retry-menu');
    split.append(main, caret);
    wrap.appendChild(split);
    if (retryMenuId === targetId) {
      const snap = ev.request_snapshot || {};
      const rawRef = snap.preview?.ref;
      const previewRel = typeof rawRef === 'string' ? rawRef : rawRef?.rel_path || '';
      const assetCount = Array.isArray(snap.asset_refs) ? snap.asset_refs.length : (Array.isArray(ev.assets) ? ev.assets.length : 0);
      const menu = kit.el('div', 'ex-retry-menu');
      menu.appendChild(kit.el('div', 'ex-retry-snap', [T.snapshotTitle, previewRel ? T.snapshotFile(previewRel) : '',
        snap.model_alias ? T.snapshotModel(snap.model_alias, snap.effort || '') : '', assetCount ? T.snapshotImages(assetCount) : '']
        .filter(Boolean).join(' | ')));
      const cfg = current.config;
      const curLabel = cfg ? `${cfg.main_route || cfg.model_alias || ''} · ${cfg.main_effort || ''}` : T.currentModel;
      const same = kit.button(T.retrySameOriginal, 'ctl-xs is-active', '', () => {
        retryMenuId = '';
        void controller.retryTurn(targetId, 'same_params');
      });
      const withCurrent = kit.button(T.retryWithCurrent(curLabel), 'ctl-xs', '', () => {
        retryMenuId = '';
        void controller.retryTurn(targetId, 'with_current_model');
      });
      withCurrent.setAttribute('data-action', 'retry-current-model');
      menu.append(same, withCurrent);
      wrap.appendChild(menu);
    }
    foot.appendChild(wrap);
  }

  function renderRemediationProposals(turn, proposals) {
    for (const prop of proposals) {
      if (!prop || prop.kind !== 'remediation_draft') continue;
      const p = prop.payload && typeof prop.payload === 'object' ? prop.payload : {};
      const box = kit.el('div', 'cc-sub warn');
      box.dataset.proposalId = prop.proposal_id || '';
      box.appendChild(kit.el('span', 'cc-g', '⎿'));
      const col = kit.el('div', 'cc-subcol');
      const sid8 = p.target_sid ? ` · ${String(p.target_sid).slice(0, 8)}` : '';
      const foldPost = (action) => api.postJson(explainRoutes.remediateFold, {
        eid: current.eid,
        event_id: prop.proposal_id,
        action,
      });
      if (prop.skipped && prop.status !== 'sent') {
        const head = kit.el('div', 'cc-vhead cc-fold-head', T.remediationSkippedHead(sid8, true));
        head.setAttribute('data-action', 'remediation-toggle');
        const body = kit.el('div', 'cc-fold-body');
        body.hidden = true;
        if (p.summary) body.appendChild(kit.el('div', 'cc-dimline', p.summary));
        if (p.command) body.appendChild(kit.el('pre', 'cc-dimline', p.command));
        const back = kit.button(T.remediationRestore, 'ctl-xs', T.remediationRestoreTitle, async () => {
          back.disabled = true;
          const res = await foldPost('unskip');
          back.disabled = false;
          if (res?.ok && res.data?.ok) await controller.loadSession({ silentKeepScroll: true });
          else controller.setNotice(resultDetail(res, T.remediationRestoreFailed), 'alert');
        });
        back.setAttribute('data-action', 'remediation-unskip');
        body.appendChild(back);
        head.addEventListener('click', () => {
          body.hidden = !body.hidden;
          head.textContent = T.remediationSkippedHead(sid8, body.hidden);
        });
        col.append(head, body);
        box.appendChild(col);
        turn.appendChild(box);
        continue;
      }
      const stTxt = prop.status === 'sent'
        ? T.remediationStatusSent
        : prop.status === 'failed'
          ? T.remediationStatusFailed
          : T.remediationStatusPending;
      col.appendChild(kit.el('div', 'cc-vhead', T.remediationHead(stTxt, sid8)));
      if (p.summary) col.appendChild(kit.el('div', 'cc-dimline', p.summary));
      if (p.evidence) col.appendChild(kit.el('div', 'cc-dimline', T.remediationEvidence(p.evidence)));
      const ta = kit.el('textarea', 'ex-rem-cmd');
      ta.rows = 2;
      ta.value = p.command || '';
      if (prop.status === 'sent') ta.readOnly = true;
      col.appendChild(ta);
      if (prop.status !== 'sent') {
        const sendB = kit.button(T.remediationSend, 'ctl-xs ex-danger', T.remediationSendTitle, async () => {
          // Snapshot the command before opening the non-modal confirmation bar so edits made while
          // waiting for confirmation cannot alter the payload that was confirmed.
          const command = ta.value;
          const ok = typeof confirm === 'function'
            ? await confirm(T.remediationSendConfirm(String(p.target_sid || '').slice(0, 8)), T.send, command)
            : false;
          if (!ok) return;
          sendB.disabled = true;
          const res = await api.postJson(explainRoutes.remediate, {
            action: 'send',
            eid: current.eid,
            event_id: prop.proposal_id,
            target_sid: p.target_sid || '',
            version: prop.version || 1,
            command,
          });
          sendB.disabled = false;
          if (res?.ok && res.data) {
            const msg = res.data.ok
              ? T.remediationSent
              : (res.data.result?.detail || T.remediationUnconfirmed);
            controller.setNotice(msg, res.data.ok ? 'info' : 'alert');
            await controller.loadSession({ silentKeepScroll: true });
          } else {
            controller.setNotice(resultDetail(res, T.remediationSendFailed), 'alert');
          }
        });
        sendB.setAttribute('data-action', 'remediation-send');
        const dropB = kit.button(T.remediationSkip, 'ctl-xs', T.remediationSkipTitle, async () => {
          dropB.disabled = true;
          sendB.disabled = true;
          const res = await foldPost('skip');
          dropB.disabled = false;
          sendB.disabled = false;
          if (res?.ok && res.data?.ok) await controller.loadSession({ silentKeepScroll: true });
          else controller.setNotice(resultDetail(res, T.actionFailed), 'alert');
        });
        dropB.setAttribute('data-action', 'remediation-skip');
        const acts = kit.el('div', 'cc-acts');
        acts.append(dropB, sendB);
        col.appendChild(acts);
      }
      box.appendChild(col);
      turn.appendChild(box);
    }
  }

  function renderAssistant(ev, { readOnly = false, hasNewer = false } = {}) {
    if (ev.held) return renderHeldPair(null, ev);
    const turn = kit.el('section', `cc-turn cc-a${focusClass([ev.id])}`);
    if (ev.id) turn.dataset.evId = ev.id;
    if (ev.turn_id) turn.dataset.turnId = ev.turn_id;
    if (Array.isArray(ev.blocks) && ev.blocks.length) {
      turn.appendChild(transcript.renderTurn({ role: 'assistant', blocks: normalizeNativeBlocks(ev.blocks) }, current.eid, false));
    } else if (!ev.error_text && ev.text) {
      const row = kit.el('div', 'cc-body');
      row.appendChild(kit.el('span', 'cc-dot', '⏺'));
      const body = kit.el('div', 'ex-md');
      md.render(body, ev.text, { wiki: (target) => () => openKbNote(target) });
      row.appendChild(body);
      turn.appendChild(row);
    }
    if (ev.error_text) {
      const err = kit.el('div', 'cc-sub bad');
      err.append(kit.el('span', 'cc-g', '⎿'), kit.el('span', '', ev.error_text));
      turn.appendChild(err);
    }
    if (!readOnly && Array.isArray(ev.proposals) && ev.proposals.length) {
      renderRemediationProposals(turn, ev.proposals);
    }
    if (readOnly) return turn;
    transcript.renderLeanChecks(turn, ev);
    const foot = kit.el('div', 'cc-foot');
    const modelTag = ev.model_alias ? `${ev.model_alias}${ev.effort ? ` · ${ev.effort}` : ''}` : (ev.model_used || ev.route_used || '');
    if (modelTag) foot.appendChild(kit.el('span', 'cc-model', modelTag));
    renderRetryControls(ev, foot);
    notes.renderContextControl(ev, foot);
    const plain = ev.text || (Array.isArray(ev.blocks) ? ev.blocks.filter((b) => b?.type === 'text' && b.text).map((b) => b.text).join('\n\n') : '');
    const copyBtn = kit.button(T.copy, 'ctl-xs cc-link', T.copyMarkdownTitle, () => copy(plain, T.copiedMarkdown));
    copyBtn.setAttribute('data-action', 'copy-answer');
    const noteBtn = kit.button(T.makeNote, 'ctl-xs cc-link', T.makeNoteTitle, () => void notes.requestNotePreview(ev.id));
    noteBtn.setAttribute('data-action', 'note-preview');
    foot.append(copyBtn, noteBtn);
    turn.appendChild(foot);
    notes.renderAssistantNote(turn, ev, current, hasNewer);
    return turn;
  }

  function renderEvent(ev, hasNewer) {
    if (ev.role === 'topic_divider') {
      const div = kit.el('div', 'ex-divider');
      div.dataset.evId = ev.id || '';
      div.appendChild(kit.el('span', '', ev.text || ev.source_label || ev.source_title || T.newSource));
      return div;
    }
    if (ev.role === 'compaction_boundary') {
      const det = kit.el('details', 'ex-divider');
      det.dataset.evId = ev.id || '';
      det.appendChild(kit.el('summary', '', T.compacted(ev.compacted_turns || 0, ev.pre_tokens ? Math.round(ev.pre_tokens / 1000) : 0)));
      if (ev.summary) det.appendChild(kit.el('div', 'cc-sub', ev.summary));
      return det;
    }
    if (ev.role === 'user') return renderUser(ev);
    if (ev.role === 'assistant') return renderAssistant(ev, { hasNewer });
    const turn = kit.el('section', `cc-turn cc-sys${focusClass([ev.id])}`);
    if (ev.id) turn.dataset.evId = ev.id;
    if (ev.role === 'note_proposal') {
      notes.renderNoteProposal(turn, ev, hasNewer);
      return turn;
    }
    const line = kit.el('div', `cc-sub${ev.role === 'system_error' ? ' bad' : ''}`);
    line.appendChild(kit.el('span', 'cc-g', '⎿'));
    const body = kit.el('div', 'ex-md');
    md.render(body, ev.text || '');
    line.appendChild(body);
    turn.appendChild(line);
    return turn;
  }

  function renderHits(state) {
    renderMode = 'hits';
    nodeCache.clear();
    inner.replaceChildren(kit.el('div', 'cc-note', T.hitCount(state.hits.length)));
    if (!state.hits.length) inner.appendChild(kit.el('div', 'empty', T.noHits));
    for (const hit of state.hits) {
      const item = kit.button('', 'ex-hit', '', () => void controller.jumpToEvent(hit.event_id));
      item.setAttribute('data-hit-event-id', hit.event_id || '');
      item.appendChild(kit.el('div', 'ex-dim', `${hit.role === 'user' ? T.hitQuestion : T.hitAnswer}${hit.source_label ? ` · ${hit.source_label}` : ''}`));
      item.appendChild(kit.el('div', '', hit.snippet || ''));
      inner.appendChild(item);
    }
  }

  function desiredItems(state) {
    const events = state.events;
    const desired = [];
    if (state.hasMoreBefore && state.offset > 0) {
      const off = state.offset;
      desired.push({
        key: '__more__', fp: String(off), build: () => {
          const more = kit.el('div', 'ex-more');
          const b = kit.button(T.earlier(off), 'ctl-sm', T.loadEarlierTitle, () => void controller.loadOlder());
          b.setAttribute('data-action', 'load-older');
          more.appendChild(b);
          return more;
        },
      });
    }
    if (!events.length) desired.push({ key: '__empty__', fp: '1', build: () => kit.el('div', 'empty', T.streamEmpty) });
    // Pair excluded turns by the server's canonical context_turn_id, never by adjacency.
    const excluded = new Map();
    let lastNewerIdx = -1;
    events.forEach((ev, i) => {
      if (ev.role === 'user' || ev.role === 'note_proposal') lastNewerIdx = i;
      if (ev.context_excluded !== true || !['user', 'assistant'].includes(ev.role)) return;
      const id = ev.context_turn_id || ev.id;
      if (!excluded.has(id)) excluded.set(id, {});
      excluded.get(id)[ev.role] = ev;
    });
    const failed = new Map();
    for (const ev of events) {
      const key = failedTurnKey(ev);
      if (!key) continue;
      if (!failed.has(key)) failed.set(key, { user: null, errors: [] });
      if (ev.role === 'user') failed.get(key).user = ev;
      else failed.get(key).errors.push(ev);
    }
    const rendered = new Set();
    for (let i = 0; i < events.length; i++) {
      const ev = events[i];
      const next = events[i + 1];
      const pairKey = ev.context_turn_id || ev.id;
      if (ev.context_excluded === true && excluded.has(pairKey)) {
        if (rendered.has(pairKey)) continue;
        rendered.add(pairKey);
        const { user, assistant } = excluded.get(pairKey);
        desired.push({
          key: `excl:${pairKey}`,
          fp: [pairKey, focusClass([user?.id, assistant?.id]), user ? userFingerprint(user) : '',
            assistant ? `${assistant.id}:${assistant.ts}:${assistant.held ? 'H' : ''}:${hashText(assistant.text)}:${hashText(assistant.thinking)}` : ''].join('||'),
          build: () => renderExcludedPair(pairKey, user, assistant),
        });
        continue;
      }
      const fKey = failedTurnKey(ev);
      if (fKey) {
        if (rendered.has(`failed:${fKey}`)) continue;
        rendered.add(`failed:${fKey}`);
        const group = failed.get(fKey);
        desired.push({
          key: `failed:${fKey}`,
          fp: [fKey, focusClass([group.user?.id, ...group.errors.map((x) => x.id)]), group.user ? userFingerprint(group.user) : '',
            group.errors.map((x) => eventFingerprint(x, false)).join(','), openFailed.has(fKey) ? 'O' : '',
            deletingFailed.has(fKey) ? 'D' : '', state.activeJob ? 'J' : ''].join('||'),
          build: () => renderFailedTurn(fKey, group.user, group.errors),
        });
        continue;
      }
      if (ev.role === 'user' && next?.role === 'assistant' && next.held && !next.context_excluded) {
        desired.push({
          key: `held:${next.id || ev.id || i}`,
          fp: [next.id || '', focusClass([next.id]), userFingerprint(ev), next.question || '',
            next.context_excludable ? 'E' : '', next.context_excluded ? 'X' : ''].join('||'),
          build: () => renderHeldPair(ev, next),
        });
        i++;
        continue;
      }
      const hasNewer = i < lastNewerIdx;
      desired.push({ key: `ev:${ev.id || `idx_${i}`}`, fp: eventFingerprint(ev, hasNewer), build: () => renderEvent(ev, hasNewer) });
    }
    return desired;
  }

  function reconcile(state) {
    current = state;
    if (state.hits !== null) {
      renderHits(state);
      return;
    }
    if (renderMode !== 'stream') {
      inner.replaceChildren();
      nodeCache.clear();
      renderMode = 'stream';
    }
    const nextCache = new Map();
    const nodes = [];
    for (const item of desiredItems(state)) {
      const cached = nodeCache.get(item.key);
      const node = cached && cached.fp === item.fp ? cached.node : item.build();
      if (!node) continue;
      nextCache.set(item.key, { node, fp: item.fp });
      nodes.push(node);
    }
    nodes.push(liveTurnEl, workersEl);
    const keep = new Set(nodes);
    for (const child of Array.from(inner.children)) if (!keep.has(child)) child.remove();
    let cursor = inner.firstChild;
    for (const node of nodes) {
      if (cursor === node) cursor = cursor.nextSibling;
      else inner.insertBefore(node, cursor);
    }
    nodeCache.clear();
    for (const [key, value] of nextCache) nodeCache.set(key, value);
  }

  function paintLive(state) {
    const blocks = normalizeNativeBlocks(state.liveBlocks);
    const turnId = blocks.length ? state.liveTurnId || '' : '';
    const reset = turnId !== liveTurnId || state.eid !== liveEid || blocks.length < liveBlockCache.length;
    const next = blocks.map((block, index) => {
      const fp = JSON.stringify(block);
      const cached = reset ? null : liveBlockCache[index];
      return cached && cached.fp === fp ? cached : { fp, nodes: transcript.renderBlock(block, state.eid) };
    });
    if (reset) liveTurnBody.replaceChildren();
    // Work backward so even a block with zero or multiple nodes can be replaced in place.
    let anchor = null;
    for (let index = next.length - 1; index >= 0; index--) {
      const entry = next[index];
      const prev = reset ? null : liveBlockCache[index];
      if (entry !== prev) {
        for (const node of prev?.nodes ?? []) node.remove();
        for (const node of entry.nodes) liveTurnBody.insertBefore(node, anchor);
      }
      if (entry.nodes.length) anchor = entry.nodes[0];
    }
    liveBlockCache = next;
    liveTurnId = turnId;
    liveEid = state.eid;
    if (turnId) liveTurnEl.setAttribute('data-live-turn-id', turnId);
    else liveTurnEl.removeAttribute('data-live-turn-id');
    liveTurnEl.hidden = !blocks.length;
    if (!blocks.length) liveTurnBody.remove();
    else if (!liveTurnBody.parentNode) liveTurnEl.appendChild(liveTurnBody);
  }

  // In-flight steps sit at the end of the stream, where Claude Code draws running tools. The active
  // job is addressable as a pending turn as soon as the server acknowledges it.
  function paintWorkers(state) {
    workersEl.replaceChildren();
    const job = state.activeJob;
    if (job) {
      workersEl.setAttribute('data-turn-id', String(job.turn_id || job.job_id));
      workersEl.setAttribute('data-job-status', String(job.status || ''));
    } else {
      workersEl.removeAttribute('data-turn-id');
      workersEl.removeAttribute('data-job-status');
    }
    const workers = state.workers;
    if (!workers.length) {
      if (state.submitting) workersEl.appendChild(kit.el('div', 'cc-step run', T.preparing));
      else if (job) workersEl.appendChild(kit.el('div', 'cc-step run', `✻ ${T.jobKind(job.kind)} · ${T.jobStage(job.stage)}`));
      return;
    }
    for (const worker of workers) {
      const st = worker.status === 'done' ? 'done' : worker.status === 'failed' ? 'fail' : 'run';
      const row = kit.el('div', `cc-step ${st}`);
      row.append(kit.el('span', 'cc-g', st === 'done' ? '⏺' : st === 'fail' ? '✗' : '✻'),
        kit.el('span', '', `${worker.role || ''}${worker.detail ? ` · ${worker.detail}` : ''}`));
      workersEl.appendChild(row);
    }
  }

  function closeRetryMenu() {
    if (!retryMenuId) return false;
    retryMenuId = '';
    return true;
  }

  return { flow, inner, reconcile, paintLive, paintWorkers, closeRetryMenu, get renderMode() { return renderMode; } };
}
