// Control panel (opt-in bundle): the real service web UIs in lazily created iframes, the code-server
// overlay with exclusive takeover, and the self-drawn pages (UCP models, UCP perf, runtime
// policies, hosts/VPN/Colab, Claude settings + MCP) over the legacy control-panel routes.
// Mounting builds DOM only and injects /static/control-panel/control-panel.css once; nothing is
// fetched and no timer runs until activate(). deactivate() stops every page's polling and unloads
// the embedded UI, matching the legacy panel close.
import { createPanelKit } from '../control-panel/panel.js';
import { SERVICE_TABS, createServiceFrames } from '../control-panel/services.js';
import { createCodeLayer } from '../control-panel/code-layer.js';
import { createModelsPage } from '../control-panel/models.js';
import { createPerfPage } from '../control-panel/perf.js';
import { createPoliciesPage } from '../control-panel/policies.js';
import { createHostsPage } from '../control-panel/hosts.js';
import { createClaudePage } from '../control-panel/claude-settings.js';

const STYLESHEET_HREF = '/static/control-panel/control-panel.css';
const NOTICE_MS = 4000;

export const CONTROL_PANEL_STRINGS = Object.freeze({
  tabsLabel: '服务面板页面',
  code: '代码',
  codeTitle: '代码（VS Code）',
  models: '模型',
  perf: 'UCP 性能',
  policy: '策略',
  hosts: '主机',
  claude: 'Claude',
  reload: '重新载入当前页',
  pop: '在独立窗口中打开',
  windowTitle: '服务 · ',
  close: '关闭',
});

// Self-drawn pages in tab order after the embedded service tabs.
const PAGE_TABS = Object.freeze([
  Object.freeze({ id: 'models', create: createModelsPage }),
  Object.freeze({ id: 'perf', create: createPerfPage }),
  Object.freeze({ id: 'policy', create: createPoliciesPage }),
  Object.freeze({ id: 'hosts', create: createHostsPage }),
  Object.freeze({ id: 'claude', create: createClaudePage }),
]);

/**
 * Mount the control panel into `container`. Returns {activate, deactivate, dispose}: activate()
 * when the panel becomes visible (hydrates the current tab and starts its polling), deactivate()
 * when it is hidden (stops polling, unloads the embedded UI). `renderer` is accepted for the
 * optional-view contract; these pages render plain DOM text only. With `onClose` (the host's
 * "hide this panel" action) the panel is the legacy full-screen overlay with its own close
 * buttons and Escape; without it the panel fills its container. The optional underlying-view
 * callbacks run synchronously as the touch code layer covers or reveals the workspace.
 */
export function mountControlPanel({
  container,
  api,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  renderer = null,
  setTimer,
  clearTimer,
  setRepeat,
  clearRepeat,
  onClose = null,
  onPop = null,
  onCodePop = null,
  onCodeOpen = null,
  onCodeClose = null,
  onSuspendUnderlying = null,
  onResumeUnderlying = null,
  standalone = false,
  codeStandalone = false,
} = {}) {
  if (!container || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected a DOM container and document.');
  }
  void renderer;
  if (doc.head && !doc.querySelector?.('link[data-control-panel-css]')) {
    const link = doc.createElement('link');
    link.setAttribute('rel', 'stylesheet');
    link.setAttribute('href', STYLESHEET_HREF);
    link.setAttribute('data-control-panel-css', '');
    doc.head.appendChild(link);
  }

  let noticeTimer = null;
  const kit = createPanelKit({
    document: doc, window: win, api, setTimer, clearTimer, setRepeat, clearRepeat,
    notify: (message) => showNotice(message),
  });
  const { el, button } = kit;
  const S = CONTROL_PANEL_STRINGS;

  const closable = typeof onClose === 'function';
  const root = el('div', closable ? 'cp-root cp-overlay' : 'cp-root');
  const bar = el('header', 'ph cp-tabs');
  bar.setAttribute('role', 'tablist');
  bar.setAttribute('aria-label', S.tabsLabel);
  const notice = el('div', 'cp-notice');
  notice.setAttribute('role', 'status');
  notice.hidden = true;
  const body = el('div', 'cp-body');
  root.append(bar, notice, body);
  container.appendChild(root);

  const frames = createServiceFrames(kit, { host: body });
  const code = createCodeLayer(kit, {
    host: root,
    onSuspendUnderlying,
    onResumeUnderlying,
    onPopOut: onCodePop,
    onOpen: onCodeOpen,
    onClose: onCodeClose,
    standalone: codeStandalone,
  });
  const pages = new Map();
  for (const spec of PAGE_TABS) {
    const page = spec.create(kit);
    page.root.hidden = true;
    body.appendChild(page.root);
    pages.set(spec.id, page);
  }

  const tabButtons = new Map();
  function addTab(id, label, title, onClick) {
    const b = button(label, '', title, onClick);
    b.dataset.v = id;
    b.setAttribute('role', 'tab');
    bar.appendChild(b);
    tabButtons.set(id, b);
    return b;
  }
  // Close buttons on both ends: one-handed phones cannot reach the far corner.
  const closeButton = () => {
    const b = button('✕', 'svcx', S.close, () => onClose());
    b.setAttribute('aria-label', S.close);
    return b;
  };
  if (closable) bar.appendChild(closeButton());
  const [bifrost, cpa, a2a] = SERVICE_TABS;
  for (const t of [bifrost, cpa]) addTab(t.id, t.label, '', () => show(t.id));
  addTab('code', S.code, S.codeTitle, () => {
    if (active) code.open();
  });
  addTab(a2a.id, a2a.label, '', () => show(a2a.id));
  for (const spec of PAGE_TABS) addTab(spec.id, S[spec.id], '', () => show(spec.id));
  bar.appendChild(el('span', 'grow'));
  if (!standalone && typeof onPop === 'function') {
    const pop = button('⧉', 'cp-pop', S.pop, () => { if (active) onPop(view); });
    pop.setAttribute('id', 'svcpop');
    pop.setAttribute('aria-label', S.pop);
    bar.appendChild(pop);
  }
  const reloadBtn = button('↺', 'cp-reload', S.reload, () => reloadCurrent());
  reloadBtn.setAttribute('aria-label', S.reload);
  bar.appendChild(reloadBtn);
  if (closable) bar.appendChild(closeButton());

  let view = bifrost.id;
  let active = false;
  let disposed = false;

  function showNotice(message) {
    if (disposed) return;
    notice.textContent = String(message ?? '');
    notice.hidden = !notice.textContent;
    kit.cancel(noticeTimer);
    noticeTimer = kit.later(() => {
      notice.hidden = true;
      noticeTimer = null;
    }, NOTICE_MS);
  }

  function stopPages() {
    for (const page of pages.values()) page.close();
  }

  // Hide everything, stop every page, then show exactly one: a table instead of per-page branches.
  function show(id) {
    if (!tabButtons.has(id) || id === 'code') return;
    if (disposed || !active) {
      view = id;
      return;
    }
    view = id;
    if (standalone) doc.title = S.windowTitle + tabButtons.get(id).textContent;
    for (const [tabId, b] of tabButtons) {
      b.classList.toggle('on', tabId === id);
      b.setAttribute('aria-selected', String(tabId === id));
    }
    stopPages();
    for (const page of pages.values()) page.root.hidden = true;
    const page = pages.get(id);
    if (page) {
      frames.hide();
      page.root.hidden = false;
      page.open();
      return;
    }
    frames.show(id);
  }

  function reloadCurrent() {
    if (!active) return;
    const page = pages.get(view);
    if (page) page.refresh();
    else frames.reload();
  }

  function onVisibility() {
    if (!active) return;
    pages.get(view)?.onVisibility?.(!kit.pageHidden());
  }

  // Escape closes the overlay; the code layer above it handles its own Escape first.
  function onKey(e) {
    if (e.key === 'Escape' && active && closable && !code.isOpen && !e.defaultPrevented) onClose();
  }

  function activate() {
    if (disposed || active) return;
    active = true;
    doc.addEventListener?.('visibilitychange', onVisibility);
    doc.addEventListener?.('keydown', onKey);
    show(view);
  }

  function deactivate() {
    if (disposed || !active) return;
    active = false;
    doc.removeEventListener?.('visibilitychange', onVisibility);
    doc.removeEventListener?.('keydown', onKey);
    stopPages();
    frames.hide();
    code.close();
  }

  function dispose() {
    if (disposed) return;
    deactivate();
    disposed = true;
    for (const page of pages.values()) page.dispose();
    pages.clear();
    frames.dispose();
    code.dispose();
    kit.dispose();
    root.remove?.();
  }

  return {
    root,
    activate,
    deactivate,
    dispose,
    show,
    get view() { return view; },
    get active() { return active; },
    get disposed() { return disposed; },
    get pages() { return new Map(pages); },
    get frames() { return frames; },
    get code() { return code; },
  };
}
