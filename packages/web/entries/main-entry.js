import { createApiClient } from '../shared/api.js';
import { createPasteArbiter } from '../shared/clipboard.js';
import { WaiterRegistry, observeSnapshot } from '../shared/events.js';
import { bindPointerDragSession } from '../shared/pointer-ui.js';
import { DETACHED_PANELS_CHANNEL, confirmUnload } from '../shared/window-lease.js';
import { attachVisualViewport } from '../terminal/fit-guard.js';
import { bindAnchoredPanel, createStripMenuController, reconcileKeyed } from '../shared/ui.js';
import { createTerminalSession } from '../terminal/session.js';
import { createOsc52Clipboard, createReadModeFocusGuard } from '../terminal/input.js';
import { encodeResize, encodeStdin } from '../terminal/wire.js';
import { createTerminalControls } from '../terminal/controls.js';
import { createTmuxPoller, readTmuxWindowList } from '../terminal/tmux-poller.js';
import { attachTerminalLinks, openExternal, openTerminalLink } from '../terminal/links.js';
import { TERM_MATH_MACROS, createMathExtractor } from '../terminal/math-source.js';
import { createMathOverlay } from '../terminal/math-overlay.js';
import {
  EX_POP_PATHS, OPTIONAL_MODULE_SPECIFIERS, OPTIONAL_VIEW_SPECIFIERS,
  autoBootSurface, bindCommandButtons, createCleanupBag, createShellBanners, loadVendorAssets,
  resolveOptionalModules, resolveSurfaceCapabilities, resolveWsUrl, snapshotExitLayout, startSurfaceLifecycle,
} from './app-lifecycle.js';
import { createAskPopover, previewRefForRel } from '../shared/ask-pop.js';
import { createFileBrowser } from '../files/browser.js';
import { mountFileActions } from '../files/actions.js';
import { mountSessionsList, reattachSession } from '../files/sessions.js';
import { createOpenFilesController, pvPath } from '../preview/open-files.js';
import { createPreviewReloadController } from '../preview/reload.js';
import { wireReadingSurface } from '../preview/reading-surface.js';
import { isPopoutWindow } from '../preview/popout.js';
import { createReadingSync } from '../preview/reading.js';
import { createUiControl, deviceName } from './ui-control.js';
import { createDocumentSource, createPdfLibraryLoader } from '../preview/source.js';
import { createMarkdownDom } from '../shared/md-dom.js';
import { mountTerminalView } from '../views/terminal-view.js';
import { mountFilesPreviewView } from '../views/files-preview-view.js';
import {
  DEFAULT_UI_PREFS,
  NARROW_MEDIA_QUERY,
  SYS_SHELL_DOCKS,
  computeBothPlan,
  computeMainGridPlan,
  computePopGridPlan,
  normalizeKeybarMode,
  normalizeLayoutMode,
  normalizePopoutMode,
  normalizePreviewMode,
  normalizeUiPrefs,
  resolveMobileTabOrder,
  resolveNarrowMode,
  resolvePopoutVisible,
} from '../shared/layout-prefs.js';
import { createLayoutStudio } from '../views/layout-studio.js';

const SYS_HIDDEN_OUTPUT_LIMIT = 256 * 1024;
const COPY_FRESH_MS = 10 * 60 * 1000;
// Positions anchor at 35% of the pane's height; this fraction of a page puts its top near the pane's top.
const PAGE_TOP_REL = 0.3;
const TERMINAL_ASK = Object.freeze({
  empty: '请先选择或复制终端内容',
  unavailable: '讲解栏不可用',
  failed: '未能发送到讲解栏，请重试',
  main: '终端选区',
  sys: '独立 Shell 选区',
});

const WIN_MODE_META = Object.freeze(Object.assign(Object.create(null), {
  'claude-gw': Object.freeze({ strip: 'UCP', menu: 'UCP', tip: 'Claude · UCP' }),
  'claude-direct': Object.freeze({ strip: '直连', menu: '直连', tip: 'Claude · 直连' }),
  codex: Object.freeze({ strip: 'Codex', menu: 'Codex', tip: 'Codex · 直连' }),
  agy: Object.freeze({ strip: 'AGY', menu: 'AGY', tip: 'AGY · 直连' }),
  tool: Object.freeze({ strip: '工具', menu: '工具', tip: '工具' }),
}));

function buildXtermMounter(mod, win) {
  const TerminalCtor = win?.Terminal ?? globalThis.Terminal ?? null;
  const FitAddonCtor = win?.FitAddon?.FitAddon ?? win?.FitAddon ?? globalThis.FitAddon?.FitAddon ?? null;
  const Unicode11AddonCtor = win?.Unicode11Addon?.Unicode11Addon ?? win?.Unicode11Addon ?? globalThis.Unicode11Addon?.Unicode11Addon ?? null;
  const WebLinksAddonCtor = win?.WebLinksAddon?.WebLinksAddon ?? win?.WebLinksAddon ?? globalThis.WebLinksAddon?.WebLinksAddon ?? null;
  const disableWebgl = typeof win?.location?.search === 'string' && new URLSearchParams(win.location.search).get('webgl') === '0';
  const WebglAddonCtor = disableWebgl
    ? null
    : (win?.WebglAddon?.WebglAddon ?? win?.WebglAddon ?? globalThis.WebglAddon?.WebglAddon ?? null);
  return typeof mod?.mountXtermTerminal === 'function' && typeof TerminalCtor === 'function'
    ? (opts) => mod.mountXtermTerminal({
        TerminalCtor,
        FitAddonCtor,
        Unicode11AddonCtor,
        WebLinksAddonCtor,
        WebglAddonCtor,
        ...opts,
      })
    : null;
}

function buildDocumentRenderer(mod, win) {
  const markdownItFactory = win?.markdownit ?? globalThis.markdownit ?? null;
  const md = typeof markdownItFactory === 'function' ? markdownItFactory({ html: false }) : null;
  const katex = win?.katex ?? globalThis.katex ?? null;
  const mathSplit = win?.MathSplit ?? globalThis.MathSplit ?? null;
  const mermaid = win?.mermaid ?? globalThis.mermaid ?? null;
  const pdfjs = win?.pdfjsLib ?? globalThis.pdfjsLib ?? null;
  return typeof mod?.createDocumentRenderer === 'function' && (md || katex || mermaid || pdfjs)
    ? mod.createDocumentRenderer({
        markdownIt: md,
        katex,
        mathSplit,
        mermaid,
        pdfjs,
      })
    : null;
}

async function loadOptionalRenderers(explicitRenderers, win, doc, loadTerminal) {
  if (explicitRenderers) return explicitRenderers;
  try {
    const mod = await import('../shared/render.js');
    const assetOpts = {
      document: doc,
      window: win,
      loadScript: mod?.loadClassicScript,
      resolveUrl: mod?.resolveStaticAssetUrl,
    };
    const result = {
      sanitizeHtmlMarkup: typeof mod?.sanitizeHtmlMarkup === 'function' ? mod.sanitizeHtmlMarkup : null,
      mountXtermTerminal: null,
      createDocumentRenderer: typeof mod?.createDocumentRenderer === 'function' ? mod.createDocumentRenderer : null,
      documentRenderer: null,
      documentsReady: Promise.resolve(),
    };

    const loadDocAssets = async () => {
      await loadVendorAssets('document', assetOpts);
      result.documentRenderer = buildDocumentRenderer(mod, win);
    };

    if (loadTerminal) {
      await loadVendorAssets('terminal', assetOpts);
      result.mountXtermTerminal = buildXtermMounter(mod, win);
      result.documentsReady = loadDocAssets().catch(() => {});
    } else {
      await loadDocAssets();
    }

    return result;
  } catch {
    return null;
  }
}

function defaultModuleLoader(name) {
  const specifier = typeof name === 'string' && Object.hasOwn(OPTIONAL_MODULE_SPECIFIERS, name)
    ? OPTIONAL_MODULE_SPECIFIERS[name]
    : null;
  if (!specifier) throw new RangeError(`Unknown optional module: ${name}`);
  return import(specifier);
}

function defaultViewLoader(name) {
  const specifier = typeof name === 'string' && Object.hasOwn(OPTIONAL_VIEW_SPECIFIERS, name)
    ? OPTIONAL_VIEW_SPECIFIERS[name]
    : null;
  if (!specifier) throw new RangeError(`Unknown optional view module: ${name}`);
  return import(specifier);
}

function hasMountableDom(doc) {
  return Boolean(doc && typeof doc.createElement === 'function');
}

function canMountInto(el, doc) {
  return Boolean(hasMountableDom(doc) && el && typeof el.appendChild === 'function');
}

function clearElementChildren(el) {
  if (!el) return;
  if (typeof el.replaceChildren === 'function') {
    el.replaceChildren();
    return;
  }
  while (el.firstChild) el.removeChild(el.firstChild);
}

export async function createWorkspaceShell({
  document: doc = globalThis.document ?? null,
  window: win = globalThis.window ?? null,
  api = createApiClient({ fetchImpl: win?.fetch?.bind(win) }),
  capabilities = null,
  moduleLoader = defaultModuleLoader,
  viewLoader = null,
  renderers = null,
  terminalFactory = createTerminalSession,
  watchFactory = (url) => new EventSource(url),
  socketFactory,
  explainerSocketFactory = typeof win?.WebSocket === 'function' ? (url) => new win.WebSocket(url) : null,
} = {}) {
  const params = new URLSearchParams(win?.location?.search);
  const isDetachedSurface = isPopoutWindow(win?.location);
  const bag = createCleanupBag();
  const { listen, scheduleTimer, cancelTimer, trackedRepeat, cancelRepeat } = bag;
  const loadedModules = new Map();
  const mountedViews = new Map();
  let sysShellOpen = false;
  let sysHiddenOutput = '';
  let sysResetting = false;
  let sysLastPtyDead = false;
  let sysLastEvicted = false;
  let passiveLanding = params.getAll('passive').includes('1');
  let pendingAlertOpen = params.get('service-alerts') === '1';
  let serviceAlerts = null;
  let readModeActive = false;
  let activeOptionalPanel = null;
  let mainTermView = null;
  let sysTermView = null;
  const lastTerminalCopy = new Map();
  let mainWindowEpoch = 0;
  let terminalAskEpoch = 0;
  let hideTerminalAsk = null;
  let filesPreviewView = null;
  let readingSurface = null;
  let documentsBundleEnabled = false;
  let translateView = null;
  const requestedPane = params.get('pane');
  let mobilePane = isDetachedSurface
    ? 'preview'
    : (['term', 'files', 'preview', 'explain'].includes(requestedPane) ? requestedPane : 'term');
  const LAYOUT_MODE_KEY = 'ws:layout-mode';
  const KEYBAR_MODE_KEY = 'ws:keybar-mode';
  const POPOUT_MODE_KEY = 'ws:popout-mode';
  const PREVIEW_MODE_KEY = 'ws:preview-mode';
  const narrow = win?.matchMedia?.(NARROW_MEDIA_QUERY);
  const coarse = win?.matchMedia?.('(pointer: coarse)');
  const standalone = win?.matchMedia?.('(display-mode: standalone)');
  const phone = win?.matchMedia?.('(max-width: 600px)');
  let layoutMode = normalizeLayoutMode(readLayoutPreference(LAYOUT_MODE_KEY));
  let keybarMode = normalizeKeybarMode(readLayoutPreference(KEYBAR_MODE_KEY));
  let popoutMode = normalizePopoutMode(readLayoutPreference(POPOUT_MODE_KEY));
  let previewMode = normalizePreviewMode(readLayoutPreference(PREVIEW_MODE_KEY));
  let lastEffectiveNarrow = null;
  function isNarrowLayout() {
    if (isDetachedSurface) return Boolean(narrow?.matches);
    return resolveNarrowMode(layoutMode, narrow?.matches);
  }
  function isPopoutVisible(mode = popoutMode) {
    // Installed PWAs and iOS home-screen Web Apps may lack normal window controls.
    const standalonePwa = standalone?.matches === true || win?.navigator?.standalone === true;
    // A phone-width viewport is narrower than single-pane tablets (e.g. 960×1440).
    const phoneNarrow = phone?.matches === true;
    return resolvePopoutVisible(mode, { standalonePwa, phoneNarrow });
  }
  function syncDeviceDisplayClasses(isNarrow = isNarrowLayout()) {
    const isTouchUi = isNarrow || Boolean(coarse?.matches);
    const showPopout = isPopoutVisible();
    for (const el of [doc?.documentElement, doc?.body]) {
      setClass(el, 'ws-narrow', isNarrow);
      setClass(el, 'ws-wide', !isNarrow);
      setClass(el, 'ws-touch-ui', isTouchUi);
      setClass(el, 'ws-keybar-on', !isDetachedSurface && keybarMode === 'show');
      setClass(el, 'ws-keybar-off', !isDetachedSurface && keybarMode === 'hide');
      setClass(el, 'ws-popout-off', !showPopout);
    }
  }
  syncDeviceDisplayClasses();
  const poppedWindows = new Map();
  const boxReplies = new WaiterRegistry();
  const explainBusReplies = new WaiterRegistry();
  let previewPopped = false;
  let pvEmptyMenuOpen = false;
  let pvExportBtn = null;
  let pvTriggerBound = false;
  // User preferences, current mobile tab, and detached ownership are independent.
  const pref = {
    files: readLayoutPreference('filesoff') !== '1',
    explain: readLayoutPreference('exoff') === '0',
    preview: readLayoutPreference('pvoff') !== '1',
    popFiles: readLayoutPreference('pop:filesoff') !== '1',
  };
  let savedUiPrefs = DEFAULT_UI_PREFS;
  let savedUiPrefsRev = 'default';
  let savedUiPrefsFile = 'workspace-ui.yaml';
  let activeUiPrefs = DEFAULT_UI_PREFS;
  let activeMainPlan = computeMainGridPlan(DEFAULT_UI_PREFS.layout.main_order);
  let activePopPlan = computePopGridPlan(DEFAULT_UI_PREFS.layout.pop_order);
  let activeBothPlan = computeBothPlan(DEFAULT_UI_PREFS.layout.both_order);
  let sysShellDock = DEFAULT_UI_PREFS.layout.sys_shell_dock;
  let layoutStudio = null;
  let studioSnapshot = null;
  let uiPrefsBus = null;

  function readLayoutPreference(key) {
    try { return win?.localStorage?.getItem(key); } catch { return null; }
  }

  function saveLayoutPreference(key, value) {
    try { win?.localStorage?.setItem(key, String(value)); } catch { /* Storage may be disabled. */ }
  }

  function hydrateUiPrefs(rawPrefs, rawRev, rawFile) {
    savedUiPrefs = normalizeUiPrefs(rawPrefs);
    savedUiPrefsRev = typeof rawRev === 'string' && rawRev ? rawRev : 'default';
    if (typeof rawFile === 'string' && rawFile.trim()) savedUiPrefsFile = rawFile.trim();
    activeUiPrefs = savedUiPrefs;
    const readBoolPref = (lsKey, fallback) => {
      const raw = readLayoutPreference(lsKey);
      if (raw === '1') return false;
      if (raw === '0') return true;
      return Boolean(fallback);
    };
    const defOpen = savedUiPrefs.layout.default_open;
    pref.files = readBoolPref('filesoff', defOpen.files);
    pref.explain = readBoolPref('exoff', defOpen.explain);
    pref.preview = readBoolPref('pvoff', defOpen.preview);
    pref.popFiles = readBoolPref('pop:filesoff', defOpen.pop_files);
    sysShellDock = savedUiPrefs.layout.sys_shell_dock;
  }

  const splitterDrags = [];
  let sysGripDrag = null;
  function cancelSplitterDrags() {
    for (const drag of splitterDrags) drag?.cancel?.();
    filesPreviewView?.cancelSplitDrag?.();
  }

  function setSysShellDock(nextDock, { refit = true } = {}) {
    sysGripDrag?.cancel?.();
    const dock = SYS_SHELL_DOCKS.includes(nextDock) ? nextDock : 'bottom';
    sysShellDock = dock;
    const termPane = query('terminal-pane');
    if (termPane) {
      setClass(termPane, 'sys-dock-bottom', dock === 'bottom');
      setClass(termPane, 'sys-dock-right', dock === 'right');
      setClass(termPane, 'sys-dock-left', dock === 'left');
      if (termPane.classList?.contains?.('sys-max')) {
        setClass(termPane, 'sys-max', false);
        const maxBtn = query('systermmax');
        maxBtn?.setAttribute?.('aria-pressed', 'false');
        setClass(maxBtn, 'is-active', false);
        setClass(maxBtn, 'on', false);
      }
    }
    const grip = query('systermgrip');
    grip?.setAttribute?.('aria-orientation', dock === 'bottom' ? 'horizontal' : 'vertical');
    const drawer = query('sys-shell-drawer');
    if (drawer?.style) {
      const savedH = Number(readLayoutPreference('ws:height:sys'));
      if (savedH >= 120) drawer.style.setProperty('--sys-height', `${savedH}px`);
      const savedW = Number(readLayoutPreference('ws:width:sys'));
      if (savedW >= 180) drawer.style.setProperty('--sys-width', `${savedW}px`);
    }
    const group = query('systermdock-group');
    for (const btn of group?.querySelectorAll?.('[data-sys-dock]') ?? []) {
      const target = btn.getAttribute?.('data-sys-dock');
      btn.setAttribute?.('aria-pressed', String(target === dock));
    }
    const pinBtn = query('systermdock-pin');
    if (pinBtn) {
      const isDefault = savedUiPrefs.layout.sys_shell_dock === dock;
      const names = { bottom: '底部', right: '右侧', left: '左侧' };
      pinBtn.setAttribute?.('aria-pressed', String(isDefault));
      pinBtn.setAttribute?.(
        'title',
        isDefault
          ? `当前「${names[dock]}」已是默认停靠位置（${savedUiPrefsFile}）`
          : `将「${names[dock]}」设为默认停靠位置（写入 ${savedUiPrefsFile}）`,
      );
    }
    if (refit && sysShellOpen) {
      sysTermView?.fit?.({ resetGuard: true });
      mainTermView?.fit?.({ resetGuard: true });
      if (terminalControls.selection?.active) terminalControls.selection.paintSoon();
    }
  }

  function refreshVisiblePreview() {
    const isNarrow = isNarrowLayout();
    if (previewPopped || (!isDetachedSurface && (!pref.preview && !isNarrow))
        || (isNarrow && mobilePane !== 'preview')) return;
    readingSync.reveal(true);
    void filesPreviewView?.checkPreviewUpdate?.();
  }

  function syncFilesControlsPlacement(isNarrow) {
    const upBtn = filesPreviewView?.elements?.upBtn;
    const sortBtn = filesPreviewView?.elements?.sortSelect;
    const filesBar = filesPreviewView?.elements?.filesBar;
    const crumbs = filesPreviewView?.elements?.breadcrumbNav;
    const actions = mountedViews.get('file-actions');
    const tools = actions?.tools;
    const uploadBtn = actions?.uploadBtn;
    if (!upBtn || !sortBtn || !filesBar || !crumbs || !tools || !uploadBtn) return;
    if (typeof tools.insertBefore !== 'function' || typeof filesBar.insertBefore !== 'function') return;
    if (isNarrow) {
      if (upBtn.parentNode !== tools) tools.insertBefore(upBtn, uploadBtn);
      if (sortBtn.parentNode !== tools) tools.insertBefore(sortBtn, uploadBtn);
    } else {
      if (upBtn.parentNode !== filesBar) filesBar.insertBefore(upBtn, crumbs);
      if (sortBtn.parentNode !== filesBar) filesBar.insertBefore(sortBtn, crumbs);
    }
    syncCrumbLeft();
  }

  let crumbLeftVal = '';
  let crumbXNum = null;
  let crumbRightEdgeNum = null;
  function updateCrumbBoxVars() {
    const root = doc?.documentElement;
    if (!root?.style?.setProperty) return;
    if (Number.isFinite(crumbXNum)) {
      root.style.setProperty('--crumb-x', `${crumbXNum}px`);
      if (Number.isFinite(crumbRightEdgeNum)) {
        root.style.setProperty('--crumb-w', `${Math.max(0, Math.round(crumbRightEdgeNum - crumbXNum - 8))}px`);
      }
    }
  }

  function syncCrumbLeft() {
    if (bag.disposed) return;
    const ph = filesPreviewView?.elements?.filesBar ?? query('filesbar');
    const root = doc?.documentElement;
    if (!ph || !root?.style?.setProperty || typeof ph.getBoundingClientRect !== 'function') return;
    const btns = [...(ph.children ?? [])].filter((el) => el?.tagName === 'BUTTON' && el.offsetWidth > 0);
    if (!btns.length) return;
    const right = Math.max(...btns.map((b) => b.getBoundingClientRect().right));
    const base = ph.getBoundingClientRect().left - (ph.scrollLeft || 0);
    if (!Number.isFinite(right) || !Number.isFinite(base) || right <= base) return;
    crumbXNum = Math.round(right + 8);
    const next = `${Math.round(right - base + 8)}px`;
    if (next !== crumbLeftVal) {
      crumbLeftVal = next;
      root.style.setProperty('--crumbl', next);
    }
    updateCrumbBoxVars();
  }

  let crumbRightVal = '';
  let crumbRightRaf = 0;
  function doSyncCrumbRight() {
    crumbRightRaf = 0;
    if (bag.disposed || isDetachedSurface) return;
    const ph = doc?.querySelector?.('.ws-term-bar');
    const root = doc?.documentElement;
    if (!ph || !root?.style?.setProperty || typeof ph.getBoundingClientRect !== 'function') return;
    const grow = ph.querySelector?.('.grow');
    if (!grow) return;
    const vis = [];
    let after = false;
    for (const ch of ph.children ?? []) {
      if (ch === grow) { after = true; continue; }
      if (!after || ch.hidden) continue;
      const cs = typeof win?.getComputedStyle === 'function' ? win.getComputedStyle(ch) : null;
      if (cs && cs.display === 'none') continue;
      const rect = typeof ch.getBoundingClientRect === 'function' ? ch.getBoundingClientRect() : null;
      if (rect && rect.width > 0) vis.push(rect.left);
    }
    const vw = win?.innerWidth || root.clientWidth || 0;
    if (!vis.length || !vw) return;
    const minL = Math.min(...vis);
    if (!Number.isFinite(minL) || vw <= minL) return;
    crumbRightEdgeNum = minL;
    const next = `${Math.round(vw - minL + 8)}px`;
    if (next !== crumbRightVal) {
      crumbRightVal = next;
      root.style.setProperty('--crumbr', next);
    }
    updateCrumbBoxVars();
  }

  function syncCrumbRight() {
    if (bag.disposed || isDetachedSurface) return;
    if (crumbRightRaf) return;
    if (typeof win?.requestAnimationFrame === 'function') {
      crumbRightRaf = win.requestAnimationFrame(doSyncCrumbRight);
    } else {
      doSyncCrumbRight();
    }
  }

  function isFilesPaneVisible() {
    if (bag.disposed || !isVisible()) return false;
    const filesPane = query('files-pane');
    if (filesPane?.hidden) return false;
    if (isDetachedSurface) return pref.popFiles;
    if (isNarrowLayout()) return mobilePane === 'files';
    return pref.files && !previewPopped;
  }

  function setPopFilesOpen(open) {
    pref.popFiles = Boolean(open);
    saveLayoutPreference('pop:filesoff', pref.popFiles ? '0' : '1');
    syncPaneLayout();
    syncCrumbLeft();
    mountedViews.get('sessions')?.kick?.();
    if (pref.popFiles) void filesPreviewView?.refreshDir?.();
  }

  const lastAppliedGrid = new Map();
  function setGridVar(el, name, val) {
    if (lastAppliedGrid.get(name) === val) return;
    lastAppliedGrid.set(name, val);
    el.style.setProperty(name, val);
  }

  function applyLayoutGridVars(main, exVisible) {
    const visibleMap = {
      files: pref.files && !previewPopped,
      term: true,
      explain: exVisible,
      preview: pref.preview && !previewPopped,
    };
    activeMainPlan = computeMainGridPlan(activeUiPrefs.layout.main_order, visibleMap);
    activePopPlan = computePopGridPlan(activeUiPrefs.layout.pop_order);
    activeBothPlan = computeBothPlan(activeUiPrefs.layout.both_order);
    if (main?.style?.setProperty) {
      for (const [name, val] of [
        ['--ws-main-cols', activeMainPlan.gridTemplateColumns],
        ['--col-files', String(activeMainPlan.columns.files)],
        ['--col-gutter-files', String(activeMainPlan.gutters.files.col)],
        ['--col-term', String(activeMainPlan.columns.term)],
        ['--col-gutter-explain', String(activeMainPlan.gutters.explain.col)],
        ['--col-explain', String(activeMainPlan.columns.explain)],
        ['--col-gutter-preview', String(activeMainPlan.gutters.preview.col)],
        ['--col-preview', String(activeMainPlan.columns.preview)],
        ['--ws-pop-cols', activePopPlan.gridTemplateColumns],
        ['--pop-col-files', String(activePopPlan.filesCol)],
        ['--pop-col-gutter', String(activePopPlan.gutterCol)],
        ['--pop-col-preview', String(activePopPlan.previewCol)],
      ]) setGridVar(main, name, val);
    }
    setClass(doc?.body, 'files-left-of-term', !isDetachedSurface && activeMainPlan.filesLeftOfTerm);
    setClass(doc?.body, 'pop-files-right', isDetachedSurface && activePopPlan.barReversed);
    filesPreviewView?.setBothReversed?.(activeBothPlan.reversed);
    const tabOrder = resolveMobileTabOrder(activeUiPrefs);
    for (const tab of query('tabs')?.querySelectorAll?.('[data-pane]') ?? []) {
      const idx = tabOrder.indexOf(tab.getAttribute('data-pane'));
      if (idx >= 0 && tab.style && tab.style.order !== String(idx)) tab.style.order = String(idx);
    }
  }

  function applyUiLayout(nextPrefs, { applyVisibility = false, applySysDock = false, refit = false } = {}) {
    activeUiPrefs = normalizeUiPrefs(nextPrefs);
    if (applyVisibility) {
      const defOpen = activeUiPrefs.layout.default_open;
      pref.files = defOpen.files;
      pref.explain = defOpen.explain;
      pref.preview = defOpen.preview;
      pref.popFiles = defOpen.pop_files;
    }
    if (applySysDock) {
      setSysShellDock(activeUiPrefs.layout.sys_shell_dock, { refit: false });
    }
    syncPaneLayout();
    if (refit) {
      mainTermView?.fit?.({ resetGuard: true });
      if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
      filesPreviewView?.pdfView?.relayout?.(true);
      mountedViews.get('translate')?.relayout?.();
      syncCrumbLeft();
      syncCrumbRight();
      syncWinStripLayout();
    }
  }

  function placeAlertTrigger(isNarrow) {
    const trigger = query('service-alert-trigger');
    if (!trigger || isDetachedSurface) return;
    const paneHeader = isNarrow && ({
      files: filesPreviewView?.elements?.filesBar,
      preview: filesPreviewView?.elements?.previewHeader,
      explain: mountedViews.get('explainer')?.view?.elements?.header,
    })[mobilePane];
    const header = paneHeader || doc.querySelector?.('.ws-term-bar');
    if (!header) return;
    // The shield leads the header's right-hand button group: right after its spacer, else at the end.
    const spacer = [...(header.children || [])].find((child) => child.classList?.contains?.('grow'));
    if (!spacer) {
      if (header.lastElementChild !== trigger) header.appendChild(trigger);
    } else if (spacer.nextElementSibling !== trigger) {
      spacer.after(trigger);
    }
  }

  function projectLayout() {
    const isNarrow = isNarrowLayout();
    const exLoaded = loadedModules.has('explainer');
    const exPopped = !isDetachedSurface && poppedWindows.has('explain');
    const exVisible = !isDetachedSurface && !exPopped && (isNarrow ? mobilePane === 'explain' : pref.explain);
    return {
      isNarrow,
      exLoaded,
      exPopped,
      exVisible,
      exShown: exVisible && exLoaded,
      bodyClasses: [
        ['files-off', !isDetachedSurface && !pref.files],
        ['pv-off', !isDetachedSurface && !pref.preview],
        ['ex-off', !pref.explain || exPopped || !exLoaded],
        ['ex-popped', exPopped],
        ['pv-popped', previewPopped],
        ['pop-files-off', isDetachedSurface && !pref.popFiles],
      ],
      toggles: [
        ['toggle-files', pref.files, previewPopped || isDetachedSurface],
        ['toggle-preview', pref.preview, previewPopped || isDetachedSurface],
        ['toggle-explainer', exVisible, exPopped || !exLoaded],
      ],
      backHidden: [
        ['exback', !exPopped],
        ['pvback', !previewPopped],
      ],
    };
  }

  function syncPaneLayout() {
    cancelSplitterDrags();
    const layout = projectLayout();
    syncDeviceDisplayClasses(layout.isNarrow);
    const narrowFlipped = lastEffectiveNarrow !== null && lastEffectiveNarrow !== layout.isNarrow;
    lastEffectiveNarrow = layout.isNarrow;
    if (layout.isNarrow && mobilePane !== 'term') exitTerminalSelection();
    else if (terminalControls.selection?.active) terminalControls.selection.paintSoon();
    const main = query('ws-main');
    const exPanel = query('explainer-panel');
    const exView = mountedViews.get('explainer');
    if (!layout.exShown) exView?.setVisible?.(false);
    if (exPanel && exPanel.hidden !== !layout.exShown) exPanel.hidden = !layout.exShown;
    for (const [cls, on] of layout.bodyClasses) setClass(doc?.body, cls, on);
    if (main?.getAttribute?.('data-pane') !== mobilePane) main?.setAttribute?.('data-pane', mobilePane);
    applyLayoutGridVars(main, layout.exShown);
    for (const [id, shown, hidden] of layout.toggles) {
      const button = query(id);
      if (!button) continue;
      button.setAttribute?.('aria-pressed', String(shown));
      setClass(button, 'is-active', shown);
      if (button.hidden !== hidden) button.hidden = hidden;
    }
    for (const [id, hidden] of layout.backHidden) {
      const el = query(id);
      if (el && el.hidden !== hidden) el.hidden = hidden;
    }
    for (const tab of query('tabs')?.querySelectorAll?.('[data-pane]') ?? []) {
      const name = tab.getAttribute('data-pane');
      tab.setAttribute('aria-pressed', String(mobilePane === name));
      if (name === 'explain') tab.hidden = !layout.exLoaded || layout.exPopped;
    }
    syncFilesControlsPlacement(layout.isNarrow);
    placeAlertTrigger(layout.isNarrow);
    syncCrumbLeft();
    syncCrumbRight();
    if (narrowFlipped) {
      lastWinContentSig = '';
      renderTmuxWindowStrip();
    }
    syncWinStripLayout(narrowFlipped);
    if (layout.exShown) void exView?.setVisible?.(true);
  }

  function setDeviceDisplayPrefs(patch = {}) {
    if (bag.disposed || isDetachedSurface) return;
    const prevNarrow = isNarrowLayout();
    let layoutChanged = false;
    let keybarChanged = false;
    let popoutChanged = false;
    if (patch && Object.hasOwn(patch, 'layoutMode')) {
      const next = normalizeLayoutMode(patch.layoutMode);
      if (next !== layoutMode) {
        layoutMode = next;
        saveLayoutPreference(LAYOUT_MODE_KEY, next);
        layoutChanged = true;
      }
    }
    if (patch && Object.hasOwn(patch, 'keybarMode')) {
      const next = normalizeKeybarMode(patch.keybarMode);
      if (next !== keybarMode) {
        keybarMode = next;
        saveLayoutPreference(KEYBAR_MODE_KEY, next);
        keybarChanged = true;
      }
    }
    if (patch && Object.hasOwn(patch, 'popoutMode')) {
      const next = normalizePopoutMode(patch.popoutMode);
      if (next !== popoutMode) {
        popoutMode = next;
        saveLayoutPreference(POPOUT_MODE_KEY, next);
        popoutChanged = true;
      }
    }
    if (patch && Object.hasOwn(patch, 'previewMode')) {
      const next = normalizePreviewMode(patch.previewMode);
      if (next !== previewMode) {
        previewMode = next;
        saveLayoutPreference(PREVIEW_MODE_KEY, next);
        filesPreviewView?.setPreviewTranslateMode?.(next);
      }
    }
    if (!layoutChanged && !keybarChanged) {
      if (popoutChanged) syncDeviceDisplayClasses();
      return;
    }
    const nextNarrow = isNarrowLayout();
    syncPaneLayout();
    // Deliberate single -> multi switch reveals the main terminal; explicitly reclaim an
    // evicted/passive landing lease without claiming on automatic media-query changes.
    if (layoutChanged && prevNarrow && !nextNarrow) {
      passiveLanding = false;
      if (mainTerminal.state.status !== 'open' && mainTerminal.state.status !== 'connecting') {
        mainTerminal.connect({ passive: false, explicitGesture: true });
      }
    }
    if (layoutChanged) {
      if (!nextNarrow) {
        if (pref.files && !previewPopped) {
          mountedViews.get('sessions')?.kick?.();
          void filesPreviewView?.refreshDir?.();
        }
        if (pref.preview && !previewPopped) refreshVisiblePreview();
      } else {
        if (mobilePane === 'files') {
          mountedViews.get('sessions')?.kick?.();
          void filesPreviewView?.refreshDir?.();
        }
        if (mobilePane === 'preview') refreshVisiblePreview();
      }
    }
    mainTermView?.fit?.({ resetGuard: true });
    if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
    filesPreviewView?.pdfView?.relayout?.(true);
    mountedViews.get('translate')?.relayout?.();
    mountedViews.get('explainer')?.view?.syncLayout?.();
    syncCrumbLeft();
    syncCrumbRight();
    syncWinStripLayout(true);
  }

  function selectPane(next) {
    mobilePane = next;
    syncPaneLayout();
    mountedViews.get('sessions')?.kick?.();
    if (next === 'files') void filesPreviewView?.refreshDir?.();
    if (next === 'preview') refreshVisiblePreview();
    if (next === 'term') (sysShellOpen ? sysTermView : mainTermView)?.fit?.({ resetGuard: true });
  }

  function togglePane(name, { force = false } = {}) {
    if (isNarrowLayout()) {
      selectPane(name === 'explain' ? 'explain' : name);
      return;
    }
    pref[name] = force || !pref[name];
    saveLayoutPreference({ files: 'filesoff', explain: 'exoff', preview: 'pvoff', popFiles: 'pop:filesoff' }[name], pref[name] ? '0' : '1');
    syncPaneLayout();
    if (name === 'files') {
      mountedViews.get('sessions')?.kick?.();
      if (pref.files) void filesPreviewView?.refreshDir?.();
    }
    if (name === 'preview') refreshVisiblePreview();
    mainTermView?.fit?.({ resetGuard: true });
    if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
    syncCrumbRight();
    syncWinStripLayout();
  }

  function wireSplitter(handle, { target, pane, geometry, onCommit }) {
    if (!handle || !target || !pane) return null;
    function apply(size, { prop, key, min, max }, commit = false) {
      const limit = Math.max(min, max);
      const px = Math.round(Math.min(limit, Math.max(min, size)));
      target.style.setProperty(prop, `${px}px`);
      if (key && commit) saveLayoutPreference(key, px);
      handle.setAttribute('aria-valuemin', String(min));
      handle.setAttribute('aria-valuenow', String(px));
      handle.setAttribute('aria-valuemax', String(limit));
      if (commit) onCommit?.();
    }
    const init = geometry();
    handle.setAttribute('aria-valuemin', String(init.min));
    const saved = Number(init.key ? readLayoutPreference(init.key) : NaN);
    if (saved >= init.min) target.style.setProperty(init.prop, `${saved}px`);
    const size = (axis) => pane.getBoundingClientRect()[axis === 'X' ? 'width' : 'height'];
    const restoreAttrs = (state) => {
      if (state.initial) target.style.setProperty(state.prop, state.initial);
      else target.style.removeProperty(state.prop);
      for (const [attr, prev] of [
        ['aria-valuemin', state.ariaMin],
        ['aria-valuenow', state.ariaNow],
        ['aria-valuemax', state.ariaMax],
      ]) {
        if (prev === null) handle.removeAttribute(attr);
        else handle.setAttribute(attr, prev);
      }
    };
    const drag = bindPointerDragSession(handle, {
      window: win,
      onStart: (event) => {
        const basis = geometry();
        const start = event[`client${basis.axis}`];
        if (!Number.isFinite(start)) return false;
        return {
          ...basis,
          start,
          moved: false,
          size: size(basis.axis),
          initial: target.style.getPropertyValue(basis.prop),
          ariaMin: handle.getAttribute('aria-valuemin'),
          ariaNow: handle.getAttribute('aria-valuenow'),
          ariaMax: handle.getAttribute('aria-valuemax'),
        };
      },
      onMove: (event, state) => {
        const cur = event[`client${state.axis}`];
        if (!Number.isFinite(cur)) return;
        if (cur !== state.start) state.moved = true;
        apply(state.size + state.direction * (cur - state.start), state);
      },
      onCommit: (event, state) => {
        const end = event?.[`client${state.axis}`];
        const moved = state.moved || (Number.isFinite(end) && end !== state.start);
        if (moved && Number.isFinite(end)) {
          apply(state.size + state.direction * (end - state.start), state, true);
        } else {
          restoreAttrs(state);
        }
      },
      onCancel: restoreAttrs,
    });
    splitterDrags.push(drag);
    bag.add(() => drag.dispose());
    listen(handle, 'dblclick', () => {
      if (drag.isActive()) return;
      const { prop, key } = geometry();
      target.style.removeProperty(prop);
      if (key) {
        try { win?.localStorage?.removeItem(key); } catch {}
      }
      onCommit?.();
    });
    listen(handle, 'keydown', (event) => {
      if (drag.isActive()) return;
      const basis = geometry();
      const step = (basis.axis === 'X' ? { ArrowLeft: -1, ArrowRight: 1 } : { ArrowUp: -1, ArrowDown: 1 })[event.key];
      if (!step) return;
      event.preventDefault();
      apply(size(basis.axis) + basis.direction * step * 16, basis, true);
    });
    return drag;
  }

  function ensureLayoutStudio() {
    if (layoutStudio || bag.disposed || !doc?.body) return layoutStudio;
    layoutStudio = createLayoutStudio({
      document: doc,
      window: win,
      getSaved: () => ({ prefs: savedUiPrefs, rev: savedUiPrefsRev, fileLabel: savedUiPrefsFile }),
      getDevicePrefs: () => ({
        layoutMode, keybarMode, popoutMode, previewMode,
        autoNarrow: Boolean(narrow?.matches),
        autoPopoutVisible: isPopoutVisible('auto'),
      }),
      onDevicePrefsChange: (patch) => setDeviceDisplayPrefs(patch),
      getWidths: () => ({
        files: query('files-pane')?.getBoundingClientRect?.().width || 224,
        term: query('terminal-pane')?.getBoundingClientRect?.().width || 560,
        explain: query('explainer-panel')?.getBoundingClientRect?.().width || 380,
        preview: query('preview-pane')?.getBoundingClientRect?.().width || 340,
      }),
      onPreviewApply: (draftPrefs) => {
        if (!studioSnapshot) {
          studioSnapshot = {
            prefs: activeUiPrefs,
            pref: { ...pref },
            sysShellDock,
          };
        }
        applyUiLayout(draftPrefs, { applyVisibility: true, applySysDock: true, refit: true });
      },
      onPreviewRevert: () => {
        if (studioSnapshot) {
          Object.assign(pref, studioSnapshot.pref);
          const prevDock = studioSnapshot.sysShellDock;
          const prevPrefs = studioSnapshot.prefs;
          studioSnapshot = null;
          setSysShellDock(prevDock, { refit: false });
          applyUiLayout(prevPrefs, { applyVisibility: false, applySysDock: false, refit: true });
        } else {
          applyUiLayout(savedUiPrefs, { applyVisibility: false, applySysDock: true, refit: true });
        }
      },
      onSave: (draftPrefs, expectedRev, isCurrent) => persistUiPrefs(draftPrefs, expectedRev, { syncVisibility: true, isCurrent }),
      notify: showToast,
    });
    return layoutStudio;
  }

  async function persistUiPrefs(draftPrefs, expectedRev, { syncVisibility = false, isCurrent } = {}) {
    const revAtRequest = savedUiPrefsRev;
    const res = await api.postJson('/api/ui/prefs', {
      prefs: draftPrefs,
      expected_rev: expectedRev ?? savedUiPrefsRev,
    });
    const current = !bag.disposed && (isCurrent?.() ?? true);
    if (!res.ok) {
      if (res.status === 409 && res.data?.prefs && !bag.disposed && savedUiPrefsRev === revAtRequest) {
        savedUiPrefs = normalizeUiPrefs(res.data.prefs);
        if (typeof res.data.rev === 'string') savedUiPrefsRev = res.data.rev;
      }
      return {
        ok: false,
        status: res.status,
        error: res.data?.error || res.error || '保存配置失败，请重试',
      };
    }
    const nextPrefs = normalizeUiPrefs(res.data?.prefs ?? draftPrefs);
    const nextRev = typeof res.data?.rev === 'string' && res.data.rev ? res.data.rev : savedUiPrefsRev;
    if (bag.disposed || (savedUiPrefsRev !== revAtRequest && savedUiPrefsRev !== nextRev)) {
      return { ok: true, prefs: nextPrefs, rev: nextRev, fileLabel: res.data?.file };
    }
    if (typeof res.data?.file === 'string' && res.data.file) savedUiPrefsFile = res.data.file;
    savedUiPrefs = nextPrefs;
    savedUiPrefsRev = nextRev;
    if (current) {
      if (syncVisibility) {
        studioSnapshot = null;
        const defOpen = nextPrefs.layout.default_open;
        saveLayoutPreference('filesoff', defOpen.files ? '0' : '1');
        saveLayoutPreference('exoff', defOpen.explain ? '0' : '1');
        saveLayoutPreference('pvoff', defOpen.preview ? '0' : '1');
        saveLayoutPreference('pop:filesoff', defOpen.pop_files ? '0' : '1');
      }
      applyUiLayout(nextPrefs, { applyVisibility: syncVisibility, applySysDock: true, refit: true });
    }
    try {
      uiPrefsBus?.postMessage?.({ type: 'ui-prefs-updated', prefs: nextPrefs, rev: nextRev, file: savedUiPrefsFile });
    } catch {}
    return { ok: true, prefs: nextPrefs, rev: nextRev, fileLabel: savedUiPrefsFile };
  }

  function wireShellLayout() {
    if (isDetachedSurface) setClass(doc?.body, 'pop', true);
    const scroller = doc?.documentElement;
    if (scroller?.clientWidth && win?.innerWidth) {
      const probe = doc.createElement('div');
      Object.assign(probe.style, { position: 'fixed', visibility: 'hidden', width: '50px', height: '50px', overflow: 'scroll' });
      doc.body?.appendChild(probe);
      setClass(scroller, 'sbar', probe.offsetWidth > probe.clientWidth);
      probe.remove();
    }
    // Terminal controls install the same adapter with fit callbacks on attached surfaces.
    if (isDetachedSurface) bag.add(attachVisualViewport({ document: doc, window: win }));
    const main = query('ws-main');
    const terminal = query('terminal-pane');
    const fillPane = isDetachedSurface ? query('preview-pane') : terminal;
    const onPaneResizeCommit = () => {
      mainTermView?.fit?.({ resetGuard: true });
      if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
      syncCrumbLeft();
      syncCrumbRight();
      syncWinStripLayout();
    };
    for (const [name, prop, min] of [['files', '--c1', 140], ['explain', '--c4', 220], ['preview', '--c3', 180]]) {
      const pane = query(name === 'explain' ? 'explainer-panel' : `${name}-pane`);
      wireSplitter(query(`gutter-${name}`), { target: main, pane, onCommit: onPaneResizeCommit,
        geometry: () => ({ prop, min, axis: 'X', key: `ws:width:${isDetachedSurface ? 'pop:' : ''}${name}`,
          direction: isDetachedSurface && name === 'files' ? activePopPlan.filesDirection
            : activeMainPlan.gutters[name]?.direction ?? (name === 'files' ? 1 : -1),
          max: pane.clientWidth + (fillPane?.clientWidth ?? 0) - (isDetachedSurface ? 360 : Math.min(320, win.innerWidth * .31)),
        }),
      });
    }
    const drawer = query('sys-shell-drawer');
    sysGripDrag = wireSplitter(query('systermgrip'), {
      target: drawer,
      pane: drawer,
      geometry() {
        const vertical = sysShellDock === 'bottom';
        const dimension = vertical ? 'height' : 'width';
        return { prop: `--sys-${dimension}`, key: `ws:${dimension}:sys`, axis: vertical ? 'Y' : 'X',
          direction: sysShellDock === 'left' ? 1 : -1, min: vertical ? 120 : 180,
          max: (vertical ? terminal?.clientHeight : terminal?.clientWidth) * .75 || 0 };
      },
      onCommit: () => {
        sysTermView?.fit?.({ resetGuard: true });
        mainTermView?.fit?.({ resetGuard: true });
      },
    });
    setSysShellDock(sysShellDock, { refit: false });
    listen(query('systermdock-group'), 'click', (event) => {
      const pinBtn = event.target?.closest?.('#systermdock-pin');
      if (pinBtn) {
        const nextPrefs = normalizeUiPrefs({
          ...savedUiPrefs,
          layout: {
            ...savedUiPrefs.layout,
            sys_shell_dock: sysShellDock,
          },
        });
        void persistUiPrefs(nextPrefs, savedUiPrefsRev, { syncVisibility: false }).then((res) => {
          const names = { bottom: '底部', right: '右侧', left: '左侧' };
          showToast(res.ok ? `独立 Shell 默认停靠已保存：${names[sysShellDock]}` : (res.error || '保存失败'));
        });
        return;
      }
      const btn = event.target?.closest?.('[data-sys-dock]');
      const target = btn?.getAttribute?.('data-sys-dock');
      if (!target) return;
      setSysShellDock(target);
    });
    listen(query('layout-studio-btn'), 'click', () => {
      const studio = ensureLayoutStudio();
      if (!studio) return;
      if (studio.isOpen() && !studio.isPreviewing()) studio.close({ revert: true });
      else {
        exitTerminalSelection();
        studio.open();
      }
    });
    const ChannelCtor = win?.BroadcastChannel ?? globalThis.BroadcastChannel;
    if (typeof ChannelCtor === 'function') {
      try {
        uiPrefsBus = new ChannelCtor('ws-ui-prefs');
        uiPrefsBus.addEventListener?.('message', (event) => {
          const msg = event?.data;
          if (!msg || msg.type !== 'ui-prefs-updated' || bag.disposed) return;
          savedUiPrefs = normalizeUiPrefs(msg.prefs);
          if (typeof msg.rev === 'string' && msg.rev) savedUiPrefsRev = msg.rev;
          if (typeof msg.file === 'string' && msg.file) savedUiPrefsFile = msg.file;
          if (!layoutStudio?.isPreviewing?.()) {
            applyUiLayout(savedUiPrefs, { applyVisibility: false, applySysDock: true, refit: true });
          }
        });
      } catch {
        uiPrefsBus = null;
      }
    }
    listen(query('systermmax'), 'click', (event) => {
      const maximize = !terminal.classList.contains('sys-max');
      exitTerminalSelection();
      setClass(terminal, 'sys-max', maximize);
      setClass(event.currentTarget, 'is-active', maximize);
      setClass(event.currentTarget, 'on', maximize);
      event.currentTarget.setAttribute('aria-pressed', String(maximize));
      sysTermView?.fit?.({ resetGuard: true });
      if (!maximize) mainTermView?.fit?.({ resetGuard: true });
    });
    for (const name of ['files', 'preview']) listen(query(`toggle-${name}`), 'click', () => togglePane(name));
    listen(query('pvback'), 'click', () => { void readingSurface?.pullBack(); });
    listen(query('tabs'), 'click', (event) => {
      const next = event.target?.closest?.('[data-pane]')?.getAttribute('data-pane');
      if (!next) return;
      selectPane(next);
      if (next === 'term' && !isDetachedSurface) {
        passiveLanding = false;
        if (mainTerminal.state.status !== 'open' && mainTerminal.state.status !== 'connecting') {
          mainTerminal.connect({ passive: false, explicitGesture: true });
        }
      }
    });
    listen(narrow, 'change', () => {
      layoutStudio?.refreshDevicePrefs?.();
      selectPane(mobilePane);
    });
    listen(coarse, 'change', () => {
      syncDeviceDisplayClasses();
      mountedViews.get('explainer')?.view?.syncLayout?.();
      mainTermView?.fit?.({ resetGuard: true });
      if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
    });
    for (const media of [standalone, phone]) {
      listen(media, 'change', () => {
        syncDeviceDisplayClasses();
        layoutStudio?.refreshDevicePrefs?.();
      });
    }
    listen(win, 'resize', () => {
      winMenuPanel?.place(); pvMenuPanel?.place();
      syncCrumbLeft(); syncCrumbRight(); syncWinStripLayout();
    });
    listen(win, 'storage', (event) => {
      if (event?.key !== PREVIEW_MODE_KEY) return;
      const next = normalizePreviewMode(event.newValue);
      if (next === previewMode) return;
      previewMode = next;
      filesPreviewView?.setPreviewTranslateMode?.(next);
      layoutStudio?.refreshDevicePrefs?.();
    });
    const termBar = doc?.querySelector?.('.ws-term-bar');
    const onBarChange = () => { syncCrumbRight(); syncWinStripLayout(); };
    if (termBar && typeof win?.ResizeObserver === 'function') {
      const ro = new win.ResizeObserver(onBarChange); ro.observe(termBar); bag.add(() => ro.disconnect());
    }
    if (termBar && typeof win?.MutationObserver === 'function') {
      const mo = new win.MutationObserver(onBarChange);
      mo.observe(termBar, { attributes: true, subtree: true, attributeFilter: ['hidden', 'style', 'class'] });
      bag.add(() => mo.disconnect());
    }
    doc?.fonts?.ready?.then?.(() => { syncCrumbLeft(); syncCrumbRight(); syncWinStripLayout(); })?.catch?.(() => {});
    wireLogoutButton();
    syncPaneLayout();
  }

  function wireLogoutButton() {
    const el = query('logout');
    if (!el) return;
    const rawHost = String(win?.location?.hostname ?? '');
    const host = rawHost || String(win?.location?.host ?? '').replace(/:\d+$/, '');
    const isLocal = host === '127.0.0.1' || host === 'localhost' || host === '::1' || host === '[::1]';
    if (isLocal) {
      el.hidden = true;
      if (el.style) el.style.display = 'none';
      el.removeAttribute?.('href');
      return;
    }
    el.hidden = false;
    listen(el, 'click', (event) => {
      event?.preventDefault?.();
      const ok = typeof win?.confirm === 'function'
        ? win.confirm('确定退出登录？再次访问需要输入密码。')
        : true;
      if (ok && win?.location) win.location.href = '/logout';
    });
  }

  function positionStripMenu(trigger, menu) {
    if (!menu || menu.hidden || !trigger?.getBoundingClientRect) return;
    const rect = trigger.getBoundingClientRect();
    menu.style.left = `${Math.max(8, Math.min(rect.left, win.innerWidth - menu.offsetWidth - 8))}px`;
    menu.style.top = `${rect.bottom + 4}px`;
  }


  function query(id) {
    return doc && typeof doc.getElementById === 'function' ? doc.getElementById(id) : null;
  }

  function isVisible() {
    if (!doc) return true;
    return doc.visibilityState !== 'hidden';
  }

  function setClass(el, name, enabled) {
    el?.classList?.toggle?.(name, Boolean(enabled));
  }

  const banners = createShellBanners({
    document: doc,
    scheduleTimer,
    cancelTimer,
    isDisposed: () => bag.disposed || !hasMountableDom(doc),
  });
  const { showAuthExpired, showToast } = banners;
  bag.add(api.subscribeAuthRequired?.(showAuthExpired));
  bag.add(() => banners.dispose());

  function sendTerminalFrame(channel, payload) {
    const session = channel === 'sys' ? sysTerminal : mainTerminal;
    return session?.send?.(payload) === true;
  }

  function renderStatusBadge() {
    const termState = mainTerminal.state;
    const el = query('ws-status');
    if (el) {
      const isAlert = termState.termEvicted || termState.authExpired || termState.ptyDead;
      const isActive = termState.status === 'open' && !isAlert;
      el.textContent = termState.authExpired
        ? 'Auth Expired'
        : termState.termEvicted
          ? 'Evicted'
          : termState.ptyDead
            ? 'PTY Closed'
            : termState.status === 'open'
              ? 'Connected'
              : 'Connecting';
      setClass(el, 'is-active', isActive);
      setClass(el, 'is-alert', isAlert);
    }
    const reclaimBtn = query('term-reclaim');
    // Eviction and PTY exit both wait for a deliberate reconnect.
    if (reclaimBtn) reclaimBtn.hidden = !(termState.termEvicted || termState.ptyDead);
    mainTermView?.render?.(mainTerminal.state);
  }

  let winStripCollection = null;
  let winMenuCollection = null;
  let lastWinContentSig = '';
  const winButtonSlots = new WeakMap();
  const keepTermFocus = (event) => event?.preventDefault?.();

  function syncPvMenuVisibility() {
    const isOpen = Boolean(openFiles.state.open || pvEmptyMenuOpen);
    if (pvMenuPanel) { if (isOpen) pvMenuPanel.show(); else pvMenuPanel.hide(); return; }
    const trigger = query('pvstrip-trigger'), menuEl = query('pvstrip-menu');
    trigger?.setAttribute?.('aria-expanded', String(isOpen));
    if (menuEl) { menuEl.hidden = !isOpen; positionStripMenu(trigger, menuEl); }
  }

  function renderStripTrigger(triggerId, menuId, controller) {
    const trigger = query(triggerId), menuEl = query(menuId), state = controller?.state ?? {};
    const ts = controller?.getTriggerState?.() ?? controller?.menu?.getTriggerState?.()
      ?? { active: false, alert: false, ariaExpanded: String(Boolean(state.open)), badgeLabel: '' };
    const isPv = triggerId === 'pvstrip-trigger';
    const isOpen = Boolean(state.open || (isPv && pvEmptyMenuOpen));
    if (trigger) {
      trigger.setAttribute?.('aria-expanded', String(isOpen));
      if (ts.badgeLabel && !isPv) trigger.setAttribute?.('aria-label', ts.badgeLabel);
      setClass(trigger, 'is-active', ts.active);
      setClass(trigger, 'is-alert', ts.alert);
    }
    const anchored = isPv ? pvMenuPanel : winMenuPanel;
    if (anchored) { if (isOpen) anchored.show(); else anchored.hide(); }
    else if (menuEl) { menuEl.hidden = !isOpen; positionStripMenu(trigger, menuEl); }
  }

  let winCompact = false;
  let winNeedW = 0;
  let winNeedSig = '';
  let winTrigWide = false;

  function isWinMenuItem(item) {
    return Boolean(item && (item.menu === true || item.launcher === true || (item.index === 0 && item.name === 'menu')));
  }

  function winDisplayItems(items) {
    if (!Array.isArray(items) || !items.length) return [];
    if (items.some(isWinMenuItem)) return items;
    return [{ id: 'menu', index: -1, menu: true, name: 'menu', title: '窗口菜单', active: false, alert: false }, ...items];
  }

  function winLayoutSig(items) {
    const key = items.map((it) => `${it.index ?? it.id}:${it.menu ? 'm' : ''}:${it.launcher ? 'l' : ''}:${it.mode ?? ''}:${it.name ?? ''}`).join('|');
    const isNarrow = isNarrowLayout() ? 'n' : 'w';
    const isPop = doc?.body?.classList?.contains?.('pv-popped') ? 'p' : '';
    const isFOff = doc?.body?.classList?.contains?.('files-off') ? 'f' : '';
    return `${key}|${isNarrow}|${isPop}|${isFOff}`;
  }

  function winCharCols(ch) {
    const cp = ch.codePointAt(0);
    if (cp === undefined) return 0;
    if (
      (cp >= 0x1100 && cp <= 0x115f)
      || (cp >= 0x2e80 && cp <= 0xa4cf && cp !== 0x303f)
      || (cp >= 0xac00 && cp <= 0xd7a3)
      || (cp >= 0xf900 && cp <= 0xfaff)
      || (cp >= 0xfe10 && cp <= 0xfe6f)
      || (cp >= 0xff01 && cp <= 0xff60)
      || (cp >= 0xffe0 && cp <= 0xffe6)
      || cp >= 0x20000
    ) return 2;
    return 1;
  }

  function splitWinTitleLines(raw, maxLineCols = 18) {
    const text = String(raw ?? '').trim().replace(/\s+/g, ' ');
    if (!text) return [];
    const chars = Array.from(text);
    const cum = [0];
    for (const ch of chars) cum.push(cum[cum.length - 1] + winCharCols(ch));
    const total = cum[chars.length];
    if (total <= 10) return [text];

    // If the title exceeds two full lines, fill line 1 up to maxLineCols and let line 2 trail with ellipsis.
    const capOverflow = total > maxLineCols * 2;
    const target = capOverflow ? maxLineCols : total / 2;
    const lo = capOverflow ? Math.max(8, maxLineCols - 6) : total * 0.28;
    const hi = capOverflow ? maxLineCols : total * 0.72;

    let bestIdx = -1;
    let bestScore = Infinity;
    let bestDropSpace = false;
    for (let i = 1; i < chars.length; i++) {
      const ch = chars[i];
      const prev = chars[i - 1];
      let leftCols = 0;
      let rightCols = 0;
      let drop = false;
      if (ch === ' ') {
        leftCols = cum[i];
        rightCols = total - cum[i + 1];
        drop = true;
      } else if (prev === '-' || prev === '_' || prev === '/' || prev === ':' || prev === '·') {
        leftCols = cum[i];
        rightCols = total - cum[i];
      } else {
        continue;
      }
      if (leftCols < lo || leftCols > hi) continue;
      const score = capOverflow
        ? (maxLineCols - leftCols)
        : Math.max(leftCols, rightCols) * 100 + Math.abs(leftCols - target) * 10 + (leftCols < rightCols ? 1 : 0);
      if (score < bestScore) {
        bestScore = score;
        bestIdx = i;
        bestDropSpace = drop;
      }
    }
    if (bestIdx > 0) {
      const a = chars.slice(0, bestIdx).join('').trim();
      const b = chars.slice(bestDropSpace ? bestIdx + 1 : bestIdx).join('').trim();
      if (a && b) return [a, b];
    }

    let cut = 1;
    let minDiff = Infinity;
    for (let i = 1; i < chars.length; i++) {
      if (capOverflow && cum[i] > maxLineCols) break;
      const diff = Math.abs(cum[i] - target);
      if (diff < minDiff) {
        minDiff = diff;
        cut = i;
      }
    }
    const a = chars.slice(0, cut).join('').trim();
    const b = chars.slice(cut).join('').trim();
    return a && b ? [a, b] : [text];
  }

  function populateWinChip(btn, item, { showTitle = true, caret = '' } = {}) {
    const isMenu = isWinMenuItem(item);
    const idx = item.index ?? item.id;
    const mode = !isMenu && typeof item.mode === 'string' && Object.hasOwn(WIN_MODE_META, item.mode) ? item.mode : '';
    const modeMeta = mode ? WIN_MODE_META[mode] : null;
    const titleText = !isMenu && showTitle ? String(item.name ?? '') : '';
    if (!canMountInto(btn, doc)) {
      const plain = isMenu
        ? '⌂'
        : showTitle
          ? (modeMeta ? `${idx}: [${modeMeta.strip}] ${titleText}` : `${idx}: ${titleText}`)
          : (modeMeta ? `#${idx} ${modeMeta.strip}` : `#${idx}`);
      btn.textContent = caret ? `${plain} ${caret}` : plain;
      return;
    }
    clearElementChildren(btn);
    if (isMenu) {
      if (!caret) {
        btn.textContent = '⌂';
        return;
      }
      const lbl = doc.createElement('span');
      lbl.className = 'wt-lbl';
      lbl.textContent = '⌂';
      btn.appendChild(lbl);
    } else {
      const lead = doc.createElement('span');
      lead.className = 'wt-lead';
      const idxSpan = doc.createElement('span');
      idxSpan.className = 'wt-idx';
      idxSpan.textContent = String(idx);
      lead.appendChild(idxSpan);
      if (modeMeta) {
        const modeSpan = doc.createElement('span');
        modeSpan.className = 'wt-mode';
        modeSpan.textContent = modeMeta.strip;
        lead.appendChild(modeSpan);
      }
      btn.appendChild(lead);
      const lines = splitWinTitleLines(titleText, isNarrowLayout() ? 14 : 18);
      if (lines.length) {
        const titleSpan = doc.createElement('span');
        titleSpan.className = 'wt-title';
        for (const line of lines) {
          const lineSpan = doc.createElement('span');
          lineSpan.className = 'wt-line';
          lineSpan.textContent = line;
          titleSpan.appendChild(lineSpan);
        }
        btn.appendChild(titleSpan);
      }
    }
    if (caret) {
      const car = doc.createElement('span');
      car.className = 'wt-car';
      car.setAttribute?.('aria-hidden', 'true');
      car.textContent = caret;
      btn.appendChild(car);
    }
  }

  function measureWinStripNeed(displayItems, termBar) {
    if (!Array.isArray(displayItems) || displayItems.length < 2 || !termBar || !canMountInto(termBar, doc)) return 0;
    let mains = 0;
    let cutIdx = displayItems.length - 1;
    for (let k = 0; k < displayItems.length; k++) {
      if (!isWinMenuItem(displayItems[k])) {
        mains += 1;
        if (mains === 2) { cutIdx = k; break; }
      }
    }
    const probe = doc.createElement('div');
    probe.className = 'winstrip-probe';
    probe.setAttribute?.('aria-hidden', 'true');
    const chips = [];
    for (let k = 0; k <= cutIdx; k++) {
      const it = displayItems[k];
      const isMenu = isWinMenuItem(it);
      const btn = doc.createElement('button');
      btn.className = isMenu ? 'ws-btn ctl-sm wmenu' : 'ws-btn ctl-sm';
      populateWinChip(btn, it);
      probe.appendChild(btn);
      chips.push(btn);
    }
    termBar.appendChild(probe);
    const probeCs = typeof win?.getComputedStyle === 'function' ? win.getComputedStyle(probe) : null;
    const gap = parseFloat(probeCs?.columnGap || probeCs?.gap) || 6;
    let need = 0;
    for (let k = 0; k < chips.length; k++) {
      const w = chips[k].offsetWidth || chips[k].getBoundingClientRect?.().width || 0;
      need += w;
      if (k > 0) need += gap;
    }
    probe.remove?.();
    return Math.ceil(need);
  }

  function paintWinTrigger(items = windowStrip.state?.items ?? [], isOpen = Boolean(windowStrip.state?.open)) {
    const triggerEl = query('winstrip-trigger');
    if (!triggerEl) return;
    const active = items.find((it) => it.active === true) ?? items[0] ?? null;
    const anyBell = items.some((it) => it.alert === true);
    const bellN = items.filter((it) => it.alert === true).length;
    triggerEl.hidden = items.length === 0;
    if (!active) {
      triggerEl.textContent = '';
      setClass(triggerEl, 'is-menu', false);
      setClass(triggerEl, 'open', false);
      setClass(triggerEl, 'bell', false);
      for (const m of Object.keys(WIN_MODE_META)) setClass(triggerEl, `mode-${m}`, false);
      triggerEl.removeAttribute?.('data-mode');
      return;
    }
    const isMenu = isWinMenuItem(active);
    const idx = active.index ?? active.id;
    const mode = !isMenu && typeof active.mode === 'string' && Object.hasOwn(WIN_MODE_META, active.mode) ? active.mode : '';
    const modeMeta = mode ? WIN_MODE_META[mode] : null;
    const tipBase = isMenu
      ? '窗口菜单'
      : modeMeta
        ? `${idx}: [${modeMeta.tip}] ${active.title || active.name || ''}`
        : (active.title ? `${idx}: ${active.title}` : `${idx}:${active.name ?? ''}`);
    const tip = `${tipBase}（共 ${items.length} 个窗口${bellN ? ` · ${bellN} 待处理` : ''}）`;
    const showTitle = Boolean(isNarrowLayout() || winTrigWide);
    populateWinChip(triggerEl, active, { showTitle, caret: isOpen ? '▴' : '▾' });
    setClass(triggerEl, 'is-menu', isMenu);
    setClass(triggerEl, 'open', isOpen);
    setClass(triggerEl, 'bell', anyBell);
    setClass(triggerEl, 'is-alert', anyBell);
    setClass(triggerEl, 'is-active', !isMenu && !anyBell);
    for (const m of Object.keys(WIN_MODE_META)) setClass(triggerEl, `mode-${m}`, !isMenu && mode === m);
    if (mode) triggerEl.setAttribute?.('data-mode', mode);
    else triggerEl.removeAttribute?.('data-mode');
    triggerEl.setAttribute?.('title', tip);
    triggerEl.setAttribute?.('aria-label', tip);
  }

  function syncWinStripLayout(forceMeasure = false) {
    if (bag.disposed || isDetachedSurface) return;
    const stripEl = query('winstrip');
    const triggerEl = query('winstrip-trigger');
    const termBar = doc?.querySelector?.('.ws-term-bar');
    const items = Array.isArray(windowStrip?.state?.items) ? windowStrip.state.items : [];
    if (!termBar || !stripEl) return;
    if (!items.length) {
      winCompact = false;
      setClass(stripEl, 'compact', false);
      setClass(termBar, 'ws-win-compact', false);
      return;
    }
    const barW = termBar.clientWidth || 0;
    if (barW <= 0 || typeof termBar.getBoundingClientRect !== 'function') return;
    const isShown = Boolean(isNarrowLayout() || doc?.body?.classList?.contains?.('pv-popped') || doc?.body?.classList?.contains?.('files-off'));
    if (!isShown) return;
    const barCs = typeof win?.getComputedStyle === 'function' ? win.getComputedStyle(termBar) : null;
    const padX = (parseFloat(barCs?.paddingLeft) || 0) + (parseFloat(barCs?.paddingRight) || 0);
    const gap = parseFloat(barCs?.columnGap || barCs?.gap) || 6;
    let rightW = 0;
    let rightCount = 0;
    for (const ch of termBar.children ?? []) {
      if (ch === stripEl || ch === triggerEl || ch.classList?.contains?.('grow') || ch.hidden) continue;
      const cs = typeof win?.getComputedStyle === 'function' ? win.getComputedStyle(ch) : null;
      if (cs && cs.display === 'none') continue;
      const rect = typeof ch.getBoundingClientRect === 'function' ? ch.getBoundingClientRect() : null;
      if (rect && rect.width > 0) {
        rightW += rect.width;
        rightCount += 1;
      }
    }
    const avail = Math.max(0, barW - padX - rightW - rightCount * gap);
    const displayItems = winDisplayItems(items);
    const sig = winLayoutSig(items);
    if (forceMeasure || sig !== winNeedSig) {
      winNeedW = measureWinStripNeed(displayItems, termBar);
      winNeedSig = sig;
    }
    const wantCompact = displayItems.length >= 2 && winNeedW > 0 && avail < winNeedW;
    const prevCompact = winCompact;
    const nextTrigWide = Boolean(isNarrowLayout() || avail >= 96);
    const trigChanged = nextTrigWide !== winTrigWide;
    winCompact = wantCompact;
    winTrigWide = nextTrigWide;
    setClass(stripEl, 'compact', winCompact);
    setClass(termBar, 'ws-win-compact', winCompact);
    if (winCompact) {
      if (prevCompact !== winCompact || trigChanged) paintWinTrigger(items, Boolean(windowStrip.state.open));
      if (windowStrip.state.open) positionStripMenu(triggerEl, query('winstrip-menu'));
    } else {
      if (windowStrip.state.open) windowStrip.closeMenu();
      if (prevCompact !== winCompact) {
        const on = stripEl.querySelector?.('button.on, button.is-active');
        on?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
      }
    }
  }

  function onTmuxMenuAction() {
    if (bag.disposed) return;
    changeMainWindow(); windowStrip.closeMenu(); mainTermView?.focus?.();
    void api.postJson('/api/tmux/menu', {}).then(() => { if (!bag.disposed) void refreshTmuxWindows(); });
  }

  function onTmuxCompactAction() {
    if (bag.disposed) return;
    windowStrip.closeMenu(); mainTermView?.focus?.();
    void api.postJson('/api/tmux/compact', {}).then((res) => {
      if (bag.disposed) return;
      if (res?.ok && res.data?.ok) {
        showToast('已压紧窗口序号');
        void refreshTmuxWindows();
        if (isFilesPaneVisible()) void mountedViews.get('sessions')?.refresh?.();
        void mathOverlay?.preload?.({ force: true });
      } else showToast(`压紧窗口序号失败：${res?.data?.why || res?.error || '未知错误'}`);
    });
  }

  function activateWinStripRow(entry, stripBtn = null) {
    if (bag.disposed) return;
    if (entry.kind === 'compact') { onTmuxCompactAction(); return; }
    if (entry.isMenu) {
      if (entry.item?.active === true) {
        windowStrip.closeMenu();
        mainTermView?.focus?.();
        return;
      }
      onTmuxMenuAction();
      return;
    }
    const idx = entry.idx;
    if (!Number.isSafeInteger(idx) || idx < 0) return;
    if (idx !== lastTmuxActiveIdx) changeMainWindow();
    windowStrip.closeMenu(); mainTermView?.focus?.();
    const stripEl = query('winstrip');
    if (canMountInto(stripEl, doc)) {
      const targetBtn = stripBtn ?? stripEl.querySelector?.(`button[data-win-index="${idx}"]`) ?? null;
      if (targetBtn) {
        for (const s of stripEl.querySelectorAll?.('button') ?? []) { setClass(s, 'is-active', s === targetBtn); setClass(s, 'on', s === targetBtn); }
        setClass(targetBtn, 'is-alert', false); setClass(targetBtn, 'bell', false);
      }
    }
    paintWinTrigger((windowStrip.state?.items ?? []).map((it) => (it.index === idx ? { ...it, active: true, alert: false } : { ...it, active: false })), false);
    mathOverlay?.selectWindow?.(idx);
    void api.postJson('/api/tmux/select', { i: idx }).then(() => { if (!bag.disposed) void refreshTmuxWindows(); });
  }

  function buildWinStripRows(displayItems) {
    const workIndices = displayItems.filter((it) => !isWinMenuItem(it)).map((it) => it.index ?? it.id)
      .filter((n) => Number.isSafeInteger(n) && n >= 0).sort((a, b) => a - b);
    const hasGap = workIndices.length >= 1 && workIndices[0] >= 1 && workIndices.some((n, pos) => n !== pos + 1);
    const compactTip = hasGap ? `压紧窗口序号（${workIndices.join(',')} → 1..${workIndices.length}）` : '';
    const rows = displayItems.map((item) => {
      const isMenu = isWinMenuItem(item), isSyntheticMenu = item.menu === true, idx = item.index ?? item.id;
      const mode = !isMenu && typeof item.mode === 'string' && Object.hasOwn(WIN_MODE_META, item.mode) ? item.mode : '';
      const modeMeta = mode ? WIN_MODE_META[mode] : null;
      const tip = isMenu ? '窗口菜单' : modeMeta ? `${idx}: [${modeMeta.tip}] ${item.title || item.name || ''}` : (item.title ? `${idx}: ${item.title}` : `${idx}: ${item.name ?? ''}`);
      return {
        id: isSyntheticMenu ? 'synthetic:menu' : `win:${idx}`, kind: 'window', item, isMenu, isSyntheticMenu, idx, mode, modeMeta, tip,
        chipSig: `${isMenu ? 'm' : idx}|${mode}|${item.name ?? ''}|${isNarrowLayout() ? 'n' : 'w'}`,
      };
    });
    if (hasGap) rows.push({ id: 'synthetic:compact', kind: 'compact', tip: compactTip, chipSig: `compact|${compactTip}` });
    return rows;
  }

  function patchWinCommonAttrs(btn, entry) {
    btn.setAttribute?.('title', entry.tip);
    if (entry.isMenu) { btn.removeAttribute?.('data-win-index'); btn.setAttribute?.('data-action', 'tmux-menu'); }
    else { btn.setAttribute?.('data-win-index', String(entry.idx)); btn.setAttribute?.('data-action', 'tmux-select'); }
    setClass(btn, 'is-active', entry.item.active === true); setClass(btn, 'on', entry.item.active === true);
    setClass(btn, 'is-alert', entry.item.alert === true); setClass(btn, 'bell', entry.item.alert === true);
  }

  function createWinButton(entry, menu) {
    const btn = doc.createElement('button');
    btn.setAttribute('type', 'button');
    const slot = { entry, chipSig: '' };
    if (menu) {
      btn.setAttribute('role', 'menuitem');
      slot.idxBadge = Object.assign(doc.createElement('span'), { className: 'wm-idx' });
      slot.nameSpan = Object.assign(doc.createElement('span'), { className: 'wm-name' });
      btn.append(slot.idxBadge, slot.nameSpan);
    }
    slot.click = () => activateWinStripRow(slot.entry, menu ? null : btn);
    winButtonSlots.set(btn, slot);
    btn.addEventListener('mousedown', keepTermFocus);
    btn.addEventListener('click', slot.click);
    return btn;
  }

  function patchWinButton(btn, entry) {
    const slot = winButtonSlots.get(btn);
    slot.entry = entry;
    if (slot.idxBadge) return patchWinMenuBtn(btn, entry, slot);
    if (entry.kind === 'compact') {
      btn.className = 'ws-btn ctl-sm ws-win-compact-btn';
      if (btn.textContent !== '⇄') btn.textContent = '⇄';
      btn.setAttribute?.('data-action', 'tmux-compact'); btn.setAttribute?.('title', entry.tip); btn.setAttribute?.('aria-label', entry.tip);
      slot.chipSig = entry.chipSig; return;
    }
    if (slot.chipSig !== entry.chipSig) {
      slot.chipSig = entry.chipSig;
      btn.className = entry.isMenu ? 'ws-btn ctl-sm wmenu' : 'ws-btn ctl-sm';
      if (entry.mode) { btn.classList?.add?.(`mode-${entry.mode}`); btn.setAttribute?.('data-mode', entry.mode); }
      else btn.removeAttribute?.('data-mode');
      populateWinChip(btn, entry.item);
    }
    if (entry.isMenu) btn.setAttribute?.('aria-label', '窗口菜单'); else btn.removeAttribute?.('aria-label');
    patchWinCommonAttrs(btn, entry);
  }

  function patchWinMenuBtn(btn, entry, slot) {
    if (entry.kind === 'compact') {
      btn.className = 'ws-menu-item ws-win-item wm-compact';
      slot.idxBadge.textContent = '⇄'; slot.nameSpan.textContent = '压紧窗口序号';
      slot.modeBadge?.remove(); slot.modeBadge = null; slot.bellSpan?.remove(); slot.bellSpan = null;
      btn.setAttribute?.('data-action', 'tmux-compact'); btn.setAttribute?.('title', entry.tip); return;
    }
    btn.className = entry.isMenu ? 'ws-menu-item ws-win-item wm-menu' : 'ws-menu-item ws-win-item';
    const idxText = entry.isMenu ? '⌂' : `#${entry.idx}`;
    if (slot.idxBadge.textContent !== idxText) slot.idxBadge.textContent = idxText;
    const nameText = entry.isMenu ? '菜单' : (entry.item.title || entry.item.name || '');
    if (slot.nameSpan.textContent !== nameText) slot.nameSpan.textContent = nameText;
    if (entry.modeMeta) {
      if (!slot.modeBadge) {
        slot.modeBadge = doc.createElement('span');
        btn.insertBefore(slot.modeBadge, slot.nameSpan);
      }
      slot.modeBadge.className = `wm-mode mode-${entry.mode}`; slot.modeBadge.textContent = entry.modeMeta.menu;
      btn.classList?.add?.(`mode-${entry.mode}`); btn.setAttribute?.('data-mode', entry.mode);
    } else { slot.modeBadge?.remove(); slot.modeBadge = null; btn.removeAttribute?.('data-mode'); }
    if (entry.item.alert === true) {
      if (!slot.bellSpan) { slot.bellSpan = Object.assign(doc.createElement('span'), { className: 'wm-bell', textContent: '🔔' }); btn.appendChild(slot.bellSpan); }
    } else { slot.bellSpan?.remove(); slot.bellSpan = null; }
    patchWinCommonAttrs(btn, entry);
  }

  function removeWinButton(btn) {
    btn.removeEventListener('mousedown', keepTermFocus);
    btn.removeEventListener('click', winButtonSlots.get(btn)?.click);
  }

  function renderTmuxWindowStrip(state = windowStrip.state) {
    renderStripTrigger('winstrip-trigger', 'winstrip-menu', windowStrip);
    const stripEl = query('winstrip'), menuEl = query('winstrip-menu');
    const items = Array.isArray(state?.items) ? state.items : [];
    paintWinTrigger(items, Boolean(state?.open));
    const canRenderStrip = canMountInto(stripEl, doc), canRenderMenu = canMountInto(menuEl, doc);
    if (!canRenderStrip && !canRenderMenu) return;
    // Exclude menu open/closed state from row reconciliation and width measurement.
    const rows = buildWinStripRows(winDisplayItems(items));
    const contentSig = rows.map((r) => `${r.id}:${r.chipSig}:${r.item?.active ? 1 : 0}:${r.item?.alert ? 1 : 0}:${r.item?.title ?? ''}`).join('\n');
    if (contentSig === lastWinContentSig) return;
    const widthChanged = winLayoutSig(items) !== winNeedSig;
    lastWinContentSig = contentSig;
    for (const [container, menu] of [[stripEl, false], [menuEl, true]]) {
      if (!(menu ? canRenderMenu : canRenderStrip)) continue;
      const collection = reconcileKeyed(container, rows, {
        create: (entry) => createWinButton(entry, menu), patch: patchWinButton, remove: removeWinButton,
      });
      if (menu) winMenuCollection = collection;
      else winStripCollection = collection;
    }
    if (widthChanged) syncWinStripLayout(true);
    if (!winCompact && canRenderStrip) stripEl.querySelector?.('button.on, button.is-active')?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  }

  const directTmuxObserver = observeSnapshot({
    want: () => !bag.disposed && !isDetachedSurface,
    read: ({ signal }) => api.getJson('/api/tmux/windows', { cache: 'no-store', signal }),
    accept(res) {
      if (bag.disposed || !res?.ok) return;
      const raw = readTmuxWindowList(res.data);
      if (raw) applyTmuxWindowList(raw);
    },
  });

  async function refreshTmuxWindows() {
    if (bag.disposed || isDetachedSurface) return null;
    if (!canMountInto(query('winstrip'), doc) && !canMountInto(query('winstrip-menu'), doc)) return null;
    if (tmuxPoller) return tmuxPoller.refresh();
    return directTmuxObserver.wake({ join: true });
  }

  function applyTmuxWindowList(rawList) {
    const seenIds = new Set();
    const mapped = [];
    for (const entry of rawList) {
      const idx = entry?.i;
      if (!Number.isSafeInteger(idx) || idx < 0 || seenIds.has(idx)) continue;
      seenIds.add(idx);
      const name = typeof entry.name === 'string' && entry.name.trim()
        ? entry.name.trim()
        : (typeof entry.title === 'string' && entry.title.trim() ? entry.title.trim() : `win-${idx}`);
      const title = typeof entry.title === 'string' ? entry.title.trim() : '';
      const mode = typeof entry.mode === 'string' && Object.hasOwn(WIN_MODE_META, entry.mode) ? entry.mode : '';
      const modeMeta = mode ? WIN_MODE_META[mode] : null;
      mapped.push({
        id: idx,
        index: idx,
        name,
        title,
        mode,
        launcher: entry.launcher === true || entry.launcher === 1,
        label: modeMeta ? `${idx}: [${modeMeta.strip}] ${name}` : `${idx}: ${name}`,
        active: entry.active === true || entry.active === 1,
        alert: entry.bell === true || entry.bell === 1 || entry.alert === true,
      });
    }
    // The window feed confirms the tmux client when capabilities omit the feature flag.
    if (mapped.length > 0) tmuxEnabled = true;
    windowStrip.setItems(mapped);
    const nonLaunchers = mapped.filter((w) => !w.launcher);
    const openKey = nonLaunchers.map((w) => w.index).join(',');
    const bellKey = nonLaunchers.filter((w) => w.alert).map((w) => w.index).join(',');
    const activeWin = nonLaunchers.find((w) => w.active);
    const activeIdx = activeWin ? activeWin.index : -1;
    const activeKey = activeWin
      ? `${activeWin.index}:${activeWin.name}:${activeWin.mode}`
      : (mapped.some((w) => w.launcher && w.active) ? 'launcher' : '');
    const activeChanged = lastTmuxActiveKey !== '' && activeKey !== lastTmuxActiveKey;
    if (activeChanged) {
      changeMainWindow();
      if (activeIdx >= 0) mathOverlay?.selectWindow?.(activeIdx);
    }
    const openChanged = openKey !== lastTmuxOpenKey;
    const bellChanged = bellKey !== '' && bellKey !== lastTmuxBellKey;
    const hadOpen = lastTmuxOpenKey !== '';
    lastTmuxActiveIdx = activeIdx;
    lastTmuxActiveKey = activeKey;
    lastTmuxOpenKey = openKey;
    lastTmuxBellKey = bellKey;
    if ((activeChanged || (openChanged && hadOpen)) && isFilesPaneVisible()) {
      void mountedViews.get('sessions')?.refresh?.();
    }
    if (nonLaunchers.length > 1 && (openChanged || bellChanged)) {
      void mathOverlay?.preload?.({ force: openChanged || bellChanged });
    }
  }

  let lastTmuxActiveIdx = -1;
  let lastTmuxActiveKey = '';
  let lastTmuxOpenKey = '';
  let lastTmuxBellKey = '';
  let tmuxEnabled = false;
  let tmuxPoller = null;
  let stripTouch = null;
  let suppressStripClick = 0;
  const winstrip = query('winstrip');
  listen(winstrip, 'pointerdown', (e) => {
    if (e.pointerType === 'touch') stripTouch = { id: e.pointerId, x: e.clientX, scroll: winstrip.scrollLeft };
  });
  for (const type of ['pointerup', 'pointercancel']) listen(winstrip, type, (e) => {
    if (e.pointerId !== stripTouch?.id) return;
    if (type === 'pointercancel' || Math.abs(e.clientX - stripTouch.x) > 8 || Math.abs(winstrip.scrollLeft - stripTouch.scroll) > 4) {
      suppressStripClick = performance.now() + 500;
    } else suppressStripClick = 0;
    stripTouch = null;
  });
  listen(winstrip, 'click', (e) => {
    if (e.detail && performance.now() < suppressStripClick) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);

  function verifyAuth() {
    return api.getJson('/api/version', { cache: 'no-store' });
  }

  const pdfLibrary = createPdfLibraryLoader();
  const fetchImpl = win?.fetch?.bind(win) ?? globalThis.fetch;
  const previewFetch = typeof fetchImpl === 'function' ? async (path, init) => {
    const response = await fetchImpl(path, init);
    // Translation may also fetch external images; those do not authenticate the workspace.
    const base = win?.location?.href;
    if (!init?.signal?.aborted && base && new URL(path, base).origin === new URL(base).origin) api.guard?.(response);
    return response;
  } : null;
  const documentSource = typeof previewFetch === 'function'
    ? createDocumentSource({ fetch: previewFetch, api, pdfLibrary, window: win })
    : null;

  function loadFileSource(relPath, opts) {
    if (!documentSource) return Promise.reject(new Error('Document loading is unavailable.'));
    return documentSource.load(relPath, opts);
  }

  function createPreviewMarkdownDom() {
    let cached = null;
    const ensure = () => {
      if (cached) return cached;
      const markdownIt = win?.markdownit ?? globalThis.markdownit ?? null;
      if (typeof markdownIt !== 'function') return null;
      cached = createMarkdownDom({ markdownIt, katex: win?.katex ?? globalThis.katex ?? null, document: doc });
      return cached;
    };
    const immediate = ensure();
    if (immediate) return immediate;
    if (activeRenderers?.documentsReady) {
      return {
        toNodes: (...args) => ensure()?.toNodes?.(...args) ?? doc?.createDocumentFragment?.(),
        renderLatex: (...args) => ensure()?.renderLatex?.(...args),
        renderMermaid: (...args) => ensure()?.renderMermaid?.(...args),
      };
    }
    return null;
  }

  const mainOutput = query('terminal-main-output');
  const sysOutput = query('terminal-sys-output');
  const mainInput = query('terminal-main-input');
  const sysInput = query('terminal-sys-input');

  const liveTextareas = [];
  if (mainInput) liveTextareas.push(mainInput);
  if (sysInput) liveTextareas.push(sysInput);

  function refreshGuardTextareas() {
    const collected = new Set();
    if (mainInput) collected.add(mainInput);
    if (sysInput) collected.add(sysInput);
    for (const ta of mainTermView?.getInputTextareas?.() ?? []) collected.add(ta);
    for (const ta of sysTermView?.getInputTextareas?.() ?? []) collected.add(ta);
    liveTextareas.splice(0, liveTextareas.length, ...collected);
  }

  function applySysPanel(action, ts) {
    // Drop stale panel pushes queued while the browser was suspended.
    if (typeof ts === 'number' && Date.now() / 1000 - ts > 5) return;
    if (action === 'open') setSysShellOpen(true);
    else if (action === 'close') setSysShellOpen(false);
    else if (action === 'toggle') setSysShellOpen(!sysShellOpen);
  }

  function shouldConnectMainPassive() {
    if (passiveLanding) return true;
    return Boolean(isNarrowLayout() && mobilePane !== 'term');
  }

  function sysSetStat(text) {
    const stat = query('systermstat');
    if (stat) stat.textContent = String(text ?? '');
  }

  function setSysReconnectVisible(visible) {
    const btn = query('systermreconn');
    if (btn) btn.hidden = !visible;
  }

  function writeSysNotice(line) {
    if (sysTermView) sysTermView.writeOutput(line);
    else if (sysOutput) sysOutput.textContent += line;
  }

  const terminalSocketFactory = socketFactory ?? ((url) => new WebSocket(url));
  const mainOpenWaiters = new Set();
  const settleMainOpenWaiters = () => {
    for (const done of mainOpenWaiters) done();
    mainOpenWaiters.clear();
  };

  const mainTerminal = terminalFactory({
    channel: 'main',
    wsUrl: resolveWsUrl(win, '/ws'),
    socketFactory: terminalSocketFactory,
    isDetachedSurface,
    isVisible,
    shouldConnectPassive: shouldConnectMainPassive,
    verifyAuth,
    onAuthExpired: showAuthExpired,
    autoReconnect: true,
    onOpen: ({ reconnected }) => {
      settleMainOpenWaiters();
      mainTermView?.fit?.();
      const dims = mainTermView?.size?.();
      if (dims) sendTerminalFrame('main', encodeResize(dims.rows, dims.cols));
      if (reconnected) tmuxPoller?.kick();
    },
    onPasteLocal: () => terminalControls?.paste.onPasteLocal('main'),
    onPanel: applySysPanel,
    onData: (chunk) => {
      if (mainTermView) mainTermView.writeOutput(chunk);
      else if (mainOutput && typeof chunk === 'string') mainOutput.textContent += chunk;
    },
    onStateChange: (state) => {
      if (state?.status === 'open' || state?.termEvicted || state?.authExpired || state?.ptyDead) {
        settleMainOpenWaiters();
      }
      terminalControls.sessionStateChanged('main', state);
      renderStatusBadge();
    },
  });

  const sysTerminal = terminalFactory({
    channel: 'sys',
    wsUrl: resolveWsUrl(win, '/ws/sys'),
    socketFactory: terminalSocketFactory,
    isDetachedSurface,
    isVisible: () => isVisible() && sysShellOpen,
    verifyAuth,
    onAuthExpired: showAuthExpired,
    autoReconnect: true,
    onOpen: () => {
      sysLastPtyDead = false;
      sysLastEvicted = false;
      sysSetStat('');
      setSysReconnectVisible(false);
      if (!sysShellOpen) return;
      sysTermView?.fit?.();
      const dims = sysTermView?.size?.();
      if (dims) sendTerminalFrame('sys', encodeResize(dims.rows, dims.cols));
    },
    onPanel: applySysPanel,
    onPasteLocal: () => terminalControls?.paste.onPasteLocal('sys'),
    onSelectionError: (message) => {
      if (typeof message === 'string' && message) sysSetStat(message);
    },
    onData: (chunk) => {
      if (typeof chunk !== 'string') return;
      if (!sysShellOpen) sysHiddenOutput = (sysHiddenOutput + chunk).slice(-SYS_HIDDEN_OUTPUT_LIMIT);
      else if (sysTermView) sysTermView.writeOutput(chunk);
      else if (sysOutput) sysOutput.textContent += chunk;
    },
    onStateChange: (next) => {
      const state = next ?? sysTerminal.state;
      terminalControls.sessionStateChanged('sys', state);
      sysTermView?.render?.(state);
      if (sysResetting) return;
      if (state.status === 'connecting') {
        sysSetStat('连接中…');
        setSysReconnectVisible(false);
        return;
      }
      if (state.termEvicted) {
        if (!sysLastEvicted) {
          sysLastEvicted = true;
          sysSetStat('已在别处打开');
          setSysReconnectVisible(true);
          writeSysNotice('\r\n\x1b[33m[独立 Shell 已在别处打开]\x1b[0m\r\n');
        }
        return;
      }
      if (state.ptyDead) {
        if (sysLastPtyDead) return;
        sysLastPtyDead = true;
        if (state.ptyExitCode === 0) {
          sysHiddenOutput = '';
          sysSetStat('');
          setSysReconnectVisible(false);
          sysTermView?.reset?.();
          if (sysOutput) sysOutput.textContent = '';
          if (sysShellOpen) setSysShellOpen(false);
        } else {
          sysSetStat('已退出');
          setSysReconnectVisible(true);
          const code = state.ptyExitCode === null || state.ptyExitCode === undefined ? '' : ` (code ${state.ptyExitCode})`;
          writeSysNotice(`\r\n\x1b[33m[独立 Shell 已退出${code}]\x1b[0m\r\n`);
        }
        return;
      }
      if (state.status === 'closed') {
        sysSetStat('重连中…');
      }
    },
  });

  const sessionSenders = {
    main: {
      send: (payload) => mainTerminal.send(payload),
      resume: () => {
        if (shouldConnectMainPassive()) {
          if (isDetachedSurface || !isVisible() || mainTerminal.state.termEvicted || mainTerminal.state.authExpired || mainTerminal.state.ptyDead) {
            return false;
          }
          if (mainTerminal.state.status === 'open' || mainTerminal.state.status === 'connecting') return false;
          return mainTerminal.connect({ passive: true }).ok === true;
        }
        return mainTerminal.resume?.();
      },
    },
    sys: { send: (payload) => sysTerminal.send(payload), resume: () => sysTerminal.resume?.() },
  };
  const pasteArbiter = createPasteArbiter({
    document: doc,
    getSurfaces: () => {
      const narrowNow = isNarrowLayout();
      const layout = projectLayout();
      return [
        {
          name: 'explainer',
          root: query('explainer-panel'),
          isVisible: () => layout.exShown,
        },
        {
          name: 'terminal',
          root: query('terminal-pane'),
          isVisible: () => !isDetachedSurface && (!narrowNow || mobilePane === 'term'),
        },
        {
          name: 'files',
          root: query('files-pane'),
          isVisible: () => (isDetachedSurface ? pref.popFiles : (narrowNow ? mobilePane === 'files' : pref.files && !previewPopped)),
        },
        {
          name: 'preview',
          root: query('preview-pane'),
          isVisible: () => (isDetachedSurface ? true : (narrowNow ? mobilePane === 'preview' : pref.preview && !previewPopped)),
        },
      ];
    },
    isBlocked: () => {
      const cp = mountedViews.get('control-panel');
      if (activeOptionalPanel === 'control-panel' || activeOptionalPanel === 'voice' || cp?.code?.isOpen) {
        return query('control-panel-pane') ?? true;
      }
      const modals = doc?.querySelectorAll?.('[role="dialog"][aria-modal="true"], dialog[open], .ex-imgov, .cp-drawer-backdrop') ?? [];
      for (const el of modals) {
        if (!el || el.hidden || el.closest?.('[hidden]')) continue;
        return el;
      }
      return false;
    },
  });
  if (!isDetachedSurface) pasteArbiter.noteSurface('terminal');
  bag.add(() => pasteArbiter.dispose());

  const terminalControls = createTerminalControls({
    document: doc,
    window: win,
    api,
    sessions: sessionSenders,
    getView: (channel) => (channel === 'sys' ? sysTermView : mainTermView),
    isSysOpen: () => sysShellOpen,
    isReadMode: () => readModeActive,
    onToggleReadMode: () => toggleReadMode(),
    onAskSelection: askFromTerminalSelection,
    canAskSelection: () => canDeliverToExplainer(),
    onDismissSelection: dismissTerminalAsk,
    getStatusRows: () => (tmuxEnabled ? 2 : 0),
    notify: (msg) => showToast(msg),
    resolvePasteOwner: pasteArbiter.resolveOwner,
    isDetachedSurface,
  });

  const focusGuard = createReadModeFocusGuard({
    textareas: liveTextareas,
    clearSelection: () => win?.getSelection?.()?.removeAllRanges?.(),
  });

  const windowStrip = createStripMenuController({ onStateChange: renderTmuxWindowStrip });

  const fileBrowser = createFileBrowser({
    api,
    storage: win?.localStorage ?? null,
    onStateChange: (state) => {
      const pathEl = query('files-path');
      if (pathEl) pathEl.textContent = state.relPath ? `/${state.relPath}` : '/';
      filesPreviewView?.renderFiles?.(state);
    },
  });

  const previewReload = createPreviewReloadController({
    onCommit: (artifact) => {
      const titleEl = query('preview-title');
      if (titleEl && artifact?.name) titleEl.textContent = artifact.name;
      filesPreviewView?.renderPreviewContent?.();
    },
  });

  const openFiles = createOpenFilesController({
    api,
    onStateChange: (state) => {
      if ((state?.items?.length ?? 0) > 0) pvEmptyMenuOpen = false;
      renderStripTrigger('pvstrip-trigger', 'pvstrip-menu', {
        state,
        getTriggerState: () => openFiles.menu.getTriggerState(),
      });
      filesPreviewView?.renderOpenStrip?.(state);
    },
  });

  /** Show a file for an agent; null once it is displayed, otherwise why it is not. */
  async function showForAgent(rel, name, { page, line } = {}) {
    const target = pvPath(rel);
    const before = filesPreviewView?.activeDocument;
    const same = before?.rel === target && before.kind !== 'error';
    await openPreviewTarget(target, name, { page, line });
    // The agent shows a file again after changing it.
    if (same && !page && !line) await filesPreviewView?.reloadPreview?.();
    const active = filesPreviewView?.activeDocument;
    if (!active || active.rel !== target) return 'another file was opened instead';
    return active.kind === 'error' ? 'the preview could not load it' : null;
  }

  const uiControl = createUiControl({
    api,
    document: doc,
    window: win,
    isDetached: isDetachedSurface,
    device: deviceName(win?.navigator, { standalone: standalone?.matches === true || win?.navigator?.standalone === true }),
    scheduleTimer,
    hooks: {
      isNarrow: isNarrowLayout,
      isPopped: () => previewPopped,
      views: () => {
        if (isDetachedSurface) return ['preview'];
        const names = { term: 'terminal', files: 'files', preview: 'preview', explain: 'explainer' };
        if (isNarrowLayout()) return [names[mobilePane]];
        return ['terminal', ...['files', 'preview', 'explain'].filter((pane) => pref[pane] && !(pane === 'preview' && previewPopped)).map((pane) => names[pane])];
      },
      file: () => filesPreviewView?.activeDocument?.rel ?? null,
      open: showForAgent,
      go: (view) => {
        const pane = { terminal: 'term', files: 'files', preview: 'preview', explainer: 'explain' }[view];
        if (isNarrowLayout()) selectPane(pane);
        else if (pane !== 'term') togglePane(pane, { force: true });
      },
    },
  });
  bag.add(() => uiControl.dispose());

  const readingSync = createReadingSync({
    api,
    control: uiControl,
    watchFactory,
    openFiles,
    storage: win?.localStorage ?? null,
    notify: (message) => showToast(message),
    raf: typeof win?.requestAnimationFrame === 'function' ? (fn) => win.requestAnimationFrame(fn) : null,
    onStateChange: (state) => filesPreviewView?.renderProgress?.(state),
  });

  let activeRenderers = renderers;

  // A newer user gesture cancels a pending link resolution (it must not hijack the preview).
  let linkGesture = 0;
  listen(doc, 'pointerdown', () => { linkGesture += 1; }, true);
  listen(doc, 'keydown', () => { linkGesture += 1; }, true);

  async function openPreviewTarget(target, name, { line, page } = {}, isCurrent = () => true) {
    const toPage = Number.isSafeInteger(page) && page > 0;
    const jump = toPage || (Number.isSafeInteger(line) && line > 0);
    // A detached preview's open message carries a path only; keep a line-targeted open local.
    if (jump && previewPopped) await readingSurface?.pullBack();
    if (!isCurrent()) return null;
    // A separate window is the preview: it has no other pane to leave.
    if (!isDetachedSurface) {
      if (isNarrowLayout()) selectPane('preview');
      else if (!pref.preview && !previewPopped) togglePane('preview', { force: true });
    }
    const opts = jump ? {
      mapPos: (pos) => {
        if (!isCurrent() || filesPreviewView?.activeDocument?.rel !== target) return pos;
        const { kind, text } = filesPreviewView.activeDocument;
        if (toPage) return kind === 'pdf' ? { v: 1, view: 'pdf', at: { page, rel: PAGE_TOP_REL } } : pos;
        if (kind !== 'text' || !text) return pos;
        let off = 0;
        for (let n = 1; n < line; n++) {
          const end = text.indexOf('\n', off);
          if (end < 0) break;
          off = end + 1;
        }
        filesPreviewView.setPreviewMode('source');
        return { v: 1, view: 'text', at: { off, len: text.length } };
      },
    } : undefined;
    return filesPreviewView?.openAndReloadDocument?.(target, name, opts) ?? null;
  }

  function openExplainerFile(href) {
    const ticket = ++linkGesture;
    const isCurrent = () => ticket === linkGesture;
    return openTerminalLink(href, {
      api, notify: showToast, isCurrent,
      onOpenPreview: (target, name, options) => openPreviewTarget(target, name, options, isCurrent),
      openWeb: () => false,
    });
  }

  function openExternalLink(uri) {
    return openExternal(uri, { window: win, document: doc });
  }

  function makeLinkAttacher() {
    const WebLinksAddonCtor = win?.WebLinksAddon?.WebLinksAddon ?? null;
    return (term, element) => attachTerminalLinks({
      term,
      element,
      selecting: () => Boolean(terminalControls.selection?.active),
      hitOverride: (x, y) => (term === mainTermView?.xterm ? mathOverlay?.hitLink?.(x, y) : undefined),
      WebLinksAddonCtor,
      loadHttpAddon: false,
      document: doc,
      window: win,
      open: (text) => {
        const ticket = ++linkGesture;
        void openTerminalLink(text, {
          api,
          notify: showToast,
          isCurrent: () => ticket === linkGesture,
          onOpenPreview: (target, name) => openPreviewTarget(target, name),
          openWeb: (uri) => openExternalLink(uri),
        });
      },
    });
  }

  let mathOverlay = null;
  let sharedMathExtractor = null;

  // One extractor (and its source cache) for the overlay, once the parsers are loaded.
  function mathExtractor() {
    if (sharedMathExtractor) return sharedMathExtractor;
    if (typeof win?.markdownit !== 'function' || !win?.MathSplit) return null;
    sharedMathExtractor = createMathExtractor({ markdownIt: win.markdownit, mathSplit: win.MathSplit });
    return sharedMathExtractor;
  }

  function typesetMath(tex, display, target) {
    const renderMath = activeRenderers?.documentRenderer?.renderMath;
    const sanitize = activeRenderers?.sanitizeHtmlMarkup;
    if (typeof renderMath !== 'function' || typeof sanitize !== 'function') throw new Error('KaTeX is not loaded');
    // The terminal overlay is aria-hidden="true": emit HTML only so invisible MathML never inflates the DOM.
    const markup = renderMath(tex, { displayMode: display, macros: TERM_MATH_MACROS, output: 'html', throwOnError: true });
    const clean = sanitize(markup, { document: doc });
    if (typeof clean !== 'string') throw new Error('Sanitizer rejected the formula markup');
    target.innerHTML = clean;
  }

  async function copyText(text) {
    if (typeof win?.navigator?.clipboard?.writeText !== 'function') throw new Error('Clipboard unavailable');
    await win.navigator.clipboard.writeText(text);
  }

  function mountMathOverlay(term) {
    if (!term || mathOverlay) return;
    mathOverlay = createMathOverlay({
      term,
      document: doc,
      window: win,
      getExtractor: mathExtractor,
      fetchSources: async (since) => {
        const res = await api.postJson('/api/term/math', since ? { since } : {});
        return res.ok ? res.data : null;
      },
      fetchAllSources: async (known) => {
        const res = await api.postJson('/api/term/math', { all: true, known: known ?? {} });
        return res.ok ? res.data : null;
      },
      typeset: typesetMath,
      copy: copyText,
    });
    bag.add(() => { mathOverlay?.dispose(); mathOverlay = null; });
    // The parsers and KaTeX load after the terminal: draw again (and pre-warm preloaded windows) once they are in.
    Promise.resolve(activeRenderers?.documentsReady).then(() => {
      mathOverlay?.refresh();
      if (lastTmuxOpenKey.includes(',')) void mathOverlay?.preload?.({ force: true });
    });
  }

  function dismissTerminalAsk() {
    terminalAskEpoch += 1;
    hideTerminalAsk?.();
    hideTerminalAsk = null;
  }

  function exitTerminalSelection(channel) {
    terminalControls.selection?.exit(channel);
    if (channel !== 'sys') dismissTerminalAsk();
  }

  function changeMainWindow() {
    mainWindowEpoch += 1;
    lastTerminalCopy.delete('main');
    exitTerminalSelection('main');
  }

  async function askFromTerminalSelection(channel = terminalControls.target) {
    if (bag.disposed || (channel !== 'main' && channel !== 'sys')) return false;
    const selection = terminalControls.selection;
    const native = selection?.mode === 'native' && selection.isSelecting(channel);
    const term = (channel === 'sys' ? sysTermView : mainTermView)?.xterm;
    const copied = lastTerminalCopy.get(channel);
    const startEpoch = mainWindowEpoch;
    const startAskEpoch = terminalAskEpoch;
    const startPane = mobilePane;
    const stale = () => bag.disposed || startEpoch !== mainWindowEpoch || startAskEpoch !== terminalAskEpoch
      || (isNarrowLayout() && mobilePane !== startPane);
    try {
      if (native && !canDeliverToExplainer()) {
        showToast(TERMINAL_ASK.unavailable);
        return false;
      }
      const selected = native ? await selection.commitForText(channel)
        : term?.hasSelection?.() ? String(term.getSelection() || '').trim()
          : (copied && Date.now() - copied.at <= COPY_FRESH_MS ? copied.text.trim() : '');
      if (stale()) return false;
      if (!selected.trim()) {
        showToast(TERMINAL_ASK.empty);
        return false;
      }
      if (!canDeliverToExplainer()) {
        showToast(TERMINAL_ASK.unavailable);
        return false;
      }
      let sid = '';
      if (channel === 'main') {
        const res = await api.postJson('/api/term/math', {});
        if (stale()) return false;
        if (res?.ok && typeof res.data?.sid === 'string') sid = res.data.sid;
      }
      if (bag.disposed) return false;
      return await routeToExplainer({
        selected_text: selected, quoted_claim: selected, source_sid: sid, source_label: TERMINAL_ASK[channel],
      }, { surface: 'terminal' });
    } catch {
      if (!bag.disposed) showToast(TERMINAL_ASK.failed);
      return false;
    }
  }

  async function refitTerminal() {
    const view = terminalControls.target === 'sys' ? sysTermView : mainTermView;
    const channel = terminalControls.target;
    const before = view?.size?.() ?? null;
    view?.fit?.({ resetGuard: true });
    const after = view?.size?.() ?? null;
    if (after) sendTerminalFrame(channel, encodeResize(after.rows, after.cols));
    const res = await api.postJson('/api/refit', {
      before, after, ua: String(win?.navigator?.userAgent ?? '').slice(0, 80),
    });
    if (res.ok && res.data?.repainted) {
      const changed = before && after && (before.cols !== after.cols || before.rows !== after.rows);
      showToast(changed
        ? `⤢ 已重绘 ${after.cols}×${after.rows}（原 ${before.cols}×${before.rows}）`
        : `⤢ 已重绘 ${after?.cols ?? '?'}×${after?.rows ?? '?'}`);
    } else {
      showToast(`⤢ 重绘失败：${res.data?.why || res.error || '服务端未连接 tmux'}`);
    }
  }

  let osc52Clipboard = null;
  function mountTerminalChannel({ channel, viewport, session, title, focusRegion = viewport }) {
    if (!canMountInto(viewport, doc)) return null;
    const view = mountTerminalView({
      container: viewport,
      session,
      inputGuard: focusGuard,
      xtermFactory: activeRenderers?.mountXtermTerminal ?? null,
      onSendInput: (data) => sendTerminalFrame(channel, encodeStdin(data)),
      onSendResize: ({ rows, cols }) => sendTerminalFrame(channel, encodeResize(rows, cols)),
      keyHandler: terminalControls.keyHandlerFor(channel),
      osc52Clipboard,
      onOsc52Copy: (text) => {
        if (terminalControls.selection?.handleOsc52(channel, text) === true) return true;
        lastTerminalCopy.set(channel, { text, at: Date.now() });
        return false;
      },
      linkAttacher: isDetachedSurface ? null : makeLinkAttacher(),
      wheelHandler: terminalControls.wheelHandlerFor(channel),
      transformInput: terminalControls.transformInput,
      showToolbar: false,
      title,
      document: doc,
    });
    mountedViews.set(`terminal-${channel}`, view);
    refreshGuardTextareas();
    if (channel === 'sys') {
      view?.setReadMode?.(readModeActive);
      terminalControls.attachViewport('sys', viewport, focusRegion);
    }
    return view;
  }

  function ensureSysTermMounted() {
    if (sysTermView || bag.disposed || isDetachedSurface) return sysTermView;
    const sysViewport = query('terminal-sys-viewport');
    sysTermView = mountTerminalChannel({
      channel: 'sys',
      viewport: sysViewport,
      session: sysTerminal,
      title: '独立 Shell',
      focusRegion: query('sys-shell-drawer') ?? sysViewport,
    });
    return sysTermView;
  }

  function mountCoreViews() {
    const mainViewport = !isDetachedSurface ? query('terminal-main-viewport') : null;
    osc52Clipboard = createOsc52Clipboard({ document: doc, window: win });
    bag.add(() => osc52Clipboard.dispose());
    if (canMountInto(mainViewport, doc)) {
      mainTermView = mountTerminalChannel({
        channel: 'main',
        viewport: mainViewport,
        session: mainTerminal,
        title: '终端',
      });
      if (!isDetachedSurface) mountMathOverlay(mainTermView.xterm);
      if (win && typeof win === 'object') {
        win.__wsTerminalDiag = () => ({
          main: mainTermView?.rendererInfo?.() ?? null,
          sys: sysTermView?.rendererInfo?.() ?? null,
        });
        bag.add(() => { try { delete win.__wsTerminalDiag; } catch {} });
      }
    }

    // sysTermView mounts lazily on first setSysShellOpen(true) to avoid a 2nd xterm + WebGL context at boot.

    refreshGuardTextareas();
    if (!isDetachedSurface) {
      terminalControls.attachViewport('main', mainViewport);
      const keybarHost = query('keybar-host');
      if (canMountInto(keybarHost, doc)) terminalControls.mountKeys(keybarHost);
    }

    const filesPane = query('files-pane');
    const previewPane = query('preview-pane');
    for (const host of [filesPane, query('pvstrip'), query('pvstrip-menu')]) listen(host, 'click', (event) => {
      const button = event.target?.closest?.('button[data-rel], [data-action="select-open-file"]');
      if (!button || previewPopped) return;
      if (host === filesPane && button.getAttribute('data-kind') === 'dir') return;
      if (!isNarrowLayout() && !pref.preview) togglePane('preview', { force: true });
    }, true);
    const filesActionsHost = query('files-actions');
    if (canMountInto(filesActionsHost, doc)) {
      mountedViews.set('file-actions', mountFileActions({
        container: filesActionsHost,
        dropTarget: filesPane,
        document: doc,
        api,
        getDir: () => fileBrowser.state.relPath ?? '',
        reload: (rel) => fileBrowser.loadDir(rel, { sort: fileBrowser.state.sort }),
        notify: showToast,
        onSessionCreated: () => {
          changeMainWindow();
          tmuxPoller?.kick();
          mainTermView?.focus?.();
        },
      }));
    }
    const sessionsHost = query('sessions-host');
    if (canMountInto(sessionsHost, doc)) {
      const sessions = mountSessionsList({
        container: sessionsHost,
        document: doc,
        api,
        reattach: (project) => reattachSessionFromSurface(project),
        notify: showToast,
        onOpenProject: (rel) => { void fileBrowser.loadDir(rel ?? '', { sort: fileBrowser.state.sort }); },
        onAttached: () => {
          if (!isDetachedSurface) {
            tmuxPoller?.kick();
            mainTermView?.focus?.();
          }
        },
        isWanted: () => isFilesPaneVisible(),
        setRepeat: trackedRepeat,
        clearRepeat: (id) => clearInterval(id),
      });
      mountedViews.set('sessions', sessions);
      sessions.kick();
      listen(doc, 'visibilitychange', () => sessions.kick());
      listen(win, 'online', () => sessions.kick());
    }
    if (canMountInto(filesPane, doc) && canMountInto(previewPane, doc)) {
      const filesHeaderHost = query('files-header-host');
      const filesTreeHost = query('files-tree-host');
      const pvMenuFilesHost = query('pvstrip-menu-files') ?? query('pvstrip-menu');
      filesPreviewView = mountFilesPreviewView({
        filesContainer: filesPane,
        filesHeaderContainer: canMountInto(filesHeaderHost, doc) ? filesHeaderHost : null,
        filesTreeContainer: canMountInto(filesTreeHost, doc) ? filesTreeHost : null,
        previewContainer: previewPane,
        openStripContainer: canMountInto(query('pvstrip'), doc) ? query('pvstrip') : null,
        openMenuContainer: canMountInto(pvMenuFilesHost, doc) ? pvMenuFilesHost : null,
        onHidePreview: !isDetachedSurface ? () => togglePane('preview') : null,
        browser: fileBrowser,
        openFiles,
        reloader: previewReload,
        readingSync,
        loadFileSource,
        markdownDom: createPreviewMarkdownDom(),
        pdfLibrary,
        // Vector pages come from the documents bundle's /api/pagesvg; otherwise pdf.js renders.
        vectorPages: () => documentsBundleEnabled,
        onPdfZoom: () => mountedViews.get('translate')?.relayout?.(),
        onPdfPageReady: (n) => mountedViews.get('translate')?.pageReady?.(n),
        notify: (message) => showToast(message),
        window: win,
        fetch: previewFetch,
        storage: win?.localStorage ?? null,
        previewMode,
        onDocumentLoaded: (artifact) => {
          if (artifact && isNarrowLayout() && mobilePane === 'files') selectPane('preview');
          if (!filesPreviewView?.setTranslateController) translateView?.setDocument?.(artifact);
        },
        document: doc,
      });
      mountedViews.set('files-preview', filesPreviewView);
      bindStripMenuPanels();
      readingSurface = wireReadingSurface({
        document: doc,
        window: win,
        view: filesPreviewView,
        readingSync,
        openFiles,
        followHost: query('pvstrip-follow-host') ?? null,
        isDetachedSurface,
        notify: (message) => showToast(message),
        dir: {
          get: () => fileBrowser.state.relPath ?? '',
          set: (rel) => { void fileBrowser.loadDir(rel, { sort: fileBrowser.state.sort }); },
        },
        getTranslate: () => mountedViews.get('translate') ?? null,
        isPaneVisible: () => !previewPopped && (isNarrowLayout() ? mobilePane === 'preview' : isDetachedSurface || pref.preview),
        onPoppedChange: (popped) => {
          previewPopped = popped;
          if (mobilePane === 'files' || mobilePane === 'preview') selectPane(popped ? 'term' : 'preview');
          else { syncPaneLayout(); if (!popped) refreshVisiblePreview(); }
          mainTermView?.fit?.({ resetGuard: true });
          if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
          syncWinStripLayout(true);
          syncCrumbRight();
          tmuxPoller?.kick();
          if (!popped) mountedViews.get('sessions')?.kick?.();
        },
        onExplainAsk: (ctx, opts) => routeToExplainer(ctx, { silent: true, expiresAt: opts?.expiresAt }),
        onReattach: (project) => reattachSessionInMain(project),
        onSessionsRefresh: () => { mountedViews.get('sessions')?.kick?.(); },
        onFrameSelection,
      });
      const pvPopBtn = filesPreviewView.elements.previewHeader.querySelector?.('[data-action="preview-pop"]');
      if (pvPopBtn) {
        pvPopBtn.setAttribute('id', 'pvpop');
        pvPopBtn.className = 'ws-btn ctl-sm ws-icon-btn';
      }
      listen(filesPreviewView.elements.hideFilesBtn, 'click', () => setPopFilesOpen(false));
      listen(filesPreviewView.elements.showFilesBtn, 'click', () => setPopFilesOpen(true));
      listen(filesPreviewView.elements.previewHeader, 'scroll', () => {
        positionStripMenu(query('pvstrip-trigger'), query('pvstrip-menu'));
      });
      if (isDetachedSurface) {
        const mainEl = query('ws-main');
        const { filesBar, previewHeader } = filesPreviewView.elements;
        if (canMountInto(mainEl, doc) && filesBar && previewHeader) {
          const popbar = doc.createElement('div');
          popbar.setAttribute('id', 'popbar');
          popbar.append(filesBar, previewHeader);
          if (typeof mainEl.prepend === 'function') mainEl.prepend(popbar);
          else if (mainEl.firstChild && typeof mainEl.insertBefore === 'function') mainEl.insertBefore(popbar, mainEl.firstChild);
          else mainEl.appendChild(popbar);
          listen(popbar, 'dragover', (event) => event.preventDefault());
          listen(popbar, 'drop', (event) => event.preventDefault());
          bag.add(() => popbar.remove?.());
        }
      }
      if (filesPreviewView.elements.filesBar && typeof win?.ResizeObserver === 'function') {
        const filesRo = new win.ResizeObserver(() => syncCrumbLeft());
        filesRo.observe(filesPreviewView.elements.filesBar);
        bag.add(() => filesRo.disconnect());
      }
      filesPreviewView.setBothReversed?.(activeBothPlan.reversed);
      syncFilesControlsPlacement(isNarrowLayout());
      syncCrumbLeft();
      syncCrumbRight();
    }
  }

  async function prepareSessionTerminal() {
    if (isDetachedSurface || bag.disposed) return;
    passiveLanding = false;
    if (isNarrowLayout()) selectPane('term');
    if (mainTerminal.state.status === 'open') return;
    if (mainTerminal.state.status !== 'connecting') {
      mainTerminal.connect({ passive: false, explicitGesture: true });
    }
    if (mainTerminal.state.status === 'open') return;
    await new Promise((resolve) => {
      let timer = null;
      const done = () => {
        mainOpenWaiters.delete(done);
        if (timer !== null) { cancelTimer(timer); timer = null; }
        resolve();
      };
      mainOpenWaiters.add(done);
      timer = scheduleTimer(done, 2500);
    });
  }

  async function reattachSessionInMain(project) {
    await prepareSessionTerminal();
    changeMainWindow();
    const res = await reattachSession(api, project);
    if (res.ok) {
      try { win?.focus?.(); } catch {}
      mainTermView?.focus?.();
      tmuxPoller?.kick();
      readingSurface?.popout?.notifySessionsChanged?.();
      mountedViews.get('sessions')?.kick?.();
    }
    return res;
  }

  async function reattachSessionFromSurface(project) {
    if (isDetachedSurface) {
      const viaMain = await readingSurface?.popout?.reattach?.(project);
      if (viaMain && typeof viaMain === 'object') {
        if (viaMain.message) return viaMain;
        const name = project.name || project.rel || '';
        return {
          ok: Boolean(viaMain.ok),
          mode: viaMain.mode,
          index: viaMain.index ?? viaMain.i ?? null,
          message: viaMain.ok
            ? (viaMain.mode === 'switched' ? `已切换到终端 #${viaMain.index ?? viaMain.i} · ${name}` : `已在终端中恢复 · ${name}`)
            : `未能接入终端：${viaMain.why || 'tmux 未运行'}`,
        };
      }
      return reattachSession(api, project);
    }
    return reattachSessionInMain(project);
  }

  let winMenuPanel = null;
  let pvMenuPanel = null;

  function attachStripMenuPanel(triggerId, menuId, { canOpen, onChange }) {
    const trigger = query(triggerId), panel = query(menuId);
    if (!trigger || !panel || !panel.ownerDocument?.addEventListener) return null;
    if (!panel.ownerDocument.defaultView && win) panel.ownerDocument.defaultView = win;
    const bound = bindAnchoredPanel({
      trigger, panel, returnFocus: false,
      state: { canOpen, onChange },
      placement: ({ anchor, panel: rect, viewport }) => ({
        left: Math.max(8, Math.min(anchor.left, (win?.innerWidth ?? viewport.right) - (panel.offsetWidth || rect.width) - 8)),
        top: anchor.bottom + 4,
      }),
    });
    bag.add(() => bound.dispose());
    return bound;
  }

  function bindStripMenuPanels() {
    if (!winMenuPanel) {
      winMenuPanel = attachStripMenuPanel('winstrip-trigger', 'winstrip-menu', {
        canOpen: () => (windowStrip.state?.items?.length ?? 0) > 0,
        onChange: (open) => { if (open) windowStrip.openMenu(); else windowStrip.closeMenu(); },
      });
      if (!winMenuPanel && !winTriggerFallbackBound && query('winstrip-trigger')) {
        winTriggerFallbackBound = true;
        listen(query('winstrip-trigger'), 'click', () => windowStrip.toggleMenu());
      }
    }
    if (!pvMenuPanel && !pvTriggerBound && query('pvstrip-trigger')) {
      pvMenuPanel = attachStripMenuPanel('pvstrip-trigger', 'pvstrip-menu', {
        onChange: (open) => {
          if ((openFiles.state?.items?.length ?? 0) > 0) {
            pvEmptyMenuOpen = false;
            if (open) openFiles.menu.openMenu(); else openFiles.menu.closeMenu();
          } else {
            pvEmptyMenuOpen = open;
            if (!open) openFiles.menu.closeMenu();
          }
        },
      });
      if (!pvMenuPanel) {
        pvTriggerBound = true;
        listen(query('pvstrip-trigger'), 'click', () => {
          if ((openFiles.state?.items?.length ?? 0) > 0) { pvEmptyMenuOpen = false; openFiles.menu.toggleMenu(); }
          else { pvEmptyMenuOpen = !pvEmptyMenuOpen; syncPvMenuVisibility(); }
        });
      }
    }
  }
  let winTriggerFallbackBound = false;
  bindStripMenuPanels();
  listen(query('term-reclaim'), 'click', () => {
    passiveLanding = false;
    if (!isDetachedSurface) mainTerminal.connect({ passive: false, explicitGesture: true });
  });
  function toggleReadMode() {
    readModeActive = !readModeActive;
    refreshGuardTextareas();
    const btn = query('term-read-mode');
    btn?.setAttribute?.('aria-pressed', String(readModeActive));
    setClass(btn, 'is-active', readModeActive);
    if (readModeActive) focusGuard.enterReadMode();
    else focusGuard.leaveReadMode({ restoreWritable: true });
    mainTermView?.setReadMode?.(readModeActive);
    sysTermView?.setReadMode?.(readModeActive);
    terminalControls.setReadMode(readModeActive);
    if (!readModeActive) (terminalControls.target === 'sys' ? sysTermView : mainTermView)?.focus?.();
  }
  listen(query('term-read-mode'), 'click', () => toggleReadMode());
  listen(query('term-refit'), 'click', () => { void refitTerminal(); });

  function setSysShellOpen(nextOpen, { explicitGesture } = {}) {
    sysGripDrag?.cancel?.();
    const collapsing = sysShellOpen && !nextOpen;
    sysShellOpen = Boolean(nextOpen);
    terminalControls.setTarget(sysShellOpen ? 'sys' : 'main', { collapsing });
    const drawer = query('sys-shell-drawer');
    const toggleBtn = query('sys-shell-toggle');
    if (drawer) drawer.hidden = !sysShellOpen;
    setClass(drawer, 'sys-active', sysShellOpen);
    setClass(query('terminal-pane'), 'sys-open', sysShellOpen);
    if (!sysShellOpen) {
      setClass(query('terminal-pane'), 'sys-max', false);
      const maxBtn = query('systermmax');
      maxBtn?.setAttribute('aria-pressed', 'false');
      setClass(maxBtn, 'is-active', false);
      setClass(maxBtn, 'on', false);
      mainTermView?.fit?.({ resetGuard: true });
    }
    toggleBtn?.setAttribute?.('aria-expanded', String(sysShellOpen));
    setClass(toggleBtn, 'is-active', sysShellOpen);
    if (sysShellOpen && !isDetachedSurface) {
      ensureSysTermMounted();
      const connectOpts = explicitGesture === true
        ? { passive: false, explicitGesture: true }
        : { passive: !isVisible(), explicitGesture: isVisible() };
      sysTerminal.connect(connectOpts);
      sysTermView?.fit?.({ resetGuard: true });
      mainTermView?.fit?.({ resetGuard: true });
      if (sysHiddenOutput) {
        if (sysTermView) sysTermView.writeOutput(sysHiddenOutput);
        else if (sysOutput) sysOutput.textContent += sysHiddenOutput;
        sysHiddenOutput = '';
      }
    }
    // A collapsed drawer keeps its session; only reconnect if it was actually lost.
  }

  for (const type of ['pointerdown', 'focusin']) {
    listen(query('terminal-main-viewport'), type, () => setClass(query('sys-shell-drawer'), 'sys-active', false));
    listen(query('sys-shell-drawer'), type, () => setClass(query('sys-shell-drawer'), 'sys-active', sysShellOpen));
  }

  async function resetSysShell() {
    if (sysResetting || isDetachedSurface) return;
    sysResetting = true;
    exitTerminalSelection();
    lastTerminalCopy.delete('sys');
    terminalControls.setTarget('sys');
    sysSetStat('重启中…');
    setSysReconnectVisible(false);
    // Detach the old socket first so its disconnect(rc=0) does not auto-collapse the drawer.
    sysTerminal.disconnect();
    sysHiddenOutput = '';
    sysTermView?.reset?.();
    if (sysOutput) sysOutput.textContent = '';
    try {
      await api.postJson('/api/systerm/reset', {});
    } catch {}
    sysResetting = false;
    sysLastPtyDead = false;
    sysLastEvicted = false;
    if (sysShellOpen && !bag.disposed) {
      sysTerminal.connect({ passive: false, explicitGesture: true });
    } else {
      sysSetStat('');
    }
  }

  listen(query('sys-shell-toggle'), 'click', () => setSysShellOpen(!sysShellOpen, { explicitGesture: true }));
  listen(query('sys-shell-close'), 'click', () => setSysShellOpen(false));
  listen(query('systermreconn'), 'click', () => {
    if (isDetachedSurface) return;
    terminalControls.setTarget('sys');
    sysTerminal.connect({ passive: false, explicitGesture: true });
  });
  listen(query('systermreset'), 'click', () => { void resetSysShell(); });

  const optionalViewDescriptors = Object.assign(Object.create(null), {
    translate: {
      panelId: 'translate-panel',
      host: () => filesPreviewView?.elements?.translateHost,
      mountExport: 'mountTranslateView',
      mount: (mount, panelEl) => {
        const view = translateView = mount({
          container: panelEl,
          api,
          document: doc,
          window: win,
          markdownDom: createPreviewMarkdownDom(),
          storage: win?.localStorage ?? null,
          notify: showToast,
          fetch: previewFetch,
          pdfLibrary,
          findHost: filesPreviewView?.elements?.previewHeader ?? null,
          setTimer: (fn, ms) => setTimeout(fn, ms),
          clearTimer: (id) => clearTimeout(id),
        });
        // Legacy #pvzip: export the translation (Markdown + cropped figures) as a ZIP.
        const headerHost = filesPreviewView?.elements?.previewHeader ?? panelEl;
        const reloadBtn = headerHost?.querySelector?.('#pvreload') ?? null;
        const hideBtn = filesPreviewView?.elements?.hidePreviewBtn;
        const beforeNode = (reloadBtn && reloadBtn.parentNode === headerHost)
          ? reloadBtn
          : ((hideBtn && hideBtn.parentNode === headerHost) ? hideBtn : null);
        const [exportBtn] = bindCommandButtons(headerHost, doc, listen, [{
          id: 'pvzip',
          title: '导出译文',
          ariaLabel: '导出译文',
          text: '⇩',
          hidden: true,
          before: beforeNode,
          onClick: () => { void view.exportZip?.(); },
        }]);
        if (exportBtn) pvExportBtn = exportBtn;
        filesPreviewView?.setTranslateController?.(translateView);
        bag.add(view.subscribeState?.(paintTranslateToggle));
        const currentDoc = filesPreviewView?.activeDocument ?? previewReload.active ?? null;
        if (currentDoc && !filesPreviewView?.setTranslateController) view.setDocument(currentDoc);
        return view;
      },
    },
    explainer: {
      panelId: 'explainer-panel',
      host: () => query('explainer-mount'),
      mountExport: 'mountExplainer',
      mount: (mount, panelEl) => {
        const explainer = mount({
          container: panelEl,
          api,
          watchFactory,
          socketFactory: explainerSocketFactory ? (path) => explainerSocketFactory(resolveWsUrl(win, path)) : null,
          onAuthExpired: showAuthExpired,
          markdownDom: createPreviewMarkdownDom(),
          document: doc,
          window: win,
          onOpenFile: openExplainerFile,
          onRequestVisible: () => togglePane('explain', { force: true }),
          resolvePasteOwner: pasteArbiter.resolveOwner,
        });
        bindCommandButtons(explainer?.view?.elements?.header, doc, listen, [
          {
            id: 'expop',
            title: '在独立窗口中打开讲解与知识库',
            ariaLabel: '独立窗口打开',
            hidden: !panelBus,
            icon: { rect: { x: '2', y: '5.5', width: '8.5', height: '8.5', rx: '1.2' }, paths: EX_POP_PATHS },
            onClick: () => { openWindow('explain'); },
          },
          {
            id: 'exhide',
            className: 'ws-btn ctl-sm ws-icon-btn ws-desktop-only',
            title: '收起讲解栏',
            ariaLabel: '收起讲解栏',
            text: '×',
            onClick: () => togglePane('explain'),
          },
        ]);
        // Mark #expop as bound so openDetachedBus never double-wires the same button.
        if (query('expop')) exPopBound = true;
        return explainer;
      },
    },
    'control-panel': {
      panelId: 'control-panel-pane',
      mountExport: 'mountControlPanel',
      mount: (mount, panelEl) => mount({
        container: panelEl,
        api,
        document: doc,
        window: win,
        renderer: activeRenderers?.documentRenderer ?? null,
        setTimer: (fn, ms) => setTimeout(fn, ms),
        clearTimer: (id) => clearTimeout(id),
        setRepeat: (fn, ms) => setInterval(fn, ms),
        clearRepeat: (id) => clearInterval(id),
        onSuspendUnderlying: () => { filesPreviewView?.suspendPreview?.(); translateView?.suspend?.(); },
        onResumeUnderlying: () => { filesPreviewView?.resumePreview?.(); translateView?.resume?.(); },
        onClose: () => {
          if (activeOptionalPanel === 'control-panel') setActiveOptionalPanel(null);
        },
        onPop: isDetachedSurface ? null : (view) => {
          if (openWindow('svc', view)) setActiveOptionalPanel(null);
        },
        onCodePop: isDetachedSurface ? null : popCodeWindow,
        onCodeOpen: syncCodeOverlayVisibility,
        onCodeClose: syncCodeOverlayVisibility,
      }),
    },
    voice: {
      panelId: 'voice-panel',
      mountExport: 'mountVoice',
      mount: (mount, panelEl) => mount({
        container: panelEl,
        api,
        document: doc,
        window: win,
        socketFactory: socketFactory ?? ((url) => new WebSocket(url)),
        url: resolveWsUrl(win, '/ws/voice'),
        notify: showToast,
        onAuthExpired: showAuthExpired,
        // The legacy overlay closes itself (close buttons, Escape, pagehide); keep the toggle in sync.
        onClose: () => {
          if (activeOptionalPanel === 'voice') setActiveOptionalPanel('voice');
        },
      }),
    },
  });

  async function mountOptionalView(name) {
    const desc = optionalViewDescriptors[name];
    if (!desc) return null;
    const panelEl = desc.host?.() ?? query(desc.panelId);
    if (!canMountInto(panelEl, doc)) return null;
    const resolveView = viewLoader ?? defaultViewLoader;
    const viewMod = await resolveView(name, OPTIONAL_VIEW_SPECIFIERS[name]);
    const mount = viewMod?.[desc.mountExport];
    if (bag.disposed || typeof mount !== 'function') return null;
    const view = desc.mount(mount, panelEl);
    if (view) mountedViews.set(name, view);
    return view;
  }

  function paintTranslateToggle() {
    const shown = Boolean(translateView?.isOn?.() && translateView?.showMode?.() !== 'src');
    query('toggle-translate')?.setAttribute('aria-pressed', String(shown));
    setClass(query('toggle-translate'), 'is-active', shown);
    if (pvExportBtn) pvExportBtn.hidden = !Boolean(translateView?.isOn?.());
  }

  function setActiveOptionalPanel(panelName) {
    if (panelName !== null && !loadedModules.has(panelName)) return false;
    if (panelName && panelName !== activeOptionalPanel) exitTerminalSelection();
    if (panelName === 'explainer') { togglePane('explain'); return true; }
    if (panelName === 'translate') {
      if (previewPopped) { void readingSurface?.pullBack(); return true; }
      if (isNarrowLayout()) selectPane('preview');
      else if (!isDetachedSurface && !pref.preview) togglePane('preview', { force: true });
      if (filesPreviewView?.elements?.translateHost) {
        translateView?.toggle?.();
        paintTranslateToggle();
        return true;
      }
    }
    activeOptionalPanel = activeOptionalPanel === panelName ? null : panelName;
    const host = query('optional-panels');
    if (host) host.hidden = activeOptionalPanel === null;
    for (const [name, desc] of Object.entries(optionalViewDescriptors)) {
      if (name === 'explainer' || (name === 'translate' && filesPreviewView?.elements?.translateHost)) continue;
      const panelEl = query(desc.panelId);
      const btn = query(`toggle-${name}`);
      const shown = activeOptionalPanel === name;
      if (panelEl) panelEl.hidden = !shown;
      btn?.setAttribute?.('aria-pressed', String(shown));
      setClass(btn, 'is-active', shown);
    }
    const controlPanel = mountedViews.get('control-panel');
    if (activeOptionalPanel === 'control-panel') {
      setClass(query('control-panel-pane'), 'cp-code-only', false);
      controlPanel?.activate?.();
    } else {
      controlPanel?.deactivate?.();
    }
    syncCodeOverlayVisibility();
    const voice = mountedViews.get('voice');
    if (activeOptionalPanel === 'voice') voice?.open?.();
    else voice?.close?.();
    if (!filesPreviewView?.elements?.translateHost) {
      if (activeOptionalPanel === 'translate') translateView?.activate?.();
      else translateView?.deactivate?.();
    }
    return true;
  }

  function syncCodeOverlayVisibility() {
    const panel = mountedViews.get('control-panel');
    const codeOnly = Boolean(panel?.code?.isOpen) && activeOptionalPanel !== 'control-panel';
    const pane = query('control-panel-pane');
    const host = query('optional-panels');
    setClass(pane, 'cp-code-only', codeOnly);
    if (codeOnly) {
      if (host) host.hidden = false;
      if (pane) pane.hidden = false;
    } else if (activeOptionalPanel !== 'control-panel') {
      if (pane) pane.hidden = true;
      if (host) host.hidden = activeOptionalPanel === null;
    }
  }

  function openCodeLayer() {
    const panel = mountedViews.get('control-panel');
    if (!panel?.code) return;
    exitTerminalSelection();
    if (activeOptionalPanel !== 'control-panel') {
      const host = query('optional-panels');
      const pane = query('control-panel-pane');
      setClass(pane, 'cp-code-only', true);
      if (host) host.hidden = false;
      if (pane) pane.hidden = false;
    }
    panel.code.open?.();
    syncCodeOverlayVisibility();
  }

  let panelBus = null;
  let exPopBound = false;
  let handoff = null;
  let codePopPending = false;
  // Window references from openWindow (lost when this page reloads): they tell a reload from a close.
  const windowRefs = new Map();

  function openWindow(kind, view, beforeNavigate) {
    if (!win?.location?.href) return false;
    const url = new URL('/', win.location.href);
    url.searchParams.set('win', kind);
    if (view) url.searchParams.set('v', view);
    const popup = win.open?.(beforeNavigate ? '' : 'about:blank', '_blank', 'popup,width=1200,height=900');
    if (!popup) { showToast('新窗口被浏览器拦截'); return false; }
    exitTerminalSelection();
    windowRefs.set(kind, popup);
    const navigate = () => {
      if (bag.disposed || popup.closed) return false;
      try { popup.location.replace(url.href); return true; }
      catch { popup.close?.(); showToast('新窗口被浏览器拦截'); return false; }
    };
    if (!beforeNavigate) return navigate();
    void beforeNavigate().then(navigate, () => { popup.close?.(); showToast('无法移交代码窗口'); });
    return true;
  }

  function sendOpenerMessage(type, extra = {}) {
    panelBus?.postMessage({ type, ...extra });
  }

  function adoptWindow(kind, view) {
    const panel = mountedViews.get('control-panel');
    if (kind === 'explain') {
      if (isNarrowLayout()) selectPane('explain');
      else syncPaneLayout();
    }
    if (kind === 'svc') {
      if (view) panel?.show?.(view);
      if (activeOptionalPanel !== 'control-panel') setActiveOptionalPanel('control-panel');
    }
    if (kind === 'code') {
      openCodeLayer();
    }
  }

  function paintWindowClaim(kind) {
    if (kind === 'explain') {
      if (poppedWindows.has(kind) && mobilePane === 'explain') selectPane('term');
      else syncPaneLayout();
      mainTermView?.fit?.({ resetGuard: true });
      if (sysShellOpen) sysTermView?.fit?.({ resetGuard: true });
      syncCrumbRight();
      syncWinStripLayout();
    }
    const buttons = kind === 'svc' ? [query('toggle-control-panel')]
      : kind === 'code' ? [
        query('codebtn'),
        mountedViews.get('control-panel')?.root?.querySelector('[data-view="code"], [data-v="code"], .cp-code-tab'),
      ] : [];
    for (const button of buttons) {
      if (!button) continue;
      if (button.dataset && button.dataset.title0 === undefined) {
        button.dataset.title0 = button.getAttribute?.('title') ?? '';
      }
      setClass(button, 'winout', poppedWindows.has(kind));
      if (poppedWindows.has(kind)) {
        button.setAttribute('title', '在独立窗口中 · 点击拉回');
      } else if (button.dataset?.title0) {
        button.setAttribute('title', button.dataset.title0);
      } else if (button.getAttribute('title') === '在独立窗口中 · 点击拉回') {
        button.removeAttribute('title');
      }
    }
  }

  function clearWindowClaim(kind) {
    poppedWindows.delete(kind);
    paintWindowClaim(kind);
  }

  function pullWindow(kind, view) {
    const peer = poppedWindows.get(kind);
    if (!peer || !panelBus) return false;
    if (handoff?.kind === kind) {
      if (view) handoff.view = view;
      return true;
    }
    handoff = { kind, claim: peer.claim, view };
    sendOpenerMessage('pull', { kind, claim: peer.claim });
    scheduleTimer(() => {
      if (handoff?.claim !== peer.claim) return;
      const nextView = handoff.view ?? peer.view;
      handoff = null;
      clearWindowClaim(kind);
      adoptWindow(kind, nextView);
    }, 4500);
    return true;
  }

  function openServiceAlerts() {
    pendingAlertOpen = !serviceAlerts;
    if (!serviceAlerts) return;
    exitTerminalSelection();
    serviceAlerts.open();
  }

  function openAlertPanel(tab) {
    const panel = mountedViews.get('control-panel');
    // The panel itself owns the tab ids; do not allow an unknown target to open a different tab.
    if (!Array.from(panel?.root?.querySelectorAll('[role="tab"]') ?? []).some((el) => el.dataset.v === tab)) return false;
    panel.code?.close?.();
    if (!pullWindow('svc', tab)) adoptWindow('svc', tab);
    return true;
  }

  function openDetachedBus() {
    if (isDetachedSurface || typeof win?.BroadcastChannel !== 'function') return;
    panelBus = new win.BroadcastChannel(DETACHED_PANELS_CHANNEL);
    bag.add(() => panelBus?.close?.());
    listen(panelBus, 'message', ({ data: m }) => {
      if (m && typeof m === 'object') {
        while (explainBusReplies.resolve(m));
      }
      if (!['explain', 'svc', 'code'].includes(m?.kind) || typeof m.claim !== 'string' || !m.claim) return;
      const existing = poppedWindows.get(m.kind);
      if (m.type === 'gone' && existing?.claim === m.claim) {
        const settle = () => clearWindowClaim(m.kind);
        if (handoff?.claim === m.claim) {
          const nextView = handoff.view ?? m.view;
          settle();
          handoff = null;
          adoptWindow(m.kind, nextView);
        } else if (m.why === 'retired') {
          settle();
        } else {
          // An unload is also a reload: keep the panel out of this window until the window is known gone.
          confirmUnload({
            later: scheduleTimer,
            ref: windowRefs.get(m.kind) ?? null,
            stillPending: () => poppedWindows.get(m.kind)?.claim === m.claim,
            onGone: settle,
          });
        }
      } else if ((m.type === 'claim' || m.type === 'here') && Number.isFinite(m.at)
            && (!existing || m.at > existing.at || (m.at === existing.at && m.claim >= existing.claim))) {
        poppedWindows.set(m.kind, { ...m, seen: Date.now() });
        paintWindowClaim(m.kind);
        if (m.kind === 'code') mountedViews.get('control-panel')?.code?.close?.();
        if (m.kind === 'svc' && activeOptionalPanel === 'control-panel') setActiveOptionalPanel(null);
      }
    });
    const exPop = query('expop');
    if (exPop) {
      exPop.hidden = !panelBus;
      if (!exPopBound) {
        exPopBound = true;
        listen(exPop, 'click', () => { openWindow('explain'); });
      }
    }
    listen(query('exback'), 'click', () => pullWindow('explain'));
    sendOpenerMessage('who');
  }

  function wireDetachedWindows() {
    if (isDetachedSurface) return;
    if (panelBus) {
      const probe = () => {
        for (const [kind, peer] of poppedWindows) if (Date.now() - peer.seen > 7000) clearWindowClaim(kind);
        sendOpenerMessage('who');
      };
      probe();
      trackedRepeat(probe, 2000);
    }
    const control = mountedViews.get('control-panel');
    listen(control?.root, 'click', (event) => {
      if (event.target?.closest?.('[data-view="code"], [data-v="code"], .cp-code-tab') && pullWindow('code')) {
        event.preventDefault(); event.stopPropagation();
      }
    }, true);
  }

  function popCodeWindow() {
    if (!isPopoutVisible()) return false;
    const control = mountedViews.get('control-panel');
    if (!control?.code || codePopPending) return true;
    codePopPending = openWindow('code', null, async () => {
      try {
        await control.code.handover?.();
        control.code.close?.();
      } finally {
        codePopPending = false;
      }
    });
    return true;
  }

  let boxSequence = 0;
  let stopBox = null;
  const intersects = (a, b) => Boolean(b && b.right > b.left && b.bottom > b.top
    && a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top);

  function canDeliverToExplainer() {
    if (isDetachedSurface) return Boolean(readingSurface?.popout?.available);
    if (poppedWindows.has('explain') && panelBus) return true;
    return typeof mountedViews.get('explainer')?.sendContext === 'function';
  }

  function routeToExplainer(ctx, { surface = 'box', silent = false, expiresAt = Infinity } = {}) {
    if (!ctx) return false;
    if (isDetachedSurface) {
      const pop = readingSurface?.popout;
      if (!pop || !pop.available || pop.retired) {
        if (!silent) showToast('未能发送到讲解栏，请重试');
        return Promise.resolve(false);
      }
      return pop.askExplain(ctx).then((ok) => {
        if (!silent) showToast(ok ? '已发送到讲解栏' : '未能发送到讲解栏，请重试');
        return ok;
      });
    }
    const waitMs = Math.max(0, Math.min(3000, expiresAt - Date.now()));
    if (waitMs <= 0) return false;
    const explainPeer = poppedWindows.get('explain');
    if (explainPeer && panelBus) {
      const requestId = `ex_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      const deadline = Date.now() + waitMs;
      const ack = explainBusReplies.wait(
        (m) => m.type === 'explain-ack' && m.kind === 'explain' && m.claim === explainPeer.claim && m.request_id === requestId,
        waitMs,
      );
      panelBus.postMessage({
        type: 'explain-ask',
        kind: 'explain',
        claim: explainPeer.claim,
        request_id: requestId,
        expires_at: deadline,
        ctx,
      });
      return ack.then((reply) => {
        const ok = Boolean(reply && reply.accepted === true);
        if (!silent) showToast(ok ? '已发送到独立讲解窗口' : '未能发送到独立讲解窗口，请重试');
        return ok;
      });
    }
    const ok = mountedViews.get('explainer')?.sendContext?.(ctx, { surface }) === true;
    if (!silent) showToast(ok ? '已发送到讲解栏' : '未能发送到讲解栏，请重试');
    return ok;
  }

  function sendPreviewContext(text, { rel = readingSync.state.rel || readingSync.state.docKey || '', mixed = false,
    boxed = false, preview = true, images = [] } = {}) {
    if (!text && !images.length) return false;
    const ctx = { selected_text: text, quoted_claim: text,
      source_label: !preview || mixed ? '屏幕框选' : boxed ? `${rel || '预览'} [框选]` : rel || '预览选区' };
    if (images.length) ctx.images = images;
    const ref = preview && !mixed ? previewRefForRel(rel) : null;
    if (ref) ctx.preview_ref = ref;
    return routeToExplainer(ctx, { surface: ref ? 'preview' : 'box' });
  }

  async function rasterizeSvgOntoCanvas(svgEl, hit, rect, ctx) {
    const XMLSerializerCtor = win?.XMLSerializer ?? globalThis.XMLSerializer;
    const ImageCtor = win?.Image ?? globalThis.Image;
    const UrlApi = win?.URL ?? globalThis.URL;
    if (typeof XMLSerializerCtor !== 'function' || typeof ImageCtor !== 'function' || typeof UrlApi?.createObjectURL !== 'function') {
      return false;
    }
    const clone = svgEl.cloneNode(true);
    if (!clone.getAttribute?.('xmlns')) clone.setAttribute?.('xmlns', 'http://www.w3.org/2000/svg');
    const serialized = new XMLSerializerCtor().serializeToString(clone);
    const blob = new Blob([serialized], { type: 'image/svg+xml;charset=utf-8' });
    const url = UrlApi.createObjectURL(blob);
    try {
      const img = new ImageCtor();
      await new Promise((resolve) => {
        img.onload = resolve;
        img.onerror = resolve;
        img.src = url;
      });
      if (!(img.naturalWidth > 0 && img.naturalHeight > 0)) return false;
      const ix0 = Math.max(rect.left, hit.left);
      const iy0 = Math.max(rect.top, hit.top);
      const ix1 = Math.min(rect.right, hit.right);
      const iy1 = Math.min(rect.bottom, hit.bottom);
      if (ix1 <= ix0 || iy1 <= iy0 || !hit.width || !hit.height) return false;
      const sx = ((ix0 - hit.left) / hit.width) * img.naturalWidth;
      const sy = ((iy0 - hit.top) / hit.height) * img.naturalHeight;
      const sw = ((ix1 - ix0) / hit.width) * img.naturalWidth;
      const sh = ((iy1 - iy0) / hit.height) * img.naturalHeight;
      ctx.drawImage(img, sx, sy, sw, sh, ix0 - rect.left, iy0 - rect.top, ix1 - ix0, iy1 - iy0);
      return true;
    } finally {
      try { UrlApi.revokeObjectURL?.(url); } catch {}
    }
  }

  async function captureBox(rect) {
    const ticket = ++boxSequence;
    const artifact = filesPreviewView?.activeDocument;
    const rel = readingSync.state.rel || readingSync.state.docKey || '';
    const pdf = filesPreviewView?.pdfView;
    const frame = filesPreviewView?.elements?.previewFrame;
    const frameSrc = frame?.getAttribute('src');
    const preview = filesPreviewView?.elements?.previewBody;
    const hitPreview = intersects(rect, preview?.getBoundingClientRect());
    const scopes = [preview, query('explainer-panel'), query('files-pane'), query('terminal-main-viewport'), query('terminal-sys-viewport')]
      .filter((element) => intersects(rect, element?.getBoundingClientRect()));
    const mixed = scopes.some((element) => element !== preview);
    const range = doc.createRange();
    const texts = [];
    for (const scope of scopes) {
      const walker = doc.createTreeWalker(scope, win.NodeFilter.SHOW_TEXT);
      for (let node; (node = walker.nextNode());) {
        const text = node.nodeValue.trim();
        if (!text) continue;
        range.selectNodeContents(node);
        if ([...range.getClientRects()].some((hit) => intersects(rect, hit))) texts.push(text);
      }
    }
    const canvas = doc.createElement('canvas');
    const scale = Math.min(2, win.devicePixelRatio || 1, 2048 / Math.max(rect.width, rect.height));
    canvas.width = Math.ceil(rect.width * scale);
    canvas.height = Math.ceil(rect.height * scale);
    const ctx = canvas.getContext('2d');
    const images = [];
    if (ctx) {
      ctx.scale(scale, scale);
      ctx.fillStyle = win.getComputedStyle(doc.body).backgroundColor;
      ctx.fillRect(0, 0, rect.width, rect.height);
      let drawn = false;
      for (const scope of scopes) for (const media of scope.querySelectorAll('canvas, img, svg')) {
        const hit = media.getBoundingClientRect();
        if (!intersects(rect, hit) || (hit.width < 24 && hit.height < 24)) continue;
        const tag = String(media.tagName || '').toLowerCase();
        if (tag === 'svg') {
          try {
            if (await rasterizeSvgOntoCanvas(media, hit, rect, ctx)) drawn = true;
          } catch { /* An unpaintable SVG does not discard the text. */ }
          continue;
        }
        if (tag === 'img' && (!media.complete || !media.naturalWidth)) continue;
        try { ctx.drawImage(media, hit.left - rect.left, hit.top - rect.top, hit.width, hit.height); drawn = true; }
        catch { /* An unpaintable image does not discard the text. */ }
      }
      if (drawn) {
        try { images.push({ data: canvas.toDataURL('image/png'), media_type: 'image/png' }); }
        catch { /* Canvas may include an opaque-origin resource. */ }
      }
    }
    const fr = frame?.getBoundingClientRect();
    if (frame?.contentWindow && intersects(rect, fr)) {
      const reply = boxReplies.wait((m) => m.id === ticket, 300);
      frame.contentWindow.postMessage({ ws: 'fh', t: 'boxtext', id: ticket, rect: {
        left: Math.max(0, rect.left - fr.left), top: Math.max(0, rect.top - fr.top),
        right: Math.min(fr.width, rect.right - fr.left), bottom: Math.min(fr.height, rect.bottom - fr.top),
      } }, '*');
      const result = await reply;
      if (result?.text) texts.push(result.text);
    }
    if (bag.disposed || ticket !== boxSequence || (hitPreview && (artifact !== filesPreviewView?.activeDocument
        || pdf !== filesPreviewView?.pdfView || frameSrc !== frame?.getAttribute('src')
        || rel !== (readingSync.state.rel || readingSync.state.docKey || '')))) return;
    sendPreviewContext(texts.join(' ').trim().slice(0, 3000), { rel, mixed, boxed: true, preview: hitPreview, images });
  }

  function startBox(x, y) {
    if (!canDeliverToExplainer() || !doc?.body || !doc.createRange) return;
    exitTerminalSelection();
    stopBox?.();
    boxSequence++;
    const overlay = doc.createElement('div');
    const marker = doc.createElement('div');
    overlay.className = 'box-sel-ov';
    marker.className = 'box-sel-rect';
    overlay.appendChild(marker);
    doc.body.appendChild(overlay);
    const rectAt = (event) => {
      const left = Math.min(x, event.clientX), top = Math.min(y, event.clientY);
      const width = Math.abs(x - event.clientX), height = Math.abs(y - event.clientY);
      return { left, top, width, height, right: left + width, bottom: top + height };
    };
    const draw = (event) => {
      const { left, top, width, height } = rectAt(event);
      Object.assign(marker.style, { left: `${left}px`, top: `${top}px`, width: `${width}px`, height: `${height}px` });
    };
    const finish = (event) => {
      const rect = rectAt(event);
      stopBox?.();
      if (rect.width >= 12 && rect.height >= 12) void captureBox(rect).catch(() => showToast('无法读取框选内容'));
    };
    const cancel = (event) => { if (event.type !== 'keydown' || event.key === 'Escape') stopBox?.(); };
    const listeners = [[win, 'pointermove', draw], [win, 'pointerup', finish], [win, 'pointercancel', cancel],
      [win, 'blur', cancel], [doc, 'keydown', cancel]];
    for (const [target, type, handler] of listeners) target?.addEventListener(type, handler, true);
    stopBox = () => {
      for (const [target, type, handler] of listeners) target?.removeEventListener(type, handler, true);
      overlay.remove();
      stopBox = null;
    };
  }

  function onFrameSelection(payload) {
    if (payload?.t === 'boxtext_res') { boxReplies.resolve(payload); return; }
    if (payload?.t === 'boxstart') {
      const fr = filesPreviewView?.elements?.previewFrame?.getBoundingClientRect();
      if (fr && payload.x >= 0 && payload.x <= fr.width && payload.y >= 0 && payload.y <= fr.height) startBox(fr.left + payload.x, fr.top + payload.y);
      return;
    }
    if (payload?.t === 'sel' && typeof payload.text === 'string') sendPreviewContext(payload.text.trim());
  }

  // Terminal and preview selections hand off to the explainer through a small ask/copy bar.
  function wireSelectionHandOff() {
    if (!doc?.body) return;
    if (!isDetachedSurface && !canDeliverToExplainer()) return;
    listen(query('ws-main'), 'pointerdown', (event) => {
      if (!event.altKey || event.button !== 0 || event.pointerType === 'touch'
        || event.target?.closest?.('.ws-gutter, #systermgrip, #tpsplit, [role="separator"]')) return;
      event.preventDefault();
      event.stopPropagation();
      startBox(event.clientX, event.clientY);
    }, true);
    const pop = createAskPopover({ document: doc, window: win, notify: showToast });
    bag.add(() => pop.dispose());
    const mainViewport = !isDetachedSurface ? query('terminal-main-viewport') : null;
    if (mainViewport) {
      const finePointer = () => win?.matchMedia?.('(hover: hover) and (pointer: fine)')?.matches === true;
      const selSub = mainTermView?.xterm?.onSelectionChange?.(() => {
        if (!mainTermView?.xterm?.hasSelection?.()) dismissTerminalAsk();
      });
      if (selSub?.dispose) bag.add(() => selSub.dispose());
      listen(mainViewport, 'mouseup', (event) => {
        const term = mainTermView?.xterm;
        if (!finePointer() || terminalControls.selection?.active || !term?.hasSelection?.()) return;
        const selected = String(term.getSelection() || '').trim();
        if (selected.length < 2) return;
        const epoch = ++terminalAskEpoch;
        scheduleTimer(() => {
          if (epoch !== terminalAskEpoch || terminalControls.target !== 'main'
              || !isVisible() || !term.hasSelection()) return;
          const bar = pop.show(event.clientX, event.clientY, {
            onAsk: () => askFromTerminalSelection('main'),
            onCopy: () => (term.hasSelection() ? copyText(term.getSelection()) : false),
          });
          hideTerminalAsk = () => { if (pop.element === bar) pop.hide(); };
        }, 10);
      });
    }
    const previewPane = query('preview-pane');
    listen(previewPane, 'mouseup', (event) => {
      if (event.target?.closest?.('input, textarea, select, button')) return;
      scheduleTimer(() => {
        const selection = win?.getSelection?.();
        const text = selection ? String(selection.toString() || '').trim() : '';
        if (text.length < 2 || !selection.rangeCount) return;
        const range = selection.getRangeAt(0);
        if (!previewPane.contains(range.commonAncestorContainer)) return;
        const mixed = !previewPane.contains(range.startContainer) || !previewPane.contains(range.endContainer);
        const rect = range.getBoundingClientRect();
        if (!rect || (!rect.width && !rect.height)) return;
        const rel = readingSync.state.docKey || '';
        pop.show(rect.left + rect.width / 2, rect.top, {
          onAsk: () => {
            if ((readingSync.state.docKey || '') !== rel) return false;
            const ctx = { selected_text: text, quoted_claim: text, source_label: rel || '预览选区' };
            const ref = mixed ? null : previewRefForRel(rel);
            if (ref) ctx.preview_ref = ref;
            return routeToExplainer(ctx, { surface: 'preview' });
          },
          onCopy: () => copyText(text),
        });
      }, 10);
    });
  }

  function startPageLifecycle(caps) {
    startSurfaceLifecycle({
      bag,
      document: doc,
      window: win,
      api,
      barSelector: '.ws-strip, .ws-keybar, .ws-pane-header, .ws-files-bar, .ws-term-bar, .ws-breadcrumb, .ws-preview-bar, .ex-bar, .cp-tabstrip, .cp-codebar',
      exitKind: isDetachedSurface ? 'pop' : 'main',
      isBusy: () => isDetachedSurface
        || mainTerminal.state.status === 'open'
        || mainTerminal.state.termEvicted
        || Boolean(readingSync.state.docKey)
        || activeOptionalPanel !== null,
      exitSnapshot: () => snapshotExitLayout({ document: doc, window: win, preview: filesPreviewView,
        translate: translateView, file: readingSync.state.rel || readingSync.state.docKey || '',
        pane: isNarrowLayout() ? mobilePane : 'wide' }),
    });
    const bundles = Array.isArray(caps?.bundles) ? caps.bundles : [];
    const alertTrigger = query('service-alert-trigger');
    if (!isDetachedSurface && mountedViews.has('control-panel') && alertTrigger?.querySelector('[data-alert-count]')) {
      void import('../alerts/center.js').then(({ mountServiceAlerts }) => {
        if (bag.disposed) return;
        serviceAlerts = mountServiceAlerts({
          trigger: alertTrigger, document: doc, window: win, api, listen, position: positionStripMenu,
          openPanel: openAlertPanel, notify: showToast, setTimer: scheduleTimer,
          clearTimer: cancelTimer,
        });
        bag.add(serviceAlerts.dispose);
        if (pendingAlertOpen) openServiceAlerts();
        if (params.has('service-alerts')) {
          const url = new URL(win.location.href);
          url.searchParams.delete('service-alerts');
          win.history?.replaceState(win.history.state, '', url);
        }
      }).catch((err) => showToast(`服务通知不可用：${err?.message ?? err}`));
    }
    const pushButton = query('push-toggle');
    if (!isDetachedSurface && pushButton && bundles.includes('notifications')) {
      void import('../notifications/push.js').then((mod) => {
        if (bag.disposed) return;
        const push = mod.createPushController({
          api,
          window: win,
          button: pushButton,
          notify: showToast,
          watchFactory,
          onNotificationClick: (payload) => {
            try { win.focus?.(); } catch {}
            if (payload?.source === 'service') openServiceAlerts();
            else tmuxPoller?.kick?.();
          },
        });
        bag.add(() => push.dispose?.());
        listen(pushButton, 'click', () => { void push.toggle(); });
        return push.init();
      }).catch((err) => showToast(`通知不可用：${err?.message ?? err}`));
    }
  }

  function dispose() {
    if (bag.disposed) return;
    if (crumbRightRaf) {
      win?.cancelAnimationFrame?.(crumbRightRaf);
      crumbRightRaf = 0;
    }
    stopBox?.();
    settleMainOpenWaiters();
    boxReplies.clear();
    explainBusReplies.clear();
    readingSurface?.dispose();
    readingSurface = null;
    winStripCollection?.dispose();
    winStripCollection = null;
    winMenuCollection?.dispose();
    winMenuCollection = null;
    directTmuxObserver.dispose();
    tmuxPoller?.dispose();
    terminalControls.dispose();
    bag.dispose(() => {
      for (const view of mountedViews.values()) {
        try { view?.dispose?.(); } catch {}
      }
      mountedViews.clear();
      mainTermView = null;
      sysTermView = null;
      filesPreviewView = null;
      mainTerminal.disconnect();
      sysTerminal.disconnect();
      readingSync.close();
      previewReload.cancel();
      try { layoutStudio?.dispose?.(); } catch {}
      layoutStudio = null;
      try { uiPrefsBus?.close?.(); } catch {}
      uiPrefsBus = null;
      for (const mod of loadedModules.values()) {
        try { mod?.dispose?.(); } catch {}
        try { mod?.close?.(); } catch {}
      }
      loadedModules.clear();
    });
  }

  let enabledSpecs = [];
  try {
    // Open detached-window BroadcastChannel and bind #exback/#expop before async boot work so
    // any live detached window replies 'here' before the first syncPaneLayout() paints.
    openDetachedBus();
    if (!isDetachedSurface) listen(win?.navigator?.serviceWorker, 'message', (event) => {
      if (event?.data?.type !== 'notification_click') return;
      passiveLanding = event.data.passive !== false;
      if (event.data.source === 'service') openServiceAlerts();
    });
    // Capabilities first: prefer SSR-inlined window.__CAPABILITIES__ to avoid a blocking round-trip.
    const resolvedCapabilities = await resolveSurfaceCapabilities({ capabilities, window: win, api });
    const tmuxCapability = resolvedCapabilities?.tmux ?? resolvedCapabilities?.modules?.tmux;
    tmuxEnabled = tmuxCapability === true;
    hydrateUiPrefs(resolvedCapabilities?.ui_prefs, resolvedCapabilities?.ui_prefs_rev, resolvedCapabilities?.ui_prefs_file);
    documentsBundleEnabled = Array.isArray(resolvedCapabilities?.bundles) && resolvedCapabilities.bundles.includes('documents');
    wireShellLayout();
    if (hasMountableDom(doc)) {
      activeRenderers = await loadOptionalRenderers(renderers, win, doc, !isDetachedSurface);
      if (!bag.disposed) {
        mountCoreViews();
        if (filesPreviewView && !isDetachedSurface) {
          void fileBrowser.loadDir('');
        }
      }
    }
    enabledSpecs = resolveOptionalModules(resolvedCapabilities);
    if (isDetachedSurface) enabledSpecs = enabledSpecs.filter(({ name }) => name === 'translate');

    const startCoreConnections = () => {
      if (bag.disposed || isDetachedSurface) return;
      // A page loaded while hidden (e.g. woken by a push), via ?passive=1, or on a narrow
      // non-terminal pane must not evict an active desktop terminal lease.
      if (isVisible()) mainTerminal.connect({ passive: shouldConnectMainPassive() });
      renderStatusBadge();
      if (tmuxCapability !== false && (canMountInto(query('winstrip'), doc) || canMountInto(query('winstrip-menu'), doc))) {
        tmuxPoller = createTmuxPoller({
          fetchWindows: ({ signal } = {}) => api.getJson('/api/tmux/windows', { cache: 'no-store', signal }),
          onList: (list) => applyTmuxWindowList(list),
          isWanted: () => !bag.disposed && isVisible(),
          watchUrl: '/api/tmux/watch',
          watchFactory,
          setRepeat: trackedRepeat,
          clearRepeat: cancelRepeat,
          setTimer: (fn, ms) => {
            const id = setTimeout(fn, ms);
            id?.unref?.();
            return id;
          },
          clearTimer: (id) => clearTimeout(id),
        });
        tmuxPoller.kick();
        listen(doc, 'visibilitychange', () => tmuxPoller?.kick());
        listen(win, 'online', () => tmuxPoller?.kick());
        listen(win, 'focus', () => tmuxPoller?.focusKick());
      }
    };

    // In browser DOM with a mounted terminal viewport, connect /ws and kick tmux immediately
    // before optional panels finish importing. In headless non-DOM unit harnesses, connect after
    // optional module loading succeeds so boot-failure cleanup tests observe zero sockets.
    const connectEarly = Boolean(mainTermView) && !isDetachedSurface;
    if (connectEarly) startCoreConnections();

    if (isDetachedSurface) {
      void readingSurface?.restoreLast();
    }

    const loadOptionalSpec = async (spec) => {
      if (bag.disposed) return;
      const mod = await moduleLoader(spec.name, spec.specifier);
      if (bag.disposed) {
        try { mod?.dispose?.(); } catch {}
        try { mod?.close?.(); } catch {}
        return;
      }
      loadedModules.set(spec.name, mod);
      await mountOptionalView(spec.name);
      if (bag.disposed) return;
      const btn = query(`toggle-${spec.name}`);
      if (btn) {
        btn.hidden = false;
        listen(btn, 'click', () => {
          if (spec.name === 'control-panel' && pullWindow('svc')) return;
          setActiveOptionalPanel(spec.name);
        });
      }
      if (spec.name === 'control-panel') {
        const codeBtn = query('codebtn');
        if (codeBtn) {
          codeBtn.hidden = false;
          listen(codeBtn, 'click', () => {
            if (pullWindow('code')) return;
            openCodeLayer();
          });
        }
      }
    };

    // Load optional modules in parallel; if any fails, dispose cleanly after settling peers.
    const optionalResults = await Promise.allSettled(enabledSpecs.map(loadOptionalSpec));
    const firstFailure = optionalResults.find((r) => r.status === 'rejected');
    if (firstFailure) throw firstFailure.reason;

    syncPaneLayout();
    if (!isDetachedSurface) {
      void readingSurface?.restoreLast();
    }
    wireDetachedWindows();

    if (!bag.disposed && hasMountableDom(doc) && win?.location?.protocol?.startsWith?.('http')) {
      startPageLifecycle(resolvedCapabilities);
      wireSelectionHandOff();
    }

    if (!connectEarly) startCoreConnections();
    void uiControl.catchUp();
  } catch (err) {
    dispose();
    throw err;
  }

  return {
    get disposed() { return bag.disposed; },
    get enabledModules() { return enabledSpecs.map((spec) => spec.name); },
    get loadedModules() { return new Map(loadedModules); },
    get mountedViews() { return new Map(mountedViews); },
    api,
    mainTerminal,
    sysTerminal,
    focusGuard,
    windowStrip,
    fileBrowser,
    openFiles,
    previewReload,
    readingSync,
    refreshTmuxWindows,
    setSysShellOpen,
    setActiveOptionalPanel,
    scheduleTimer,
    dispose,
  };
}

autoBootSurface(createWorkspaceShell);
