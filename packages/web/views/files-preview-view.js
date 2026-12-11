import { pvShortDir } from '../preview/open-files.js';
import { createPreviewPane, previewModes } from '../preview/pane.js';
import { fileDownloadUrl } from '../files/actions.js';
import { formatRelativeTime } from '../files/sessions.js';
import { createSvgIcon, sanitizeHtmlMarkup } from '../shared/render.js';

const PREVIEW_STAT_INTERVAL_MS = 4000;
const DIRECTORY_INTERVAL_MS = 5000;
const BOTH_MIN_WIDTH = 720;
const SPLIT_KEY = 'tp:split';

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
  previewMode: '预览模式',
  modeLabels: Object.freeze({ source: '源码', rendered: '渲染', frame: '原页' }),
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

const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = Object.freeze({
  mdSource: Object.freeze(['M5 4.5L1.5 8 5 11.5M11 4.5l3.5 3.5-3.5 3.5M9.5 2.5l-3 11']),
  translate: Object.freeze([
    'M2.5 4h7A1.5 1.5 0 0 1 11 5.5v4A1.5 1.5 0 0 1 9.5 11h-2L4.5 13v-2h-2A1.5 1.5 0 0 1 1 9.5v-4A1.5 1.5 0 0 1 2.5 4z',
    'M5.5 2h7A1.5 1.5 0 0 1 14 3.5v5',
  ]),
  crop: Object.freeze(['M4 1.5v9A1.5 1.5 0 0 0 5.5 12h9M1.5 4h9A1.5 1.5 0 0 1 12 5.5v9']),
});

function makeSvgIcon(doc, paths) {
  return createSvgIcon(doc, paths);
}

function clearNode(node) {
  if (!node) return;
  if (typeof node.replaceChildren === 'function') {
    node.replaceChildren();
    return;
  }
  while (node.firstChild) node.removeChild(node.firstChild);
}

function makeNode(doc, tag, className, text) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function makeButton(doc, label, action, className = 'ws-btn ctl-xs') {
  const btn = makeNode(doc, 'button', className, label);
  btn.setAttribute('type', 'button');
  if (action) btn.setAttribute('data-action', action);
  return btn;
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

export function applyPressedModeButtons(modeButtons, activeMode) {
  for (const [key, btn] of modeButtons.entries()) {
    const pressed = key === activeMode;
    btn.setAttribute('aria-pressed', String(pressed));
    btn.classList?.toggle?.('is-active', pressed);
  }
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
  const openStripRenderDisposers = [];
  let disposed = false;
  let currentDoc = null;
  let currentItemId = null;
  let loadSeq = 0;
  let reloading = null;
  let statTimer = null;
  let directoryTimer = null;
  let statLoading = null;
  let translate = null;
  let unsubscribeTranslate = null;
  let handLayout = null;
  let bothAllowed = false;
  let splitDriver = 'pdf';
  let splitFrame = null;
  let splitDrag = null;
  let splitValue = 50;
  let renderedDirectory = null;
  let renderedItems = null;
  let selectedPath = null;
  let timeLabels = [];
  const directoryListeners = new Set();
  try { splitValue = Number(storage?.getItem(SPLIT_KEY)) || 50; } catch { /* storage may be disabled */ }
  let openInterceptor = null;
  let documentClosed = false;

  // A closed document must not fall back to the reload controller's last committed artifact.
  function shownArtifact() {
    return documentClosed ? null : currentDoc ?? reloader.active ?? null;
  }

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
  const filesBar = makeNode(doc, 'header', 'ws-pane-header ws-files-bar');
  filesBar.setAttribute('id', 'filesbar');
  const upBtn = makeButton(doc, '↑', 'files-up', 'ws-btn ctl-sm ws-icon-btn');
  upBtn.setAttribute('id', 'files-up');
  upBtn.setAttribute('title', copy.up);
  upBtn.setAttribute('aria-label', copy.up);
  upBtn.disabled = true;
  const breadcrumbNav = makeNode(doc, 'nav', 'ws-breadcrumb');
  breadcrumbNav.setAttribute('id', 'crumbs');
  breadcrumbNav.setAttribute('aria-label', copy.breadcrumb);
  const sortOrder = copy.sortOptions.map(([val]) => val);
  const sortLabelFor = (val) => (copy.sortOptions.find(([key]) => key === val) || copy.sortOptions[0])[1];
  let currentSort = sortOrder.includes(browser.state?.sort) ? browser.state.sort : 'mtime';
  const sortSelect = makeButton(doc, sortLabelFor(currentSort), 'files-sort', 'ws-btn ctl-sm ws-sort-btn');
  sortSelect.setAttribute('id', 'files-sort-btn');
  sortSelect.setAttribute('aria-label', copy.sort);
  sortSelect.setAttribute('title', copy.sort);
  sortSelect.setAttribute('data-role', 'files-sort');
  sortSelect.setAttribute('data-sort', currentSort);
  function syncSortButton(nextSort) {
    const valid = sortOrder.includes(nextSort) ? nextSort : 'mtime';
    currentSort = valid;
    sortSelect.textContent = sortLabelFor(valid);
    sortSelect.setAttribute('data-sort', valid);
    sortSelect.value = valid;
  }
  syncSortButton(currentSort);
  const refreshBtn = makeButton(doc, copy.refresh, 'files-refresh');
  const filesStatus = makeNode(doc, 'div', 'ws-pane-meta ws-files-status');
  filesStatus.setAttribute('role', 'status');
  filesStatus.setAttribute('aria-live', 'polite');
  filesStatus.hidden = true;
  const filesList = makeNode(doc, 'ul', 'ws-list');
  filesList.setAttribute('id', 'tree');
  filesList.setAttribute('role', 'listbox');
  filesList.setAttribute('aria-label', copy.entries);
  const hideFilesBtn = makeButton(doc, copy.close, 'pop-files-hide', 'ws-btn ctl-sm ws-icon-btn');
  hideFilesBtn.setAttribute('id', 'fileshide');
  hideFilesBtn.setAttribute('title', copy.hideFilesTitle);
  hideFilesBtn.setAttribute('aria-label', copy.hideFilesTitle);
  filesBar.append(upBtn, sortSelect, breadcrumbNav, hideFilesBtn);
  if (filesHeaderContainer) {
    filesHeaderContainer.appendChild(filesBar);
  } else {
    filesRoot.appendChild(filesBar);
  }
  filesRoot.append(filesStatus, filesList);
  (filesTreeContainer ?? filesContainer).appendChild(filesRoot);

  // --- Preview Stage DOM ---
  const previewRoot = makeNode(doc, 'div', 'ws-preview-view');
  const previewHeader = makeNode(doc, 'header', 'ws-pane-header ws-preview-bar');
  previewHeader.setAttribute('id', 'pvbar');
  const showFilesBtn = makeButton(doc, '▤', 'pop-files-show', 'ws-btn ctl-sm ws-icon-btn');
  showFilesBtn.setAttribute('id', 'filesshow');
  showFilesBtn.setAttribute('title', copy.showFilesTitle);
  showFilesBtn.setAttribute('aria-label', copy.showFilesTitle);
  const fileTriggerBtn = makeButton(doc, undefined, 'preview-files', 'ws-btn ctl-sm pv-files-btn pv-empty');
  if (!doc.getElementById?.('pvstrip-trigger')) fileTriggerBtn.setAttribute('id', 'pvstrip-trigger');
  fileTriggerBtn.setAttribute('aria-expanded', 'false');
  fileTriggerBtn.setAttribute('aria-controls', 'pvstrip-menu');
  fileTriggerBtn.setAttribute('aria-label', copy.openFilesLabel);
  fileTriggerBtn.setAttribute('title', copy.openFilesLabel);
  const previewTitle = makeNode(doc, 'span', 'pv-name', copy.noDocument);
  previewTitle.setAttribute('data-role', 'preview-title');
  const openCountBadge = makeNode(doc, 'span', 'pv-count', '');
  openCountBadge.setAttribute('data-role', 'preview-count');
  openCountBadge.hidden = true;
  const openCaret = makeNode(doc, 'span', 'pv-caret', '▾');
  openCaret.setAttribute('aria-hidden', 'true');
  openCaret.hidden = true;
  fileTriggerBtn.append(previewTitle, openCountBadge, openCaret);
  const closeFileBtn = makeButton(doc, copy.close, 'preview-close-file', 'ws-btn ctl-sm ws-icon-btn pv-close-cur');
  closeFileBtn.setAttribute('id', 'pvx');
  closeFileBtn.setAttribute('title', copy.closeFileTitle);
  closeFileBtn.setAttribute('aria-label', copy.closeFileTitle);
  closeFileBtn.hidden = true;
  const headerSpacer = makeNode(doc, 'span', 'grow');
  const translateProg = makeNode(doc, 'span', 'pg pv-prog', '');
  translateProg.setAttribute('id', 'pvprog');
  translateProg.setAttribute('data-role', 'translate-progress');
  translateProg.hidden = true;
  const modeGroup = makeNode(doc, 'div', 'ws-mode-switch');
  modeGroup.setAttribute('role', 'group');
  modeGroup.setAttribute('aria-label', copy.previewMode);
  modeGroup.hidden = true;
  const modeButtons = new Map();
  for (const candidate of previewModes) {
    const btn = makeButton(doc, copy.modeLabels[candidate]);
    btn.setAttribute('data-preview-mode', candidate);
    btn.setAttribute('aria-pressed', 'false');
    on(btn, 'click', () => { setPreviewMode(candidate); });
    modeButtons.set(candidate, btn);
    modeGroup.appendChild(btn);
  }
  const mdSourceBtn = makeButton(doc, undefined, 'preview-md-source', 'ws-btn ctl-sm ws-icon-btn');
  mdSourceBtn.setAttribute('id', 'pvsrc');
  mdSourceBtn.setAttribute('title', copy.mdSourceTitle);
  mdSourceBtn.setAttribute('aria-label', copy.mdSourceTitle);
  mdSourceBtn.setAttribute('aria-pressed', 'false');
  mdSourceBtn.appendChild(makeSvgIcon(doc, ICONS.mdSource));
  mdSourceBtn.hidden = true;
  on(mdSourceBtn, 'click', () => {
    setPreviewMode(pane.mode === 'source' ? 'rendered' : 'source');
  });
  const pageLabel = makeNode(doc, 'span', 'pg pv-pages-label');
  pageLabel.setAttribute('id', 'pvpage');
  pageLabel.setAttribute('data-role', 'preview-pages');
  pageLabel.hidden = true;
  const zoomOutBtn = makeButton(doc, copy.zoomOut, 'preview-zoom-out', 'ws-btn ctl-sm ws-icon-btn');
  const zoomLabel = makeNode(doc, 'span', 'pg pv-zoom-label', '100%');
  zoomLabel.setAttribute('data-role', 'preview-zoom');
  const zoomInBtn = makeButton(doc, copy.zoomIn, 'preview-zoom-in', 'ws-btn ctl-sm ws-icon-btn');
  const cropBtn = makeButton(doc, undefined, 'preview-crop', 'ws-btn ctl-sm ws-icon-btn');
  cropBtn.setAttribute('id', 'pvcrop');
  cropBtn.setAttribute('title', copy.cropTitle);
  cropBtn.setAttribute('aria-label', copy.cropTitle);
  cropBtn.appendChild(makeSvgIcon(doc, ICONS.crop));
  const reloadBtn = makeButton(doc, copy.reload, 'preview-reload', 'ws-btn ctl-sm ws-icon-btn');
  reloadBtn.setAttribute('id', 'pvreload');
  reloadBtn.setAttribute('title', copy.reloadTitle);
  const translateBtn = makeButton(doc, undefined, 'preview-translate', 'ws-btn ctl-sm ws-icon-btn pv-tr-btn');
  translateBtn.setAttribute('id', 'pvtr');
  translateBtn.setAttribute('title', copy.translateTitle);
  translateBtn.setAttribute('aria-label', copy.translate);
  translateBtn.appendChild(makeSvgIcon(doc, ICONS.translate));
  const refreshTranslateBtn = makeButton(doc, '↻', 'preview-translate-refresh', 'ws-btn ctl-sm ws-icon-btn');
  refreshTranslateBtn.setAttribute('id', 'pvfresh');
  refreshTranslateBtn.setAttribute('title', copy.translateRefresh);
  refreshTranslateBtn.setAttribute('aria-label', copy.translateRefresh);
  const translateLayout = makeNode(doc, 'div', 'ws-mode-switch');
  translateLayout.setAttribute('id', 'pvlay');
  translateLayout.setAttribute('role', 'group');
  translateLayout.setAttribute('aria-label', copy.translateLayout);
  const layoutButtons = new Map();
  for (const [mode, label] of Object.entries(copy.translateLayouts)) {
    const button = makeButton(doc, label, undefined, 'ws-btn ctl-sm');
    button.setAttribute('data-v', mode);
    on(button, 'click', () => changeTranslateLayout(mode));
    layoutButtons.set(mode, button);
    translateLayout.appendChild(button);
  }
  const downloadLink = makeNode(doc, 'a', 'ws-btn ctl-sm ws-icon-btn pv-download', copy.download);
  downloadLink.setAttribute('id', 'pvdl');
  downloadLink.setAttribute('data-role', 'preview-download');
  downloadLink.setAttribute('title', copy.downloadTitle);
  downloadLink.setAttribute('aria-label', copy.downloadTitle);
  downloadLink.setAttribute('download', '');
  downloadLink.hidden = true;
  const progressBadge = makeNode(doc, 'span', 'ws-status ctl-xs pv-sync-badge', copy.progressNone);
  progressBadge.setAttribute('data-role', 'reading-progress');
  progressBadge.hidden = true;
  const hidePreviewBtn = typeof onHidePreview === 'function'
    ? makeButton(doc, copy.close, 'preview-hide', 'ws-btn ctl-sm ws-icon-btn ws-desktop-only pv-hide-btn')
    : null;
  if (hidePreviewBtn) {
    hidePreviewBtn.setAttribute('id', 'pvhide');
    hidePreviewBtn.setAttribute('title', copy.hidePreviewTitle);
    hidePreviewBtn.setAttribute('aria-label', copy.hidePreviewTitle);
    on(hidePreviewBtn, 'click', () => onHidePreview());
  }
  for (const node of [
    showFilesBtn, fileTriggerBtn, closeFileBtn, headerSpacer,
    translateProg, pageLabel, progressBadge,
    modeGroup, mdSourceBtn, translateBtn, translateLayout,
    cropBtn, zoomOutBtn, zoomLabel, zoomInBtn,
    reloadBtn, refreshTranslateBtn, downloadLink,
    ...(hidePreviewBtn ? [hidePreviewBtn] : []),
  ]) previewHeader.appendChild(node);

  const previewBody = makeNode(doc, 'div', 'ws-preview-body pv-body');
  previewBody.setAttribute('id', 'pvbody');
  const previewOriginal = makeNode(doc, 'div', 'ws-preview-original');
  const translateHost = makeNode(doc, 'div', 'ws-translate-host');
  translateHost.setAttribute('id', 'tp-host');
  translateHost.hidden = true;
  const translateSplit = makeNode(doc, 'div', 'ws-translate-split');
  translateSplit.setAttribute('id', 'tpsplit');
  translateSplit.setAttribute('role', 'separator');
  translateSplit.setAttribute('aria-orientation', 'vertical');
  translateSplit.setAttribute('aria-label', copy.translateLayout);
  translateSplit.tabIndex = 0;
  translateSplit.hidden = true;
  setSplit(splitValue);
  const previewStatus = makeNode(doc, 'div', 'ws-pane-meta pv-status');
  previewStatus.setAttribute('data-role', 'preview-status');
  previewStatus.setAttribute('role', 'status');
  previewStatus.hidden = true;
  const sourcePre = makeNode(doc, 'pre', 'ws-preview-source');
  sourcePre.setAttribute('data-role', 'preview-source');
  const renderedPane = makeNode(doc, 'div', 'ws-preview-rendered');
  renderedPane.setAttribute('data-role', 'preview-rendered');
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

  function checkPreviewUpdate() {
    if (!previewVisible() || typeof openFiles.checkUpdates !== 'function' || typeof browser.statBatch !== 'function') return null;
    const loadingId = () => statLoading?.id ?? openFiles.state?.items?.find((item) =>
      (item.fullPath || item.rel) === statLoading?.rel)?.id ?? null;
    return Promise.resolve(openFiles.checkUpdates(pollStatBatch, { loadingId })).catch(() => null);
  }

  function startStatPolling() {
    if (statTimer !== null || disposed) return;
    statTimer = setInterval(checkPreviewUpdate, PREVIEW_STAT_INTERVAL_MS);
    // Non-browser hosts (tests) must not be kept alive by the poll; browsers return a number.
    statTimer?.unref?.();
  }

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
    reloadBtn.hidden = !shownArtifact();
  }

  async function loadIntoPane(relPath, displayName, { transactional, openResult = null, cloud = false }) {
    const token = `load:${++loadSeq}`;
    let staged = null;
    const pendingStat = { id: currentItemId, rel: relPath };
    statLoading = pendingStat;
    pane.setLoading(true, { cloud });
    let outcome;
    try {
      outcome = await reloader.reload({
        version: token,
        metadata: token,
        async prepare({ generation, signal }) {
          const artifact = await pane.prepare({ rel: relPath, name: displayName, signal, transactional });
          staged = artifact;
          const ver = artifact.ver || openResult?.data?.ver || openResult?.data?.item?.ver || null;
          const meta = artifact.meta || openResult?.data?.meta || openResult?.data?.item?.meta || null;
          return Object.assign(artifact, {
            version: token, metadata: token, generation,
            authoritativeVer: typeof ver === 'string' && ver ? ver : null,
            authoritativeMeta: typeof meta === 'string' && meta ? meta : null,
          });
        },
      });
    } finally {
      if (statLoading === pendingStat) statLoading = null;
      if (token === `load:${loadSeq}`) pane.setLoading(false);
    }
    if (outcome.status !== 'committed') staged?.dispose?.();
    return outcome;
  }

  function commitLoaded(outcome, relPath, { pos = null, mapPos = null, reload = false } = {}) {
    if (currentDoc?.rel !== relPath) { handLayout = null; splitDriver = 'pdf'; }
    if (pos?.tp?.mark && pos.tp.mode !== 'src') setSplitDriver('tp');
    currentDoc = outcome.value;
    selectFile(relPath);
    documentClosed = false;
    const itemId = currentItemId;
    if (itemId && (currentDoc.authoritativeVer || currentDoc.authoritativeMeta)) {
      openFiles.setLoadedMetadata?.(itemId, { ver: currentDoc.authoritativeVer, meta: currentDoc.authoritativeMeta });
    }
    translate?.setDocument(currentDoc, { autoActivate: false });
    renderPreviewContent();
    onDocumentLoaded?.(currentDoc);
    let restoration;
    if (readingSync && typeof readingSync.loadDocument === 'function') {
      const loadPromise = readingSync.loadDocument(relPath, {
        name: currentDoc.name, id: itemId, ver: currentDoc.authoritativeVer || '', meta: currentDoc.authoritativeMeta || '',
        pos, mapPos, reload,
      });
      restoration = Promise.resolve(loadPromise).finally(() => { if (!disposed) renderProgress(); });
    } else if (pos?.tp) restoration = translate?.applyState(pos.tp);
    renderProgress();
    startStatPolling();
    void checkPreviewUpdate();
    return restoration;
  }

  function sameOpenDocument(relPath) {
    return Boolean(currentDoc && currentDoc.rel === relPath && currentDoc.kind !== 'error' && currentItemId);
  }

  /**
   * Open a document in this window (legacy preview()): `opts.pos` places a handed-over position
   * instead of the shared one and `opts.mapPos` rewrites the fetched position. Selecting the file
   * already on screen is not a reload; a remotely closed current file is only re-registered.
   */
  async function openAndReloadDocument(relPath, name, opts = {}) {
    if (disposed || typeof relPath !== 'string' || !relPath) return null;
    const displayName = typeof name === 'string' && name ? name : relPath.split('/').at(-1) || relPath;
    const redirected = openInterceptor?.(relPath, displayName, opts ?? {});
    if (redirected) return redirected === true ? null : redirected;
    const { pos = null, mapPos = null, cloud = false } = opts ?? {};
    if (sameOpenDocument(relPath) && !pos && !mapPos) {
      if (!openFiles.state?.remoteClosed?.has?.(currentItemId)) return null;
      const again = await openFiles.open(relPath, { name: displayName, doc_key: relPath });
      if (!disposed && again?.item?.id && currentDoc?.rel === relPath) {
        currentItemId = again.item.id;
        openFiles.setCurrent?.({ ...again.item, rel: relPath });
      }
      return null;
    }
    if (readingSync?.beginDocument && !(await readingSync.beginDocument(relPath, displayName))) return null;
    if (disposed) return null;
    const pendingStat = { rel: relPath };
    statLoading = pendingStat;
    let openResult;
    try {
      openResult = await openFiles.open(relPath, { name: displayName, doc_key: relPath });
    } finally {
      if (statLoading === pendingStat) statLoading = null;
    }
    if (disposed) return null;
    const item = openResult?.item ?? null;
    currentItemId = item?.id ?? openResult?.data?.last_active_id ?? null;
    if (currentItemId) openFiles.setCurrent?.({ id: currentItemId, rel: relPath, name: displayName, rev: item?.rev ?? null });
    const outcome = await loadIntoPane(relPath, displayName, { transactional: false, openResult, cloud });
    if (disposed) return outcome;
    if (outcome.status === 'committed') {
      commitLoaded(outcome, relPath, { pos, mapPos });
    } else if (outcome.status === 'failed') {
      documentClosed = false;
      currentDoc = {
        kind: 'error', rel: relPath, name: displayName, text: '',
        message: outcome.error?.message || copy.loadFailed, dispose() {},
      };
      translate?.setDocument(null, { autoActivate: false });
      renderPreviewContent();
      readingSync?.failDocument?.();
    }
    return outcome;
  }

  /** Close the document on screen (legacy closeFile); `keepPointer` keeps the server's last-opened pointer. */
  function closeDocument({ keepPointer = false } = {}) {
    if (disposed) return;
    readingSync?.closeDocument?.(keepPointer);
    reloader.cancel?.();
    documentClosed = true;
    currentDoc = null;
    currentItemId = null;
    openFiles.setCurrent?.(null);
    selectFile(null);
    translate?.setDocument(null, { autoActivate: false });
    pane.show(null);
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
    const active = shownArtifact();
    if (disposed || !active?.rel || reloading) return null;
    if (active.kind === 'error') return openAndReloadDocument(active.rel, active.name);
    const anchor = pane.captureAnchor();
    const tp = translate ? { on: translate.on, mode: translate.mode, mark: translate.captureAnchor() } : null;
    const captured = readingSync?.snapshot?.() ?? null;
    const position = tp ? { ...(captured ?? { v: 1, view: tp.on && tp.mode !== 'src' ? 'tp' : null }), tp } : captured;
    reloading = loadIntoPane(active.rel, active.name, { transactional: true });
    let outcome;
    try {
      outcome = await reloading;
    } finally {
      reloading = null;
    }
    if (disposed) return outcome;
    if (outcome.status === 'committed') {
      const restoring = commitLoaded(outcome, active.rel, { pos: position, reload: true });
      const originalPlaced = pane.restoreAnchor(anchor);
      const restored = await restoring;
      if (!disposed && currentDoc === outcome.value) {
        const placed = tp?.mark ? (restored?.placed ?? restored?.back) : (originalPlaced || !anchor);
        notify?.(placed ? copy.reloaded : copy.reloadedUnplaced);
      }
    } else if (outcome.status === 'failed') {
      pane.markStale(true);
      notify?.(copy.reloadFailed(outcome.error?.message || copy.loadFailed));
    }
    return outcome;
  }

  function renderFiles(state = browser.state) {
    if (disposed) return;
    const current = state ?? browser.state ?? {};
    const rel = current.relPath ?? '';
    const changedDirectory = current.relPath != null && current.relPath !== renderedDirectory;
    const prevScroll = changedDirectory ? 0 : filesList.scrollTop;
    if (changedDirectory) renderedDirectory = current.relPath;
    if (current.sort && currentSort !== current.sort) syncSortButton(current.sort);
    filesStatus.textContent = current.loading ? copy.loading
      : current.error ? String(current.error) : copy.items((current.items ?? []).length);
    filesStatus.classList?.toggle?.('is-alert', Boolean(current.error));
    filesStatus.hidden = !current.error;
    upBtn.disabled = !rel;
    if (!changedDirectory && renderedItems === current.items) return;
    renderedItems = current.items;
    flushBucket(filesRenderDisposers);
    renderBreadcrumb(rel);
    clearNode(filesList);
    timeLabels = [];
    const parentRel = rel.split('/').slice(0, -1).join('/');
    const items = current.items ?? [];
    const rows = rel && !items.some((item) => item.name === '..') ? [{ name: '..', dir: true }, ...items] : items;
    for (const item of rows) {
      const li = makeNode(doc, 'li', 'ws-file-row');
      li.setAttribute('role', 'option');
      const isDir = item.dir === true;
      const parent = isDir && item.name === '..';
      const itemRel = parent ? parentRel : joinRelPath(rel, item.name);
      li.classList.toggle('up', parent);
      li.classList.toggle('sel', !isDir && itemRel === selectedPath);
      li.setAttribute('aria-selected', String(!isDir && itemRel === selectedPath));
      const rowBtn = makeNode(doc, 'button', 'ws-btn ctl-sm ws-list-item');
      rowBtn.setAttribute('type', 'button');
      rowBtn.setAttribute('data-rel', itemRel);
      rowBtn.setAttribute('data-kind', isDir ? 'dir' : 'file');
      const nameSpan = makeNode(doc, 'span', 'ws-file-name', item.name);
      nameSpan.setAttribute('title', item.name);
      if (parent) rowBtn.setAttribute('aria-label', copy.parent);
      const metaLabel = !isDir && Number.isFinite(item.size) ? `${item.size} B` : '';
      const cloud = !isDir && item.cloud === true;
      const icon = makeNode(doc, 'span', 'ws-file-icon', isDir ? '📁' : cloud ? '☁️' : '📄');
      icon.setAttribute('aria-hidden', 'true');
      rowBtn.append(icon, nameSpan);
      const ts = item.mtime ?? (item.mtime_ns / 1e9);
      const date = new Date(ts * 1000);
      if (current.sort === 'mtime' && Number.isFinite(ts) && ts > 0 && Number.isFinite(date.getTime())) {
        const label = makeNode(doc, 'time', 'ws-menu-sub ws-file-time', formatRelativeTime(ts));
        label.setAttribute('datetime', date.toISOString());
        label.setAttribute('title', date.toLocaleString());
        timeLabels.push([label, ts]);
        rowBtn.appendChild(label);
      } else if (metaLabel) rowBtn.appendChild(makeNode(doc, 'span', 'ws-menu-sub', metaLabel));
      on(rowBtn, 'click', async () => {
        if (isDir) { await browser.loadDir(itemRel); return; }
        selectFile(itemRel);
        await openAndReloadDocument(itemRel, item.name, cloud ? { cloud } : undefined);
        if (cloud && !disposed) await browser.recheckCloud?.(current.relPath ?? '', item.name);
      }, undefined, filesRenderDisposers);
      li.appendChild(rowBtn);
      if (!isDir) {
        const dl = makeNode(doc, 'a', 'ws-file-download', '⤓');
        dl.setAttribute('href', fileDownloadUrl(itemRel));
        dl.setAttribute('download', '');
        dl.setAttribute('title', copy.download);
        dl.setAttribute('aria-label', copy.downloadName(item.name));
        on(dl, 'click', (ev) => ev.stopPropagation?.(), undefined, filesRenderDisposers);
        li.appendChild(dl);
      }
      filesList.appendChild(li);
    }
    if (Number.isFinite(prevScroll)) filesList.scrollTop = prevScroll;
    if (changedDirectory && !current.loading && !current.error) {
      for (const fn of directoryListeners) fn(current);
    }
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

  function renderOpenStrip(state = openFiles.state) {
    if (disposed) return;
    flushBucket(openStripRenderDisposers);
    const current = state ?? openFiles.state ?? {};
    for (const target of [openStripContainer, openMenuContainer].filter(Boolean)) {
      clearNode(target);
      for (const item of current.items ?? []) {
        const isActive = item.active === true;
        const isStale = item.alert === true || Boolean(current.staleIds?.has?.(item.id));
        const row = makeNode(doc, 'div', 'ws-open-row');
        row.setAttribute('role', 'menuitem');
        row.setAttribute('data-file-id', item.id);
        for (const [cls, flag] of [['is-active', isActive], ['is-alert', isStale], ['active', isActive], ['stale', isStale]]) {
          row.classList?.toggle?.(cls, flag);
        }
        const isMenu = target === openMenuContainer;
        const selectBtn = makeButton(doc, undefined, 'select-open-file', 'ws-menu-item');
        selectBtn.appendChild(makeNode(doc, 'span', 'ws-open-name', isMenu ? item.name : (item.label || item.name)));
        if (item.tag) selectBtn.appendChild(makeNode(doc, 'span', 'ws-menu-sub pv-tag', item.tag));
        selectBtn.appendChild(makeNode(doc, 'span', 'ws-menu-sub', item.shortDir || pvShortDir(item.fullPath || item.rel || item.name)));
        selectBtn.setAttribute('title', [item.fullPath, item.tag, item.staleTitle].filter(Boolean).join(' · '));
        if (isActive) selectBtn.setAttribute('aria-current', 'true');
        on(selectBtn, 'click', () => {
          openFiles.menu?.closeMenu?.();
          const targetRel = item.fullPath || item.rel || item.id;
          if (isActive && !item.remoteClosed && sameOpenDocument(targetRel)) return;
          void openAndReloadDocument(targetRel, item.name);
        }, undefined, openStripRenderDisposers);
        const closeBtn = makeButton(doc, copy.close, 'close-open-file');
        closeBtn.setAttribute('aria-label', copy.closeName(item.label || item.name));
        closeBtn.disabled = item.closing === true;
        on(closeBtn, 'click', () => { void closeOpenItem(item); }, undefined, openStripRenderDisposers);
        row.appendChild(selectBtn);
        row.appendChild(closeBtn);
        target.appendChild(row);
      }
    }
    syncFileTrigger(current);
    renderReloadState();
  }

  function syncFileTrigger(openState = openFiles.state) {
    const active = shownArtifact();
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
    modeGroup.hidden = true;
    const allowed = pane.allowedModes();
    const canToggleMdSource = !zh && allowed.includes('source') && allowed.includes('rendered');
    mdSourceBtn.hidden = !canToggleMdSource;
    mdSourceBtn.classList?.toggle?.('is-active', canToggleMdSource && pane.mode === 'source');
    mdSourceBtn.setAttribute('aria-pressed', String(canToggleMdSource && pane.mode === 'source'));
    const prog = translate?.progress?.();
    const progText = translate?.on && prog?.total ? `译 ${prog.done}/${prog.total}` : '';
    translateProg.textContent = progText;
    translateProg.hidden = !progText;
    const artifact = shownArtifact();
    const originalZoom = pane.pdfView || (artifact?.kind === 'text' && pane.mode !== 'frame');
    zoomOutBtn.hidden = zoomInBtn.hidden = zoomLabel.hidden = !shown && !originalZoom;
    if (shown) zoomLabel.textContent = `${translate.fontSize}px`;
    else if (originalZoom) zoomLabel.textContent = `${Math.round((pane.pdfView?.zoom ?? pane.textZoom) * 100)}%`;
    if (both) queueSplitSync();
  }

  function updateTranslateWidth() {
    if (!translate) { renderTranslateControls(); return; }
    const width = previewRoot.clientWidth;
    const pdf = shownArtifact()?.kind === 'pdf';
    // Hidden panes have no layout box; retain the last meaningful width.
    if (width || !pdf) bothAllowed = pdf && width >= BOTH_MIN_WIDTH;
    translate.allowBoth(bothAllowed);
    if (translate.on && (width || !pdf)) {
      if (!bothAllowed && translate.mode === 'both') translate.setMode('zh');
      else if (bothAllowed && (handLayout === null || handLayout === 'both') && translate.mode === 'zh') translate.setMode('both');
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
    if (mode || wasOn) handLayout = mode ?? (before === 'zh' ? 'src' : 'zh');
    if (mode) translate.setMode(mode);
    else translate.toggle();
    if (position && translate.mode === 'src') pdf?.scrollToAnchor(position, renderedPane);
    else if (position && (before === 'src' || !wasOn)) {
      if (translate.mode === 'both') { splitDriver = 'pdf'; queueSplitSync(); }
      else translate.placePage?.(position);
    }
  }

  function queueSplitSync() {
    if (disposed || !pane?.pdfView || translate?.mode !== 'both' || translateSplit.hidden || splitFrame !== null) return;
    const redraw = () => { splitFrame = null; syncSplit(); };
    splitFrame = win?.requestAnimationFrame ? win.requestAnimationFrame(redraw) : setTimeout(redraw, 0);
  }

  function syncSplit() {
    const pdf = pane.pdfView;
    if (disposed || !pdf || translateSplit.hidden || splitDrag !== null) return;
    const from = splitDriver === 'tp' ? translate.flow : renderedPane;
    if (translate.syncPdfParagraphs(renderedPane, pdf, from)) return;
    if (splitDriver === 'tp') pdf.scrollToAnchor(translate.pdfPosition(), renderedPane);
    else translate.placePage(pdf.pageAtAnchor(renderedPane));
  }

  function setSplit(value, commit = false) {
    splitValue = Math.min(75, Math.max(25, value));
    previewBody.style?.setProperty?.('--tp-split', `${splitValue}%`);
    translateSplit.setAttribute('aria-valuenow', String(Math.round(splitValue)));
    translateSplit.setAttribute('aria-valuemin', '25');
    translateSplit.setAttribute('aria-valuemax', '75');
    if (commit) {
      try { storage?.setItem(SPLIT_KEY, String(splitValue)); } catch { /* storage may be disabled */ }
      pane.pdfView?.relayout(true);
      translate?.relayout();
      queueSplitSync();
    }
  }

  let bothReversed = false;
  function setBothReversed(reversed) {
    bothReversed = Boolean(reversed);
    previewRoot.classList?.toggle?.('both-reversed', bothReversed);
    previewBody.setAttribute?.('data-both-order', bothReversed ? 'translation-first' : 'original-first');
  }

  on(translateSplit, 'pointerdown', (event) => {
    if (event.button !== 0 || translateSplit.hidden) return;
    event.preventDefault();
    splitDrag = event.pointerId;
    translateSplit.classList.add('is-dragging');
    translateSplit.setPointerCapture?.(splitDrag);
  });
  on(translateSplit, 'pointermove', (event) => {
    if (splitDrag === null || splitDrag !== event.pointerId) return;
    const rect = previewBody.getBoundingClientRect();
    if (!rect.width) return;
    const offset = bothReversed ? (rect.right - event.clientX) : (event.clientX - rect.left);
    setSplit(100 * offset / rect.width);
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    on(translateSplit, type, (event) => {
      if (splitDrag === null || event.pointerId !== splitDrag) return;
      splitDrag = null;
      translateSplit.classList.remove('is-dragging');
      setSplit(splitValue, true);
    });
  }
  on(translateSplit, 'dblclick', () => setSplit(50, true));
  on(translateSplit, 'keydown', (event) => {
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
    on(box, 'scroll', () => { if (splitDriver === driver) queueSplitSync(); }, { passive: true }, flowDisposers);
  }

  /** Attach the host's translation controller and synchronize toolbar and PDF layout. */
  function setTranslateController(controller) {
    unsubscribeTranslate?.();
    disconnectSplitObserver();
    flushBucket(flowDisposers);
    translate = controller ?? null;
    if (translate) {
      unsubscribeTranslate = translate.subscribeState(updateTranslateWidth);
      translate.setDocument(shownArtifact(), { autoActivate: false });
      bindSplitDriver(renderedPane, 'pdf');
      bindSplitDriver(translate.flow, 'tp');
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

  function renderModeButtons() {
    const allowed = pane.allowedModes();
    applyPressedModeButtons(modeButtons, pane.mode);
    for (const [key, btn] of modeButtons.entries()) btn.disabled = !allowed.includes(key);
    const canToggleMdSource = !translationShown() && allowed.includes('source') && allowed.includes('rendered');
    mdSourceBtn.hidden = !canToggleMdSource;
    mdSourceBtn.classList?.toggle?.('is-active', canToggleMdSource && pane.mode === 'source');
    mdSourceBtn.setAttribute('aria-pressed', String(canToggleMdSource && pane.mode === 'source'));
  }

  function setPreviewMode(nextMode) {
    const ok = pane.setMode(nextMode);
    renderModeButtons();
    return ok;
  }

  function renderPreviewContent() {
    if (disposed) return;
    const active = shownArtifact();
    syncFileTrigger();
    pane.show(active && typeof active.kind === 'string' ? active : null);
    renderModeButtons();
    renderReloadState();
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
  on(refreshBtn, 'click', () => { reloadDir(); void checkPreviewUpdate(); });
  on(reloadBtn, 'click', () => { void reloadPreview(); });
  on(zoomOutBtn, 'click', () => zoomPreview(-1));
  on(zoomInBtn, 'click', () => zoomPreview(1));
  on(translateBtn, 'click', () => changeTranslateLayout());
  on(refreshTranslateBtn, 'click', () => { void translate?.refresh(); });
  on(doc, 'visibilitychange', () => { void refreshDir(); void checkPreviewUpdate(); });
  const offWatchPoll = openFiles.onStatNeeded?.(() => { void checkPreviewUpdate(); });
  if (offWatchPoll) disposers.push(offWatchPoll);
  startStatPolling();
  directoryTimer = setInterval(refreshDir, DIRECTORY_INTERVAL_MS);
  directoryTimer?.unref?.();
  on(cropBtn, 'click', () => { void pane.toggleCrop(); });

  function render() {
    renderFiles();
    renderOpenStrip();
    renderPreviewContent();
    renderProgress();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    if (statTimer !== null) clearInterval(statTimer);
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
    statTimer = directoryTimer = null;
    flushBucket(filesRenderDisposers);
    flushBucket(openStripRenderDisposers);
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
    get activeDocument() { return currentDoc; },
    get pdfView() { return pane.pdfView; },
    get textZoom() { return pane.textZoom; },
    get reloading() { return reloading !== null; },
    get translateController() { return translate; },
    get splitDriver() { return splitDriver; },
    elements: {
      filesRoot, filesBar, upBtn, breadcrumbNav, sortSelect, refreshBtn, filesStatus, filesList, hideFilesBtn,
      previewRoot, previewHeader, showFilesBtn, fileTriggerBtn, closeFileBtn, previewBody, previewTitle,
      modeGroup, mdSourceBtn, translateProg, pageLabel, zoomOutBtn, zoomLabel, zoomInBtn,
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
    setSplitDriver,
    setBothReversed,
    onDirectoryChange(fn) { directoryListeners.add(fn); return () => directoryListeners.delete(fn); },
    zoomStep: zoomPreview,
    toggleCrop: () => pane.toggleCrop(),
    suspendPreview: () => pane.suspend(),
    resumePreview: () => pane.resume(),
    dispose,
  };
}
