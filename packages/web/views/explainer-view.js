// Explainer panel view: Explain/Compute/Knowledge tabs, settings popover, the continuous stream with its
// status dock and context-gap warning, the composer, attachments by picker/drop/paste, and the
// selection hand-off entry point. Styles load from /static/explainer/explainer.css on first mount.
import { createExplainerController, createExplainScroller } from '../explainer/panel.js';
import { T } from '../explainer/strings.js';
import { askConfirm, copyText, createDomKit, explainerIcons, zoomImage } from '../explainer/dom.js';
import { createMarkdownRenderer } from '../explainer/markdown.js';
import { createTranscriptRenderer } from '../explainer/transcript.js';
import { createNoteActions } from '../explainer/notes.js';
import { createContextPicker } from '../explainer/context-picker.js';
import { createComposer } from '../explainer/composer.js';
import { createStreamView } from '../explainer/stream.js';
import { mountKbBrowser } from '../explainer/kb-browser.js';
import { formatExplainHandoff, mountComputePane } from '../explainer/compute-pane.js';
import { COMPUTE_EID, formatTokens } from '../explainer/wire.js';
import { resolveStaticAssetUrl } from '../shared/render.js';

const STYLESHEET_HREF = '/static/explainer/explainer.css';
const NOTICE_MS = 4000;
const NARROW_TOP_CONTROLS_PX = 640; // match kb-browser.js NARROW_PX: hoist route/peer controls whenever the pane itself is narrow

export function ensureExplainerStyles(doc, win = doc?.defaultView ?? globalThis.window ?? null) {
  if (!doc?.head || typeof doc.createElement !== 'function') return null;
  const existing = doc.querySelector?.('link[data-explainer-css]');
  if (existing) return existing;
  const link = doc.createElement('link');
  link.setAttribute('rel', 'stylesheet');
  link.setAttribute('href', resolveStaticAssetUrl(STYLESHEET_HREF, win));
  link.setAttribute('data-explainer-css', '');
  doc.head.appendChild(link);
  return link;
}

function clipboardFiles(data) {
  if (!data) return [];
  const out = Array.from(data.files || []);
  if (!out.length) {
    for (const item of Array.from(data.items || [])) {
      if (item.kind === 'file') {
        const file = item.getAsFile?.();
        if (file) out.push(file);
      }
    }
  }
  return out;
}

export function mountExplainerView({
  container,
  controller,
  scroller = null,
  markdownDom = null,
  api = null,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  onRequestVisible = null,
  watchFactory, socketFactory, onAuthExpired,
} = {}) {
  if (!container || !doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a DOM container and document.');
  if (!controller || typeof controller.submitAsk !== 'function' || typeof controller.setDraft !== 'function') {
    throw new TypeError('Expected an Explainer controller.');
  }
  const client = api ?? controller.api;
  ensureExplainerStyles(doc, win);
  const kit = createDomKit(doc);
  const disposers = [];
  let disposed = false;
  let tab = 'chat';
  let cfgOpen = false;
  let lastCfgKey = '';
  let drawerOpen = false;
  let savedSnapshot = null;
  let noticeSeq = 0;
  let noticeTimer = 0;
  let lastPointerInside = false;
  let kb = null;
  let compute = null;
  let computeController = null;
  let state = controller.state;

  function listen(target, type, fn, options) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, fn, options);
    disposers.push(() => target.removeEventListener(type, fn, options));
  }

  const root = kit.el('div', 'ws-explainer-view ex-root');
  root.setAttribute('data-role', 'explainer-root');
  root.setAttribute('data-drop-hint', T.dropHint);
  const confirm = (message, okLabel, detail) => askConfirm(kit, root, message, okLabel, detail);
  const showImage = (url, alt) => zoomImage(kit, root, url, alt);
  const copy = async (text, okText) => {
    const res = await copyText(win, text);
    controller.setNotice(res.ok ? (okText || T.copied) : (res.error || T.copyFailed), res.ok ? 'info' : 'alert');
  };
  const md = createMarkdownRenderer({ markdownDom, window: win, kit, onImage: showImage, onCopy: copy });
  const transcript = createTranscriptRenderer({
    api: client, kit, md, onImage: showImage,
    onNotice: (text, tone) => controller.setNotice(text, tone),
    onEventPatched: (id, patch) => controller.patchEvent(id, patch),
    compute: { window: win, copy, onExplain: (context) => sendToExplain(formatExplainHandoff(context)) },
  });
  const openKbNote = (rel) => {
    switchTab('kb');
    void kb?.openNote(rel);
  };
  const notes = createNoteActions({ api: client, controller, kit, md, confirm, openKbNote });
  const picker = createContextPicker({ api: client, controller, kit });
  const composer = createComposer({ controller, kit, picker, window: win });
  const stream = createStreamView({
    controller, api: client, kit, md, transcript, notes, confirm, openKbNote, copy, onImage: showImage,
    requestRender: () => renderStream(controller.state, { kind: 'stream', stick: false }),
  });
  const activeScroller = scroller ?? createExplainScroller({
    requestFrame: typeof win?.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : undefined,
  });

  /* Header */
  const header = kit.el('header', 'ws-pane-header ex-bar');
  const chatTab = kit.button(T.tabExplain, 'ctl-sm is-active', T.tabExplainTitle, () => switchTab('chat'));
  chatTab.setAttribute('data-action', 'explainer-tab-chat');
  const computeTab = kit.button(T.tabCompute, 'ctl-sm', T.tabComputeTitle, () => switchTab('compute'));
  computeTab.setAttribute('data-action', 'explainer-tab-compute');
  computeTab.setAttribute('aria-pressed', 'false');
  const kbTab = kit.button(T.tabKnowledge, 'ctl-sm', T.tabKnowledgeTitle, () => switchTab('kb'));
  kbTab.setAttribute('data-action', 'explainer-tab-kb');
  chatTab.setAttribute('aria-pressed', 'true');
  kbTab.setAttribute('aria-pressed', 'false');
  const cfgBtn = kit.iconButton(explainerIcons.gear, 'ctl-sm', T.settings, () => {
    cfgOpen = !cfgOpen;
    if (cfgOpen) { composer.closeMenus(); compute?.closeMenus(); }
    paintConfig();
    if (cfgOpen) void controller.refreshConfig();
  });
  cfgBtn.setAttribute('data-action', 'explainer-settings');
  const engineDot = kit.el('span', 'cp-engine-dot');
  engineDot.setAttribute('aria-hidden', 'true');
  const libraryBtn = kit.button('', 'ctl-sm cp-library-button', T.compute.libraryTitle, () => compute?.toggleDrawer());
  libraryBtn.setAttribute('data-action', 'compute-library-toggle');
  libraryBtn.setAttribute('aria-expanded', 'false');
  libraryBtn.append(engineDot, kit.el('span', '', T.compute.library));
  libraryBtn.hidden = true;
  header.append(chatTab, computeTab, kbTab, kit.el('span', 'grow'), libraryBtn, cfgBtn);
  const cfgSlot = kit.el('div', 'ex-slot ex-cfg-slot');
  cfgSlot.hidden = true;

  /* Chat pane */
  const chatPane = kit.el('div', 'ex-chat');
  const subbar = kit.el('div', 'ex-subbar');
  const searchIn = kit.el('input', 'ws-input ctl-sm');
  searchIn.type = 'search';
  searchIn.placeholder = T.streamSearchPlaceholder;
  searchIn.setAttribute('data-role', 'explainer-search');
  const doSearch = () => void controller.search(String(searchIn.value ?? ''));
  listen(searchIn, 'keydown', (event) => { if (event.key === 'Enter') doSearch(); });
  const searchBtn = kit.button('⌕', 'ctl-sm', T.searchStream, doSearch);
  searchBtn.setAttribute('data-action', 'explainer-search');
  const backBtn = kit.button(T.back, 'ctl-sm', T.backToStream, () => {
    searchIn.value = '';
    void controller.clearSearch();
  });
  backBtn.hidden = true;
  subbar.append(searchIn, searchBtn, backBtn);

  const flowWrap = kit.el('div', 'ex-flow-wrap');
  const jumpBtn = kit.button('', 'ctl-sm ex-jump-bottom', T.jumpBottomTitle);
  jumpBtn.append(kit.el('span', 'dot'), kit.el('span', '', T.jumpBottom));
  jumpBtn.hidden = true;
  flowWrap.append(stream.flow, jumpBtn);

  const dock = kit.el('div', 'ex-status-dock idle');
  dock.setAttribute('role', 'status');
  dock.setAttribute('aria-live', 'polite');
  const dockBar = kit.el('div', 'ex-status-bar');
  const phase = kit.el('span', 'ex-status-phase', T.ready);
  const detail = kit.el('span', 'ex-status-detail', '');
  const elapsed = kit.el('span', 'ex-status-meta', '');
  const tokens = kit.el('span', 'ex-status-meta', '');
  const drawerBtn = kit.button(T.details, 'ctl-xs', T.detailsTitle, () => {
    drawerOpen = !drawerOpen;
    paintDock(state);
  });
  drawerBtn.hidden = true;
  const stopBtn = kit.button(T.stop, 'ctl-xs is-alert ex-status-stop', T.stopTurnTitle, () => void controller.interrupt());
  stopBtn.setAttribute('data-action', 'explainer-stop');
  stopBtn.hidden = true;
  dockBar.append(kit.el('span', 'ex-pulse'), phase, detail, elapsed, tokens, drawerBtn, stopBtn);
  const drawer = kit.el('div', 'ex-status-drawer');
  dock.append(dockBar, drawer);

  const warnBar = kit.el('div', 'ex-ctx-warn is-alert');
  warnBar.setAttribute('role', 'alert');
  warnBar.hidden = true;
  const warnText = kit.el('div', 'ex-ctx-warn-text', '');
  const warnClose = kit.button('×', 'ctl-xs', T.dismissWarning, () => controller.dismissContextWarning());
  warnBar.append(warnText, warnClose);

  chatPane.append(subbar, flowWrap, dock, warnBar, composer.element);
  const computePane = kit.el('div', 'ex-compute');
  computePane.hidden = true;
  const kbPane = kit.el('div', 'ex-kb');
  kbPane.hidden = true;
  const toast = kit.el('div', 'ex-toast');
  toast.setAttribute('role', 'status');
  toast.setAttribute('aria-live', 'polite');
  toast.hidden = true;
  root.append(header, cfgSlot, chatPane, computePane, kbPane, toast);
  container.appendChild(root);

  const mobileMedia = win?.matchMedia?.('(max-width: 820px), (pointer: coarse)') ?? null;
  function isNarrowPane() {
    const width = root.clientWidth || container?.clientWidth || 0;
    return width > 0 && width < NARROW_TOP_CONTROLS_PX;
  }
  function syncMobileHeaderControls() {
    const toTop = Boolean(mobileMedia?.matches) || isNarrowPane();
    root.classList?.toggle?.('ex-mobile-top-controls', toTop);
    const { routePill, peerToggle, routeSlot, bar } = composer;
    if (!routePill || !peerToggle || !routeSlot || !bar) return;
    if (toTop) {
      if (typeof header.insertBefore === 'function') {
        if (routePill.parentNode !== header) header.insertBefore(routePill, libraryBtn);
        if (peerToggle.parentNode !== header) header.insertBefore(peerToggle, libraryBtn);
      }
      if (typeof root.insertBefore === 'function' && routeSlot.parentNode !== root) {
        root.insertBefore(routeSlot, chatPane);
      }
      routePill.hidden = tab === 'kb';
      peerToggle.hidden = tab !== 'chat';
    } else {
      routePill.hidden = false;
      peerToggle.hidden = false;
      if (typeof bar.insertBefore === 'function') {
        const anchor = bar.firstChild;
        if (routePill.parentNode !== bar) bar.insertBefore(routePill, anchor);
        if (peerToggle.parentNode !== bar) bar.insertBefore(peerToggle, routePill.nextSibling ?? anchor);
      }
      if (typeof composer.element.insertBefore === 'function' && routeSlot.parentNode !== composer.element) {
        composer.element.insertBefore(routeSlot, composer.element.firstChild);
      }
    }
  }
  syncMobileHeaderControls();
  listen(mobileMedia, 'change', syncMobileHeaderControls);
  listen(win, 'resize', syncMobileHeaderControls);

  const detachScroller = typeof activeScroller.attach === 'function'
    ? activeScroller.attach({
      flow: stream.flow,
      inner: stream.inner,
      jumpButton: jumpBtn,
      ResizeObserver: win?.ResizeObserver ?? globalThis.ResizeObserver ?? null,
      onUi: ({ showJump, hasNew }) => {
        jumpBtn.hidden = !showJump;
        jumpBtn.classList.toggle('has-new', Boolean(hasNew));
      },
    })
    : null;

  function sendToExplain(draftText) {
    controller.setDraft(draftText);
    switchTab('chat');
    composer.textarea.focus?.();
  }

  function switchTab(next) {
    if (disposed) return;
    const target = next === 'kb' || next === 'compute' ? next : 'chat';
    if (target === tab) {
      if (target === 'kb') void kb?.refreshNotes();
      if (target === 'compute') void compute?.refreshStatus();
      return;
    }
    if (tab === 'chat') {
      savedSnapshot = activeScroller.beforeHide?.() ?? null;
      composer.closeMenus();
    }
    if (tab === 'compute') { compute?.setDrawer(false); compute?.closeMenus(); }
    tab = target;
    root.classList.toggle('ex-compute-active', tab === 'compute');
    libraryBtn.hidden = tab !== 'compute';
    for (const [name, button, pane] of [['chat', chatTab, chatPane], ['compute', computeTab, computePane], ['kb', kbTab, kbPane]]) {
      const active = tab === name;
      pane.hidden = !active;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', String(active));
    }
    syncMobileHeaderControls();
    if (tab === 'compute') {
      if (!compute) {
        const timers = typeof win?.setTimeout === 'function' ? win : globalThis;
        computeController = createExplainerController({
          api: client, eid: COMPUTE_EID, connectOnInit: false, timers, socketFactory, onAuthExpired,
          ...(typeof watchFactory === 'function' ? { watchFactory } : typeof win?.EventSource === 'function' ? { watchFactory: (url) => new win.EventSource(url) } : {}),
          isVisible: () => tab === 'compute' && !container?.closest?.('[hidden]'),
          onStateChange: (next) => compute?.render(next),
        });
        compute = mountComputePane({
          api: client, controller: computeController, kit, md, copy, onImage: showImage, onSendToExplain: sendToExplain,
          notify: (text, tone) => controller.setNotice(text, tone), timers, window: win,
          narrow: (computePane.clientWidth || root.clientWidth || container.clientWidth || win?.innerWidth || 0) <= 640,
          onHealth: ({ tone, title }) => {
            engineDot.setAttribute('data-health', tone);
            libraryBtn.title = title;
            libraryBtn.setAttribute('aria-label', [T.compute.library, title].join(' · '));
          },
          onDrawerChange: (open, focus) => {
            libraryBtn.classList.toggle('is-active', open);
            libraryBtn.setAttribute('aria-expanded', String(open));
            if (focus) libraryBtn.focus?.();
          },
        });
        computePane.appendChild(compute.element);
        if (typeof socketFactory === 'function' || typeof watchFactory === 'function' || typeof (win?.EventSource ?? globalThis.EventSource) === 'function') {
          computeController.connectWatch();
        }
        void computeController.refresh({ absorbInitialWatchSync: true });
      }
      void compute.refreshStatus();
    } else if (tab === 'kb') {
      if (!kb) {
        kb = mountKbBrowser({
          api: client, kit, md, confirm, notify: (text, tone) => controller.setNotice(text, tone),
          timers: win ?? globalThis,
          requestFrame: typeof win?.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : undefined,
          cancelFrame: typeof win?.cancelAnimationFrame === 'function' ? (id) => win.cancelAnimationFrame(id) : undefined,
          ResizeObserver: win?.ResizeObserver ?? globalThis.ResizeObserver ?? null,
        });
        kbPane.appendChild(kb.element);
        kb.render();
      }
      void kb.refreshNotes();
    } else {
      renderStream(controller.state, { kind: 'stream', stick: false });
      activeScroller.afterShow?.(savedSnapshot);
      savedSnapshot = null;
    }
    queueMathFit();
  }

  function toggleRow(label, on, title, patch, ariaLabel) {
    const row = kit.el('div', 'ex-cfg-row');
    row.appendChild(kit.el('label', '', label));
    const b = kit.button(on ? T.on : T.off, `ctl-sm${on ? ' is-active' : ''}`, title, () => void controller.saveConfig(patch));
    b.setAttribute('aria-pressed', String(on));
    b.setAttribute('aria-label', ariaLabel || label);
    row.appendChild(b);
    return row;
  }

  function paintConfig() {
    const key = cfgOpen ? JSON.stringify(state.config ?? null) : '';
    cfgBtn.classList.toggle('is-active', cfgOpen);
    cfgSlot.hidden = !cfgOpen;
    if (key === lastCfgKey) return;
    lastCfgKey = key;
    cfgSlot.replaceChildren();
    if (!cfgOpen) return;
    const box = kit.el('section', 'ex-cfg-pop');
    box.setAttribute('data-role', 'explainer-settings');
    const cfg = state.config;
    if (!cfg) {
      box.appendChild(kit.el('div', 'ex-dim', T.loadingConfig));
      cfgSlot.appendChild(box);
      return;
    }
    const vaultRow = kit.el('div', 'ex-cfg-row');
    vaultRow.appendChild(kit.el('label', '', T.vaultLabel));
    const vaultIn = kit.el('input', 'ws-input ctl-sm');
    vaultIn.type = 'text';
    vaultIn.value = cfg.vault_dir || '';
    vaultIn.setAttribute('data-role', 'vault-dir');
    vaultRow.append(vaultIn, kit.button(T.save, 'ctl-sm', T.saveVaultTitle, () => void controller.saveConfig({ vault_dir: String(vaultIn.value ?? '').trim() })));
    box.appendChild(vaultRow);
    const leanOn = cfg.lean_auto !== 'off';
    box.appendChild(toggleRow(T.leanAutoLabel, leanOn, T.leanAutoTitle, { lean_auto: leanOn ? 'off' : 'auto' }));
    const compactOn = cfg.compaction_enabled !== false;
    box.appendChild(toggleRow(T.autoCompactLabel, compactOn, T.autoCompactTitle, { compaction_enabled: !compactOn }));
    box.appendChild(kit.el('div', 'ex-cfg-note', T.autoCompactNote));
    const conceptOn = cfg.concept_auto_handoff === true;
    box.appendChild(toggleRow(T.conceptHandoffLabel, conceptOn, T.conceptHandoffTitle, { concept_auto_handoff: !conceptOn }));
    box.appendChild(kit.el('div', 'ex-cfg-note', T.conceptHandoffNote));
    const kbOn = cfg.knowledge_mcp === true;
    box.appendChild(toggleRow(T.knowledgeMcpLabel, kbOn, T.knowledgeMcpTitle, { knowledge_mcp: !kbOn }));
    const actRow = kit.el('div', 'ex-cfg-row');
    actRow.appendChild(kit.el('label', '', T.contextActions));
    actRow.appendChild(kit.button(T.compact, 'ctl-sm', T.compactHistoryTitle, () => {
      cfgOpen = false;
      paintConfig();
      if (tab === 'compute') compute?.setDraft('/compact');
      else {
        controller.setDraft('/compact');
        switchTab('chat');
        composer.textarea.focus?.();
      }
    }));
    box.appendChild(actRow);
    const lean = cfg.lean_status || {};
    box.appendChild(kit.el('div', 'ex-cfg-note', T.leanStatusNote(lean.available ? T.leanAvailable(lean.version || '', Boolean(lean.has_mathlib)) : T.leanMissing)));
    cfgSlot.appendChild(box);
  }

  function paintDock(current) {
    const st = current.runtime || {};
    const busy = Boolean(st.busy || current.activeJob);
    const waiting = Boolean(st.waiting_peer);
    dock.className = `ex-status-dock ${waiting ? 'waiting-peer' : busy ? 'busy' : 'idle'}`;
    phase.textContent = st.phase_label || (busy ? T.thinking : T.ready);
    const ver = st.claude_version ? T.claudeVersion(st.claude_version) : '';
    const model = st.model_alias ? `${st.model_alias} · ${st.effort || ''}` : '';
    detail.textContent = st.phase_detail || [ver, model].filter(Boolean).join(' · ');
    elapsed.textContent = busy && st.elapsed_s ? `${st.elapsed_s}s` : '';
    tokens.textContent = st.context_tokens ? T.contextMeter(formatTokens(st.context_tokens)) : '';
    tokens.title = st.context_tokens ? T.contextMeterTitle : '';
    const acts = Array.isArray(st.activities) ? st.activities : [];
    drawerBtn.hidden = !acts.length;
    drawerBtn.textContent = drawerOpen ? T.collapseDetails : T.details;
    stopBtn.hidden = !busy;
    stopBtn.textContent = waiting ? T.stopWaiting : T.stop;
    drawer.classList.toggle('open', drawerOpen && acts.length > 0);
    drawer.replaceChildren();
    if (!drawerOpen) return;
    for (const act of acts) {
      const row = kit.el('div', `ex-act-row ${act.status || 'running'}`);
      const glyph = act.status === 'done' ? '✓' : act.status === 'error' ? '✗' : act.status === 'waiting' ? '…' : '✻';
      row.append(kit.el('span', 'st', glyph), kit.el('span', 'txt', `${act.label || ''}${act.detail ? ` · ${act.detail}` : ''}`),
        kit.el('span', 'tm', act.elapsed_s ? `${act.elapsed_s}s` : ''));
      if (act.kind === 'subagent' && act.task_id && act.status === 'running') {
        const stopSub = kit.button(T.stopSubagent, 'ctl-xs', T.stopSubagentTitle, () => void controller.stopTask(act.task_id));
        stopSub.setAttribute('data-action', 'stop-subagent');
        row.appendChild(stopSub);
      }
      drawer.appendChild(row);
    }
  }

  function paintNotice(current) {
    const n = current.notice;
    if (!n || n.seq === noticeSeq) return;
    noticeSeq = n.seq;
    toast.textContent = n.text;
    toast.hidden = false;
    toast.classList.toggle('is-alert', n.tone === 'alert');
    const timers = win ?? globalThis;
    if (noticeTimer) timers.clearTimeout(noticeTimer);
    noticeTimer = timers.setTimeout(() => {
      noticeTimer = 0;
      toast.hidden = true;
    }, NOTICE_MS);
  }

  function scrollIntent(change) {
    if (change.stick === true || change.stick === 'bottom') return 'bottom';
    if (change.stick === 'top') return 'top';
    if (change.stick === false) return 'keep';
    return undefined;
  }

  // Live deltas can arrive many times per frame; paint the live turn at most once per frame.
  let livePaintQueued = false;
  function paintLiveNow() {
    livePaintQueued = false;
    if (disposed) return;
    stream.paintLive(controller.state);
    if (tab === 'chat') activeScroller.noteNewContent?.();
  }

  function scheduleLivePaint() {
    if (livePaintQueued) return;
    if (typeof win?.requestAnimationFrame !== 'function') {
      paintLiveNow();
      return;
    }
    livePaintQueued = true;
    win.requestAnimationFrame(paintLiveNow);
  }

  function renderStream(current, change) {
    if (disposed) return;
    if (change.kind === 'live') {
      stream.paintWorkers(current);
      scheduleLivePaint();
      return;
    }
    const keepTop = stream.flow.scrollTop || 0;
    if (change.prepend) activeScroller.prependKeepingAnchor(() => stream.reconcile(current));
    else stream.reconcile(current);
    stream.paintLive(current);
    stream.paintWorkers(current);
    backBtn.hidden = current.hits === null;
    if (tab !== 'chat' || change.prepend) return;
    if (change.focus) {
      const target = Array.from(stream.inner.querySelectorAll?.('[data-ev-id],[data-turn-id],[data-user-event-id],[data-assistant-event-id]') ?? [])
        .find((node) => [node.dataset?.evId, node.dataset?.turnId, node.dataset?.userEventId, node.dataset?.assistantEventId].includes(change.focus));
      target?.scrollIntoView?.({ block: 'center' });
      return;
    }
    activeScroller.commitAfterRender?.(scrollIntent(change), keepTop);
  }

  const streamKinds = new Set(['stream', 'jobs', 'live', 'workers', 'state', 'handoff']);
  function render(next = controller.state) {
    if (disposed || !next) return;
    state = next;
    const change = next.change ?? { kind: 'state' };
    composer.render(next);
    paintDock(next);
    warnText.textContent = next.contextWarning || '';
    warnBar.hidden = !next.contextWarning;
    if (cfgOpen && change.kind === 'config') paintConfig();
    paintNotice(next);
    if (change.kind === 'handoff') {
      switchTab('chat');
      onRequestVisible?.();
    }
    if (streamKinds.has(change.kind) || change.submitted) renderStream(next, change);
  }

  /* Attachments: picker, drop and paste share one ingestion path. */
  let dragDepth = 0;
  const hasFiles = (event) => Array.from(event.dataTransfer?.types || []).includes('Files');
  listen(root, 'dragenter', (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth++;
    root.classList.add('ex-drop');
  });
  listen(root, 'dragover', (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
  });
  listen(root, 'dragleave', (event) => {
    if (!hasFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) root.classList.remove('ex-drop');
  });
  listen(root, 'drop', (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    root.classList.remove('ex-drop');
    if (tab === 'compute') void compute?.ingestFiles(event.dataTransfer.files);
    else { switchTab('chat'); void composer.ingestFiles(event.dataTransfer.files); }
  });
  // Capture phase on the document so a paste aimed at the panel (or at the body right after a
  // click inside it) is claimed here before any global terminal paste handler.
  listen(doc, 'pointerdown', (event) => {
    lastPointerInside = Boolean(event.target && root.contains?.(event.target));
  }, true);
  listen(doc, 'paste', (event) => {
    const target = event.target;
    const inside = Boolean(target && target.nodeType === 1 && root.contains?.(target));
    const bodyish = !target || target === doc || target === doc.body || target === doc.documentElement;
    if (!inside && !(bodyish && lastPointerInside)) return;
    const files = clipboardFiles(event.clipboardData);
    if (files.length) {
      event.preventDefault();
      event.stopImmediatePropagation?.();
      if (tab === 'compute') void compute?.ingestFiles(files);
      else { switchTab('chat'); void composer.ingestFiles(files); }
      return;
    }
    const isField = Boolean(target && target.nodeType === 1 && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT|MATH-FIELD)$/.test(target.tagName)));
    if (isField) return;
    let text = '';
    try {
      text = event.clipboardData?.getData?.('text/plain') || '';
    } catch {
      return; // Clipboard read refused: leave the paste to the browser's native handling.
    }
    if (!text) return;
    event.preventDefault();
    event.stopImmediatePropagation?.();
    if (tab === 'compute') compute?.appendDraft(text);
    else {
      switchTab('chat');
      controller.appendDraft(text);
      composer.textarea.focus?.();
    }
  }, true);
  listen(root, 'click', (event) => {
    if (event.target?.closest?.('.ex-retry-wrap')) return;
    if (stream.closeRetryMenu()) renderStream(controller.state, { kind: 'stream', stick: false });
  });
  // KaTeX lays out ordinary inline math in the paragraph. Only an atom that cannot fit
  // gets its own scroller; wrapping every formula would change line breaks and baselines.
  let mathFrame = null;
  function visibleMathScopes() {
    if (tab === 'kb') return [kbPane];
    if (tab === 'compute') return [computePane];
    const flowRect = stream.flow.getBoundingClientRect?.();
    if (!flowRect || flowRect.height <= 0) return [];
    const top = flowRect.top - 400;
    const bottom = flowRect.bottom + 400;
    const scopes = [];
    for (const turn of stream.inner.querySelectorAll('.cc-turn')) {
      const rect = turn.getBoundingClientRect?.();
      if (!rect || (rect.bottom >= top && rect.top <= bottom)) scopes.push(turn);
    }
    return scopes;
  }
  function queueMathFit() {
    if (disposed || mathFrame !== null || typeof win?.requestAnimationFrame !== 'function') return;
    mathFrame = win.requestAnimationFrame(() => {
      mathFrame = null;
      const updates = [];
      for (const scope of visibleMathScopes()) {
        for (const math of scope.querySelectorAll('.ex-md .tp-math:not(.tp-math-d)')) {
          if (math.closest('.tp-tablewrap')) continue;
          const line = math.parentElement?.closest('p, li, .tp-algo-c, .ex-md');
          if (!line?.clientWidth) continue;
          const wasWide = math.classList.contains('ex-math-wide');
          const bounds = line.getBoundingClientRect();
          const wide = wasWide
            ? math.scrollWidth > math.clientWidth + 1
            : Array.from(math.getClientRects()).some((rect) => rect.right > bounds.right + 1 || rect.left < bounds.left - 1);
          if (wide !== wasWide) updates.push([math, wide]);
        }
      }
      for (const [math, wide] of updates) math.classList.toggle('ex-math-wide', wide);
    });
  }
  const mathObserver = typeof win?.MutationObserver === 'function' ? new win.MutationObserver(queueMathFit) : null;
  mathObserver?.observe(stream.inner, { childList: true, subtree: true });
  mathObserver?.observe(kbPane, { childList: true, subtree: true });
  mathObserver?.observe(computePane, { childList: true, subtree: true });
  listen(stream.flow, 'scroll', queueMathFit, { passive: true });
  listen(doc.fonts, 'loadingdone', queueMathFit);
  const RO = win?.ResizeObserver ?? globalThis.ResizeObserver ?? null;
  const panelObserver = typeof RO === 'function' ? new RO(() => {
    syncMobileHeaderControls();
    kb?.relayout();
    queueMathFit();
  }) : null;
  panelObserver?.observe?.(root);
  panelObserver?.observe?.(stream.flow);
  panelObserver?.observe?.(kbPane);
  panelObserver?.observe?.(computePane);

  function sendContext(ctx, opts = {}) {
    if (disposed) return false;
    const ok = controller.sendContext(ctx, opts);
    if (!ok) return false;
    switchTab('chat');
    onRequestVisible?.();
    composer.textarea.focus?.();
    return true;
  }

  render(controller.state);

  function dispose() {
    if (disposed) return;
    disposed = true;
    for (const off of disposers.splice(0)) {
      try { off(); } catch { /* listener already gone */ }
    }
    panelObserver?.disconnect?.();
    mathObserver?.disconnect();
    if (mathFrame !== null) win?.cancelAnimationFrame?.(mathFrame);
    detachScroller?.();
    if (noticeTimer) (win ?? globalThis).clearTimeout(noticeTimer);
    kb?.dispose();
    compute?.dispose();
    computeController?.close();
    root.remove?.();
  }

  return {
    get disposed() { return disposed; },
    get tab() { return tab; },
    get computeController() { return computeController; },
    root,
    elements: {
      header, chatTab, computeTab, kbTab, libraryBtn, cfgBtn, cfgSlot, searchInput: searchIn, stream: stream.flow, inner: stream.inner, jumpBtn,
      statusDock: dock, stopBtn, warnBar, composer: composer.element, promptInput: composer.textarea, startBtn: composer.sendBtn,
      computePane, kbPane, toast,
    },
    render,
    switchTab,
    openKbNote,
    sendContext,
    beforeHide: () => activeScroller.beforeHide?.() ?? null,
    afterShow: () => {
      syncMobileHeaderControls();
      return activeScroller.afterShow?.();
    },
    dispose,
  };
}

// One-call integration entry: controller + scroller + view. activate() connects the legacy watch
// stream and loads config, the first stream page and the job list.
export function mountExplainer({
  container, api, watchFactory, socketFactory, onAuthExpired, markdownDom = null,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  onRequestVisible = null,
} = {}) {
  let view = null;
  const controller = createExplainerController({
    api,
    ...(typeof watchFactory === 'function' ? { watchFactory } : {}),
    socketFactory,
    onAuthExpired,
    connectOnInit: false,
    onStateChange: (next) => view?.render(next),
    timers: win && typeof win.setTimeout === 'function' ? win : globalThis,
    isVisible: () => !container?.closest?.('[hidden]'),
  });
  const scroller = createExplainScroller({
    requestFrame: typeof win?.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : undefined,
  });
  view = mountExplainerView({ container, controller, scroller, markdownDom, api, document: doc, window: win, onRequestVisible, watchFactory, socketFactory, onAuthExpired });
  let activated = false;
  return {
    view,
    controller,
    scroller,
    activate() {
      controller.resume();
      controller.connectWatch();
      if (activated) return Promise.resolve({ ok: true, reason: 'already_active' });
      activated = true;
      return controller.refresh({ absorbInitialWatchSync: true });
    },
    sendContext: (ctx, opts) => view.sendContext(ctx, opts),
    beforeHide: () => view.beforeHide(),
    afterShow: () => view.afterShow(),
    dispose() {
      view.dispose();
      controller.close();
    },
  };
}
