// Preview source loading: classify a path, fetch its bytes, and return a prepared document
// (parsed PDF, isolated-view token URL, image blob URL, or text). Nothing here touches the live DOM.
import { createDocumentRenderer, resolveStaticAssetUrl } from '../shared/render.js';

const PDF_URL = '/static/vendor/dist/pdf.mjs';
const PDF_WORKER_URL = '/static/vendor/dist/pdf.worker.mjs';
const PDF_VIEWER_URL = '/static/vendor/dist/pdf_viewer.mjs';
const VIEW_TIMEOUT_MS = 90000;

const copy = Object.freeze({
  pdfUnreadable: '无法读取 PDF',
  viewUnavailable: '无法打开隔离原页',
  viewSourceUnreadable: '无法读取原页内容',
  changedWhileReading: '文件在读取期间发生变化',
  fileUnreadable: '无法读取文件（可能已被删除或移动）',
  unsupported: '不支持预览此文件',
  libraryUnavailable: 'PDF 组件未加载',
});

/** Extension tables shared with the server (docview OFFICE_EXT, DOCV_KIND, TEXT_EXT). */
export const previewPatterns = Object.freeze({
  pdf: /\.pdf$/i,
  image: /\.(png|jpe?g|gif|svg|webp|bmp|ico|avif)$/i,
  text: /\.(txt|md|markdown|epub|py|js|ts|json|ya?ml|sh|zsh|bash|c|h|cpp|rs|go|java|rb|toml|ini|cfg|conf|css|xml|sql|tex|log|csv)$/i,
  isolated: /\.(x?html?|mhtml?|ipynb)$/i,
  office: /\.(docx?|odt|rtf|pptx?|odp)$/i,
  markdown: /\.(md|markdown|epub)$/i,
});

/** Document query parameter: `path=<rel>` for workspace paths, `abs=<path>` for absolute (terminal link) paths. */
export function documentQuery(rel) {
  const path = String(rel ?? '');
  return `${path.startsWith('/') ? 'abs' : 'path'}=${encodeURIComponent(path)}`;
}

/** `/api/file` URL for a workspace-relative path, or an absolute path opened from a terminal link. */
export function previewFileUrl(rel) {
  return `/api/file?${documentQuery(rel)}`;
}

/** Decide how a path is previewed: pdf, office (converted to PDF), isolated, image, text or download. */
export function classifyPreviewPath(rel, name = String(rel ?? '').split('/').pop() ?? '') {
  const isAbs = String(rel ?? '').startsWith('/');
  if (previewPatterns.pdf.test(name)) return 'pdf';
  if (!isAbs && previewPatterns.office.test(name)) return 'office';
  if (!isAbs && previewPatterns.isolated.test(name)) return 'isolated';
  if (previewPatterns.image.test(name)) return 'image';
  if (previewPatterns.text.test(name) || (isAbs && previewPatterns.isolated.test(name))) return 'text';
  return 'download';
}

function workerOptionsFor(pdfjs) {
  // pdf.js exposes GlobalWorkerOptions as a class with a static workerSrc setter; forward writes to it.
  return {
    get workerSrc() { return pdfjs.GlobalWorkerOptions?.workerSrc ?? ''; },
    set workerSrc(value) { pdfjs.GlobalWorkerOptions.workerSrc = value; },
  };
}

/**
 * Lazy loader for the pinned pdf.js build: pdf.mjs is imported on the first PDF only,
 * pdf_viewer.mjs (TextLayerBuilder) on the first text layer. Documents open through
 * shared/render.js loadPdfDocument (isEvalSupported:false, pinned worker URL).
 */
export function createPdfLibraryLoader({
  importModule = (url) => import(url),
  pdfUrl = resolveStaticAssetUrl(PDF_URL),
  viewerUrl = resolveStaticAssetUrl(PDF_VIEWER_URL),
  workerUrl = resolveStaticAssetUrl(PDF_WORKER_URL),
} = {}) {
  let pdfjsPromise = null;
  let viewerPromise = null;
  let opener = null;

  function loadPdfjs() {
    if (!pdfjsPromise) {
      pdfjsPromise = Promise.resolve().then(() => importModule(pdfUrl)).then((mod) => {
        if (!mod || typeof mod.getDocument !== 'function' || !mod.GlobalWorkerOptions) {
          throw new Error(copy.libraryUnavailable);
        }
        opener = createDocumentRenderer({
          pdfjs: { getDocument: (src) => mod.getDocument(src), GlobalWorkerOptions: workerOptionsFor(mod) },
          workerSrc: workerUrl,
        });
        return mod;
      });
      pdfjsPromise.catch(() => { pdfjsPromise = null; });
    }
    return pdfjsPromise;
  }

  function loadViewer() {
    if (!viewerPromise) {
      viewerPromise = loadPdfjs().then(() => importModule(viewerUrl));
      viewerPromise.catch(() => { viewerPromise = null; });
    }
    return viewerPromise;
  }

  async function openDocument(data) {
    await loadPdfjs();
    return opener.loadPdfDocument(data);
  }

  return { loadPdfjs, loadViewer, openDocument };
}

/**
 * Document source: `load(rel, {name, signal, transactional})` resolves to a prepared document.
 * Transactional loads (reload) also collect every page viewport and refuse download-only files.
 */
export function createDocumentSource({
  fetch: fetchImpl = globalThis.fetch,
  api,
  pdfLibrary = createPdfLibraryLoader(),
  window: win = globalThis.window ?? null,
} = {}) {
  if (typeof fetchImpl !== 'function') throw new TypeError('Expected a fetch implementation.');
  if (!api || typeof api.postJson !== 'function') throw new TypeError('Expected an API client.');
  const urlApi = win?.URL ?? globalThis.URL;

  async function request(url, signal) {
    try {
      return await fetchImpl(url, { credentials: 'same-origin', cache: 'no-store', signal });
    } catch (error) {
      signal?.throwIfAborted();
      throw new Error(copy.fileUnreadable, { cause: error });
    }
  }

  const header = (response, name) => response.headers?.get?.(name) || '';

  async function readPdf(base, url, { signal, transactional }) {
    const response = await request(url, signal);
    if (!response.ok) {
      const detail = await response.text().then((t) => t.trim().slice(0, 150), () => '');
      throw new Error(detail || copy.pdfUnreadable);
    }
    const ver = header(response, 'X-Doc-Ver');
    const meta = header(response, 'X-Doc-Meta');
    const data = new Uint8Array(await response.arrayBuffer());
    signal?.throwIfAborted();
    const task = await pdfLibrary.openDocument(data);
    const dispose = () => { Promise.resolve(task?.destroy?.()).catch(() => {}); };
    signal?.addEventListener('abort', dispose, { once: true });
    try {
      signal?.throwIfAborted();
      const doc = await task.promise;
      let geometry = null;
      if (transactional) {
        geometry = [];
        for (let n = 1; n <= doc.numPages; n++) {
          signal?.throwIfAborted();
          const vp = (await doc.getPage(n)).getViewport({ scale: 1 });
          geometry.push({ width: vp.width, height: vp.height });
        }
      }
      signal?.throwIfAborted();
      return { ...base, kind: 'pdf', doc, geometry, ver, meta, dispose };
    } catch (error) {
      dispose();
      throw error;
    } finally {
      signal?.removeEventListener('abort', dispose);
    }
  }

  async function readIsolated(base, { signal }) {
    const view = await api.postJson('/api/view', { path: base.rel }, { signal, timeoutMs: VIEW_TIMEOUT_MS });
    signal?.throwIfAborted();
    const d = view.ok ? view.data : null;
    if (!d || typeof d.url !== 'string' || !d.url.startsWith('/api/raw/')) {
      const detail = typeof view.data?.detail === 'string' ? view.data.detail : '';
      throw new Error(detail ? `${copy.viewUnavailable} ${detail}` : copy.viewUnavailable);
    }
    const response = await request(d.kind === 'mhtml' ? d.url : previewFileUrl(base.rel), signal);
    if (!response.ok) throw new Error(copy.viewSourceUnreadable);
    const text = await response.text();
    signal?.throwIfAborted();
    const sourceVer = header(response, 'X-Doc-Ver');
    if (sourceVer && d.ver && sourceVer !== d.ver) throw new Error(copy.changedWhileReading);
    return {
      ...base, kind: 'frame', url: d.url, docKind: String(d.kind || ''), text,
      ver: d.ver || sourceVer || '', meta: d.meta || header(response, 'X-Doc-Meta'),
    };
  }

  async function readPlain(base, url, category, { signal }) {
    const response = await request(url, signal);
    if (!response.ok) {
      const detail = response.status === 502 ? await response.text().catch(() => '') : '';
      throw new Error(detail.trim() || copy.fileUnreadable);
    }
    const ver = header(response, 'X-Doc-Ver');
    const meta = header(response, 'X-Doc-Meta');
    if (category === 'image') {
      const blob = await response.blob();
      signal?.throwIfAborted();
      const objectUrl = urlApi.createObjectURL(blob);
      return { ...base, kind: 'image', url: objectUrl, ver, meta, dispose: () => urlApi.revokeObjectURL(objectUrl) };
    }
    const text = await response.text();
    signal?.throwIfAborted();
    return { ...base, kind: 'text', text, markdown: previewPatterns.markdown.test(base.name), ver, meta };
  }

  async function load(rel, { name, signal, transactional = false } = {}) {
    if (typeof rel !== 'string' || !rel) throw new TypeError('Expected a document path.');
    signal?.throwIfAborted();
    const displayName = typeof name === 'string' && name ? name : rel.split('/').pop() || rel;
    const base = { rel, name: displayName, text: '' };
    const category = classifyPreviewPath(rel, displayName);
    const url = previewFileUrl(rel);
    if (category === 'pdf') return readPdf(base, url, { signal, transactional });
    if (category === 'office') return readPdf(base, `${url}&as=pdf`, { signal, transactional });
    if (category === 'isolated') return readIsolated(base, { signal });
    if (category === 'image' || category === 'text') return readPlain(base, url, category, { signal });
    if (transactional) throw new Error(copy.unsupported);
    return { ...base, kind: 'download', url, ver: '', meta: '' };
  }

  return { load };
}
