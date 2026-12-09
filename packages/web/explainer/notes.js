// Note drafts (inline cards, version bars, folds) and per-turn context/delete
// actions. Every action surfaces the server's real result; nothing is written before approval.
import { T } from './strings.js';
import { explainRoutes, firstLine, resultDetail } from './wire.js';
import { mountLazyDetails } from './transcript.js';

export function createNoteActions({ api, controller, kit, md, confirm, openKbNote }) {
  const eid = () => controller.state.eid;

  async function post(route, body, fallback, accept = (res) => res.ok && res.data?.ok) {
    const res = await api.postJson(route, body);
    if (accept(res)) return res;
    controller.setNotice(resultDetail(res, fallback), 'alert');
    return { ...res, ok: false };
  }

  async function requestNotePreview(eventId) {
    controller.setNotice(T.noteDrafting);
    const res = await post(explainRoutes.notePreview, { eid: eid(), event_id: eventId || '' }, T.noteDraftFailed,
      (r) => r.ok && Boolean(r.data));
    if (res.ok) controller.setInlineProposal(eventId || '_latest', res.data);
    return res;
  }

  async function dismissNote(eventId) {
    if (!eventId) return { ok: false };
    const res = await post(explainRoutes.noteDismiss, { eid: eid(), event_id: eventId }, T.noteDismissFailed,
      (r) => r.ok && Boolean(r.data?.updated_event));
    if (res.ok) controller.applyUpdatedEvent(res.data.updated_event);
    return res;
  }

  async function switchNoteVersion(eventId, version) {
    const res = await post(explainRoutes.noteVersion, { eid: eid(), event_id: eventId, version }, T.switchVersionFailed,
      (r) => r.ok && Boolean(r.data?.updated_event));
    if (res.ok) controller.applyUpdatedEvent(res.data.updated_event);
    return res;
  }

  async function approveNote({ relPath, content, eventId, draftEid }) {
    const res = await post(explainRoutes.noteApprove, {
      rel_path: relPath, content, eid: draftEid || eid(), event_id: eventId || '',
    }, T.noteWriteFailed);
    if (!res.ok) return res;
    const savedRel = res.data.note?.rel_path || relPath;
    controller.setNotice(T.noteSaved(savedRel));
    return { ...res, savedRel, updatedEvent: res.data.updated_event || null };
  }

  function renderInlineNoteCard(draft, { onDismiss, onApproved, eventId }) {
    const wrap = kit.el('div', 'ex-note-inline');
    wrap.appendChild(kit.el('div', 'cc-dimline', T.noteDraftHeader));
    const pathRow = kit.el('div', 'ex-cfg-row');
    pathRow.appendChild(kit.el('label', '', T.notePath));
    const pathIn = kit.el('input', 'ws-input ctl-sm');
    pathIn.type = 'text';
    pathIn.value = draft.rel_path || '';
    pathIn.setAttribute('data-role', 'note-path');
    pathRow.appendChild(pathIn);
    wrap.appendChild(pathRow);
    const bodyTa = kit.el('textarea', 'ex-note-edit');
    bodyTa.value = draft.content || '';
    bodyTa.setAttribute('data-role', 'note-content');
    if (Array.isArray(draft.cross_links) && draft.cross_links.length) {
      const links = kit.el('div', 'ex-links-suggest');
      links.appendChild(kit.el('span', 'ex-dim', T.noteLinkTo));
      for (const link of draft.cross_links) {
        links.appendChild(kit.button(link.wikilink, 'ctl-xs', link.category, () => {
          bodyTa.value = `${bodyTa.value.trimEnd()}\n- ${T.noteRelated}${link.wikilink}\n`;
        }));
      }
      wrap.appendChild(links);
    }
    wrap.appendChild(bodyTa);
    const acts = kit.el('div', 'ex-note-acts');
    const dismissBtn = kit.button(T.fold, 'ctl-sm', T.foldNoteTitle, async () => {
      dismissBtn.disabled = true;
      try {
        await onDismiss?.();
      } finally {
        dismissBtn.disabled = false;
      }
    });
    dismissBtn.setAttribute('data-action', 'note-dismiss');
    const okBtn = kit.button(T.noteApprove, 'ctl-sm is-active', T.noteApproveTitle, async () => {
      okBtn.disabled = true;
      dismissBtn.disabled = true;
      const res = await approveNote({ relPath: pathIn.value.trim(), content: bodyTa.value, eventId, draftEid: draft.eid });
      okBtn.disabled = false;
      dismissBtn.disabled = false;
      if (!res.ok) return;
      onApproved?.(res.savedRel, res.updatedEvent);
      openKbNote?.(res.savedRel);
    });
    okBtn.setAttribute('data-action', 'note-approve');
    acts.append(dismissBtn, okBtn);
    wrap.appendChild(acts);
    return wrap;
  }

  function versionBar(versions, active, onPick) {
    if (!Array.isArray(versions) || versions.length < 2) return null;
    const bar = kit.el('div', 'ex-ver-bar');
    bar.appendChild(kit.el('span', 'ex-dim', T.versionsLabel));
    for (const v of versions) {
      const on = Number(v.v) === Number(active);
      const b = kit.button(on ? T.versionCurrent(v.v) : `v${v.v}`, `ctl-xs${on ? ' is-active' : ''}`,
        `${v.source || ''} · ${v.status || 'pending'}`, () => { if (!on) void onPick(Number(v.v)); });
      b.setAttribute('aria-pressed', String(on));
      b.setAttribute('data-version', String(v.v));
      bar.appendChild(b);
    }
    return bar;
  }

  function noteVersionBar(ev, draft) {
    return versionBar(draft?.versions || [], draft?.active_v || 0, (v) => switchNoteVersion(ev.id, v));
  }

  function approvedFallback(ev) {
    return (savedPath, updatedEv) => {
      if (updatedEv?.id) controller.applyUpdatedEvent(updatedEv);
      else controller.patchEvent(ev.id, { draft: null, approved_rel: savedPath, text: T.noteSavedText(savedPath) });
    };
  }

  function renderFoldedNote(ev, draft) {
    const det = kit.el('details', 'ex-fold');
    const autoHint = ev.skipped || ev.dismissed ? T.folded : T.autoFolded;
    det.appendChild(kit.el('summary', '', T.foldedNoteSummary(autoHint, draft?.title || T.noteDraftTitle, draft?.active_v ? `v${draft.active_v}` : 'v1')));
    mountLazyDetails(det, () => {
      const inner = kit.el('div', 'ex-fold-body');
      const bar = noteVersionBar(ev, draft);
      if (bar) inner.appendChild(bar);
      inner.appendChild(renderInlineNoteCard(draft, {
        eventId: ev.id || '',
        onDismiss: async () => {
          await dismissNote(ev.id);
          det.open = false;
        },
        onApproved: approvedFallback(ev),
      }));
      det.appendChild(inner);
    });
    return det;
  }

  function vaultLink(relPath) {
    const line = kit.el('div', 'cc-sub');
    line.appendChild(kit.el('span', 'cc-g', '⎿'));
    line.appendChild(kit.button(T.openVaultNote(relPath), 'ctl-xs cc-link', T.openVaultNoteTitle, () => openKbNote?.(relPath)));
    return line;
  }

  // Body of a `note_proposal` stream event.
  function renderNoteProposal(turn, ev, hasNewer) {
    const draft = ev.draft || ev.skipped_draft;
    const shouldFold = !ev.approved_rel && (Boolean(ev.skipped) || Boolean(ev.dismissed) || (Boolean(ev.draft) && hasNewer));
    if (shouldFold && draft) {
      turn.appendChild(renderFoldedNote(ev, draft));
      return;
    }
    const head = kit.el('div', 'cc-body');
    head.appendChild(kit.el('span', 'cc-dot', '⏺'));
    const body = kit.el('div', 'ex-md');
    md.render(body, ev.text || T.noteDraftPending);
    head.appendChild(body);
    turn.appendChild(head);
    if (ev.draft) {
      const bar = noteVersionBar(ev, ev.draft);
      if (bar) turn.appendChild(bar);
      turn.appendChild(renderInlineNoteCard(ev.draft, {
        eventId: ev.id || '',
        onDismiss: () => dismissNote(ev.id),
        onApproved: approvedFallback(ev),
      }));
    } else if (ev.approved_rel) {
      turn.appendChild(vaultLink(ev.approved_rel));
      if (Array.isArray(ev.archived_versions) && ev.archived_versions.length > 1) {
        const det = kit.el('details', 'ex-fold');
        det.appendChild(kit.el('summary', '', T.archivedVersions(ev.archived_versions.length)));
        const ul = kit.el('ul', 'ob-tl-list');
        for (const v of ev.archived_versions) ul.appendChild(kit.el('li', 'ob-tl-item', `v${v.v} · ${v.title || v.rel_path || ''}`));
        det.appendChild(ul);
        turn.appendChild(det);
      }
    }
  }

  // Inline note proposal or approved link under an assistant answer.
  function renderAssistantNote(turn, ev, state, hasNewer) {
    const proposal = ev.id ? state.inlineProposals[ev.id] : null;
    if (proposal) {
      const makeCard = () => renderInlineNoteCard(proposal, {
        eventId: ev.id,
        onDismiss: () => controller.foldInlineProposal(ev.id),
        onApproved: (savedPath, updatedEv) => {
          controller.clearInlineProposal(ev.id);
          if (updatedEv?.id) controller.applyUpdatedEvent(updatedEv);
          else controller.patchEvent(ev.id, { approved_rel: savedPath });
        },
      });
      if (state.inlineFolded[ev.id] || hasNewer) {
        const det = kit.el('details', 'ex-fold');
        det.appendChild(kit.el('summary', '', T.foldedInlineNote(proposal.title || T.noteDraftTitle)));
        mountLazyDetails(det, () => det.appendChild(makeCard()));
        turn.appendChild(det);
      } else {
        turn.appendChild(makeCard());
      }
    } else if (ev.approved_rel) {
      turn.appendChild(vaultLink(ev.approved_rel));
    }
  }

  function renderContextControl(ev, parent) {
    if (!ev?.id || ev.context_excludable !== true) return;
    const excluded = ev.context_excluded === true;
    const b = kit.button(excluded ? T.contextRestore : T.contextExclude, 'ctl-xs cc-link', T.contextControlTitle, async () => {
      b.disabled = true;
      const res = await post(explainRoutes.eventContext, { eid: eid(), event_id: ev.id, excluded: !excluded }, T.contextUpdateFailed);
      b.disabled = false;
      if (res.ok) controller.applyContextUpdate(res.data);
    });
    b.setAttribute('data-action', excluded ? 'context-restore' : 'context-exclude');
    parent.appendChild(b);
  }

  async function deleteFailedTurn(eventId) {
    if (!eventId) return { ok: false };
    if (!await confirm(T.deleteFailedConfirm, T.delete)) return { ok: false, reason: 'declined' };
    const res = await post(explainRoutes.eventDelete, { eid: eid(), event_id: eventId }, T.deleteFailed);
    if (res.ok) controller.applyRemovedEvents(res.data);
    return res;
  }

  function failedSummary(userEv, errors, standalone) {
    return standalone
      ? T.failedStandalone(firstLine(errors[0]?.text || '', 40) || T.errorWord)
      : T.failedTurn(firstLine(userEv?.text || userEv?.quoted || '', 40) || T.thisQuestion);
  }

  return {
    requestNotePreview, dismissNote, switchNoteVersion, approveNote, renderInlineNoteCard, renderNoteProposal,
    renderAssistantNote, renderContextControl, deleteFailedTurn, failedSummary,
  };
}
