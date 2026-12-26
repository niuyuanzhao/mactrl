// Composer region: persistent textarea, quote/preview-candidate strip, attachment chips, live job
// chips, recovered drafts, route menu, temporary context picker and the action bar. The textarea is
// never rebuilt, so focus, caret and IME composition survive every state change.
import { T } from './strings.js';
import { contextRefLabels, formatTokens, isTerminalJobStatus } from './wire.js';
import { explainerIcons } from './dom.js';
import { isElementVisible, readSystemClipboard } from '../shared/clipboard.js';

const TEXT_FILE_RE = /\.(md|markdown|txt|text|tex|bib|rst|org|py|ipynb|js|mjs|ts|tsx|jsx|json|jsonl|ya?ml|toml|ini|cfg|conf|csv|tsv|log|sh|zsh|bash|fish|c|cc|cpp|cxx|h|hpp|rs|go|java|kt|swift|rb|lua|r|jl|m|mm|scala|hs|ml|el|vim|html?|css|scss|xml|svg|sql|diff|patch)$/i;
const MAX_TEXT_FILE_BYTES = 400 * 1024;
const RUNTIME_ONLY = new Set(['live', 'workers', 'watch']);
const PREVIEW_REASONS = Object.freeze({ file_evidence: T.reasonFileEvidence, same_directory: T.reasonSameDirectory, parent_directory: T.reasonParentDirectory });

function readFile(win, file, mode) {
  const Reader = win?.FileReader ?? globalThis.FileReader;
  if (typeof Reader !== 'function') return Promise.reject(new Error(T.fileReaderUnavailable));
  return new Promise((resolve, reject) => {
    const reader = new Reader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error(T.fileReadFailed));
    if (mode === 'dataurl') reader.readAsDataURL(file);
    else reader.readAsText(file);
  });
}

function insertTextAtSelection(textarea, text) {
  if (!textarea) return String(text || '');
  const cur = String(textarea.value ?? '');
  const start = typeof textarea.selectionStart === 'number' ? textarea.selectionStart : cur.length;
  const end = typeof textarea.selectionEnd === 'number' ? textarea.selectionEnd : start;
  if (typeof textarea.setRangeText === 'function') {
    textarea.setRangeText(text, start, end, 'end');
  } else {
    textarea.value = cur.slice(0, start) + text + cur.slice(end);
    const pos = start + text.length;
    if (typeof textarea.setSelectionRange === 'function') {
      try { textarea.setSelectionRange(pos, pos); } catch { /* Fake DOM may not support selection ranges. */ }
    }
    try {
      textarea.selectionStart = pos;
      textarea.selectionEnd = pos;
    } catch { /* Read-only selection properties on some inputs. */ }
  }
  return String(textarea.value ?? '');
}

/** Create the persistent composer region; accepts `{ input, controls, prepareDraft, onAccepted, onInsertText }` for Chat or Compute. */
export function createComposer({
  controller, kit, picker, window: win = globalThis.window ?? null,
  input = null, controls = null, prepareDraft = null, onAccepted = null, onInsertText = null,
}) {
  let routeMenuOpen = false;
  let pasting = false;
  const c = {
    routeAction: 'route-menu', attachAction: 'attach', attachIcon: explainerIcons.paperclip,
    pasteAction: 'paste', pickerAction: 'context-picker',
    showPeer: true, showMeter: true, showCompact: true, extraBeforeGrow: [],
    sendAction: 'explainer-start', sendLabel: '↑', ...controls,
  };
  const wrap = kit.el('div', 'ex-comp-wrap');
  wrap.setAttribute('data-role', 'explainer-composer');
  const [routeSlot, pickerSlot, quoteSlot, recSlot] = Array.from({ length: 4 }, () => kit.el('div', 'ex-slot'));
  const attSlot = kit.el('div', 'ex-attachments'), jobSlot = kit.el('div', 'ex-attachments'), comp = kit.el('div', 'ex-comp');
  for (const slot of [routeSlot, pickerSlot, quoteSlot, attSlot, jobSlot, recSlot]) slot.hidden = true;

  const inputWrap = kit.el('div', 'ex-comp-in');
  let textarea;
  if (input) {
    textarea = input.textarea;
    inputWrap.append(...(input.nodes ?? [textarea]));
  } else {
    textarea = kit.el('textarea', 'ex-input');
    textarea.rows = 2; textarea.placeholder = T.composerPlaceholder;
    textarea.setAttribute('aria-label', T.composerLabel); textarea.setAttribute('data-role', 'explainer-draft');
    textarea.addEventListener('input', () => controller.setDraft(String(textarea.value ?? ''), { silent: true }));
    textarea.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); void submit(); } });
    inputWrap.appendChild(textarea);
  }

  const bar = kit.el('div', 'ex-comp-bar');
  const routePill = kit.button('', 'ctl-sm ex-route-pill', T.routeTitle, () => {
    routeMenuOpen = !routeMenuOpen; if (routeMenuOpen) picker.setOpen(false);
    render(controller.state);
    if (routeMenuOpen && !controller.state.config) void controller.refreshConfig();
  });
  routePill.setAttribute('data-action', c.routeAction);
  const routeLabel = kit.el('span', 'ex-route-label');
  routePill.append(kit.icon(explainerIcons.sliders), routeLabel);
  const peerToggle = c.showPeer ? kit.button('', 'ctl-sm ex-peer-toggle', '', () => void controller.togglePeerInquiry()) : null;
  if (peerToggle) {
    peerToggle.setAttribute('data-action', 'peer-inquiry');
    peerToggle.addEventListener('mousedown', (e) => { if (kit.doc.activeElement === textarea) e.preventDefault?.(); });
  }
  const fileInput = kit.el('input');
  fileInput.type = 'file'; fileInput.multiple = true; fileInput.hidden = true;
  fileInput.addEventListener('change', () => { ingestFiles(fileInput.files); fileInput.value = ''; });
  const attachBtn = kit.button('', 'ctl-sm ex-attach-btn', T.attachTitle, () => fileInput.click());
  attachBtn.setAttribute('data-action', c.attachAction);
  attachBtn.setAttribute('aria-label', T.attachTitle);
  attachBtn.appendChild(kit.icon(c.attachIcon || explainerIcons.paperclip));
  const pasteBtn = kit.button('', 'ctl-sm ex-paste-btn', T.pasteBtnTitle, () => void pasteFromClipboard());
  pasteBtn.setAttribute('data-action', c.pasteAction);
  pasteBtn.setAttribute('aria-label', T.pasteBtnTitle);
  pasteBtn.append(kit.icon(explainerIcons.clipboard), kit.el('span', '', T.pasteBtn));
  pasteBtn.addEventListener('mousedown', (e) => { if (kit.doc.activeElement === textarea) e.preventDefault?.(); });
  const pickerBtn = kit.button(T.addContext, 'ctl-sm ex-ctx-btn', T.addContextTitle, () => {
    if (picker.toggle()) routeMenuOpen = false;
    render(controller.state);
  });
  pickerBtn.setAttribute('data-action', c.pickerAction);
  const ctxMeter = c.showMeter ? kit.el('span', 'ex-ctx-meter', T.contextMeterEmpty) : null;
  const compactBtn = c.showCompact ? kit.button(T.compact, 'ctl-sm ex-compact-btn', T.compactTitle, () => void controller.submitAsk('/compact', { compactOnly: true })) : null;
  compactBtn?.setAttribute('data-action', 'compact');
  const sendBtn = kit.button(c.sendLabel, 'ctl-sm ex-send-btn', T.sendTitle, () => void submit());
  sendBtn.setAttribute('data-action', c.sendAction); sendBtn.setAttribute('aria-label', T.send);
  bar.append(...[routePill, peerToggle, attachBtn, pasteBtn, pickerBtn, fileInput, ctxMeter, compactBtn, ...c.extraBeforeGrow, kit.el('span', 'grow'), sendBtn].filter(Boolean));
  comp.append(quoteSlot, attSlot, jobSlot, recSlot, inputWrap, bar);
  wrap.append(routeSlot, pickerSlot, comp);

  const sendBlocked = (state, compactOnly = false) => Boolean(
    state.submitting || state.activeJob || (input && state.runtime?.busy) || (!compactOnly && state.peerSaving),
  );

  async function submit() {
    const state = controller.state;
    if (sendBlocked(state)) return null;
    if (prepareDraft) {
      const prepared = prepareDraft(state);
      if (!prepared) return null;
      closeMenus();
      const sending = controller.submitAsk(prepared.question, { compactOnly: Boolean(prepared.compactOnly), priorContext: prepared.priorContext || '' });
      if (controller.state.submitting) onAccepted?.(prepared);
      return sending;
    }
    routeMenuOpen = false; picker.setOpen(false);
    return controller.submitAsk(String(textarea.value ?? ''));
  }

  async function ingestOne(file) {
    const name = file.name || T.pastedContent;
    const type = file.type || '';
    if (type.startsWith('image/')) {
      const data = await readFile(win, file, 'dataurl');
      controller.addImage({ data, media_type: type });
      return;
    }
    if (/\.pdf$/i.test(name) || type === 'application/pdf') {
      controller.setNotice(T.pdfHint(name), 'alert');
      return;
    }
    if (TEXT_FILE_RE.test(name) || type.startsWith('text/') || /json|xml|yaml|toml/.test(type)) {
      if (file.size > MAX_TEXT_FILE_BYTES) {
        controller.setNotice(T.fileTooLarge(name), 'alert');
        return;
      }
      controller.addTextFile({ name, text: await readFile(win, file, 'text') });
      return;
    }
    controller.setNotice(T.unsupportedAttachment(name), 'alert');
  }

  function ingestFiles(fileList) {
    const files = Array.from(fileList || []);
    return Promise.all(files.map((file) => ingestOne(file).catch((error) => {
      controller.setNotice(T.attachmentFailed(file.name || T.pastedContent, error?.message || ''), 'alert');
    })));
  }

  function chip(content, removeTitle, onRemove, className = 'ex-att-chip') {
    const node = kit.el('div', className);
    for (const part of content) node.appendChild(part);
    const remove = kit.button('×', 'ctl-xs', removeTitle, onRemove);
    remove.setAttribute('aria-label', removeTitle);
    node.appendChild(remove);
    return node;
  }

  function previewCandidates(ctx) {
    const lookup = ctx?.previewLookup;
    if (!ctx?.preview_ref || !lookup) return null;
    const box = kit.el('div', 'ex-attachments ex-preview-candidates');
    box.setAttribute('data-preview-candidates', '');
    const detail = (text) => box.appendChild(kit.el('span', 'cc-dimline', text));
    const candidates = lookup.candidates || [];
    const incomplete = lookup.status === 'ready' && !lookup.complete;
    let status = '';
    if (lookup.status === 'loading') status = T.previewLookupLoading;
    else if (lookup.status === 'unsupported') status = T.previewLookupUnsupported;
    else if (lookup.status === 'failed') status = T.previewLookupFailed(lookup.detail || '');
    else if (incomplete) status = candidates.length ? T.previewLookupPartial : T.previewLookupPartialEmpty;
    else if (!candidates.length) status = T.previewLookupNone;
    if (status) {
      if (lookup.status !== 'ready' && candidates.length) status += T.previewKeepsLast;
      detail(status).setAttribute('role', 'status');
    }
    if (lookup.selectionLost) detail(T.previewSelectionLost);
    if (lookup.status === 'failed' || incomplete) {
      const retry = kit.button(T.previewRetry, 'ctl-xs cc-link', T.previewRetryTitle, () => void controller.retryPreviewCandidates());
      retry.setAttribute('data-action', 'preview-retry');
      box.appendChild(retry);
    }
    if (!candidates.length) return box;
    const select = kit.el('select', 'ws-input ctl-xs');
    select.setAttribute('aria-label', T.previewSessionLabel);
    select.appendChild(kit.option('', T.previewNoSession));
    for (const c of candidates) {
      const name = c.title || String(c.sid || '').slice(0, 8) || T.originalSession;
      select.appendChild(kit.option(c.sid, `${name} · ${PREVIEW_REASONS[c.reason] || T.reasonDirectory}${c.online ? '' : T.offlineSuffix}`));
    }
    select.value = lookup.sid || '';
    select.addEventListener('change', () => controller.selectPreviewCandidate(select.value));
    box.appendChild(select);
    const chosen = candidates.find((c) => c.sid === lookup.sid);
    if (chosen) {
      const last = Number.isFinite(chosen.last_activity) && chosen.last_activity > 0 ? new Date(chosen.last_activity * 1000).toLocaleString() : '';
      detail([chosen.cwd, PREVIEW_REASONS[chosen.reason] || T.reasonDirectory,
        last ? `${chosen.activity_estimated ? T.approximately : ''}${last}` : '',
        chosen.agent_id ? T.previewSubagent(chosen.agent_id) : '',
        !chosen.online ? T.previewOffline : !chosen.can_inquire ? T.previewOnlineUnconfirmed : T.online].filter(Boolean).join(' · '));
    }
    return box;
  }

  function renderRouteMenu(config) {
    const pop = kit.el('div', 'ex-route-menu');
    pop.setAttribute('data-role', 'route-menu');
    const models = Array.isArray(config.native_models) ? config.native_models : [];
    pop.appendChild(kit.el('div', 'ex-dim', T.routeModels));
    if (models.length) {
      const opts = kit.el('div', 'ex-route-opts');
      for (const m of models) {
        const current = m.alias === config.model_alias || m.route === config.main_route;
        const b = kit.button(m.label || m.route, `ctl-sm${current ? ' is-active' : ''}`, m.model || '', () => {
          routeMenuOpen = false;
          void controller.saveConfig({ model_alias: m.alias, main_route: m.route });
        });
        b.setAttribute('aria-pressed', String(current));
        opts.appendChild(b);
      }
      pop.appendChild(opts);
    } else {
      pop.appendChild(kit.el('div', 'ex-dim', T.routeNoModels));
    }
    const efforts = Array.isArray(config.efforts) ? config.efforts : [];
    pop.appendChild(kit.el('div', 'ex-dim', T.routeEfforts));
    if (efforts.length) {
      const opts = kit.el('div', 'ex-route-opts');
      for (const effort of efforts) {
        const b = kit.button(effort, `ctl-sm${effort === config.main_effort ? ' is-active' : ''}`, '', () => {
          routeMenuOpen = false;
          void controller.saveConfig({ main_effort: effort });
        });
        opts.appendChild(b);
      }
      pop.appendChild(opts);
    } else {
      pop.appendChild(kit.el('div', 'ex-dim', T.routeNoEfforts));
    }
    return pop;
  }

  function renderQuote(ctx) {
    quoteSlot.replaceChildren();
    const show = Boolean(ctx && (ctx.quoted_claim || ctx.selected_text || ctx.source_label || ctx.preview_ref));
    quoteSlot.hidden = !show;
    if (!show) return;
    const text = `${ctx.source_label ? `[${ctx.source_label}] ` : ''}${ctx.quoted_claim || ctx.selected_text || ''}`;
    quoteSlot.appendChild(chip([kit.el('span', 'ex-quote-t', text.slice(0, 160))], T.removeQuote, () => controller.clearQuote(), 'ex-quote'));
    const candidates = previewCandidates(ctx);
    if (candidates) quoteSlot.appendChild(candidates);
  }

  function renderAttachments(ctx) {
    attSlot.replaceChildren();
    const previewImages = ctx?.previewImages || [];
    const images = ctx?.images || [];
    const files = ctx?.files || [];
    const refs = Array.isArray(ctx?.context_refs) ? ctx.context_refs : [];
    attSlot.hidden = !(previewImages.length || images.length || files.length || refs.length);
    const thumb = (src) => {
      const img = kit.el('img');
      img.src = src;
      return img;
    };
    previewImages.forEach((img, idx) => attSlot.appendChild(chip([thumb(img.data), kit.el('span', '', T.previewImageLabel(idx + 1))],
      T.removePreviewImage, () => controller.removeAttachment('preview', idx))));
    images.forEach((img, idx) => attSlot.appendChild(chip([thumb(img.data), kit.el('span', '', T.imageLabel(idx + 1))],
      T.removeImage, () => controller.removeAttachment('image', idx))));
    files.forEach((file, idx) => {
      const node = chip([kit.el('span', 'ex-att-ico', '📄'), kit.el('span', 'ex-att-name', file.name)], T.removeAttachment,
        () => controller.removeAttachment('file', idx));
      node.title = T.fileChipTitle(file.name, file.text.length);
      attSlot.appendChild(node);
    });
    refs.forEach((ref, idx) => {
      const label = contextRefLabels([ref])[0] || T.contextDirLabel('.');
      attSlot.appendChild(chip([kit.el('span', 'ex-att-name', label)], T.removeContextRef,
        () => controller.removeAttachment('context', idx), 'ex-att-chip ex-ctx-chip'));
    });
  }

  function renderJobs(state) {
    jobSlot.replaceChildren();
    const live = state.jobs.filter((job) => job.eid === state.eid && !isTerminalJobStatus(job.status));
    jobSlot.hidden = !live.length;
    for (const job of live) {
      const node = kit.el('div', 'ex-att-chip ex-job-chip');
      node.setAttribute('data-job-id', job.job_id);
      node.title = job.job_id;
      const label = `${T.jobKind(job.kind)} · ${T.jobStage(job.stage)}`;
      node.appendChild(kit.el('span', '', live.length > 1 ? `${label} · ${String(job.job_id).slice(0, 6)}` : label));
      if (job.cancellable) {
        const stop = kit.button(T.stop, 'ctl-xs is-alert', T.stopJobTitle, () => void controller.cancelActiveJob(job.job_id));
        stop.setAttribute('data-action', 'job-cancel');
        stop.disabled = state.cancelling.includes(job.job_id);
        node.appendChild(stop);
      }
      jobSlot.appendChild(node);
    }
  }

  function renderRecovered(state) {
    recSlot.replaceChildren();
    recSlot.hidden = !state.recovered.length;
    for (const saved of state.recovered) {
      const row = kit.el('div', 'ex-quote');
      row.setAttribute('data-recovered-id', saved.id);
      row.appendChild(kit.el('span', 'ex-quote-t', T.recoveredDraft(saved.text.split('\n').find((l) => l.trim())?.slice(0, 70) || T.quoteOrAttachment)));
      const restore = kit.button(T.restoreDraft, 'ctl-xs', T.restoreDraftTitle, () => controller.restoreRecoveredDraft(saved.id));
      restore.setAttribute('data-action', 'restore-draft');
      const drop = kit.button('×', 'ctl-xs', T.discardDraft, () => controller.discardRecoveredDraft(saved.id));
      row.append(restore, drop);
      recSlot.appendChild(row);
    }
  }

  function render(state) {
    if (ctxMeter) {
      const tokens = Number(state.runtime?.context_tokens || 0);
      ctxMeter.textContent = tokens > 0 ? T.contextMeter(formatTokens(tokens)) : T.contextMeterEmpty;
      ctxMeter.title = tokens > 0 ? T.contextMeterTitle : '';
    }
    if (compactBtn) compactBtn.disabled = sendBlocked(state, true);
    sendBtn.disabled = sendBlocked(state);
    sendBtn.textContent = state.submitting ? '…' : c.sendLabel;
    if (RUNTIME_ONLY.has(state.change?.kind)) return;

    routeSlot.replaceChildren();
    routeSlot.hidden = !(routeMenuOpen && state.config);
    if (routeMenuOpen && state.config) routeSlot.appendChild(renderRouteMenu(state.config));
    pickerSlot.hidden = !picker.isOpen;
    if (picker.isOpen && picker.element.parentNode !== pickerSlot) pickerSlot.appendChild(picker.element);
    if (picker.isOpen) picker.repaint();
    renderQuote(state.pending);
    renderAttachments(state.pending);
    renderJobs(state);
    renderRecovered(state);
    if (!input && textarea.value !== state.draft) textarea.value = state.draft;
    const cfg = state.config;
    routeLabel.textContent = cfg ? `${cfg.main_route || cfg.model_alias || ''} · ${cfg.main_effort || ''} ▾` : '…';
    routePill.setAttribute('aria-expanded', String(routeMenuOpen && Boolean(cfg)));
    pickerBtn.setAttribute('aria-expanded', String(picker.isOpen));
    pickerBtn.classList.toggle('is-active', picker.isOpen);
    if (peerToggle) {
      const peer = cfg?.peer_inquiry_enabled;
      const peerLoaded = typeof peer === 'boolean';
      peerToggle.textContent = peerLoaded ? (peer ? T.peerOn : T.peerOff) : T.peerUnloaded;
      peerToggle.disabled = !peerLoaded || state.peerSaving;
      peerToggle.setAttribute('aria-pressed', String(peerLoaded && peer));
      peerToggle.title = state.peerSaving ? T.peerSaving : peerLoaded ? T.peerTitle : T.peerUnloadedTitle;
    }
  }

  function insertText(text) {
    if (typeof text !== 'string' || !text) return false;
    const nextValue = insertTextAtSelection(textarea, text);
    if (typeof onInsertText === 'function') onInsertText(nextValue, text);
    else controller.setDraft(nextValue, { silent: true });
    return true;
  }

  async function pasteFromClipboard(clipboard = win?.navigator?.clipboard ?? globalThis.navigator?.clipboard) {
    if (pasting) return false;
    pasting = true;
    pasteBtn.disabled = true;
    const stillActive = () => wrap.isConnected !== false && isElementVisible(wrap);
    try {
      const res = await readSystemClipboard(clipboard);
      if (!stillActive()) return false;
      if (res.files.length) {
        await ingestFiles(res.files);
        return true;
      }
      if (res.ok && res.text) {
        return insertText(res.text);
      }
      if (res.status === 'unavailable') controller.setNotice(T.pasteUnavailable, 'alert');
      else if (res.status === 'denied') controller.setNotice(T.pasteDenied, 'alert');
      else if (res.status === 'uri-only') controller.setNotice(T.pasteUriOnly, 'alert');
      else if (res.status === 'unsupported') controller.setNotice(T.pasteUnsupported, 'alert');
      else controller.setNotice(T.pasteEmpty, 'alert');
      return false;
    } finally {
      pasting = false;
      pasteBtn.disabled = false;
    }
  }

  function closeMenus() {
    routeMenuOpen = false;
    picker.setOpen(false);
    render(controller.state);
  }

  return {
    element: wrap, bar, textarea, sendBtn, pasteBtn, routePill, peerToggle, routeSlot,
    render, submit, sendBlocked, ingestFiles, insertText, pasteFromClipboard, closeMenus,
  };
}
