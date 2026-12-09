// Composer state for the explain stream: the unsent draft, the pending context (quote, preview
// reference, attachments, temporary context refs), submitted-draft bookkeeping with failure
// recovery, and preview-candidate session lookup. Recovery never overwrites newer input.
import { T } from './strings.js';
import { MAX_CONTEXT_REFS, explainRoutes, pendingContextIsEmpty, sanitizeExplainContext } from './wire.js';

export function createComposerState({ api, eid, onChange, setNotice, isClosed = () => false }) {
  const submitted = new Map();
  const recovered = new Map();
  let draft = '';
  let pending = null;
  let parkedSeq = 0;

  const changed = () => onChange?.();

  function ensurePending() {
    pending = pending || { images: [] };
    return pending;
  }

  function dropPendingIfEmpty() {
    if (pendingContextIsEmpty(pending)) pending = null;
  }

  function adopt(saved, { refreshPreview = false } = {}) {
    draft = saved.text;
    pending = saved.context;
    if (pending?.preview_ref && (refreshPreview || pending.previewLookup?.status === 'loading')) void loadPreviewCandidates(pending);
  }

  // `silent` records keystrokes already visible in the textarea without a re-render.
  function setDraft(text, { silent = false } = {}) {
    if (typeof text !== 'string') throw new TypeError('Expected draft text to be a string.');
    if (draft === text) return;
    draft = text;
    if (!silent) changed();
  }

  function appendDraft(text) {
    setDraft(draft ? draft + text : text);
  }

  function addImage(image) {
    if (!image || typeof image.data !== 'string' || !image.data.startsWith('data:image/')) return false;
    const ctx = ensurePending();
    ctx.images = [...(ctx.images || []), { data: image.data, media_type: image.media_type || 'image/png' }];
    changed();
    return true;
  }

  function addTextFile(file) {
    if (!file || typeof file.name !== 'string' || typeof file.text !== 'string') return false;
    const ctx = ensurePending();
    ctx.files = [...(ctx.files || []), { name: file.name, text: file.text }];
    changed();
    return true;
  }

  function removeAttachment(kind, index) {
    const key = { image: 'images', file: 'files', preview: 'previewImages', context: 'context_refs' }[kind];
    if (!key || !pending || !Array.isArray(pending[key])) return false;
    pending[key] = pending[key].filter((_, i) => i !== index);
    dropPendingIfEmpty();
    changed();
    return true;
  }

  function clearQuote() {
    if (pending) {
      for (const key of ['quoted_claim', 'selected_text', 'source_label', 'preview_ref', 'previewLookup', 'previewImages',
        'source_sid', 'source_agent_id', 'turn_uuid']) delete pending[key];
      dropPendingIfEmpty();
    }
    changed();
  }

  function addContextRef(ref) {
    const existing = Array.isArray(pending?.context_refs) ? pending.context_refs : [];
    const dup = ref.kind === 'session'
      ? existing.some((r) => r?.kind === 'session' && r.sid === ref.sid)
      : existing.some((r) => r?.kind === 'dir' && r.rel_path === ref.rel_path);
    if (dup) return { ok: false, reason: 'duplicate' };
    if (existing.length >= MAX_CONTEXT_REFS) {
      setNotice(T.contextRefLimit(MAX_CONTEXT_REFS), 'alert');
      return { ok: false, reason: 'limit' };
    }
    ensurePending().context_refs = [...existing, ref];
    changed();
    return { ok: true };
  }

  function toggleSessionContextRef(item) {
    const sid = String(item?.sid || '').trim();
    if (!sid) return { ok: false, reason: 'invalid' };
    const refs = Array.isArray(pending?.context_refs) ? pending.context_refs : [];
    if (refs.some((r) => r?.kind === 'session' && r.sid === sid)) {
      pending.context_refs = refs.filter((r) => !(r?.kind === 'session' && r.sid === sid));
      dropPendingIfEmpty();
      changed();
      return { ok: true, attached: false };
    }
    const title = String(item.title || item.name || item.rel || sid.slice(0, 8)).trim();
    const res = addContextRef({ kind: 'session', sid, title });
    return { ...res, attached: res.ok };
  }

  async function loadPreviewCandidates(ctx) {
    const ref = ctx?.preview_ref;
    if (!ref || pending !== ctx) return null;
    const { sid, candidates = [] } = ctx.previewLookup || {};
    const lookup = { status: 'loading', sid, candidates };
    ctx.previewLookup = lookup;
    changed();
    const result = await api.postJson(explainRoutes.previewResolve, ref);
    if (isClosed() || pending !== ctx || ctx.preview_ref !== ref || ctx.previewLookup !== lookup) return result;
    const data = result.data;
    if (result.status === 404) {
      ctx.previewLookup = { ...lookup, status: 'unsupported' };
    } else if (!result.ok || data?.unavailable || typeof data?.complete !== 'boolean' || !Array.isArray(data.candidates)
        || !data.candidates.every((c) => typeof c?.sid === 'string' && c.sid)) {
      const detail = result.ok ? data?.unavailable : data?.detail;
      ctx.previewLookup = { ...lookup, status: 'failed', detail: typeof detail === 'string' ? detail : '' };
    } else {
      const hasSid = (value) => data.candidates.some((c) => c.sid === value);
      // A retry keeps the same choice (including an explicit "no session"); a vanished choice is never re-targeted.
      const selectionLost = lookup.sid !== undefined && lookup.sid !== '' && !hasSid(lookup.sid);
      const nextSid = lookup.sid !== undefined ? (selectionLost ? '' : lookup.sid)
        : hasSid(data.recommended_sid) ? data.recommended_sid : '';
      ctx.previewLookup = { status: 'ready', candidates: data.candidates, sid: nextSid, complete: data.complete, selectionLost };
    }
    changed();
    return result;
  }

  function selectPreviewCandidate(sid) {
    const lookup = pending?.previewLookup;
    if (!lookup) return false;
    lookup.sid = String(sid ?? '');
    lookup.selectionLost = false;
    changed();
    return true;
  }

  function retryPreviewCandidates() {
    return pending ? loadPreviewCandidates(pending) : Promise.resolve(null);
  }

  // Merge an external selection (legacy askWithContext): one gesture brings one set of references,
  // never inheriting an older file, session or box image; pasted attachments and refs are kept.
  function mergeContext(ctx, opts = {}) {
    const incoming = sanitizeExplainContext(ctx, opts);
    const ref = incoming.preview_ref;
    const preview = Boolean(ref && ref.kind === 'workspace_file' && ref.rel_path);
    const next = {
      images: pending?.images || [],
      files: pending?.files || [],
      ...(pending?.context_refs?.length ? { context_refs: [...pending.context_refs] } : {}),
      ...incoming,
    };
    next.images = [...(pending?.images || []), ...(preview ? [] : (incoming.images || []))];
    if (preview) {
      next.previewImages = Array.isArray(incoming.images) ? [...incoming.images] : [];
      next.previewLookup = { status: 'loading' };
      delete next.source_sid;
      delete next.source_agent_id;
      delete next.turn_uuid;
    }
    delete next.autoSend;
    delete next.question;
    pending = next;
    changed();
    if (preview) void loadPreviewCandidates(next);
    return { incoming, preview };
  }

  // Take the composer content for submission; returns the snapshot used for recovery.
  function take({ compactOnly = false, text = draft } = {}) {
    const saved = { eid, text: String(text ?? ''), context: pending };
    if (!compactOnly) {
      draft = '';
      pending = null;
    }
    return saved;
  }

  function park(saved) {
    recovered.set(`ask:${++parkedSeq}`, saved);
  }

  // Return a failed submission to an empty composer, or park it when newer input exists.
  function restoreOrPark(saved) {
    if (saved.eid === eid && !draft && !pending) adopt(saved, { refreshPreview: true });
    else park(saved);
  }

  function trackSubmission(jobId, saved) {
    submitted.set(jobId, saved);
  }

  function hasSubmission(jobId) {
    return submitted.has(jobId);
  }

  function forgetSubmission(jobId) {
    submitted.delete(jobId);
  }

  function recoverSubmission(jobId) {
    const saved = submitted.get(jobId);
    submitted.delete(jobId);
    if (!saved) return;
    if (saved.eid === eid && !draft && !pending) adopt(saved);
    else recovered.set(`job:${jobId}`, saved);
  }

  function restoreRecoveredDraft(id) {
    const saved = recovered.get(id);
    if (!saved) return { ok: false, reason: 'missing' };
    if (draft || pending) {
      setNotice(T.restoreDraftBlocked, 'alert');
      return { ok: false, reason: 'composer_busy' };
    }
    recovered.delete(id);
    adopt(saved);
    changed();
    return { ok: true };
  }

  function discardRecoveredDraft(id) {
    recovered.delete(id);
    changed();
  }

  return {
    get draft() { return draft; },
    get pending() { return pending; },
    get recovered() {
      return Array.from(recovered.entries()).filter(([, d]) => d.eid === eid).map(([id, d]) => ({ id, text: d.text }));
    },
    setDraft, appendDraft, addImage, addTextFile, removeAttachment, clearQuote, addContextRef, toggleSessionContextRef,
    loadPreviewCandidates, selectPreviewCandidate, retryPreviewCandidates, mergeContext, take, restoreOrPark,
    trackSubmission, hasSubmission, forgetSubmission, recoverSubmission, restoreRecoveredDraft, discardRecoveredDraft,
  };
}
