// Preview pane controller: turns a loaded source into a prepared (detached) view, swaps it into the
// live pane on commit, and owns per-document toolbar state (page count, zoom, crop, download).
import { previewFileUrl, previewPatterns } from './source.js';
import { createPdfPageView } from './pdf-pages.js';
import {
  TEXT_ZOOM_100, TEXT_ZOOM_STEPS, applyTextZoom, buildDownloadView, buildErrorView, buildImageView,
  buildMarkdownView, readMarkdownSourcePreference, stepTextZoomIndex, writeMarkdownSourcePreference,
} from './doc-view.js';

export const previewModes = Object.freeze(['source', 'rendered', 'frame']);

const copy = Object.freeze({
  pageCount: (n) => `${n} 页`,
  zoomOut: '缩小',
  zoomIn: '放大',
  textSmaller: '缩小字体',
  textLarger: '放大字体',
  loading: '正在加载…',
  loadingCloud: '正在从 iCloud 下载…',
  noLoader: '未配置文档加载器。',
  noDocument: '文档加载器未返回内容。',
  blankFrame: 'about:blank',
});

function normalizePrepared(result, rel, name) {
  if (typeof result === 'string') {
    return { kind: 'text', rel, name, text: result, markdown: previewPatterns.markdown.test(name), ver: '', meta: '' };
  }
  if (!result || typeof result !== 'object') throw new Error(copy.noDocument);
  if (typeof result.kind === 'string') return { rel, name, text: '', ver: '', meta: '', ...result };
  return {
    kind: 'text', rel, name, text: String(result.text ?? ''), markdown: previewPatterns.markdown.test(name),
    ver: typeof result.ver === 'string' ? result.ver : '', meta: typeof result.meta === 'string' ? result.meta : '',
  };
}

/**
 * Create the preview pane controller over the view's live elements. `prepare()` builds a detached
 * artifact (never touching the live DOM); `show()` swaps it in and disposes the previous one.
 */
export function createPreviewPane({
  document: doc,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  fetch: fetchImpl = globalThis.fetch,
  elements,
  loadFileSource = null,
  markdownDom = null,
  pdfLibrary = null,
  vectorPages = true,
  storage = win?.localStorage ?? null,
  notify = null,
  onOpenLink = null,
  onChange = null,
  onPdfZoom = null,
  onPdfPageReady = null,
} = {}) {
  const { sourcePre, renderedPane, previewFrame, status, pageLabel, zoomOut, zoomLabel, zoomIn, cropBtn, downloadLink } = elements;
  let mounted = null;
  let mdView = null;
  let mode = 'source';
  let textZoomIdx = TEXT_ZOOM_100;
  let stale = false;

  const openLink = (path, name) => onOpenLink?.(path, name);
  const changed = () => onChange?.();

  function once(fns) {
    let done = false;
    return () => {
      if (done) return;
      done = true;
      for (const fn of fns) {
        try { fn(); } catch { /* release is best effort */ }
      }
    };
  }

  async function prepare({ rel, name, signal, transactional = false } = {}) {
    if (typeof loadFileSource !== 'function') throw new Error(copy.noLoader);
    const prepared = normalizePrepared(await loadFileSource(rel, { name, signal, transactional }), rel, name);
    const release = [];
    if (typeof prepared.dispose === 'function') release.push(prepared.dispose);
    const artifact = { ...prepared, node: null, mdView: null, pdfView: null };
    artifact.dispose = once(release);
    try {
      signal?.throwIfAborted();
      if (prepared.kind === 'pdf') {
        artifact.pdfView = createPdfPageView({
          vectorPages: typeof vectorPages === 'function' ? vectorPages() !== false : vectorPages !== false,
          document: doc, window: win, fetch: fetchImpl, pdfLibrary, scrollBox: renderedPane, rel: prepared.rel,
          pdfDoc: prepared.doc, geometry: prepared.geometry, ver: prepared.ver, notify,
          onStale: () => markStale(true),
          onZoomChange: (zoom) => { updateToolbar(); onPdfZoom?.(zoom); },
          onPageReady: (n) => onPdfPageReady?.(n),
          onCropBusy: (busy) => cropBtn?.classList?.toggle?.('is-busy', busy),
        });
        release.unshift(() => artifact.pdfView.dispose());
      } else if (prepared.kind === 'image') {
        artifact.node = await buildImageView(doc, prepared.url);
      } else if (prepared.kind === 'download') {
        artifact.node = buildDownloadView(doc, prepared.url);
      } else if (prepared.kind === 'text' && prepared.markdown && markdownDom && !readMarkdownSourcePreference(storage)) {
        artifact.mdView = buildMarkdownView(doc, markdownDom, prepared.text, prepared.rel, { onOpen: openLink });
      }
      signal?.throwIfAborted();
    } catch (error) {
      artifact.dispose();
      throw error;
    }
    return artifact;
  }

  function zoomMode() {
    if (mounted?.pdfView) return 'pdf';
    if (mounted?.kind === 'text') return 'text';
    return 'none';
  }

  function applyZoom() {
    applyTextZoom({ mdView, sourcePre }, TEXT_ZOOM_STEPS[textZoomIdx]);
  }

  function applyMode() {
    sourcePre.hidden = mode !== 'source';
    renderedPane.hidden = mode !== 'rendered';
    previewFrame.hidden = mode !== 'frame';
  }

  function updateToolbar() {
    const zm = zoomMode();
    for (const node of [zoomOut, zoomLabel, zoomIn]) if (node) node.hidden = zm === 'none';
    zoomOut?.setAttribute('title', zm === 'text' ? copy.textSmaller : copy.zoomOut);
    zoomIn?.setAttribute('title', zm === 'text' ? copy.textLarger : copy.zoomIn);
    zoomOut?.setAttribute('aria-label', zm === 'text' ? copy.textSmaller : copy.zoomOut);
    zoomIn?.setAttribute('aria-label', zm === 'text' ? copy.textLarger : copy.zoomIn);
    if (zoomLabel) {
      if (zm === 'pdf') zoomLabel.textContent = `${Math.round(mounted.pdfView.zoom * 100)}%`;
      else if (zm === 'text') zoomLabel.textContent = `${Math.round(TEXT_ZOOM_STEPS[textZoomIdx] * 100)}%`;
    }
    const pdf = mounted?.pdfView ?? null;
    if (pageLabel) {
      pageLabel.hidden = !pdf;
      pageLabel.textContent = pdf ? copy.pageCount(pdf.numPages) : '';
    }
    if (cropBtn) {
      cropBtn.hidden = !pdf;
      cropBtn.setAttribute('aria-pressed', String(Boolean(pdf?.cropActive)));
      cropBtn.classList?.toggle?.('is-active', Boolean(pdf?.cropActive));
    }
    if (downloadLink) {
      const canDownload = Boolean(mounted && mounted.kind !== 'error');
      downloadLink.hidden = !canDownload;
      if (canDownload) downloadLink.setAttribute('href', `${previewFileUrl(mounted.rel)}&dl=1`);
      else downloadLink.removeAttribute?.('href');
    }
    changed();
  }

  function ensureMdView() {
    if (mdView || !mounted || !markdownDom) return mdView;
    mdView = mounted.mdView ?? buildMarkdownView(doc, markdownDom, mounted.text, mounted.rel, { onOpen: openLink });
    mounted.mdView = mdView;
    return mdView;
  }

  function clearLive() {
    renderedPane.replaceChildren();
    sourcePre.textContent = '';
    mdView = null;
  }

  function show(artifact) {
    if (artifact === mounted) {
      applyMode();
      updateToolbar();
      return;
    }
    const previous = mounted;
    const sameDoc = Boolean(previous && artifact && previous.rel === artifact.rel);
    clearLive();
    if (previous?.kind === 'frame' && artifact?.kind !== 'frame') previewFrame.setAttribute('src', copy.blankFrame);
    previous?.dispose?.();
    mounted = artifact ?? null;
    stale = false;
    if (!sameDoc) textZoomIdx = TEXT_ZOOM_100;
    mode = 'source';
    if (artifact?.kind === 'pdf') {
      mode = 'rendered';
      artifact.pdfView.mount(renderedPane);
    } else if (artifact?.kind === 'image' || artifact?.kind === 'download') {
      mode = 'rendered';
      renderedPane.appendChild(artifact.node);
    } else if (artifact?.kind === 'error') {
      mode = 'rendered';
      renderedPane.appendChild(buildErrorView(doc, artifact.message));
    } else if (artifact?.kind === 'frame') {
      mode = 'frame';
      previewFrame.setAttribute('sandbox', 'allow-scripts');
      previewFrame.setAttribute('referrerpolicy', 'no-referrer');
      previewFrame.setAttribute('data-generation', String(artifact.generation ?? ''));
      previewFrame.setAttribute('src', artifact.url);
    } else if (artifact?.kind === 'text') {
      sourcePre.textContent = artifact.text;
      if (artifact.markdown && markdownDom && !readMarkdownSourcePreference(storage)) {
        renderedPane.appendChild(ensureMdView());
        mode = 'rendered';
      }
    }
    applyZoom();
    applyMode();
    updateToolbar();
  }

  function allowedModes() {
    if (!mounted) return [];
    if (mounted.kind === 'frame') return ['frame'];
    if (mounted.kind === 'text') return mounted.markdown && markdownDom ? ['source', 'rendered'] : ['source'];
    return ['rendered'];
  }

  function setMode(next) {
    if (!previewModes.includes(next) || !allowedModes().includes(next)) return false;
    if (mounted.kind === 'text' && mounted.markdown) {
      writeMarkdownSourcePreference(storage, next === 'source');
      if (next === 'rendered' && !mdView) renderedPane.appendChild(ensureMdView());
    }
    mode = next;
    applyZoom();
    applyMode();
    updateToolbar();
    return true;
  }

  function zoomStep(dir) {
    const zm = zoomMode();
    if (zm === 'pdf') return mounted.pdfView.zoomStep(dir);
    if (zm !== 'text') return false;
    const next = stepTextZoomIndex(textZoomIdx, dir);
    if (next === textZoomIdx) return false;
    textZoomIdx = next;
    applyZoom();
    updateToolbar();
    return true;
  }

  async function toggleCrop() {
    const pdf = mounted?.pdfView;
    if (!pdf) return false;
    const result = await pdf.toggleCrop();
    if (mounted?.pdfView === pdf) updateToolbar();
    return result;
  }

  function markStale(on) {
    stale = Boolean(on);
    changed();
  }

  function setLoading(on, { cloud = false } = {}) {
    if (!status) return;
    status.hidden = !on;
    status.textContent = on ? (cloud ? copy.loadingCloud : copy.loading) : '';
  }

  function captureAnchor() {
    if (!mounted) return null;
    if (mounted.pdfView) return { kind: 'pdf', at: mounted.pdfView.pageAtAnchor() };
    const box = mode === 'source' ? sourcePre : renderedPane;
    return { kind: 'scroll', mode, top: box.scrollTop };
  }

  function restoreAnchor(anchor) {
    if (!anchor || !mounted) return false;
    if (anchor.kind === 'pdf') {
      if (!anchor.at || !mounted.pdfView) return !anchor.at;
      return mounted.pdfView.scrollToAnchor(anchor.at);
    }
    if (anchor.kind === 'scroll' && anchor.mode === mode) {
      (mode === 'source' ? sourcePre : renderedPane).scrollTop = anchor.top;
      return true;
    }
    return false;
  }

  function dispose() {
    if (mounted?.kind === 'frame') previewFrame.setAttribute('src', copy.blankFrame);
    mounted?.dispose?.();
    mounted = null;
    clearLive();
  }

  return {
    get mode() { return mode; },
    get active() { return mounted; },
    get stale() { return stale; },
    get textZoom() { return TEXT_ZOOM_STEPS[textZoomIdx]; },
    get pdfView() { return mounted?.pdfView ?? null; },
    prepare,
    show,
    allowedModes,
    setMode,
    zoomStep,
    toggleCrop,
    markStale,
    setLoading,
    captureAnchor,
    restoreAnchor,
    suspend: () => mounted?.pdfView?.suspend(),
    resume: () => mounted?.pdfView?.resume(),
    dispose,
  };
}
