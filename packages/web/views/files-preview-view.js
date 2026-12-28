import { pvShortDir } from '../preview/open-files.js';
import { createPreviewPane } from '../preview/pane.js';
import { fileDownloadUrl } from '../files/actions.js';
import { formatRelativeTime } from '../files/sessions.js';
import { observeSnapshot } from '../shared/events.js';
import { normalizePreviewMode, resolvePreviewTranslateMode } from '../shared/layout-prefs.js';
import { bindPointerDragSession } from '../shared/pointer-ui.js';
import { createSvgIcon, sanitizeHtmlMarkup } from '../shared/render.js';
import { reconcileKeyed } from '../shared/ui.js';

const PREVIEW_STAT_INTERVAL_MS = 4000;
const DIRECTORY_INTERVAL_MS = 5000;
const BOTH_MIN_WIDTH = 720;
const SPLIT_KEY = 'tp:split';
const DOUBLE_TAP_MS = 320;
const DOUBLE_TAP_PX = 24;

const copy = Object.freeze({
  breadcrumb: '目录路径',
  rootLabel: '~/Documents',
  up: '上一级',
  sort: '切换排序',
  parent: '上级目录',
  translate: '双语对照',
  translateTitle: '切换原文与译文',
  translateRefresh: '清空本文件译文缓存并重新翻译',
  translateLayout: '译文布局',
  translateLayouts: Object.freeze({ src: '原文', both: '并列', zh: '译文' }),
  sortOptions: Object.freeze([['name', '名称'], ['mtime', '时间'], ['size', '大小']]),
  refresh: '刷新',
  loading: '正在加载…',
  items: (n) => `${n} 项`,
  entries: '文件列表',
  download: '⤓',
  downloadTitle: '下载',
  downloadName: (name) => `下载 ${name}`,
  noDocument: '',
  openFilesLabel: '打开的文件与跟读',
  closeFileTitle: '关闭此文件',
  hidePreviewTitle: '收起预览栏',
  hideFilesTitle: '收起文件栏',
  showFilesTitle: '展开文件栏',
  mdSourceTitle: '显示 Markdown 源码',
  frameTitle: '预览原页',
  reload: '↺',
  reloadTitle: '重新读取原文（保留译文缓存）',
  reloadStale: '磁盘已更新，点击 ↺ 重读',
  reloaded: '已重新读取原文',
  reloadedUnplaced: '已重新读取原文，未匹配到原阅读位置',
  reloadFailed: (detail) => `重新读取失败：${detail}`,
  loadFailed: '无法读取文件',
  crop: '裁边',
  cropTitle: '裁剪空白边距',
  zoomOut: '−',
  zoomIn: '＋',
  close: '×',
  closeName: (name) => `关闭 ${name}`,
  closeStale: '打开列表已更新，请重试',
  closeFailed: '未能关闭文件，请重试',
  progressNone: '',
  progressPage: (n) => `第 ${n} 页`,
  progressBlock: (n) => `第 ${n} 块`,
  syncing: '同步中…',
  synced: '已同步',
  syncError: '同步异常',
  syncReconnecting: '重连中…',
});

const ICONS = Object.freeze({
  mdSource: Object.freeze(['M5 4.5L1.5 8 5 11.5M11 4.5l3.5 3.5-3.5 3.5M9.5 2.5l-3 11']),
  translate: Object.freeze([
    'M2.5 4h7A1.5 1.5 0 0 1 11 5.5v4A1.5 1.5 0 0 1 9.5 11h-2L4.5 13v-2h-2A1.5 1.5 0 0 1 1 9.5v-4A1.5 1.5 0 0 1 2.5 4z',
    'M5.5 2h7A1.5 1.5 0 0 1 14 3.5v5',
  ]),
  crop: Object.freeze(['M4 1.5v9A1.5 1.5 0 0 0 5.5 12h9M1.5 4h9A1.5 1.5 0 0 1 12 5.5v9']),
});

function clearNode(node) {
  if (!node) return;
  if (typeof node.replaceChildren === 'function') {
    node.replaceChildren();
    return;
  }
  while (node.firstChild) node.removeChild(node.firstChild);
}

function makeNode(doc, tag, className, text, attrs) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  if (attrs) for (const [k, v] of Object.entries(attrs)) if (v !== undefined) node.setAttribute(k, String(v));
  return node;
}

function makeButton(doc, label, action, className = 'ws-btn ctl-xs', attrs) {
  return makeNode(doc, 'button', className, label, { type: 'button', ...(action ? { 'data-action': action } : null), ...attrs });
}

function joinRelPath(baseRel, entryName) {
  const cleanBase = typeof baseRel === 'string' ? baseRel.replace(/^\/+|\/+$/g, '') : '';
  const cleanName = typeof entryName === 'string' ? entryName.replace(/^\/+/, '') : '';
  if (!cleanBase) return cleanName;
  if (!cleanName) return cleanBase;
  return `${cleanBase}/${cleanName}`;
}

function findReusablePreviewFrame(previewContainer, doc) {
  const candidate = (typeof previewContainer.querySelector === 'function'
    ? previewContainer.querySelector('#preview-frame')
    : null)
    ?? (Array.isArray(previewContainer.children)
      ? previewContainer.children.find((child) => child?.id === 'preview-frame' || child?.tagName === 'IFRAME')
      : null)
    ?? (typeof doc.getElementById === 'function' ? doc.getElementById('preview-frame') : null);
  if (!candidate || candidate.tagName !== 'IFRAME') return null;
  if (candidate.parentNode && candidate.parentNode !== previewContainer && candidate.parentNode.parentNode !== previewContainer) {
    return null;
  }
  const sandbox = candidate.getAttribute?.('sandbox');
  if (typeof sandbox === 'string' && /allow-same-origin/i.test(sandbox)) return null;
  return candidate;
}

export function renderSanitizedMarkdown(target, text, renderer, { allowMath = true, allowMermaid = false } = {}) {
  const safeText = typeof text === 'string' ? text : '';
  if (renderer && typeof renderer.renderMarkdown === 'function' && typeof target.innerHTML === 'string') {
    const html = renderer.renderMarkdown(safeText, { allowMath, allowMermaid });
    if (typeof html === 'string' && html.length > 0) {
      const clean = sanitizeHtmlMarkup(html, { document: target.ownerDocument ?? null });
      if (typeof clean === 'string') {
        target.innerHTML = clean;
        return true;
      }
    }
  }
  target.textContent = safeText;
  return false;
}

export function mountFilesPreviewView({
  filesContainer,
  filesHeaderContainer = null,
  filesTreeContainer = null,
  previewContainer,
  openStripContainer = null,
  openMenuContainer = null,
  onHidePreview = null,
  rootLabel = copy.rootLabel,
  browser,
  openFiles,
  reloader,
  readingSync = null,
  loadFileSource = null,
  markdownDom = null,
  pdfLibrary = null,
  vectorPages = true,
  onPdfZoom = null,
  onPdfPageReady = null,
  notify = null,
  onDocumentLoaded = null,
  previewMode: initialPreviewMode = 'auto',
  document: doc = filesContainer?.ownerDocument ?? previewContainer?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? null,
  fetch: fetchImpl = win?.fetch?.bind(win) ?? globalThis.fetch,
  storage = win?.localStorage ?? null,
} = {}) {
  if (!filesContainer || !previewContainer || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected filesContainer, previewContainer, and document.');
  }
  if (!browser || typeof browser.loadDir !== 'function') throw new TypeError('Expected a file browser controller.');
  if (!openFiles || typeof openFiles.open !== 'function') throw new TypeError('Expected an open-files controller.');
  if (!reloader || typeof reloader.reload !== 'function') throw new TypeError('Expected a preview reload controller.');

  const disposers = [];
  const filesRenderDisposers = [];
  const lifetime = new AbortController();
  let disposed = false;
  let currentDoc = null;
  let currentItemId = null;
  let reloading = null;
  let directoryTimer = null;
  let statLoading = null;
  let translate = null;
  let unsubscribeTranslate = null;
  let handLayout = null;
  let preferredTranslateMode = normalizePreviewMode(initialPreviewMode);
  let inheritedTranslate = null;
  let bothAllowed = false;
  let splitDriver = 'pdf';
  let splitFrame = null;
  let splitHeld = false;
  let splitValue = 50;
  let renderedDirectory = null;
  let renderedItems = null;
  let selectedPath = null;
  let timeLabels = [];
  const openStripCollections = new Map();
  const directoryListeners = new Set();
  try { splitValue = Number(storage?.getItem(SPLIT_KEY)) || 50; } catch { /* storage may be disabled */ }
  let openInterceptor = null;

  function on(target, type, handler, options, bucket = disposers) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, handler, options);
    bucket.push(() => target.removeEventListener(type, handler, options));
  }

  function flushBucket(bucket) {
    for (const off of bucket.splice(0)) {
      try { off(); } catch { /* target already detached */ }
    }
  }

  // --- Files Browser DOM ---
  const filesRoot = makeNode(doc, 'div', 'ws-files-view');
  const filesBar = makeNode(doc, 'header', 'ws-pane-header ws-files-bar', undefined, { id: 'filesbar' });
  const upBtn = makeButton(doc, '↑', 'files-up', 'ws-btn ctl-sm ws-icon-btn', { id: 'files-up', title: copy.up, 'aria-label': copy.up });
  upBtn.disabled = true;
  const breadcrumbNav = makeNode(doc, 'nav', 'ws-breadcrumb', undefined, { id: 'crumbs', 'aria-label': copy.breadcrumb });
  const sortOrder = copy.sortOptions.map(([val]) => val);
  const sortLabelFor = (val) => (copy.sortOptions.find(([key]) => key === val) || copy.sortOptions[0])[1];
  let currentSort = sortOrder.includes(browser.state?.sort) ? browser.state.sort : 'mtime';
  const sortSelect = makeButton(doc, sortLabelFor(currentSort), 'files-sort', 'ws-btn ctl-sm ws-sort-btn', {
    id: 'files-sort-btn', 'aria-label': copy.sort, title: copy.sort, 'data-role': 'files-sort', 'data-sort': currentSort,
  });
  function syncSortButton(nextSort) {
    currentSort = sortOrder.includes(nextSort) ? nextSort : 'mtime';
    sortSelect.textContent = sortLabelFor(currentSort);
    sortSelect.setAttribute('data-sort', currentSort);
    sortSelect.value = currentSort;
  }
  syncSortButton(currentSort);
  const refreshBtn = makeButton(doc, copy.refresh, 'files-refresh');
  const filesStatus = makeNode(doc, 'div', 'ws-pane-meta ws-files-status', undefined, { role: 'status', 'aria-live': 'polite' });
  filesStatus.hidden = true;
  const filesList = makeNode(doc, 'ul', 'ws-list', undefined, { id: 'tree', role: 'listbox', 'aria-label': copy.entries });
  const hideFilesBtn = makeButton(doc, copy.close, 'pop-files-hide', 'ws-btn ctl-sm ws-icon-btn', { id: 'fileshide', title: copy.hideFilesTitle, 'aria-label': copy.hideFilesTitle });
  filesBar.append(upBtn, sortSelect, breadcrumbNav, hideFilesBtn);
  (filesHeaderContainer ?? filesRoot).appendChild(filesBar);
  filesRoot.append(filesStatus, filesList);
  (filesTreeContainer ?? filesContainer).appendChild(filesRoot);

  // --- Preview Stage DOM ---
  const previewRoot = makeNode(doc, 'div', 'ws-preview-view');
  const previewHeader = makeNode(doc, 'header', 'ws-pane-header ws-preview-bar', undefined, { id: 'pvbar' });
  const showFilesBtn = makeButton(doc, '▤', 'pop-files-show', 'ws-btn ctl-sm ws-icon-btn', { id: 'filesshow', title: copy.showFilesTitle, 'aria-label': copy.showFilesTitle });
  const fileTriggerBtn = makeButton(doc, undefined, 'preview-files', 'ws-btn ctl-sm pv-files-btn pv-empty', {
    ...(doc.getElementById?.('pvstrip-trigger') ? null : { id: 'pvstrip-trigger' }),
    'aria-expanded': 'false', 'aria-controls': 'pvstrip-menu', 'aria-label': copy.openFilesLabel, title: copy.openFilesLabel,
  });
  const previewTitle = makeNode(doc, 'span', 'pv-name', copy.noDocument, { 'data-role': 'preview-title' });
  const openCountBadge = makeNode(doc, 'span', 'pv-count', '', { 'data-role': 'preview-count' });
  openCountBadge.hidden = true;
  const openCaret = makeNode(doc, 'span', 'pv-caret', '▾', { 'aria-hidden': 'true' });
  openCaret.hidden = true;
  fileTriggerBtn.append(previewTitle, openCountBadge, openCaret);
  const closeFileBtn = makeButton(doc, copy.close, 'preview-close-file', 'ws-btn ctl-sm ws-icon-btn pv-close-cur', { id: 'pvx', title: copy.closeFileTitle, 'aria-label': copy.closeFileTitle });
  closeFileBtn.hidden = true;
  const headerSpacer = makeNode(doc, 'span', 'grow');
  const translateProg = makeNode(doc, 'span', 'pg pv-prog', '', { id: 'pvprog', 'data-role': 'translate-progress' });
  translateProg.hidden = true;
  const mdSourceBtn = makeButton(doc, undefined, 'preview-md-source', 'ws-btn ctl-sm ws-icon-btn', { id: 'pvsrc', title: copy.mdSourceTitle, 'aria-label': copy.mdSourceTitle, 'aria-pressed': 'false' });
  mdSourceBtn.appendChild(createSvgIcon(doc, ICONS.mdSource));
  mdSourceBtn.hidden = true;
  on(mdSourceBtn, 'click', () => { setPreviewMode(pane.mode === 'source' ? 'rendered' : 'source'); });
  const pageLabel = makeNode(doc, 'span', 'pg pv-pages-label', undefined, { id: 'pvpage', 'data-role': 'preview-pages' });
  pageLabel.hidden = true;
  const zoomOutBtn = makeButton(doc, copy.zoomOut, 'preview-zoom-out', 'ws-btn ctl-sm ws-icon-btn');
  const zoomLabel = makeNode(doc, 'span', 'pg pv-zoom-label', '100%', { 'data-role': 'preview-zoom' });
  const zoomInBtn = makeButton(doc, copy.zoomIn, 'preview-zoom-in', 'ws-btn ctl-sm ws-icon-btn');
  const cropBtn = makeButton(doc, undefined, 'preview-crop', 'ws-btn ctl-sm ws-icon-btn', { id: 'pvcrop', title: copy.cropTitle, 'aria-label': copy.cropTitle });
  cropBtn.appendChild(createSvgIcon(doc, ICONS.crop));
  const reloadBtn = makeButton(doc, copy.reload, 'preview-reload', 'ws-btn ctl-sm ws-icon-btn', { id: 'pvreload', title: copy.reloadTitle });
  const translateBtn = makeButton(doc, undefined, 'preview-translate', 'ws-btn ctl-sm ws-icon-btn pv-tr-btn', { id: 'pvtr', title: copy.translateTitle, 'aria-label': copy.translate });
  translateBtn.appendChild(createSvgIcon(doc, ICONS.translate));
  const refreshTranslateBtn = makeButton(doc, '↻', 'preview-translate-refresh', 'ws-btn ctl-sm ws-icon-btn', { id: 'pvfresh', title: copy.translateRefresh, 'aria-label': copy.translateRefresh });
  const translateLayout = makeNode(doc, 'div', 'ws-mode-switch', undefined, { id: 'pvlay', role: 'group', 'aria-label': copy.translateLayout });
  const layoutButtons = new Map();
  for (const [mode, label] of Object.entries(copy.translateLayouts)) {
    const button = makeButton(doc, label, undefined, 'ws-btn ctl-sm', { 'data-v': mode });
    on(button, 'click', () => changeTranslateLayout(mode));
    layoutButtons.set(mode, button);
    translateLayout.appendChild(button);
  }
  const downloadLink = makeNode(doc, 'a', 'ws-btn ctl-sm ws-icon-btn pv-download', copy.download, { id: 'pvdl', 'data-role': 'preview-download', title: copy.downloadTitle, 'aria-label': copy.downloadTitle, download: '' });
  downloadLink.hidden = true;
  const progressBadge = makeNode(doc, 'span', 'ws-status ctl-xs pv-sync-badge', copy.progressNone, { 'data-role': 'reading-progress' });
  progressBadge.hidden = true;
  const hidePreviewBtn = typeof onHidePreview === 'function'
    ? makeButton(doc, copy.close, 'preview-hide', 'ws-btn ctl-sm ws-icon-btn ws-desktop-only pv-hide-btn', { id: 'pvhide', title: copy.hidePreviewTitle, 'aria-label': copy.hidePreviewTitle })
    : null;
  if (hidePreviewBtn) on(hidePreviewBtn, 'click', () => onHidePreview());
  for (const node of [
    showFilesBtn, fileTriggerBtn, closeFileBtn, headerSpacer,
    translateProg, pageLabel, progressBadge,
    mdSourceBtn, translateBtn, translateLayout,
    cropBtn, zoomOutBtn, zoomLabel, zoomInBtn,
    reloadBtn, refreshTranslateBtn, downloadLink,
    ...(hidePreviewBtn ? [hidePreviewBtn] : []),
  ]) previewHeader.appendChild(node);

  const previewBody = makeNode(doc, 'div', 'ws-preview-body pv-body', undefined, { id: 'pvbody' });
  const previewOriginal = makeNode(doc, 'div', 'ws-preview-original');
  const translateHost = makeNode(doc, 'div', 'ws-translate-host', undefined, { id: 'tp-host' });
  translateHost.hidden = true;
  const translateSplit = makeNode(doc, 'div', 'ws-translate-split', undefined, { id: 'tpsplit', role: 'separator', 'aria-orientation': 'vertical', 'aria-label': copy.translateLayout });
  translateSplit.tabIndex = 0;
  translateSplit.hidden = true;
  setSplit(splitValue);
  const previewStatus = makeNode(doc, 'div', 'ws-pane-meta pv-status', undefined, { 'data-role': 'preview-status', role: 'status' });
  previewStatus.hidden = true;
  const sourcePre = makeNode(doc, 'pre', 'ws-preview-source', undefined, { 'data-role': 'preview-source' });
  const renderedPane = makeNode(doc, 'div', 'ws-preview-rendered', undefined, { 'data-role': 'preview-rendered' });
  renderedPane.hidden = true;

  // Adopt the pre-existing sandboxed #preview-frame so exactly one iframe exists.
  const adoptedFrame = findReusablePreviewFrame(previewContainer, doc);
  const previewFrame = adoptedFrame ?? makeNode(doc, 'iframe', 'ws-preview-frame');
  previewFrame.className = 'ws-preview-frame';
  previewFrame.setAttribute('id', 'preview-frame');
  previewFrame.setAttribute('title', copy.frameTitle);
  previewFrame.setAttribute('sandbox', 'allow-scripts');
  previewFrame.setAttribute('referrerpolicy', 'no-referrer');
  previewFrame.setAttribute('data-role', 'preview-frame');
  previewFrame.hidden = true;
  for (const node of [previewStatus, sourcePre, renderedPane, previewFrame]) previewOriginal.appendChild(node);
  previewBody.append(previewOriginal, translateSplit, translateHost);
  previewRoot.appendChild(previewHeader);
  previewRoot.appendChild(previewBody);
  previewContainer.appendChild(previewRoot);

  const pane = createPreviewPane({
    document: doc,
    window: win,
    fetch: fetchImpl,
    elements: {
      sourcePre, renderedPane, previewFrame, status: previewStatus, pageLabel,
      zoomOut: zoomOutBtn, zoomLabel, zoomIn: zoomInBtn, cropBtn, downloadLink,
    },
    loadFileSource,
    markdownDom,
    pdfLibrary,
    vectorPages,
    onPdfZoom: (...args) => { onPdfZoom?.(...args); queueSplitSync(); },
    onPdfPageReady: (...args) => { onPdfPageReady?.(...args); queueSplitSync(); },
    storage,
    notify,
    onOpenLink: (rel, name) => { void openAndReloadDocument(rel, name); },
    onChange: () => { renderReloadState(); renderTranslateControls(); },
  });

  function renderBreadcrumb(relPath) {
    clearNode(breadcrumbNav);
    const normalized = typeof relPath === 'string' ? relPath.replace(/^\/+|\/+$/g, '') : '';
    const segments = normalized ? normalized.split('/').filter(Boolean) : [];
    const rootBtn = makeButton(doc, rootLabel, undefined, segments.length ? 'ws-crumb' : 'ws-crumb is-cur');
    rootBtn.setAttribute('data-crumb', '');
    on(rootBtn, 'click', () => { void browser.loadDir(''); }, undefined, filesRenderDisposers);
    breadcrumbNav.appendChild(rootBtn);
    let prefix = '';
    for (let i = 0; i < segments.length; i++) {
      const seg = segments[i];
      prefix = prefix ? `${prefix}/${seg}` : seg;
      const targetPath = prefix;
      const isLast = i === segments.length - 1;
      const segBtn = makeButton(doc, seg, undefined, isLast ? 'ws-crumb is-cur' : 'ws-crumb');
      segBtn.setAttribute('data-crumb', targetPath);
      on(segBtn, 'click', () => { void browser.loadDir(targetPath); }, undefined, filesRenderDisposers);
      breadcrumbNav.appendChild(makeNode(doc, 'span', 'ws-crumb-sep', '›'));
      breadcrumbNav.appendChild(segBtn);
    }
    if (typeof breadcrumbNav.scrollWidth === 'number') {
      breadcrumbNav.scrollLeft = breadcrumbNav.scrollWidth;
    }
  }

  function previewVisible() {
    return !disposed && doc.visibilityState !== 'hidden' && !previewContainer.hidden;
  }

  const pollStatBatch = (batch) => browser.statBatch(batch);

  const statObserver = observeSnapshot({
    want: () => previewVisible() && typeof openFiles.checkUpdates === 'function' && typeof browser.statBatch === 'function',
    intervalMs: PREVIEW_STAT_INTERVAL_MS,
    timers: { setTimeout(fn, ms) { const id = setTimeout(fn, ms); id?.unref?.(); return id; }, clearTimeout },
    read: () => checkPreviewUpdate(),
    accept: () => {},
  });

  function checkPreviewUpdate() {
    if (!previewVisible() || typeof openFiles.checkUpdates !== 'function' || typeof browser.statBatch !== 'function') return null;
    const loadingId = () => statLoading?.id ?? openFiles.state?.items?.find((item) =>
      (item.fullPath || item.rel) === statLoading?.rel)?.id ?? null;
    return Promise.resolve(openFiles.checkUpdates(pollStatBatch, { loadingId })).catch(() => null);
  }

  const syncStatPolling = () => (previewVisible() ? statObserver.wake() : statObserver.suspend());

  function tickTimes() {
    if (doc.visibilityState === 'hidden') return;
    const now = Date.now();
    for (const [label, ts] of timeLabels) {
      const next = formatRelativeTime(ts, now);
      if (label.textContent !== next) label.textContent = next;
    }
  }

  function filesPaneVisible() {
    if (disposed || filesContainer.hidden || doc.visibilityState === 'hidden') return false;
    const bodyClasses = doc.body?.classList;
    if (bodyClasses?.contains?.('pop-files-off') || bodyClasses?.contains?.('files-off') || bodyClasses?.contains?.('pv-popped')) {
      return false;
    }
    if (typeof win?.getComputedStyle === 'function') {
      try {
        const cs = win.getComputedStyle(filesContainer);
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
      } catch { /* Non-DOM test double. */ }
    }
    return true;
  }

  function refreshDir() {
    if (!filesPaneVisible()) return null;
    tickTimes();
    return browser.refreshDir?.();
  }

  function renderReloadState() {
    if (disposed) return;
    const diskStale = Boolean(currentItemId && openFiles.state?.staleIds?.has?.(currentItemId));
    const isStale = pane.stale || diskStale;
    reloadBtn.classList?.toggle?.('is-alert', isStale);
    reloadBtn.setAttribute('title', isStale ? copy.reloadStale : copy.reloadTitle);
    reloadBtn.setAttribute('aria-label', isStale ? copy.reloadStale : copy.reloadTitle);
    reloadBtn.hidden = !currentDoc;
  }

  async function loadIntoPane(rel, name, { pos = null, mapPos = null, cloud = false, reload = false, pointerOnly = false, restore } = {}) {
    const pending = { id: reload || pointerOnly ? currentItemId : null, rel };
    statLoading = pending;
    pane.setLoading(!pointerOnly, { cloud });
    let item, opened;
    try {
      const outcome = await reloader.reload({
        version: rel, metadata: rel, signal: lifetime.signal,
        async beforePrepare({ isCurrent }) {
          if (reload) return;
          if (!pointerOnly) await readingSync?.flush?.();
          if (!isCurrent()) return false;
          opened = await openFiles.open(rel, { name, doc_key: rel });
          if (!isCurrent()) return false;
          const id = opened?.item?.id ?? opened?.data?.last_active_id ?? null;
          item = id ? { id, rel, name, rev: opened?.item?.rev ?? null } : null;
          pending.id = id;
          return !pointerOnly;
        },
        async prepare({ generation, signal, stage }) {
          const artifact = stage(await pane.prepare({ rel, name, signal, transactional: reload }));
          const ver = artifact.ver || opened?.data?.ver || opened?.data?.item?.ver;
          const meta = artifact.meta || opened?.data?.meta || opened?.data?.item?.meta;
          return Object.assign(artifact, { generation, version: rel, metadata: rel,
            authoritativeVer: typeof ver === 'string' && ver ? ver : null,
            authoritativeMeta: typeof meta === 'string' && meta ? meta : null });
        },
        commit(artifact) {
          const restoration = commitLoaded(artifact, { rel, item, pos, mapPos, reload });
          if (!disposed) restore?.(restoration);
        },
      });
      if (!disposed && statLoading === pending) {
        if (pointerOnly && outcome.status === 'superseded' && item) {
          currentItemId = item.id;
          openFiles.setCurrent?.(item);
        } else if (outcome.status === 'failed' && !pointerOnly) {
          if (reload) {
            pane.markStale(true);
            notify?.(copy.reloadFailed(outcome.error?.message || copy.loadFailed));
          } else {
            commitLoaded({ kind: 'error', rel, name, text: '', message: outcome.error?.message || copy.loadFailed }, { rel, item });
          }
        }
      }
      return pointerOnly ? null : outcome;
    } finally {
      if (statLoading === pending) {
        statLoading = null;
        if (!disposed) pane.setLoading(false);
      }
    }
  }

  function commitLoaded(artifact, { rel, item, pos, mapPos, reload }) {
    if (currentDoc?.rel !== rel) { handLayout = null; inheritedTranslate = null; splitDriver = 'pdf'; }
    if (pos?.tp?.mark && pos.tp.mode !== 'src') setSplitDriver('tp');
    currentDoc = artifact;
    if (!reload) currentItemId = item?.id ?? null;
    const { name, authoritativeVer: ver, authoritativeMeta: meta, kind } = artifact;
    selectFile(rel);
    renderPreviewContent();
    translate?.setDocument(kind === 'error' ? null : artifact, { autoActivate: false });
    if (!reload) openFiles.setCurrent?.(item ?? null);
    if (currentItemId && (ver || meta)) openFiles.setLoadedMetadata?.(currentItemId, { ver, meta });
    if (kind === 'error') {
      readingSync?.closeDocument?.(true);
      return;
    }
    const restoration = typeof readingSync?.loadDocument === 'function'
      ? readingSync.loadDocument(rel, { name, id: currentItemId, ver: ver || '', meta: meta || '', pos, mapPos, reload })
      : pos?.tp && applyFallbackTranslateState(pos.tp);
    renderProgress();
    syncStatPolling();
    onDocumentLoaded?.(artifact);
    return restoration;
  }

  function sameOpenDocument(relPath) {
    return currentDoc?.rel === relPath && currentDoc.kind !== 'error' && Boolean(currentItemId);
  }

  /** Open a replacement, or re-register the current document without reloading it. */
  async function openAndReloadDocument(rel, name, opts) {
    if (disposed || typeof rel !== 'string' || !rel) return null;
    const displayName = typeof name === 'string' && name ? name : rel.split('/').at(-1) || rel;
    const redirected = openInterceptor?.(rel, displayName, opts ?? {});
    if (redirected) return redirected === true ? null : redirected;
    const same = sameOpenDocument(rel) && !opts?.pos && !opts?.mapPos;
    if (same && !openFiles.state?.remoteClosed?.has?.(currentItemId)) {
      if (statLoading?.rel !== rel) reloader.cancel?.();
      return null;
    }
    return loadIntoPane(rel, displayName, { pos: opts?.pos, mapPos: opts?.mapPos, cloud: opts?.cloud, pointerOnly: same });
  }

  /** Close the document on screen (legacy closeFile); `keepPointer` keeps the server's last-opened pointer. */
  function closeDocument({ keepPointer = false } = {}) {
    if (disposed) return;
    reloader.cancel?.();
    statLoading = null;
    pane.setLoading(false);
    readingSync?.closeDocument?.(keepPointer);
    currentDoc = null;
    currentItemId = null;
    handLayout = null;
    inheritedTranslate = null;
    openFiles.setCurrent?.(null);
    selectFile(null);
    translate?.setDocument(null, { autoActivate: false });
    renderPreviewContent();
    renderProgress();
  }

  /** Close an open-list entry (legacy pvCloseItem); closing the current entry also closes the document. */
  async function closeOpenItem(item) {
    if (disposed || !item?.id) return null;
    if (item.remoteClosed && currentItemId === item.id) {
      closeDocument();
      return null;
    }
    const shown = currentDoc;
    const result = await openFiles.close(item.id, item.rev ?? undefined);
    if (disposed) return result;
    if (result.ok && currentDoc === shown && currentItemId === item.id) closeDocument();
    if (result.reason === 'stale') notify?.(copy.closeStale);
    else if (!result.ok) notify?.(copy.closeFailed);
    return result;
  }

  async function reloadPreview() {
    const active = currentDoc;
    if (disposed || !active?.rel || reloading) return null;
    if (active.kind === 'error') return openAndReloadDocument(active.rel, active.name);
    const anchor = pane.captureAnchor();
    const tp = translate ? { on: translate.on, mode: translate.mode, mark: translate.captureAnchor() } : null;
    const captured = readingSync?.snapshot?.() ?? null;
    const pos = tp ? { ...(captured ?? { v: 1, view: tp.on && tp.mode !== 'src' ? 'tp' : null }), tp } : captured;
    let restoring, originalPlaced;
    reloading = loadIntoPane(active.rel, active.name, { pos, reload: true, restore(restoration) {
      restoring = restoration;
      originalPlaced = pane.restoreAnchor(anchor);
    } });
    let outcome;
    try { outcome = await reloading; } finally { reloading = null; }
    if (outcome.status === 'committed') {
      const restored = await restoring;
      if (!disposed && currentDoc === outcome.value) {
        const placed = tp?.mark ? (restored?.placed ?? restored?.back) : (originalPlaced || !anchor);
        notify?.(placed ? copy.reloaded : copy.reloadedUnplaced);
      }
    }
    return outcome;
  }

  const filesListCollections = new Map();
  const fileRowSlots = new WeakMap();

  function createFileRow() {
    const li = makeNode(doc, 'li', 'ws-file-row');
    li.setAttribute('role', 'option');
    const rowBtn = makeNode(doc, 'button', 'ws-btn ctl-sm ws-list-item');
    rowBtn.setAttribute('type', 'button');
    const icon = makeNode(doc, 'span', 'ws-file-icon', '');
    icon.setAttribute('aria-hidden', 'true');
    const nameSpan = makeNode(doc, 'span', 'ws-file-name', '');
    rowBtn.append(icon, nameSpan);
    li.appendChild(rowBtn);
    const s = { rowBtn, icon, nameSpan, subEl: null, dlEl: null, entry: null };
    const onSelect = () => {
      const e = s.entry;
      if (!e) return;
      if (e.isDir) { void browser.loadDir(e.itemRel); return; }
      const cloud = e.item.cloud === true;
      void openAndReloadDocument(e.itemRel, e.item.name, cloud ? { cloud } : undefined).then(() => {
        if (cloud && !disposed) return browser.recheckCloud?.(e.baseRel, e.item.name);
      });
    };
    rowBtn.addEventListener('click', onSelect);
    s.cleanup = () => { rowBtn.removeEventListener('click', onSelect); if (s.dlEl) s.dlEl.removeEventListener('click', s.onDl); };
    fileRowSlots.set(li, s);
    return li;
  }

  function patchFileRow(li, entry) {
    const s = fileRowSlots.get(li);
    const { item, isDir, parent, itemRel, sort } = entry;
    const cloud = !isDir && item.cloud === true;
    const selected = !isDir && itemRel === selectedPath;
    li.classList.toggle('up', parent);
    li.classList.toggle('sel', selected);
    li.setAttribute('aria-selected', String(selected));
    s.rowBtn.setAttribute('data-rel', itemRel);
    s.rowBtn.setAttribute('data-kind', isDir ? 'dir' : 'file');
    if (parent) s.rowBtn.setAttribute('aria-label', copy.parent); else s.rowBtn.removeAttribute?.('aria-label');
    s.icon.textContent = isDir ? '📁' : cloud ? '☁️' : '📄';
    s.nameSpan.textContent = item.name;
    s.nameSpan.setAttribute('title', item.name);
    s.subEl?.remove(); s.subEl = null;
    const ts = item.mtime ?? (item.mtime_ns / 1e9);
    const date = new Date(ts * 1000);
    if (sort === 'mtime' && Number.isFinite(ts) && ts > 0 && Number.isFinite(date.getTime())) {
      s.subEl = makeNode(doc, 'time', 'ws-menu-sub ws-file-time', formatRelativeTime(ts));
      s.subEl.setAttribute('datetime', date.toISOString());
      s.subEl.setAttribute('title', date.toLocaleString());
      timeLabels.push([s.subEl, ts]);
      s.rowBtn.appendChild(s.subEl);
    } else if (!isDir && Number.isFinite(item.size)) {
      s.subEl = makeNode(doc, 'span', 'ws-menu-sub', `${item.size} B`);
      s.rowBtn.appendChild(s.subEl);
    }
    if (!isDir) {
      if (!s.dlEl) {
        s.dlEl = makeNode(doc, 'a', 'ws-file-download', '⤓');
        s.dlEl.setAttribute('download', '');
        s.dlEl.setAttribute('title', copy.download);
        s.onDl = (ev) => ev.stopPropagation?.();
        s.dlEl.addEventListener('click', s.onDl);
        li.appendChild(s.dlEl);
      }
      s.dlEl.setAttribute('href', fileDownloadUrl(itemRel));
      s.dlEl.setAttribute('aria-label', copy.downloadName(item.name));
    } else if (s.dlEl) { s.dlEl.removeEventListener('click', s.onDl); s.dlEl.remove(); s.dlEl = null; }
    s.entry = entry;
  }

  function renderKeyedList(target, collections, slots, entries, spec) {
    if (typeof target.insertBefore === 'function' && typeof target.contains === 'function') {
      collections.set(target, reconcileKeyed(target, entries, { ...spec, remove: (n) => slots.get(n)?.cleanup?.() }));
      return;
    }
    for (const c of [...(target.children ?? [])]) slots.get(c)?.cleanup?.();
    clearNode(target);
    for (const e of entries) { const node = spec.create(e); spec.patch(node, e); target.appendChild(node); }
  }

  function renderFiles(state = browser.state) {
    if (disposed) return;
    const current = state ?? browser.state ?? {};
    const rel = current.relPath ?? '';
    const changedDirectory = current.relPath != null && current.relPath !== renderedDirectory;
    const prevScroll = changedDirectory ? 0 : filesList.scrollTop;
    if (changedDirectory) renderedDirectory = current.relPath;
    if (current.sort && currentSort !== current.sort) syncSortButton(current.sort);
    filesStatus.textContent = current.loading ? copy.loading : current.error ? String(current.error) : copy.items((current.items ?? []).length);
    filesStatus.classList?.toggle?.('is-alert', Boolean(current.error));
    filesStatus.hidden = !current.error;
    upBtn.disabled = !rel;
    if (!changedDirectory && renderedItems === current.items) return;
    renderedItems = current.items;
    flushBucket(filesRenderDisposers);
    renderBreadcrumb(rel);
    timeLabels = [];
    const parentRel = rel.split('/').slice(0, -1).join('/');
    const items = current.items ?? [];
    const rows = rel && !items.some((item) => item.name === '..') ? [{ name: '..', dir: true }, ...items] : items;
    const entries = rows.map((item) => {
      const isDir = item.dir === true;
      const parent = isDir && item.name === '..';
      const itemRel = parent ? parentRel : joinRelPath(rel, item.name);
      return { key: `${isDir ? 'd' : 'f'}:${itemRel}`, item, isDir, parent, itemRel, sort: current.sort, baseRel: rel };
    });
    renderKeyedList(filesList, filesListCollections, fileRowSlots, entries, { key: (e) => e.key, create: createFileRow, patch: patchFileRow });
    if (Number.isFinite(prevScroll)) filesList.scrollTop = prevScroll;
    if (changedDirectory && !current.loading && !current.error) for (const fn of directoryListeners) fn(current);
  }

  function selectFile(rel) {
    selectedPath = rel;
    for (const row of filesList.children) {
      const button = row.firstChild;
      const selected = button?.getAttribute('data-kind') === 'file' && button.getAttribute('data-rel') === rel;
      row.classList.toggle('sel', selected);
      row.setAttribute('aria-selected', String(selected));
    }
  }

  const openRowHandlers = new WeakMap();

  function createOpenRow(isMenu) {
    const row = makeNode(doc, 'div', 'ws-open-row');
    row.setAttribute('role', 'menuitem');
    const selectBtn = makeButton(doc, undefined, 'select-open-file', 'ws-menu-item');
    const nameEl = makeNode(doc, 'span', 'ws-open-name', '');
    const tagEl = makeNode(doc, 'span', 'ws-menu-sub pv-tag', '');
    const dirEl = makeNode(doc, 'span', 'ws-menu-sub', '');
    selectBtn.append(nameEl, dirEl);
    const closeBtn = makeButton(doc, copy.close, 'close-open-file');
    row.append(selectBtn, closeBtn);
    const slot = { isMenu, selectBtn, nameEl, tagEl, dirEl, closeBtn, entry: null };
    const onSel = () => { if (slot.entry) onOpenRowAction('select-open-file', slot.entry); };
    const onCls = () => { if (slot.entry) onOpenRowAction('close-open-file', slot.entry); };
    selectBtn.addEventListener('click', onSel);
    closeBtn.addEventListener('click', onCls);
    slot.cleanup = () => { selectBtn.removeEventListener('click', onSel); closeBtn.removeEventListener('click', onCls); };
    openRowHandlers.set(row, slot);
    return row;
  }

  function patchOpenRow(row, entry) {
    const s = openRowHandlers.get(row);
    if (!s) return;
    const { item, isActive, isStale } = entry;
    s.entry = entry;
    row.setAttribute('data-file-id', item.id);
    for (const [cls, flag] of [['is-active', isActive], ['is-alert', isStale], ['active', isActive], ['stale', isStale]]) row.classList?.toggle?.(cls, flag);
    s.nameEl.textContent = s.isMenu ? item.name : (item.label || item.name);
    if (item.tag) {
      s.tagEl.textContent = item.tag;
      if (s.tagEl.parentNode !== s.selectBtn) (s.selectBtn.insertBefore ? s.selectBtn.insertBefore(s.tagEl, s.dirEl) : s.selectBtn.appendChild(s.tagEl));
    } else if (s.tagEl.parentNode === s.selectBtn) s.tagEl.remove();
    s.dirEl.textContent = item.shortDir || pvShortDir(item.fullPath || item.rel || item.name);
    s.selectBtn.setAttribute('title', [item.fullPath, item.tag, item.staleTitle].filter(Boolean).join(' · '));
    if (isActive) s.selectBtn.setAttribute('aria-current', 'true'); else s.selectBtn.removeAttribute?.('aria-current');
    s.closeBtn.setAttribute('aria-label', copy.closeName(item.label || item.name));
    s.closeBtn.disabled = item.closing === true;
  }

  function onOpenRowAction(action, { item, isActive }) {
    if (action === 'select-open-file') {
      openFiles.menu?.closeMenu?.();
      const targetRel = item.fullPath || item.rel || item.id;
      if (isActive && !item.remoteClosed && sameOpenDocument(targetRel)) return;
      void openAndReloadDocument(targetRel, item.name);
    } else if (action === 'close-open-file') {
      void closeOpenItem(item);
    }
  }

  function renderOpenStrip(state = openFiles.state) {
    if (disposed) return;
    const current = state ?? openFiles.state ?? {};
    const entries = (current.items ?? []).map((item) => ({
      id: item.id, item, isActive: item.active === true,
      isStale: item.alert === true || Boolean(current.staleIds?.has?.(item.id)),
    }));
    for (const target of [openStripContainer, openMenuContainer].filter(Boolean)) {
      const isMenu = target === openMenuContainer;
      renderKeyedList(target, openStripCollections, openRowHandlers, entries, {
        key: (e) => e.id, create: () => createOpenRow(isMenu), patch: patchOpenRow,
      });
    }
    syncFileTrigger(current);
    renderReloadState();
  }

  function syncFileTrigger(openState = openFiles.state) {
    const active = currentDoc;
    const list = openState?.items ?? [];
    const openCount = list.length;
    const anyStale = Boolean(
      (openState?.staleIds && openState.staleIds.size > 0)
      || list.some((item) => item.alert === true),
    );
    const activeName = active?.name ? String(active.name) : '';
    const empty = !activeName && openCount === 0;
    previewTitle.textContent = activeName;
    openCountBadge.textContent = openCount > 0 ? String(openCount) : '';
    openCountBadge.hidden = openCount === 0;
    openCaret.hidden = empty;
    fileTriggerBtn.classList?.toggle?.('pv-empty', empty);
    fileTriggerBtn.classList?.toggle?.('is-active', Boolean(activeName));
    fileTriggerBtn.classList?.toggle?.('is-alert', anyStale);
    const titleParts = [active?.rel || activeName || copy.openFilesLabel, anyStale ? copy.reloadStale : ''].filter(Boolean);
    fileTriggerBtn.setAttribute('title', titleParts.join(' · '));
    fileTriggerBtn.setAttribute('aria-label', `${titleParts[0]}（${openCount} 个文件）`);
    closeFileBtn.hidden = !active;
  }

  function translationShown() {
    return translate?.on && translate.active && translate.mode !== 'src';
  }

  function renderTranslateControls() {
    const shown = translationShown();
    const both = Boolean(shown && translate.mode === 'both');
    const zh = Boolean(shown && !both);
    translateHost.hidden = !shown;
    if (!both) splitDrag?.cancel?.();
    translateSplit.hidden = !both;
    previewOriginal.hidden = zh;
    previewRoot.classList.toggle('is-zh', zh);
    previewRoot.classList.toggle('is-both', both);
    previewHeader.classList?.toggle?.('is-zh', zh);
    previewHeader.classList?.toggle?.('is-both', both);
    translateBtn.hidden = !translate?.canTranslate() || (Boolean(translate.on) && bothAllowed);
    translateBtn.classList.toggle('is-active', Boolean(shown));
    translateBtn.setAttribute('aria-pressed', String(Boolean(shown)));
    translateLayout.hidden = !translate?.on || !bothAllowed;
    refreshTranslateBtn.hidden = !shown;
    for (const [mode, btn] of layoutButtons) {
      const selected = Boolean(translate?.on && translate.mode === mode);
      btn.classList.toggle('on', selected);
      btn.classList.toggle('is-active', selected);
      btn.setAttribute('aria-pressed', String(selected));
    }
    const allowed = pane.allowedModes();
    mdSourceBtn.hidden = zh || !allowed.includes('source') || !allowed.includes('rendered');
    const sourcePressed = !mdSourceBtn.hidden && pane.mode === 'source';
    mdSourceBtn.classList?.toggle?.('is-active', sourcePressed);
    mdSourceBtn.setAttribute('aria-pressed', String(sourcePressed));
    const prog = translate?.progress?.();
    const progText = translate?.on && prog?.total ? `译 ${prog.done}/${prog.total}` : '';
    translateProg.textContent = progText;
    translateProg.hidden = !progText;
    const artifact = currentDoc;
    const originalZoom = pane.pdfView || (artifact?.kind === 'text' && pane.mode !== 'frame');
    zoomOutBtn.hidden = zoomInBtn.hidden = zoomLabel.hidden = !shown && !originalZoom;
    if (shown) zoomLabel.textContent = `${translate.fontSize}px`;
    else if (originalZoom) zoomLabel.textContent = `${Math.round((pane.pdfView?.zoom ?? pane.textZoom) * 100)}%`;
    if (both) queueSplitSync();
  }

  function resolveTranslateMode(storedMode = 'zh', { ignoreHand = false } = {}) {
    return resolvePreviewTranslateMode(preferredTranslateMode, {
      storedMode,
      bothAllowed,
      handLayout: ignoreHand ? null : handLayout,
    });
  }

  function shouldSkipTranslateRestore() {
    return preferredTranslateMode === 'src' && handLayout === null;
  }

  function applyFallbackTranslateState(tp) {
    if (!translate || !tp) return null;
    if (!tp.on) return translate.applyState(tp);
    const storedMode = tp.mode || 'zh';
    const mode = resolveTranslateMode(storedMode);
    if (shouldSkipTranslateRestore() && mode === 'src' && !translate.on) {
      inheritedTranslate = { on: true, mode: storedMode };
      return null;
    }
    inheritedTranslate = null;
    return translate.applyState({ ...tp, mode, mark: mode === 'src' ? null : tp.mark });
  }

  function setInheritedTranslate(on, mode = 'zh') {
    inheritedTranslate = on ? { on: true, mode: mode || 'zh' } : null;
  }

  function syncBothAllowed() {
    const width = previewRoot.clientWidth;
    const pdf = currentDoc?.kind === 'pdf';
    // Hidden panes have no layout box; retain the last meaningful width.
    if (width || !pdf) bothAllowed = pdf && width >= BOTH_MIN_WIDTH;
    translate?.allowBoth?.(bothAllowed);
    return Boolean(width || !pdf);
  }

  function setPreviewTranslateMode(nextMode) {
    const next = normalizePreviewMode(nextMode);
    if (next === preferredTranslateMode) {
      updateTranslateWidth();
      return;
    }
    preferredTranslateMode = next;
    handLayout = null;
    if (!translate) { renderTranslateControls(); return; }
    syncBothAllowed();
    const pdf = pane.pdfView;
    if (translate.on) {
      const before = translate.mode;
      const target = resolvePreviewTranslateMode(preferredTranslateMode, {
        storedMode: before,
        bothAllowed,
        handLayout: null,
      });
      if (target !== before) {
        const position = before === 'src' ? pdf?.pageAtAnchor(renderedPane) : translate.pdfPosition?.();
        translate.setMode(target);
        if (position && target === 'src') pdf?.scrollToAnchor(position, renderedPane);
        else if (position && before === 'src') {
          if (target === 'both') followPdf();
          else translate.placePage?.(position);
        }
      }
      renderTranslateControls();
      return;
    }
    if (inheritedTranslate?.on && preferredTranslateMode !== 'src' && translate.canTranslate?.()) {
      const position = pdf?.pageAtAnchor(renderedPane);
      const target = resolvePreviewTranslateMode(preferredTranslateMode, {
        storedMode: inheritedTranslate.mode,
        bothAllowed,
        handLayout: null,
      });
      inheritedTranslate = null;
      if (target !== 'src') {
        translate.setMode(target);
        if (position) {
          if (target === 'both') followPdf();
          else translate.placePage?.(position);
        }
      }
    }
    renderTranslateControls();
  }

  function updateTranslateWidth() {
    if (!translate) { renderTranslateControls(); return; }
    const hasBox = syncBothAllowed();
    if (translate.on && hasBox) {
      const target = resolvePreviewTranslateMode(preferredTranslateMode, {
        storedMode: translate.mode,
        bothAllowed,
        handLayout,
      });
      if (target !== translate.mode) translate.setMode(target);
    }
    renderTranslateControls();
  }

  function zoomPreview(dir) {
    return translationShown() ? translate.adjustFontSize(dir) : pane.zoomStep(dir);
  }

  function changeTranslateLayout(mode) {
    if (!translate) return;
    const pdf = pane.pdfView;
    const before = translate.mode;
    const wasOn = translate.on;
    const position = before === 'src' || !wasOn ? pdf?.pageAtAnchor(renderedPane) : translate.pdfPosition?.();
    let nextMode = mode;
    if (mode || wasOn) handLayout = mode ?? (before === 'zh' ? 'src' : 'zh');
    else if (preferredTranslateMode === 'src') {
      handLayout = 'zh';
      nextMode = 'zh';
    } else {
      nextMode = resolvePreviewTranslateMode(preferredTranslateMode, {
        storedMode: 'zh',
        bothAllowed,
        handLayout: null,
      });
    }
    if (nextMode) {
      inheritedTranslate = null;
      translate.setMode(nextMode);
    } else {
      inheritedTranslate = null;
      translate.toggle();
    }
    if (position && translate.mode === 'src') pdf?.scrollToAnchor(position, renderedPane);
    else if (position && (before === 'src' || !wasOn)) {
      if (translate.mode === 'both') followPdf();
      else translate.placePage?.(position);
    }
  }

  function followPdf() {
    splitDriver = 'pdf';
    splitHeld = false;
    queueSplitSync();
  }

  function queueSplitSync() {
    if (disposed || !pane?.pdfView || translate?.mode !== 'both' || translateSplit.hidden || splitDrag?.isActive?.() || splitFrame !== null || splitHeld) return;
    const redraw = () => { splitFrame = null; syncSplit(); };
    splitFrame = win?.requestAnimationFrame ? win.requestAnimationFrame(redraw) : setTimeout(redraw, 0);
  }

  function syncSplit() {
    const pdf = pane.pdfView;
    if (disposed || !pdf || translateSplit.hidden || splitDrag?.isActive?.()) return;
    const from = splitDriver === 'tp' ? translate.flow : renderedPane;
    if (translate.syncPdfParagraphs(renderedPane, pdf, from)) return;
    if (splitDriver === 'tp') pdf.scrollToAnchor(translate.pdfPosition(), renderedPane);
    else translate.placePage(pdf.pageAtAnchor(renderedPane));
  }

  function applySplitVisual(value) {
    splitValue = Math.min(75, Math.max(25, value));
    previewBody.style?.setProperty?.('--tp-split', `${splitValue}%`);
    translateSplit.setAttribute('aria-valuenow', String(Math.round(splitValue)));
    translateSplit.setAttribute('aria-valuemin', '25');
    translateSplit.setAttribute('aria-valuemax', '75');
  }

  function finishSplitLayout() {
    pane.pdfView?.relayout(true);
    translate?.relayout();
    splitHeld = false;
    queueSplitSync();
  }

  function setSplit(value, commit = false) {
    applySplitVisual(value);
    if (commit) {
      try { storage?.setItem(SPLIT_KEY, String(splitValue)); } catch { /* storage may be disabled */ }
      finishSplitLayout();
    }
  }

  let bothReversed = false;
  function setBothReversed(reversed) {
    const next = Boolean(reversed);
    if (next !== bothReversed) splitDrag?.cancel?.();
    bothReversed = next;
    previewRoot.classList?.toggle?.('both-reversed', bothReversed);
    previewBody.setAttribute?.('data-both-order', bothReversed ? 'translation-first' : 'original-first');
  }

  const computeRelativeSplit = (event, state) => {
    const dx = (event?.clientX ?? state.startX) - state.startX;
    const dir = state.rev ? -1 : 1;
    return Math.min(75, Math.max(25, state.startPct + dir * (dx / state.bodyWidth) * 100));
  };

  const splitDrag = bindPointerDragSession(translateSplit, {
    window: win,
    shouldStart: () => !disposed && !translateSplit.hidden,
    onStart: (event) => {
      const rect = previewBody.getBoundingClientRect();
      if (!rect?.width) return false;
      return {
        startX: event.clientX,
        startPct: splitValue,
        bodyWidth: rect.width,
        rev: bothReversed,
        moved: false,
        prevProp: previewBody.style?.getPropertyValue?.('--tp-split') ?? '',
        prevNow: translateSplit.getAttribute?.('aria-valuenow') ?? null,
        prevMin: translateSplit.getAttribute?.('aria-valuemin') ?? null,
        prevMax: translateSplit.getAttribute?.('aria-valuemax') ?? null,
      };
    },
    onMove: (event, state) => {
      const next = computeRelativeSplit(event, state);
      if (next !== state.startPct || event.clientX !== state.startX) state.moved = true;
      applySplitVisual(next);
    },
    onCommit: (event, state) => {
      const finalPct = typeof event?.clientX === 'number' ? computeRelativeSplit(event, state) : splitValue;
      const changed = state.moved || finalPct !== state.startPct;
      if (!changed) {
        queueSplitSync();
        return;
      }
      setSplit(finalPct, true);
    },
    onCancel: (state) => {
      splitValue = state.startPct;
      if (state.prevProp) previewBody.style?.setProperty?.('--tp-split', state.prevProp);
      else previewBody.style?.removeProperty?.('--tp-split');
      for (const [attr, prev] of [['aria-valuenow', state.prevNow], ['aria-valuemin', state.prevMin], ['aria-valuemax', state.prevMax]]) {
        if (prev === null) translateSplit.removeAttribute?.(attr);
        else translateSplit.setAttribute?.(attr, prev);
      }
      if (state.moved) finishSplitLayout();
      else queueSplitSync();
    },
  });
  disposers.push(() => splitDrag.dispose());

  on(translateSplit, 'dblclick', () => {
    if (splitDrag.isActive()) return;
    setSplit(50, true);
  });
  on(translateSplit, 'keydown', (event) => {
    if (splitDrag.isActive()) return;
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const step = (event.key === 'ArrowLeft' ? -3 : 3) * (bothReversed ? -1 : 1);
    setSplit(({ Home: 25, End: 75 })[event.key] ?? splitValue + step, true);
  });

  const flowDisposers = [];
  const bridgeObserver = typeof win?.ResizeObserver === 'function' ? new win.ResizeObserver(updateTranslateWidth) : null;
  bridgeObserver?.observe(previewRoot);
  if (!bridgeObserver) on(win, 'resize', updateTranslateWidth);
  let unitResize = null;
  let unitMutation = null;

  function disconnectSplitObserver() {
    unitMutation?.disconnect();
    unitResize?.disconnect();
    unitMutation = unitResize = null;
  }

  function setSplitDriver(driver) {
    if (driver === 'pdf' || driver === 'tp') splitDriver = driver;
  }

  function bindSplitDriver(box, driver) {
    const choose = () => { if (!translateSplit.hidden) setSplitDriver(driver); };
    for (const type of ['wheel', 'touchstart', 'pointerdown', 'keydown', 'focusin']) {
      on(box, type, choose, { passive: true }, flowDisposers);
    }
    on(box, 'scroll', () => {
      if (splitDriver !== driver) return;
      splitHeld = false;
      queueSplitSync();
    }, { passive: true }, flowDisposers);
  }

  // A double click, or two quick taps on a touch screen, which sends no dblclick on every platform.
  function bindSentenceLink(box) {
    let tap = null;
    let tapped = -Infinity;
    const flash = (event) => {
      if (!translate.flashSentence?.(event, renderedPane, pane.pdfView)) return false;
      // The other side may have moved to show its sentence; it stays there until the next scroll.
      splitHeld = true;
      return true;
    };
    on(box, 'dblclick', (event) => {
      if (event.timeStamp - tapped > DOUBLE_TAP_MS * 2) flash(event);
    }, undefined, flowDisposers);
    on(box, 'pointercancel', () => { tap = null; }, { passive: true }, flowDisposers);
    on(box, 'pointerup', (event) => {
      if (event.pointerType !== 'touch' || !event.isPrimary) return;
      const next = { at: event.timeStamp, x: event.clientX, y: event.clientY, doc: currentDoc, mode: translate.mode };
      const second = tap && next.at - tap.at < DOUBLE_TAP_MS && Math.hypot(next.x - tap.x, next.y - tap.y) < DOUBLE_TAP_PX
        && next.doc === tap.doc && next.mode === tap.mode;
      tap = second ? null : next;
      if (second && flash(event)) tapped = next.at;
    }, { passive: true }, flowDisposers);
  }

  /** Attach the host's translation controller and synchronize toolbar and PDF layout. */
  function setTranslateController(controller) {
    splitDrag?.cancel?.();
    unsubscribeTranslate?.();
    disconnectSplitObserver();
    flushBucket(flowDisposers);
    translate = controller ?? null;
    if (translate) {
      unsubscribeTranslate = translate.subscribeState(updateTranslateWidth);
      translate.setDocument(currentDoc, { autoActivate: false });
      bindSplitDriver(renderedPane, 'pdf');
      bindSplitDriver(translate.flow, 'tp');
      for (const box of [renderedPane, translate.flow]) bindSentenceLink(box);
      if (bridgeObserver) {
        unitResize = new win.ResizeObserver(queueSplitSync);
        const observeUnits = () => {
          unitResize.disconnect();
          for (const unit of translate.flow.children) unitResize.observe(unit);
          queueSplitSync();
        };
        if (typeof win.MutationObserver === 'function') {
          unitMutation = new win.MutationObserver(observeUnits);
          unitMutation.observe(translate.flow, { childList: true });
        }
        observeUnits();
      }
    }
    updateTranslateWidth();
  }

  function setPreviewMode(nextMode) {
    return !disposed && pane.setMode(nextMode);
  }

  function renderPreviewContent() {
    if (disposed || pane.active === currentDoc) return;
    syncFileTrigger();
    pane.show(currentDoc);
    updateTranslateWidth();
  }

  function renderProgress(readingState = readingSync?.state) {
    if (disposed) return;
    const state = readingState ?? readingSync?.state ?? null;
    const pos = state?.serverPosition?.pos ?? null;
    const at = pos?.at ?? null;
    const errorDetail = String(state?.error || state?.watchError || '').trim();
    const alert = Boolean(errorDetail) || state?.watchStatus === 'closed';
    const reconnecting = !alert && state?.watchStatus === 'reconnecting';
    if (!state?.docKey) {
      progressBadge.textContent = copy.progressNone;
      progressBadge.removeAttribute?.('title');
      progressBadge.classList?.toggle?.('is-active', false);
      progressBadge.classList?.toggle?.('is-alert', false);
      progressBadge.hidden = true;
      return;
    }
    if (alert) {
      progressBadge.textContent = copy.syncError;
      progressBadge.setAttribute('title', errorDetail ? `${copy.syncError}：${errorDetail}` : copy.syncError);
    } else if (reconnecting) {
      progressBadge.textContent = copy.syncReconnecting;
      progressBadge.setAttribute('title', copy.syncReconnecting);
    } else {
      if (at && Number.isFinite(at.page)) progressBadge.textContent = copy.progressPage(at.page);
      else if (at && Number.isSafeInteger(at.b)) progressBadge.textContent = copy.progressBlock(at.b + 1);
      else progressBadge.textContent = state.loading ? copy.syncing : copy.synced;
      progressBadge.removeAttribute?.('title');
    }
    progressBadge.classList?.toggle?.('is-active', state.watchStatus === 'open' && !alert);
    progressBadge.classList?.toggle?.('is-alert', alert);
    progressBadge.hidden = !alert && !reconnecting;
  }

  const reloadDir = (nextSort = currentSort) => {
    void browser.loadDir(browser.state?.relPath ?? '', { sort: nextSort || 'mtime' });
  };
  on(upBtn, 'click', () => {
    const rel = browser.state?.relPath ?? '';
    if (!rel) return;
    const parentRel = rel.split('/').slice(0, -1).join('/');
    void browser.loadDir(parentRel, { sort: currentSort || 'mtime' });
  });
  on(closeFileBtn, 'click', () => {
    const cur = (openFiles.state?.items ?? []).find((item) => item.id === currentItemId);
    if (cur) void closeOpenItem(cur);
    else closeDocument();
  });
  on(sortSelect, 'click', () => {
    const idx = sortOrder.indexOf(currentSort);
    const nextSort = sortOrder[(idx + 1) % sortOrder.length];
    syncSortButton(nextSort);
    reloadDir(nextSort);
  });
  on(refreshBtn, 'click', () => { reloadDir(); syncStatPolling(); });
  on(reloadBtn, 'click', () => { void reloadPreview(); });
  on(zoomOutBtn, 'click', () => zoomPreview(-1));
  on(zoomInBtn, 'click', () => zoomPreview(1));
  on(translateBtn, 'click', () => changeTranslateLayout());
  on(refreshTranslateBtn, 'click', () => { void translate?.refresh(); });
  on(doc, 'visibilitychange', () => { void refreshDir(); syncStatPolling(); });
  const offWatchPoll = openFiles.onStatNeeded?.(() => { syncStatPolling(); });
  if (offWatchPoll) disposers.push(offWatchPoll);
  syncStatPolling();
  directoryTimer = setInterval(refreshDir, DIRECTORY_INTERVAL_MS);
  directoryTimer?.unref?.();
  on(cropBtn, 'click', () => { void pane.toggleCrop(); });

  function render() {
    renderFiles();
    renderOpenStrip();
    renderPreviewContent();
    renderTranslateControls();
    renderProgress();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    lifetime.abort();
    statLoading = null;
    currentDoc = currentItemId = null;
    statObserver.dispose();
    if (directoryTimer !== null) clearInterval(directoryTimer);
    unsubscribeTranslate?.();
    disconnectSplitObserver();
    bridgeObserver?.disconnect();
    if (splitFrame !== null) {
      if (win?.requestAnimationFrame) win.cancelAnimationFrame?.(splitFrame);
      else clearTimeout(splitFrame);
    }
    flushBucket(flowDisposers);
    directoryListeners.clear();
    directoryTimer = null;
    flushBucket(filesRenderDisposers);
    for (const ownership of filesListCollections.values()) ownership.dispose();
    filesListCollections.clear();
    for (const c of [...(filesList.children ?? [])]) fileRowSlots.get(c)?.cleanup?.();
    for (const ownership of openStripCollections.values()) ownership.dispose();
    openStripCollections.clear();
    for (const target of [openStripContainer, openMenuContainer].filter(Boolean)) {
      for (const child of [...(target.children ?? [])]) openRowHandlers.get(child)?.cleanup?.();
    }
    flushBucket(disposers);
    pane.dispose();
    if (adoptedFrame && adoptedFrame.parentNode === previewOriginal) {
      previewContainer.appendChild(adoptedFrame);
      adoptedFrame.hidden = false;
    }
    filesBar.remove?.();
    previewHeader.remove?.();
    filesRoot.remove?.();
    previewRoot.remove?.();
    if (openStripContainer) clearNode(openStripContainer);
    if (openMenuContainer) clearNode(openMenuContainer);
  }

  render();

  return {
    get disposed() { return disposed; },
    get previewMode() { return pane.mode; },
    get previewTranslateMode() { return preferredTranslateMode; },
    get bothAllowed() { return bothAllowed; },
    get activeDocument() { return currentDoc; },
    get pdfView() { return pane.pdfView; },
    get textZoom() { return pane.textZoom; },
    get reloading() { return reloading !== null; },
    get translateController() { return translate; },
    get splitDriver() { return splitDriver; },
    elements: {
      filesRoot, filesBar, upBtn, breadcrumbNav, sortSelect, refreshBtn, filesStatus, filesList, hideFilesBtn,
      previewRoot, previewHeader, showFilesBtn, fileTriggerBtn, closeFileBtn, previewBody, previewTitle,
      mdSourceBtn, translateProg, pageLabel, zoomOutBtn, zoomLabel, zoomInBtn,
      cropBtn, reloadBtn, downloadLink, progressBadge, hidePreviewBtn,
      previewStatus, sourcePre, renderedPane, previewFrame,
      previewOriginal, translateHost, translateSplit, translateBtn, translateLayout, refreshTranslateBtn,
    },
    render,
    renderFiles,
    renderOpenStrip,
    renderPreviewContent,
    renderProgress,
    setPreviewMode,
    openAndReloadDocument,
    closeDocument,
    closeOpenItem,
    refreshDir,
    /** Route opens elsewhere (e.g. the popout window); the interceptor returns true when it handled one. */
    setOpenInterceptor(fn) { openInterceptor = typeof fn === 'function' ? fn : null; },
    reloadPreview,
    checkPreviewUpdate,
    setTranslateController,
    setPreviewTranslateMode,
    resolveTranslateMode,
    shouldSkipTranslateRestore,
    setInheritedTranslate,
    setSplitDriver,
    setBothReversed,
    onDirectoryChange(fn) { directoryListeners.add(fn); return () => directoryListeners.delete(fn); },
    zoomStep: zoomPreview,
    toggleCrop: () => pane.toggleCrop(),
    suspendPreview: () => { splitDrag?.cancel?.(); return pane.suspend(); },
    cancelSplitDrag: () => splitDrag?.cancel?.(),
    resumePreview: () => pane.resume(),
    dispose,
  };
}
