import { dumpScreen } from '../terminal/input.js';

const defaultLoadedScripts = new Map();

function assertSafeStaticScriptUrl(url) {
  if (typeof url !== 'string' || !url.startsWith('/static/') || url.startsWith('//')) {
    throw new RangeError('Classic vendor script URL must be a same-origin path starting with /static/.');
  }
  if (/[\x00-\x1f\x7f\\]/.test(url)) {
    throw new RangeError('Classic vendor script URL contains disallowed control or backslash characters.');
  }
  let parsed;
  try {
    parsed = new URL(url, 'https://local.invalid');
  } catch {
    throw new RangeError('Invalid classic vendor script URL.');
  }
  if (parsed.origin !== 'https://local.invalid' || !parsed.pathname.startsWith('/static/')) {
    throw new RangeError('Classic vendor script URL escapes /static/ origin or prefix.');
  }
  if (parsed.hash) {
    throw new RangeError('Classic vendor script URL must not contain hash components.');
  }
  // Allow only the server-stamped immutable version query (?v=<digits>) from window.__ASSET_URLS.
  if (parsed.search && !/^\?v=\d+$/.test(parsed.search)) {
    throw new RangeError('Classic vendor script URL must not contain arbitrary query components.');
  }
  const rawPath = parsed.pathname;
  let decodedPath;
  try {
    decodedPath = decodeURIComponent(rawPath);
  } catch {
    throw new RangeError('Classic vendor script URL contains malformed percent encoding.');
  }
  if (/[\x00-\x1f\x7f\\]/.test(decodedPath) ||
      !decodedPath.startsWith('/static/') ||
      rawPath.split('/').some((seg) => seg === '..' || seg === '.') ||
      decodedPath.split('/').some((seg) => seg === '..' || seg === '.')) {
    throw new RangeError('Classic vendor script URL must not contain relative dot, control, or backslash characters.');
  }
  const rest = decodedPath.slice('/static/'.length);
  if (!rest || rest.split('/').some((seg) => seg.length === 0)) {
    throw new RangeError('Classic vendor script URL must reference a concrete asset under /static/.');
  }
  return parsed.pathname + parsed.search;
}

function readDottedProperty(root, dottedPath) {
  if (!root || (typeof root !== 'object' && typeof root !== 'function')) return undefined;
  const parts = dottedPath.split('.');
  let cur = root;
  for (const part of parts) {
    if (!part || part === '__proto__' || part === 'constructor' || part === 'prototype') {
      return undefined;
    }
    if (cur === null || cur === undefined || (typeof cur !== 'object' && typeof cur !== 'function')) {
      return undefined;
    }
    if (!Object.prototype.hasOwnProperty.call(cur, part)) {
      return undefined;
    }
    cur = cur[part];
  }
  return cur;
}

function readNamedGlobal(doc, globalName) {
  if (!globalName) return undefined;
  const hasView = Boolean(doc && doc.defaultView);
  const root = hasView ? doc.defaultView : globalThis;
  return readDottedProperty(root, globalName);
}

/** Resolve a lazy vendor asset URL, preferring the server-stamped window.__ASSET_URLS entry. */
export function resolveStaticAssetUrl(fallbackUrl, win = globalThis.window) {
  const safeFallback = assertSafeStaticScriptUrl(fallbackUrl);
  const name = safeFallback.slice(safeFallback.lastIndexOf('/') + 1);
  const map = win?.__ASSET_URLS;
  const candidate = map && typeof map === 'object' ? map[name] : null;
  if (typeof candidate === 'string') {
    try { return assertSafeStaticScriptUrl(candidate); } catch { /* Ignore invalid override. */ }
  }
  return safeFallback;
}

/** Build a 16x16 stroke-only SVG icon node from path data strings. */
export function createSvgIcon(doc, paths = [], { rect } = {}) {
  const mk = (tag) => (typeof doc.createElementNS === 'function' ? doc.createElementNS(SVG_NS, tag) : doc.createElement(tag));
  const svg = mk('svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('width', '16');
  svg.setAttribute('height', '16');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.5');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  if (rect) {
    const box = mk('rect');
    for (const [name, value] of Object.entries(rect)) box.setAttribute(name, value);
    svg.appendChild(box);
  }
  for (const d of paths) {
    const p = mk('path');
    p.setAttribute('d', d);
    svg.appendChild(p);
  }
  return svg;
}

export function loadClassicScript(url, {
  document: doc = globalThis.document ?? null,
  globalName = null,
  loadedScripts = defaultLoadedScripts,
} = {}) {
  const safeUrl = assertSafeStaticScriptUrl(url);
  if (globalName !== null && (typeof globalName !== 'string' || globalName.length === 0)) {
    throw new TypeError('Expected globalName to be a non-empty string or null.');
  }
  if (!loadedScripts || typeof loadedScripts.get !== 'function' || typeof loadedScripts.set !== 'function') {
    throw new TypeError('Expected loadedScripts to be a Map-like store.');
  }

  const resolveGlobal = () => {
    const value = readNamedGlobal(doc, globalName);
    if (globalName && value === undefined) {
      throw new Error(`Classic script '${safeUrl}' did not expose global '${globalName}'.`);
    }
    return value;
  };

  const existingGlobal = readNamedGlobal(doc, globalName);
  if (existingGlobal !== undefined) {
    return Promise.resolve(existingGlobal);
  }

  if (loadedScripts.has(safeUrl)) {
    return loadedScripts.get(safeUrl).then(resolveGlobal);
  }

  if (!doc || typeof doc.createElement !== 'function') {
    return Promise.reject(new Error('Document is unavailable for classic script loading.'));
  }

  const mountTarget = doc.head ?? doc.body ?? doc.documentElement;
  if (!mountTarget || typeof mountTarget.appendChild !== 'function') {
    return Promise.reject(new Error('Document has no head/body mount point for classic script loading.'));
  }

  let settled = false;
  let failed = false;
  const rawLoadPromise = new Promise((resolve, reject) => {
    const script = doc.createElement('script');
    script.src = safeUrl;
    script.async = true;

    const cleanupScriptNode = () => {
      if (typeof script.remove === 'function') script.remove();
      else script.parentNode?.removeChild?.(script);
    };

    const cleanupListeners = () => {
      if (typeof script.removeEventListener === 'function') {
        script.removeEventListener('load', onLoad);
        script.removeEventListener('error', onError);
      } else {
        script.onload = null;
        script.onerror = null;
      }
    };

    const onLoad = () => {
      if (settled) return;
      settled = true;
      cleanupListeners();
      resolve(undefined);
    };

    const onError = () => {
      if (settled) return;
      settled = true;
      failed = true;
      cleanupListeners();
      loadedScripts.delete(safeUrl);
      cleanupScriptNode();
      reject(new Error(`Failed to load classic script: ${safeUrl}`));
    };

    if (typeof script.addEventListener === 'function') {
      script.addEventListener('load', onLoad, { once: true });
      script.addEventListener('error', onError, { once: true });
    } else {
      script.onload = onLoad;
      script.onerror = onError;
    }

    try {
      mountTarget.appendChild(script);
    } catch (err) {
      if (!settled) {
        settled = true;
        failed = true;
        cleanupListeners();
        loadedScripts.delete(safeUrl);
        cleanupScriptNode();
        reject(err);
      }
    }
  });

  if (!failed) {
    loadedScripts.set(safeUrl, rawLoadPromise);
  }
  return rawLoadPromise.then(resolveGlobal);
}

function isSafeHttpUri(uri) {
  if (typeof uri !== 'string' || uri.trim().length === 0) return false;
  try {
    const parsed = new URL(uri.trim());
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

function unwrapAddonCtor(ctorOrNamespace, expectedKey, paramName) {
  if (ctorOrNamespace === null || ctorOrNamespace === undefined) return null;
  if (typeof ctorOrNamespace === 'function') return ctorOrNamespace;
  if (typeof ctorOrNamespace === 'object' && typeof ctorOrNamespace[expectedKey] === 'function') {
    return ctorOrNamespace[expectedKey];
  }
  throw new TypeError(`Expected ${paramName} to be a constructor function or UMD namespace exposing ${expectedKey}.`);
}

export const TERMINAL_FONT_FAMILY = "'Sarasa Term SC', ui-monospace, SFMono-Regular, Menlo, 'Noto Sans Mono CJK SC', monospace";
export const LOW_DPI_XTERM_FONT_SIZE = 12;
export const LOW_DPI_DPR_THRESHOLD = 1.25;

const GENERIC_FONT_FAMILIES = new Set([
  'serif', 'sans-serif', 'monospace', 'ui-monospace', 'cursive', 'fantasy', 'system-ui',
]);

function normalizeFontFamilyName(raw) {
  if (typeof raw !== 'string') return '';
  let name = raw.trim();
  if ((name.startsWith("'") && name.endsWith("'")) || (name.startsWith('"') && name.endsWith('"'))) {
    name = name.slice(1, -1).trim();
  }
  return name;
}

export function extractPrimaryFontFamily(fontFamily) {
  if (typeof fontFamily !== 'string') return null;
  for (const part of fontFamily.split(',')) {
    const name = normalizeFontFamilyName(part);
    if (!name) continue;
    return GENERIC_FONT_FAMILIES.has(name.toLowerCase()) ? null : name;
  }
  return null;
}

export function resolveXtermFontSize(hostWin, baseFontSize = DEFAULT_XTERM_OPTIONS.fontSize) {
  const dpr = Number(hostWin?.devicePixelRatio);
  if (Number.isFinite(dpr) && dpr > 0 && dpr <= LOW_DPI_DPR_THRESHOLD) {
    return Math.max(baseFontSize, LOW_DPI_XTERM_FONT_SIZE);
  }
  return baseFontSize;
}

export const DEFAULT_XTERM_OPTIONS = Object.freeze({
  fontSize: 11,
  fontFamily: TERMINAL_FONT_FAMILY,
  scrollback: 0,
  cursorBlink: true,
  customGlyphs: true,
  rescaleOverlappingGlyphs: true,
  theme: Object.freeze({ background: '#1e1e1e', foreground: '#ddd' }),
  allowProposedApi: true,
});

export function mountXtermTerminal({
  container,
  TerminalCtor,
  FitAddonCtor = null,
  Unicode11AddonCtor = null,
  WebLinksAddonCtor = null,
  WebglAddonCtor = null,
  onData = null,
  onResize = null,
  onLinkActivate = null,
  onWebglFallback = null,
  customKeyEventHandler = null,
  customWheelEventHandler = null,
  oscHandlers = null,
  options = {},
} = {}) {
  if (!container) {
    throw new TypeError('Expected a terminal mount container.');
  }
  if (typeof TerminalCtor !== 'function') {
    throw new TypeError('Expected TerminalCtor constructor function.');
  }
  const ResolvedFitAddon = unwrapAddonCtor(FitAddonCtor, 'FitAddon', 'FitAddonCtor');
  const ResolvedUnicode11Addon = unwrapAddonCtor(Unicode11AddonCtor, 'Unicode11Addon', 'Unicode11AddonCtor');
  const ResolvedWebLinksAddon = unwrapAddonCtor(WebLinksAddonCtor, 'WebLinksAddon', 'WebLinksAddonCtor');
  const ResolvedWebglAddon = unwrapAddonCtor(WebglAddonCtor, 'WebglAddon', 'WebglAddonCtor');

  const hostWin = container?.ownerDocument?.defaultView ?? globalThis.window ?? null;
  const resolvedFontSize = options?.fontSize === undefined
    ? resolveXtermFontSize(hostWin, DEFAULT_XTERM_OPTIONS.fontSize)
    : options.fontSize;
  const termOptions = {
    ...DEFAULT_XTERM_OPTIONS,
    ...options,
    fontSize: resolvedFontSize,
    theme: { ...DEFAULT_XTERM_OPTIONS.theme, ...(options?.theme && typeof options.theme === 'object' ? options.theme : {}) },
  };
  if (typeof onLinkActivate === 'function' && termOptions.linkHandler === undefined) {
    termOptions.linkHandler = {
      allowNonHttpProtocols: false,
      activate(event, uri) {
        event?.preventDefault?.();
        if (!isSafeHttpUri(uri)) return;
        onLinkActivate(uri.trim(), event);
      },
    };
  }

  const term = new TerminalCtor(termOptions);
  const disposables = [];
  const trackedDisposables = new Set();
  let fitAddon = null;
  let webglAddon = null;
  let webglActive = false;
  let glRenderer = null;
  let softwareRenderer = false;
  let disposed = false;
  let repairWebglCanvasDpr = () => {};

  const trackDisposable = (entry) => {
    if (entry && typeof entry.dispose === 'function' && !trackedDisposables.has(entry)) {
      trackedDisposables.add(entry);
      disposables.push(entry);
    }
  };

  if (ResolvedFitAddon) {
    fitAddon = new ResolvedFitAddon();
    term.loadAddon?.(fitAddon);
    trackDisposable(fitAddon);
  }

  if (ResolvedUnicode11Addon) {
    const unicodeAddon = new ResolvedUnicode11Addon();
    term.loadAddon?.(unicodeAddon);
    trackDisposable(unicodeAddon);
    if (term.unicode && typeof term.unicode === 'object') {
      term.unicode.activeVersion = '11';
    }
  }

  if (ResolvedWebLinksAddon) {
    const linkHandler = (event, uri) => {
      event?.preventDefault?.();
      if (!isSafeHttpUri(uri)) return;
      onLinkActivate?.(uri.trim(), event);
    };
    const webLinksAddon = new ResolvedWebLinksAddon(linkHandler);
    term.loadAddon?.(webLinksAddon);
    trackDisposable(webLinksAddon);
  }

  if (typeof term.open === 'function') {
    term.open(container);
  }

  if (ResolvedWebglAddon) {
    try {
      const candidate = new ResolvedWebglAddon();
      term.loadAddon?.(candidate);
      webglAddon = candidate;
      webglActive = true;
      // Guard against Chromium device-emulation / headless ResizeObserver bug where
      // devicePixelContentBoxSize reports 1× CSS pixels at devicePixelRatio > 1, causing
      // @xterm/addon-webgl to shrink canvas.{width,height} to 1× while gl.viewport stays dpr×.
      const RepairRO = hostWin?.ResizeObserver ?? globalThis.ResizeObserver ?? null;
      const getWebglCanvas = () => container?.querySelector?.('.xterm-screen canvas:not(.xterm-link-layer)') ?? null;
      repairWebglCanvasDpr = () => {
        if (disposed || !webglActive) return;
        const dpr = Number(hostWin?.devicePixelRatio);
        if (!Number.isFinite(dpr) || dpr <= 1.01) return;
        const glCanvas = getWebglCanvas();
        if (!glCanvas) return;
        const cssW = parseFloat(glCanvas.style?.width) || glCanvas.clientWidth || 0;
        const cssH = parseFloat(glCanvas.style?.height) || glCanvas.clientHeight || 0;
        if (!(cssW > 0 && cssH > 0)) return;
        const minW = Math.round(cssW * dpr * 0.85);
        const minH = Math.round(cssH * dpr * 0.85);
        if (glCanvas.width >= minW && glCanvas.height >= minH) return;
        const linkCanvas = container?.querySelector?.('.xterm-screen canvas.xterm-link-layer') ?? null;
        const targetW = linkCanvas && linkCanvas.width >= minW ? linkCanvas.width : Math.round(cssW * dpr);
        const targetH = linkCanvas && linkCanvas.height >= minH ? linkCanvas.height : Math.round(cssH * dpr);
        if (glCanvas.width === targetW && glCanvas.height === targetH) return;
        glCanvas.width = targetW;
        glCanvas.height = targetH;
        if (typeof term.refresh === 'function' && Number.isSafeInteger(term.rows) && term.rows > 0) {
          term.refresh(0, term.rows - 1);
        }
      };
      const initialGlCanvas = getWebglCanvas();
      try {
        const gl = initialGlCanvas?.getContext?.('webgl2') ?? null;
        if (gl && typeof gl.getParameter === 'function') {
          const dbg = typeof gl.getExtension === 'function' ? gl.getExtension('WEBGL_debug_renderer_info') : null;
          const raw = (dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null) ?? gl.getParameter(gl.RENDERER);
          if (typeof raw === 'string' && raw) {
            glRenderer = raw;
            softwareRenderer = /swiftshader|llvmpipe|softpipe|software|mesa offscreen|basic render/i.test(raw);
          }
        }
      } catch {}
      if (typeof RepairRO === 'function' && initialGlCanvas) {
        try {
          const dprObserver = new RepairRO(() => repairWebglCanvasDpr());
          try { dprObserver.observe(initialGlCanvas, { box: 'device-pixel-content-box' }); }
          catch { dprObserver.observe(initialGlCanvas); }
          trackDisposable({ dispose: () => dprObserver.disconnect() });
        } catch {}
      }
      repairWebglCanvasDpr();
      if (typeof candidate.onContextLoss === 'function') {
        const ctxLossDisp = candidate.onContextLoss(() => {
          if (disposed || !webglAddon) return;
          webglActive = false;
          glRenderer = null;
          softwareRenderer = false;
          const active = webglAddon;
          webglAddon = null;
          let fallbackErr = null;
          if (typeof active.dispose === 'function') {
            try {
              active.dispose();
            } catch (err) {
              fallbackErr = err;
            }
          }
          onWebglFallback?.(fallbackErr ?? new Error('WebGL context lost; fell back to Canvas/DOM renderer.'));
        });
        trackDisposable(ctxLossDisp);
      }
    } catch (err) {
      webglAddon = null;
      webglActive = false;
      glRenderer = null;
      softwareRenderer = false;
      onWebglFallback?.(err);
    }
  }

  if (typeof customKeyEventHandler === 'function' && typeof term.attachCustomKeyEventHandler === 'function') {
    term.attachCustomKeyEventHandler(customKeyEventHandler);
  }
  if (typeof customWheelEventHandler === 'function' && typeof term.attachCustomWheelEventHandler === 'function') {
    term.attachCustomWheelEventHandler(customWheelEventHandler);
  }
  if (oscHandlers && typeof term.parser?.registerOscHandler === 'function') {
    for (const [code, handler] of Object.entries(oscHandlers)) {
      const ident = Number(code);
      if (Number.isSafeInteger(ident) && typeof handler === 'function') {
        trackDisposable(term.parser.registerOscHandler(ident, handler));
      }
    }
  }
  if (typeof onData === 'function' && typeof term.onData === 'function') {
    trackDisposable(term.onData(onData));
  }
  if (typeof onResize === 'function' && typeof term.onResize === 'function') {
    trackDisposable(term.onResize(onResize));
  }

  function fit() {
    if (disposed || !fitAddon || typeof fitAddon.fit !== 'function') return null;
    return fitAddon.fit();
  }

  // Re-measure xterm CharSizeService and rebuild the WebGL glyph atlas whenever the
  // self-hosted terminal webfont (initial or lazy unicode-range slice) finishes loading.
  const primaryFontFamily = extractPrimaryFontFamily(termOptions.fontFamily);
  const fontSet = container?.ownerDocument?.fonts ?? null;
  if (fontSet && primaryFontFamily) {
    const primaryLower = primaryFontFamily.toLowerCase();
    let fontRefreshQueued = false;
    const refreshForLoadedFonts = () => {
      fontRefreshQueued = false;
      if (disposed) return;
      try { term._core?._charSizeService?.measure?.(); } catch { /* Best-effort re-measure. */ }
      try { term.clearTextureAtlas?.(); } catch { /* Best-effort atlas reset. */ }
      try { fit(); } catch { /* Best-effort fit after metric change. */ }
      repairWebglCanvasDpr();
      if (typeof term.refresh === 'function' && Number.isSafeInteger(term.rows) && term.rows > 0) {
        try { term.refresh(0, term.rows - 1); } catch { /* Best-effort redraw. */ }
      }
    };
    const scheduleFontRefresh = () => {
      if (disposed || fontRefreshQueued) return;
      fontRefreshQueued = true;
      queueMicrotask(refreshForLoadedFonts);
    };
    const onFontsLoadingDone = (event) => {
      if (disposed) return;
      const faces = event?.fontfaces;
      if (Array.isArray(faces) && faces.length > 0) {
        const matched = faces.some((face) => normalizeFontFamilyName(face?.family).toLowerCase() === primaryLower);
        if (!matched) return;
      }
      scheduleFontRefresh();
    };
    if (typeof fontSet.addEventListener === 'function') {
      fontSet.addEventListener('loadingdone', onFontsLoadingDone);
      trackDisposable({
        dispose: () => {
          try { fontSet.removeEventListener?.('loadingdone', onFontsLoadingDone); } catch {}
        },
      });
    }
    const fontPx = Number.isFinite(Number(termOptions.fontSize)) && Number(termOptions.fontSize) > 0
      ? Number(termOptions.fontSize)
      : DEFAULT_XTERM_OPTIONS.fontSize;
    const coreFontSpecs = [
      [`400 ${fontPx}px "${primaryFontFamily}"`, 'W'],
      [`400 ${fontPx}px "${primaryFontFamily}"`, '中'],
      [`700 ${fontPx}px "${primaryFontFamily}"`, 'W'],
      [`700 ${fontPx}px "${primaryFontFamily}"`, '中'],
    ];
    const alreadyReady = typeof fontSet.check === 'function' && coreFontSpecs.every(([spec, sample]) => {
      try { return Boolean(fontSet.check(spec, sample)); } catch { return false; }
    });
    if (!alreadyReady) {
      if (typeof fontSet.load === 'function') {
        Promise.allSettled(coreFontSpecs.map(([spec, sample]) => fontSet.load(spec, sample)))
          .then((results) => {
            if (disposed) return;
            const anyLoaded = results.some((r) => r.status === 'fulfilled' && Array.isArray(r.value) && r.value.length > 0);
            if (anyLoaded) scheduleFontRefresh();
          })
          .catch(() => {});
      }
      if (fontSet.ready && typeof fontSet.ready.then === 'function') {
        fontSet.ready.then(() => {
          if (!disposed) scheduleFontRefresh();
        }).catch(() => {});
      }
    }
  }

  function proposeDimensions() {
    if (disposed || !fitAddon || typeof fitAddon.proposeDimensions !== 'function') return null;
    try { return fitAddon.proposeDimensions(); } catch { return null; }
  }

  function write(data, callback) {
    if (disposed || typeof term.write !== 'function') return;
    if (callback !== undefined) term.write(data, callback);
    else term.write(data);
  }

  function reset() {
    if (disposed || typeof term.reset !== 'function') return;
    term.reset();
  }

  function focus() {
    if (disposed || typeof term.focus !== 'function') return;
    term.focus();
  }

  function paste(text) {
    if (disposed || typeof term.paste !== 'function') return false;
    term.paste(text);
    return true;
  }

  function dumpText() {
    if (disposed) return '';
    return dumpScreen(term);
  }

  // Read mode suppresses the soft keyboard only: a readonly textarea never raises it on iOS, while
  // physical keys, the key bar and paste still reach the PTY (stdin stays enabled).
  function setReadOnly(flag) {
    if (disposed) return false;
    const next = Boolean(flag);
    let updated = false;
    const textarea = term.textarea ?? container?.querySelector?.('.xterm-helper-textarea') ?? container?.querySelector?.('textarea') ?? null;
    if (textarea) {
      textarea.readOnly = next;
      if (next && typeof textarea.blur === 'function') {
        textarea.blur();
      }
      updated = true;
    }
    return updated;
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    webglActive = false;
    if (webglAddon) {
      const active = webglAddon;
      webglAddon = null;
      try { active.dispose?.(); } catch { /* Ignore teardown error. */ }
    }
    while (disposables.length > 0) {
      const item = disposables.pop();
      try { item.dispose(); } catch { /* Ignore teardown error. */ }
    }
    trackedDisposables.clear();
    try { term.dispose?.(); } catch { /* Ignore teardown error. */ }
  }

  function getRendererInfo() {
    const dpr = Number(hostWin?.devicePixelRatio);
    return {
      renderer: webglActive ? 'webgl2' : 'dom',
      glRenderer,
      softwareRenderer,
      fontFamily: termOptions.fontFamily,
      fontSize: termOptions.fontSize,
      dpr: Number.isFinite(dpr) && dpr > 0 ? dpr : 1,
      customGlyphs: Boolean(termOptions.customGlyphs),
      rescaleOverlappingGlyphs: Boolean(termOptions.rescaleOverlappingGlyphs),
      synchronizedOutputMode: Boolean(term.modes?.synchronizedOutputMode),
    };
  }

  return {
    term,
    get webglActive() { return webglActive; },
    getRendererInfo,
    fit,
    proposeDimensions,
    write,
    reset,
    focus,
    paste,
    dumpText,
    setReadOnly,
    dispose,
  };
}

// --- Structural Allowlist Sanitizers (SVG + HTML/Markdown/KaTeX) ---

const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const XMLNS_NS = 'http://www.w3.org/2000/xmlns/';
const HTML_NS = 'http://www.w3.org/1999/xhtml';
const MATHML_NS = 'http://www.w3.org/1998/Math/MathML';

const SVG_CORE_TAGS = [
  'svg', 'g', 'defs', 'symbol', 'use', 'path', 'rect', 'circle', 'ellipse',
  'line', 'polyline', 'polygon', 'text', 'tspan', 'marker',
  'clippath', 'mask', 'pattern', 'lineargradient', 'radialgradient', 'stop', 'title', 'desc',
];
const SVG_ALLOWED_TAGS = new Set([...SVG_CORE_TAGS, 'textpath', 'style', 'a', 'switch', 'image']);
const SVG_CANONICAL_TAG_CASE = Object.freeze(Object.assign(Object.create(null), {
  textpath: 'textPath', clippath: 'clipPath', lineargradient: 'linearGradient',
  radialgradient: 'radialGradient', fedropshadow: 'feDropShadow',
}));

const SVG_CORE_ATTRS = [
  'id', 'class', 'viewbox', 'width', 'height', 'x', 'y', 'x1', 'y1', 'x2', 'y2',
  'cx', 'cy', 'r', 'rx', 'ry', 'd', 'points', 'fill', 'fill-opacity', 'fill-rule',
  'stroke', 'stroke-width', 'stroke-dasharray', 'stroke-linecap', 'stroke-linejoin',
  'stroke-opacity', 'opacity', 'transform', 'text-anchor', 'dominant-baseline',
  'alignment-baseline', 'font-family', 'font-size', 'font-weight', 'font-style',
  'dx', 'dy', 'marker-start', 'marker-mid', 'marker-end', 'markerwidth', 'markerheight',
  'refx', 'refy', 'orient', 'clip-path', 'mask', 'offset', 'stop-color', 'stop-opacity',
  'gradientunits', 'gradienttransform', 'preserveaspectratio', 'xmlns', 'xmlns:xlink',
  'role', 'aria-roledescription', 'style', 'href', 'xlink:href',
];
const SVG_ALLOWED_ATTRS = new Set([...SVG_CORE_ATTRS, 'letter-spacing', 'aria-label', 'aria-hidden', 'target', 'rel']);
const SVG_CANONICAL_ATTR_CASE = Object.freeze(Object.assign(Object.create(null), {
  viewbox: 'viewBox', markerwidth: 'markerWidth', markerheight: 'markerHeight', markerunits: 'markerUnits',
  refx: 'refX', refy: 'refY', gradientunits: 'gradientUnits', gradienttransform: 'gradientTransform',
  preserveaspectratio: 'preserveAspectRatio', stddeviation: 'stdDeviation',
}));
const SVG_VOID_OR_SELF_CLOSING_OK = new Set([
  'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'use', 'stop', 'image',
]);
const SVG_TEXT_ONLY_TAGS = new Set(['title', 'desc']);
const SVG_URL_FUNC_ATTRS = new Set([
  'clip-path', 'mask', 'filter', 'fill', 'stroke', 'marker-start', 'marker-mid', 'marker-end',
]);

// Separate SVG policies (never unioned globally): standalone markup vs Markdown raw doc SVG vs Mermaid diagram SVG.
const MD_SVG_TAGS = new Set(SVG_CORE_TAGS);
const MD_SVG_ATTRS = new Set([...SVG_CORE_ATTRS, 'clip-rule', 'stroke-dashoffset', 'markerunits']);
export const SVG_POLICY_MARKUP = Object.freeze({ allowedTags: SVG_ALLOWED_TAGS, allowedAttrs: SVG_ALLOWED_ATTRS, allowStyle: true });
export const SVG_POLICY_MD_SVG = Object.freeze({ allowedTags: MD_SVG_TAGS, allowedAttrs: MD_SVG_ATTRS, allowStyle: false });
export const SVG_POLICY_MD_DIAGRAM = Object.freeze({
  allowedTags: new Set([...MD_SVG_TAGS, 'style', 'filter', 'fedropshadow']),
  allowedAttrs: new Set([...MD_SVG_ATTRS, 'filter', 'stddeviation', 'flood-opacity', 'flood-color']),
  allowStyle: true,
});

const HTML_ALLOWED_TAGS = new Set([
  'p', 'br', 'hr', 'div', 'span', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'ul', 'ol', 'li', 'dl', 'dt', 'dd', 'blockquote', 'pre', 'code',
  'em', 'strong', 'b', 'i', 'u', 's', 'del', 'ins', 'sub', 'sup',
  'small', 'mark', 'kbd', 'samp', 'var',
  'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption', 'colgroup', 'col',
  'a', 'img', 'figure', 'figcaption', 'details', 'summary', 'abbr', 'cite', 'q',
  'math', 'semantics', 'mrow', 'mi', 'mo', 'mn', 'msup', 'msub', 'msubsup',
  'mfrac', 'msqrt', 'mroot', 'mtable', 'mtr', 'mtd', 'mtext', 'mspace',
  'mstyle', 'mpadded', 'mphantom', 'mover', 'munder', 'munderover', 'annotation',
]);

const HTML_VOID_TAGS = new Set(['br', 'hr', 'img', 'col']);

const HTML_RAW_DROP_SUBTREE_TAGS = new Set([
  'script', 'style', 'iframe', 'object', 'embed', 'applet', 'noscript',
  'noembed', 'noframes', 'template', 'textarea', 'xmp', 'title', 'foreignobject',
  'form', 'select', 'button', 'input', 'meta', 'link', 'base',
]);

const HTML_ALLOWED_ATTRS = new Set([
  'class', 'id', 'title', 'colspan', 'rowspan', 'align', 'scope', 'start', 'open',
  'aria-hidden', 'aria-label', 'role', 'encoding', 'xmlns', 'mathvariant',
  'stretchy', 'fence', 'separator', 'lspace', 'rspace', 'displaystyle',
  'scriptlevel', 'columnalign', 'rowspacing', 'columnspacing', 'data-latex',
  'accent', 'display', 'mathcolor', 'mathbackground', 'height', 'width', 'voffset',
  'style', 'href', 'target', 'rel', 'src', 'alt',
]);

const KATEX_SAFE_STYLE_PROPS = new Set([
  'background-color', 'border-bottom-width', 'border-color', 'border-right-width',
  'border-top-width', 'bottom', 'color', 'display', 'font-family', 'font-size',
  'font-style', 'font-weight', 'height', 'left', 'margin-bottom', 'margin-left',
  'margin-right', 'margin-top', 'min-width', 'padding-bottom', 'padding-left',
  'padding-right', 'padding-top', 'position', 'right', 'text-align', 'top',
  'vertical-align', 'width',
]);

function decodeHtmlEntities(raw) {
  const named = Object.assign(Object.create(null), {
    amp: '&',
    lt: '<',
    gt: '>',
    quot: '"',
    apos: "'",
    colon: ':',
    tab: '\t',
    newline: '\n',
    nbsp: ' ',
  });
  return String(raw).replace(/&(?:#x([0-9a-f]+);?|#([0-9]+);?|([a-zA-Z]+);)/gi, (full, hex, dec, name) => {
    if (hex !== undefined) {
      const cp = Number.parseInt(hex, 16);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : '';
    }
    if (dec !== undefined) {
      const cp = Number.parseInt(dec, 10);
      return Number.isFinite(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : '';
    }
    const lower = name.toLowerCase();
    return Object.hasOwn(named, lower) ? named[lower] : full;
  });
}

function escapeTextNode(text) {
  return String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function escapeAttrValue(value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function decodeCssEscapesAndStripComments(css) {
  const decoded = decodeHtmlEntities(css);
  // Remove CSS comments (including unterminated trailing comment).
  const noComments = decoded.replace(/\/\*[\s\S]*?(?:\*\/|$)/g, '');
  // Decode CSS hex escapes (\XXXXXX followed by optional single whitespace) and literal backslash escapes.
  return noComments
    .replace(/\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?/g, (_, hex) => {
      const cp = Number.parseInt(hex, 16);
      if (!Number.isFinite(cp) || cp === 0 || cp > 0x10ffff) return '�';
      return String.fromCodePoint(cp);
    })
    .replace(/\\([^\r\n\f0-9a-fA-F])/g, '$1');
}

function hasUnsafeCssConstruct(css, { allowLocalFragmentUrl = true } = {}) {
  const raw = String(css);
  if (/<\s*\/\s*style\b/i.test(raw) || /<\s*style\b/i.test(raw)) return true;
  const normalized = decodeCssEscapesAndStripComments(raw);
  if (/<\s*\/\s*style\b/i.test(normalized)) return true;
  if (/@\s*import\b/i.test(normalized)) return true;
  if (/\bexpression\s*\(/i.test(normalized)) return true;
  if (/\bimage-set\s*\(/i.test(normalized)) return true;
  if (/-moz-binding\b|behavior\s*:/i.test(normalized)) return true;

  // Check every url(...) reference; when allowLocalFragmentUrl is true, ONLY url(#id) is permitted.
  const urlRe = /\burl\s*\(([^)]*)\)/gi;
  let match;
  while ((match = urlRe.exec(normalized)) !== null) {
    if (!allowLocalFragmentUrl) return true;
    const inner = match[1].trim().replace(/^(['"])(.*)\1$/, '$2').trim();
    if (!/^#[A-Za-z0-9_.:-]+$/.test(inner)) {
      return true;
    }
  }
  // Reject unterminated url( as well.
  if (/\burl\s*\([^)]*$/i.test(normalized)) return true;
  return false;
}

function sanitizeStyleBody(cssBody) {
  if (hasUnsafeCssConstruct(cssBody, { allowLocalFragmentUrl: true })) return null;
  if (cssBody.includes('<')) return null;
  return cssBody;
}

function isSafeFragmentId(value) {
  const cleaned = decodeHtmlEntities(value).replace(/[\x00-\x20\x7f]+/g, '');
  return cleaned.startsWith('#') && cleaned.length > 1 && !/[\s"'<>]/.test(cleaned);
}

function sanitizeSvgLinkUrl(value, { localFragmentOnly = false } = {}) {
  const decoded = decodeHtmlEntities(value).trim();
  const compact = decoded.replace(/[\x00-\x20\x7f]+/g, '');
  if (!compact) return null;
  if (compact.startsWith('#')) {
    return isSafeFragmentId(compact) ? compact : null;
  }
  if (localFragmentOnly) return null;
  try {
    const parsed = new URL(compact);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch {
    return null;
  }
  return null;
}

function isSafeMarkdownHref(rawUrl) {
  if (typeof rawUrl !== 'string') return false;
  const decoded = decodeHtmlEntities(rawUrl).trim();
  if (!decoded) return false;
  if (/[\x00-\x1f\x7f]/.test(decoded)) return false;
  if (decoded.startsWith('#')) return true;
  if (decoded.startsWith('//')) return false;
  if (decoded.startsWith('/')) return true;
  const schemeMatch = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(decoded);
  if (!schemeMatch) {
    // Relative path without scheme (e.g. ./doc.md or sub/page.md)
    return !decoded.includes('\\');
  }
  const scheme = schemeMatch[1].toLowerCase();
  return scheme === 'http' || scheme === 'https' || scheme === 'mailto';
}

function isSafeMarkdownImgSrc(rawUrl) {
  if (typeof rawUrl !== 'string') return false;
  const decoded = decodeHtmlEntities(rawUrl).trim();
  if (!decoded || /[\x00-\x1f\x7f\\]/.test(decoded)) return false;
  if (decoded.startsWith('//')) return false;
  if (decoded.startsWith('/api/file')) {
    const after = decoded.slice('/api/file'.length);
    return after === '' || after.startsWith('/') || after.startsWith('?');
  }
  try {
    const parsed = new URL(decoded);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

function sanitizeHtmlInlineStyle(styleValue) {
  const raw = decodeHtmlEntities(styleValue).trim();
  if (!raw) return null;
  if (hasUnsafeCssConstruct(raw, { allowLocalFragmentUrl: false })) return null;
  const safeDecls = [];
  for (const part of raw.split(';')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const colonIdx = trimmed.indexOf(':');
    if (colonIdx <= 0) return null;
    const prop = trimmed.slice(0, colonIdx).trim().toLowerCase();
    const val = trimmed.slice(colonIdx + 1).trim();
    if (!KATEX_SAFE_STYLE_PROPS.has(prop) || !val) continue;
    if (prop === 'position' && !/^(?:static|relative|absolute)$/i.test(val)) return null;
    if (/[<>\\]/.test(val) || /url\s*\(|expression\s*\(|@import|image-set\s*\(/i.test(val)) {
      return null;
    }
    safeDecls.push(`${prop}:${val}`);
  }
  return safeDecls.length > 0 ? safeDecls.join(';') : null;
}

function sanitizeSvgStyleAttr(styleValue) {
  const raw = decodeHtmlEntities(styleValue).trim();
  if (!raw) return null;
  if (hasUnsafeCssConstruct(raw, { allowLocalFragmentUrl: true })) return null;
  return raw;
}

function sanitizeSvgImageHref(rawVal) {
  const compact = decodeHtmlEntities(rawVal).trim().replace(/[\x00-\x20\x7f]+/g, '');
  // Permit only embedded raster bitmap data URIs (never SVG/HTML/JS/external URLs).
  return /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(compact) ? compact : null;
}

function shouldDropSvgRefElement(localLower, attrs) {
  if (localLower === 'use') {
    const hasAnyRef = attrs.some(({ name }) => {
      const l = name.toLowerCase();
      return l === 'href' || l === 'xlink:href';
    });
    const hasSafeRef = attrs.some(({ name, value }) => {
      const l = name.toLowerCase();
      return (l === 'href' || l === 'xlink:href') && sanitizeSvgLinkUrl(value, { localFragmentOnly: true }) !== null;
    });
    return hasAnyRef && !hasSafeRef;
  }
  if (localLower === 'image') {
    return !attrs.some(({ name, value }) => {
      const l = name.toLowerCase();
      return (l === 'href' || l === 'xlink:href') && sanitizeSvgImageHref(value) !== null;
    });
  }
  return false;
}

function sanitizeSvgAttrValue(tagLower, attrLower, rawVal, allowedAttrs = SVG_ALLOWED_ATTRS) {
  if (!allowedAttrs.has(attrLower) || attrLower.startsWith('on')) return null;

  if (attrLower === 'href' || attrLower === 'xlink:href') {
    if (tagLower === 'use') {
      return sanitizeSvgLinkUrl(rawVal, { localFragmentOnly: true });
    }
    if (tagLower === 'a') {
      return sanitizeSvgLinkUrl(rawVal, { localFragmentOnly: false });
    }
    if (tagLower === 'image') {
      return sanitizeSvgImageHref(rawVal);
    }
    return null;
  }

  if (attrLower === 'target' || attrLower === 'rel') {
    if (tagLower !== 'a') return null;
    if (attrLower === 'target') {
      return /^_(?:blank|self)$/.test(rawVal.trim()) ? rawVal.trim() : null;
    }
    return rawVal.trim();
  }

  if (attrLower === 'xmlns') {
    return rawVal.trim() === SVG_NS ? SVG_NS : null;
  }
  if (attrLower === 'xmlns:xlink') {
    return rawVal.trim() === XLINK_NS ? XLINK_NS : null;
  }

  if (attrLower === 'style') {
    return sanitizeSvgStyleAttr(rawVal);
  }

  if (SVG_URL_FUNC_ATTRS.has(attrLower)) {
    if (hasUnsafeCssConstruct(rawVal, { allowLocalFragmentUrl: true })) return null;
  }

  const decoded = decodeHtmlEntities(rawVal);
  if (/^\s*(?:javascript|vbscript|data):/i.test(decoded.replace(/[\x00-\x20\x7f]+/g, ''))) {
    return null;
  }
  return decoded;
}

function sanitizeHtmlAttrValue(tagLower, attrLower, rawVal) {
  if (!HTML_ALLOWED_ATTRS.has(attrLower) || attrLower.startsWith('on')) return null;

  if (attrLower === 'href') {
    if (tagLower !== 'a') return null;
    return isSafeMarkdownHref(rawVal) ? decodeHtmlEntities(rawVal).trim() : null;
  }
  if (attrLower === 'target' || attrLower === 'rel') {
    if (tagLower !== 'a') return null;
    if (attrLower === 'target') {
      return /^_(?:blank|self)$/.test(rawVal.trim()) ? rawVal.trim() : null;
    }
    return rawVal.trim();
  }
  if (attrLower === 'src') {
    if (tagLower !== 'img') return null;
    return isSafeMarkdownImgSrc(rawVal) ? decodeHtmlEntities(rawVal).trim() : null;
  }
  if (attrLower === 'alt') {
    if (tagLower !== 'img') return null;
    return decodeHtmlEntities(rawVal);
  }
  if (attrLower === 'xmlns') {
    const trimmed = rawVal.trim();
    return trimmed === MATHML_NS || trimmed === HTML_NS ? trimmed : null;
  }
  if (attrLower === 'style') {
    return sanitizeHtmlInlineStyle(rawVal);
  }
  const decoded = decodeHtmlEntities(rawVal);
  if (/^\s*(?:javascript|vbscript|data):/i.test(decoded.replace(/[\x00-\x20\x7f]+/g, ''))) {
    return null;
  }
  return decoded;
}

// State-machine XML/HTML tokenizer: handles quotes containing '<' or '>', '/' attribute separators,
// DOCTYPE, processing instructions, comments, CDATA, open/close/self-closing tags, and text nodes.
function tokenizeMarkup(input) {
  const tokens = [];
  const len = input.length;
  let i = 0;

  while (i < len) {
    const lt = input.indexOf('<', i);
    if (lt === -1) {
      if (i < len) tokens.push({ type: 'text', value: input.slice(i) });
      break;
    }
    if (lt > i) {
      tokens.push({ type: 'text', value: input.slice(i, lt) });
    }

    // Comment: <!-- ... -->
    if (input.startsWith('<!--', lt)) {
      const end = input.indexOf('-->', lt + 4);
      i = end === -1 ? len : end + 3;
      continue;
    }
    // CDATA: <![CDATA[ ... ]]>
    if (input.startsWith('<![CDATA[', lt)) {
      const end = input.indexOf(']]>', lt + 9);
      const data = end === -1 ? input.slice(lt + 9) : input.slice(lt + 9, end);
      tokens.push({ type: 'text', value: data });
      i = end === -1 ? len : end + 3;
      continue;
    }
    // Processing instruction: <? ... ?>
    if (input.startsWith('<?', lt)) {
      const end = input.indexOf('?>', lt + 2);
      i = end === -1 ? len : end + 2;
      continue;
    }
    // Declaration / DOCTYPE: <! ... > (supports internal subset [...])
    if (input.startsWith('<!', lt)) {
      let j = lt + 2;
      let bracketDepth = 0;
      let quote = '';
      while (j < len) {
        const ch = input[j];
        if (quote) {
          if (ch === quote) quote = '';
        } else if (ch === '"' || ch === "'") {
          quote = ch;
        } else if (ch === '[') {
          bracketDepth++;
        } else if (ch === ']' && bracketDepth > 0) {
          bracketDepth--;
        } else if (ch === '>' && bracketDepth === 0) {
          j++;
          break;
        }
        j++;
      }
      i = j;
      continue;
    }

    // Closing tag: </name ...>
    if (input[lt + 1] === '/') {
      let j = lt + 2;
      while (j < len && /[\s]/.test(input[j])) j++;
      const nameStart = j;
      while (j < len && !/[\s>\/]/.test(input[j])) j++;
      const rawName = input.slice(nameStart, j);
      const gt = input.indexOf('>', j);
      i = gt === -1 ? len : gt + 1;
      if (rawName && /^[A-Za-z][A-Za-z0-9:_.-]*$/.test(rawName)) {
        tokens.push({ type: 'close', rawName });
      }
      continue;
    }

    // Opening or self-closing tag: must start with ASCII letter after '<'
    const nextCh = input[lt + 1] ?? '';
    if (!/[A-Za-z]/.test(nextCh)) {
      tokens.push({ type: 'text', value: '<' });
      i = lt + 1;
      continue;
    }

    let j = lt + 1;
    while (j < len && !/[\s\/>]/.test(input[j])) j++;
    const rawName = input.slice(lt + 1, j);
    const attrs = [];
    let selfClosing = false;

    while (j < len) {
      // Skip whitespace and stray '/' separators (e.g. <svg/onload=alert(1)>)
      while (j < len && /[\s]/.test(input[j])) j++;
      if (j >= len) break;
      if (input[j] === '>') {
        j++;
        break;
      }
      if (input[j] === '/') {
        if (input[j + 1] === '>') {
          selfClosing = true;
          j += 2;
          break;
        }
        // Stray '/' acts as attribute separator in HTML parsers.
        j++;
        continue;
      }

      // Attribute name
      const attrStart = j;
      while (j < len && !/[\s=\/>]/.test(input[j])) j++;
      const attrName = input.slice(attrStart, j);
      if (!attrName) {
        j++;
        continue;
      }

      while (j < len && /[\s]/.test(input[j])) j++;
      let attrValue = '';
      if (j < len && input[j] === '=') {
        j++;
        while (j < len && /[\s]/.test(input[j])) j++;
        if (j < len && (input[j] === '"' || input[j] === "'")) {
          const quote = input[j++];
          const valStart = j;
          while (j < len && input[j] !== quote) j++;
          attrValue = input.slice(valStart, j);
          if (j < len && input[j] === quote) j++;
        } else {
          const valStart = j;
          while (j < len && !/[\s>]/.test(input[j])) {
            if (input[j] === '/' && input[j + 1] === '>') break;
            j++;
          }
          attrValue = input.slice(valStart, j);
        }
      }
      attrs.push({ name: attrName, value: attrValue });
    }

    tokens.push({ type: 'open', rawName, attrs, selfClosing });
    i = j;

    // Raw-text elements: scan directly to matching closing tag so '<' inside JS/CSS cannot desynchronize tags.
    if (!selfClosing) {
      const { localLower } = splitTagPrefix(rawName);
      if (localLower === 'script' || localLower === 'style' || localLower === 'xmp' ||
          localLower === 'noembed' || localLower === 'noframes' || localLower === 'iframe') {
        const escapedTag = rawName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const closeRe = new RegExp(`<\\/${escapedTag}(?:[\\s\\/][^>]*)?>`, 'i');
        const rest = input.slice(i);
        const closeMatch = closeRe.exec(rest);
        if (closeMatch) {
          if (closeMatch.index > 0) {
            tokens.push({ type: 'text', value: rest.slice(0, closeMatch.index) });
          }
          tokens.push({ type: 'close', rawName });
          i += closeMatch.index + closeMatch[0].length;
        } else {
          if (rest.length > 0) {
            tokens.push({ type: 'text', value: rest });
          }
          i = len;
        }
      }
    }
  }

  return tokens;
}

function splitTagPrefix(rawName) {
  const colonIdx = rawName.indexOf(':');
  if (colonIdx === -1) return { prefix: '', localLower: rawName.toLowerCase() };
  return {
    prefix: rawName.slice(0, colonIdx).toLowerCase(),
    localLower: rawName.slice(colonIdx + 1).toLowerCase(),
  };
}

function filterAttrs(tagLower, attrs, sanitizerFn, canonicalCaseMap) {
  const seen = new Set();
  const kept = [];
  let hasExternalLink = false;
  let hasRel = false;

  for (const { name, value } of attrs) {
    const lower = name.toLowerCase();
    if (seen.has(lower)) continue;
    const cleanVal = sanitizerFn(tagLower, lower, value);
    if (cleanVal === null) continue;
    seen.add(lower);
    const emitName = (canonicalCaseMap && Object.hasOwn(canonicalCaseMap, lower))
      ? canonicalCaseMap[lower]
      : lower;
    if (tagLower === 'a' && (lower === 'href' || lower === 'xlink:href') && /^https?:\/\//i.test(cleanVal)) {
      hasExternalLink = true;
    }
    if (tagLower === 'a' && lower === 'rel') {
      hasRel = true;
      const tokens = new Set(cleanVal.split(/\s+/).filter(Boolean));
      tokens.add('noopener');
      tokens.add('noreferrer');
      kept.push({ name: 'rel', value: [...tokens].join(' ') });
      continue;
    }
    kept.push({ name: emitName, value: cleanVal });
  }

  if (tagLower === 'a' && hasExternalLink && !hasRel) {
    kept.push({ name: 'rel', value: 'noopener noreferrer' });
  }
  return kept;
}

function formatAttrString(attrs) {
  return attrs.length > 0 ? ' ' + attrs.map(({ name, value }) => `${name}="${escapeAttrValue(value)}"`).join(' ') : '';
}

function buildFilteredAttrs(tagLower, attrs, sanitizerFn, canonicalCaseMap) {
  return formatAttrString(filterAttrs(tagLower, attrs, sanitizerFn, canonicalCaseMap));
}

const SVG_STRING_SINK = Object.freeze({
  empty: '',
  text: escapeTextNode,
  element(emitTag, localLower, attrs, children) {
    const attrStr = formatAttrString(attrs);
    const inner = children.join('');
    return !inner && SVG_VOID_OR_SELF_CLOSING_OK.has(localLower) ? `<${emitTag}${attrStr}/>` : `<${emitTag}${attrStr}>${inner}</${emitTag}>`;
  },
  rawElement: (emitTag, attrs, rawText) => `<${emitTag}${formatAttrString(attrs)}>${rawText}</${emitTag}>`,
});

/** Create a DOM sink for `projectSvgTree` that builds fresh SVG-namespace nodes on `doc`. */
export function createSvgDomSink(doc) {
  const mk = (tag, attrs) => {
    const out = doc.createElementNS(SVG_NS, tag);
    const setNs = (ns, n, v) => (typeof out.setAttributeNS === 'function' ? out.setAttributeNS(ns, n, v) : out.setAttribute(n, v));
    for (const { name, value } of attrs) {
      if (name === 'xlink:href') setNs(XLINK_NS, name, value);
      else if (name === 'xmlns:xlink') setNs(XMLNS_NS, name, value);
      else out.setAttribute(name, value);
    }
    return out;
  };
  return {
    empty: null,
    text: (val) => doc.createTextNode(val),
    element(tag, _local, attrs, children) {
      const out = mk(tag, attrs);
      for (const child of children) if (child) out.appendChild(child);
      return out;
    },
    rawElement(tag, attrs, rawText) { const out = mk(tag, attrs); out.textContent = rawText; return out; },
  };
}

/**
 * Project a parsed inert SVG DOM subtree through an allowlist `policy` into `sink` (DOM via
 * `createSvgDomSink(doc)` or string serialization). Enforces SVG namespace, refs, casing, and CSS safety.
 */
export function projectSvgTree(node, policy = SVG_POLICY_MARKUP, sink = SVG_STRING_SINK, isRoot = true) {
  if (!node) return sink.empty;
  if (node.nodeType === 3 || node.nodeType === 4) return sink.text(String(node.nodeValue ?? node.textContent ?? ''));
  if (node.nodeType !== 1) return sink.empty;

  const localLower = String(node.localName ?? node.tagName ?? '').toLowerCase();
  if (node.namespaceURI && node.namespaceURI !== SVG_NS) return sink.empty;
  if ((isRoot && localLower !== 'svg') || !policy.allowedTags.has(localLower)) return sink.empty;
  if (localLower === 'style' && !policy.allowStyle) return sink.empty;

  const emitTag = Object.hasOwn(SVG_CANONICAL_TAG_CASE, localLower) ? SVG_CANONICAL_TAG_CASE[localLower] : localLower;
  const rawAttrs = [];
  for (const attr of node.attributes ?? []) {
    if (attr.namespaceURI && attr.namespaceURI !== XLINK_NS && attr.namespaceURI !== XMLNS_NS) continue;
    rawAttrs.push({ name: attr.namespaceURI === XLINK_NS ? `xlink:${attr.localName}` : attr.name, value: attr.value ?? '' });
  }
  if (shouldDropSvgRefElement(localLower, rawAttrs)) return sink.empty;

  const filtered = filterAttrs(
    localLower, rawAttrs,
    (tag, attr, val) => sanitizeSvgAttrValue(tag, attr, val, policy.allowedAttrs),
    SVG_CANONICAL_ATTR_CASE,
  );
  if (SVG_TEXT_ONLY_TAGS.has(localLower)) {
    const content = String(node.textContent ?? '');
    return sink.element(emitTag, localLower, filtered, content ? [sink.text(content)] : []);
  }
  if (localLower === 'style') {
    const cleanCss = sanitizeStyleBody(node.textContent ?? '');
    return cleanCss === null ? sink.empty : sink.rawElement('style', filtered, cleanCss);
  }
  const children = [];
  for (const child of node.childNodes ?? []) {
    const projected = projectSvgTree(child, policy, sink, false);
    if (projected !== sink.empty && projected !== null && projected !== '') children.push(projected);
  }
  return sink.element(emitTag, localLower, filtered, children);
}

function sanitizeSvgTokens(tokens, { allowStyle = true } = {}) {
  let rootStart = -1;
  for (let idx = 0; idx < tokens.length; idx++) {
    const t = tokens[idx];
    if (t.type === 'text') {
      if (t.value.trim().length > 0) {
        throw new RangeError('Input markup does not contain an <svg> root element.');
      }
      continue;
    }
    if (t.type === 'open') {
      rootStart = idx;
      break;
    }
    throw new RangeError('Input markup does not contain an <svg> root element.');
  }
  if (rootStart === -1) {
    throw new RangeError('Input markup does not contain an <svg> root element.');
  }
  const firstTag = splitTagPrefix(tokens[rootStart].rawName);
  if (firstTag.prefix || firstTag.localLower !== 'svg') {
    throw new RangeError('Input markup does not contain an <svg> root element.');
  }

  // Build sanitized SVG strictly from the first <svg> root until its matching </svg>.
  const stack = [];
  let out = '';
  let rootSeen = false;
  let rootClosed = false;
  let skipDepth = 0;
  let skipTag = '';
  let captureMode = null; // 'style' | 'title' | 'desc' | null
  let captureAttrs = '';
  let captureText = '';

  for (let i = rootStart; i < tokens.length && !rootClosed; i++) {
    const tok = tokens[i];

    if (skipDepth > 0) {
      if (tok.type === 'open') {
        const { localLower } = splitTagPrefix(tok.rawName);
        if (!tok.selfClosing && localLower === skipTag) skipDepth++;
      } else if (tok.type === 'close') {
        const { localLower } = splitTagPrefix(tok.rawName);
        if (localLower === skipTag) skipDepth--;
      }
      continue;
    }

    if (captureMode !== null) {
      if (tok.type === 'text') {
        captureText += captureMode === 'style' ? tok.value : decodeHtmlEntities(tok.value);
      } else if (tok.type === 'close') {
        const { localLower } = splitTagPrefix(tok.rawName);
        if (localLower === captureMode) {
          if (captureMode === 'style') {
            const cleanCss = sanitizeStyleBody(captureText);
            if (cleanCss !== null) {
              out += `<style${captureAttrs}>${cleanCss}</style>`;
            }
          } else {
            out += `<${captureMode}${captureAttrs}>${escapeTextNode(captureText)}</${captureMode}>`;
          }
          captureMode = null;
          captureAttrs = '';
          captureText = '';
        }
      }
      // Child tags inside <title>/<desc>/<style> are stripped; text inside <title>/<desc> still captured.
      continue;
    }

    if (tok.type === 'text') {
      if (rootSeen) out += escapeTextNode(decodeHtmlEntities(tok.value));
      continue;
    }

    const { prefix, localLower } = splitTagPrefix(tok.rawName);

    if (tok.type === 'open') {
      // Reject any namespaced element (e.g. <x:script>, <html:iframe>). Only unprefixed SVG tags allowed.
      const allowedNs = !prefix;
      if (!allowedNs || !SVG_ALLOWED_TAGS.has(localLower) || (localLower === 'style' && !allowStyle)) {
        if (!tok.selfClosing) {
          skipDepth = 1;
          skipTag = localLower;
        }
        continue;
      }

      if (!rootSeen) {
        if (localLower !== 'svg') continue;
        rootSeen = true;
      }

      // Drop <use>/<image> with any unsafe/external/missing href or xlink:href.
      if (shouldDropSvgRefElement(localLower, tok.attrs)) {
        if (!tok.selfClosing) {
          skipDepth = 1;
          skipTag = localLower;
        }
        continue;
      }

      const attrStr = buildFilteredAttrs(localLower, tok.attrs, sanitizeSvgAttrValue, SVG_CANONICAL_ATTR_CASE);
      const emitTag = Object.hasOwn(SVG_CANONICAL_TAG_CASE, localLower)
        ? SVG_CANONICAL_TAG_CASE[localLower]
        : localLower;

      if (localLower === 'style' || SVG_TEXT_ONLY_TAGS.has(localLower)) {
        if (!tok.selfClosing) {
          captureMode = localLower;
          captureAttrs = attrStr;
          captureText = '';
        }
        continue;
      }

      if (tok.selfClosing) {
        out += `<${emitTag}${attrStr}/>`;
        if (stack.length === 0 && localLower === 'svg') {
          rootClosed = true;
        }
      } else {
        out += `<${emitTag}${attrStr}>`;
        stack.push({ localLower, emitTag });
      }
      continue;
    }

    if (tok.type === 'close') {
      if (prefix) continue;
      // Match nearest open tag on stack.
      let matchIdx = -1;
      for (let s = stack.length - 1; s >= 0; s--) {
        if (stack[s].localLower === localLower) {
          matchIdx = s;
          break;
        }
      }
      if (matchIdx === -1) continue;
      while (stack.length > matchIdx) {
        const popped = stack.pop();
        out += `</${popped.emitTag}>`;
      }
      if (stack.length === 0) {
        rootClosed = true;
      }
    }
  }

  // Close any unclosed open tags gracefully.
  while (stack.length > 0) {
    const popped = stack.pop();
    out += `</${popped.emitTag}>`;
  }

  if (!out.startsWith('<svg')) {
    return '';
  }
  return out;
}

function sanitizeSvgWithTokenizer(trimmed) {
  return sanitizeSvgTokens(tokenizeMarkup(trimmed));
}

const domParsers = new WeakMap();

function domParserFor(ParserCtor) {
  let parser = domParsers.get(ParserCtor);
  if (!parser) {
    parser = new ParserCtor();
    domParsers.set(ParserCtor, parser);
  }
  return parser;
}

export function sanitizeSvgMarkup(svg, { document: doc = globalThis.document ?? null } = {}) {
  if (typeof svg !== 'string') {
    throw new TypeError('Expected SVG markup string.');
  }
  const trimmed = svg.trim();
  if (!trimmed) return '';

  const ParserCtor = doc?.defaultView?.DOMParser ?? globalThis.DOMParser ?? null;
  if (typeof ParserCtor === 'function') {
    let parsed = null;
    try {
      const parser = domParserFor(ParserCtor);
      parsed = parser.parseFromString(trimmed, 'image/svg+xml');
    } catch {
      parsed = null;
    }
    const root = parsed?.documentElement ?? null;
    const hasParserError = Boolean(
      !root ||
      String(root.localName ?? '').toLowerCase() === 'parsererror' ||
      (typeof parsed?.getElementsByTagName === 'function' && parsed.getElementsByTagName('parsererror').length > 0),
    );
    if (!hasParserError) {
      if (String(root.localName ?? '').toLowerCase() !== 'svg' || (root.namespaceURI && root.namespaceURI !== SVG_NS)) {
        throw new RangeError('Input markup does not contain an <svg> root element.');
      }
      return projectSvgTree(root, SVG_POLICY_MARKUP, SVG_STRING_SINK, true);
    }
    throw new RangeError('Invalid SVG XML markup.');
  }

  return sanitizeSvgWithTokenizer(trimmed);
}

function serializeSanitizedHtmlNode(node) {
  const nodeType = node.nodeType;
  if (nodeType === 3 || nodeType === 4) {
    return escapeTextNode(node.nodeValue ?? '');
  }
  if (nodeType !== 1) return '';

  const localLower = String(node.localName ?? node.tagName ?? '').toLowerCase();
  if (localLower === 'svg') {
    return projectSvgTree(node, SVG_POLICY_MD_SVG, SVG_STRING_SINK, true);
  }
  if (HTML_RAW_DROP_SUBTREE_TAGS.has(localLower)) return '';
  if (!HTML_ALLOWED_TAGS.has(localLower)) {
    // Unwrap unknown non-dangerous wrapper elements (keep safe descendants).
    let inner = '';
    const children = node.childNodes ?? [];
    for (let i = 0; i < children.length; i++) {
      inner += serializeSanitizedHtmlNode(children[i]);
    }
    return inner;
  }

  const rawAttrs = [];
  const nodeAttrs = node.attributes ?? [];
  for (let i = 0; i < nodeAttrs.length; i++) {
    rawAttrs.push({ name: nodeAttrs[i].name, value: nodeAttrs[i].value ?? '' });
  }
  const attrStr = buildFilteredAttrs(localLower, rawAttrs, sanitizeHtmlAttrValue, null);
  if (HTML_VOID_TAGS.has(localLower)) {
    return `<${localLower}${attrStr}>`;
  }
  let inner = '';
  const children = node.childNodes ?? [];
  for (let i = 0; i < children.length; i++) {
    inner += serializeSanitizedHtmlNode(children[i]);
  }
  return `<${localLower}${attrStr}>${inner}</${localLower}>`;
}

function sanitizeHtmlWithTokenizer(html) {
  const tokens = tokenizeMarkup(html);
  const stack = [];
  let out = '';
  let skipDepth = 0;
  let skipTag = '';

  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];

    if (skipDepth > 0) {
      if (tok.type === 'open') {
        const { localLower } = splitTagPrefix(tok.rawName);
        if (!tok.selfClosing && localLower === skipTag) skipDepth++;
      } else if (tok.type === 'close') {
        const { localLower } = splitTagPrefix(tok.rawName);
        if (localLower === skipTag) skipDepth--;
      }
      continue;
    }

    if (tok.type === 'text') {
      out += escapeTextNode(decodeHtmlEntities(tok.value));
      continue;
    }

    const { prefix, localLower } = splitTagPrefix(tok.rawName);

    if (tok.type === 'open') {
      if (prefix) {
        if (!tok.selfClosing) {
          skipDepth = 1;
          skipTag = localLower;
        }
        continue;
      }

      // Embedded <svg> subtree: collect through matching </svg> and sanitize strictly with SVG allowlist.
      if (localLower === 'svg') {
        if (tok.selfClosing) {
          const attrStr = buildFilteredAttrs('svg', tok.attrs, sanitizeSvgAttrValue, SVG_CANONICAL_ATTR_CASE);
          out += `<svg${attrStr}></svg>`;
          continue;
        }
        const subTokens = [tok];
        let depth = 1;
        while (i + 1 < tokens.length && depth > 0) {
          i++;
          const sub = tokens[i];
          subTokens.push(sub);
          if (sub.type === 'open') {
            const subInfo = splitTagPrefix(sub.rawName);
            if (!sub.selfClosing && subInfo.localLower === 'svg') depth++;
          } else if (sub.type === 'close') {
            const subInfo = splitTagPrefix(sub.rawName);
            if (subInfo.localLower === 'svg') depth--;
          }
        }
        out += sanitizeSvgTokens(subTokens, { allowStyle: false });
        continue;
      }

      if (HTML_RAW_DROP_SUBTREE_TAGS.has(localLower)) {
        if (!tok.selfClosing) {
          skipDepth = 1;
          skipTag = localLower;
        }
        continue;
      }

      if (!HTML_ALLOWED_TAGS.has(localLower)) {
        continue;
      }

      const attrStr = buildFilteredAttrs(localLower, tok.attrs, sanitizeHtmlAttrValue, null);
      if (HTML_VOID_TAGS.has(localLower)) {
        out += `<${localLower}${attrStr}>`;
      } else if (tok.selfClosing) {
        out += `<${localLower}${attrStr}></${localLower}>`;
      } else {
        out += `<${localLower}${attrStr}>`;
        stack.push(localLower);
      }
      continue;
    }

    if (tok.type === 'close') {
      if (prefix || HTML_VOID_TAGS.has(localLower)) continue;
      let matchIdx = -1;
      for (let s = stack.length - 1; s >= 0; s--) {
        if (stack[s] === localLower) {
          matchIdx = s;
          break;
        }
      }
      if (matchIdx === -1) continue;
      while (stack.length > matchIdx) {
        out += `</${stack.pop()}>`;
      }
    }
  }

  while (stack.length > 0) {
    out += `</${stack.pop()}>`;
  }
  return out;
}

export function sanitizeHtmlMarkup(html, { document: doc = globalThis.document ?? null } = {}) {
  if (typeof html !== 'string') {
    throw new TypeError('Expected HTML markup string.');
  }
  if (!html) return '';

  const ParserCtor = doc?.defaultView?.DOMParser ?? globalThis.DOMParser ?? null;
  if (typeof ParserCtor === 'function') {
    try {
      const parser = domParserFor(ParserCtor);
      const parsed = parser.parseFromString(html, 'text/html');
      const body = parsed?.body ?? null;
      if (body && body.childNodes) {
        let out = '';
        for (let i = 0; i < body.childNodes.length; i++) {
          out += serializeSanitizedHtmlNode(body.childNodes[i]);
        }
        return out;
      }
    } catch {
      // Fall back to tokenizer path below.
    }
  }

  return sanitizeHtmlWithTokenizer(html);
}

// --- Document Renderer Adapters (markdown-it, KaTeX, Mermaid, PDF.js) ---

function makeUniqueNonce(source) {
  let nonce = '';
  do {
    const raw = typeof globalThis.crypto?.randomUUID === 'function'
      ? globalThis.crypto.randomUUID().replace(/-/g, '')
      : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`;
    nonce = `MPNONCE${raw.toUpperCase()}`;
  } while (source.includes(nonce));
  return nonce;
}

function maskProtectedMarkdownRegions(source, nonce) {
  const masks = new Map();
  let seq = 0;
  const stash = (raw) => {
    const token = `${nonce}MASK${seq++}END`;
    masks.set(token, raw);
    return token;
  };

  let out = '';
  const len = source.length;
  let i = 0;
  let atLineStart = true;

  while (i < len) {
    // 1. Fenced code block at start of line (up to 3 leading spaces + >=3 backticks or tildes).
    if (atLineStart) {
      let sp = i;
      while (sp < len && sp - i < 3 && source[sp] === ' ') sp++;
      const ch = source[sp];
      if (ch === '`' || ch === '~') {
        let fEnd = sp;
        while (fEnd < len && source[fEnd] === ch) fEnd++;
        const fenceLen = fEnd - sp;
        if (fenceLen >= 3) {
          const lineEnd = source.indexOf('\n', fEnd);
          const infoStr = lineEnd === -1 ? source.slice(fEnd) : source.slice(fEnd, lineEnd);
          // CommonMark: backtick fence info strings cannot contain backticks.
          if (ch === '~' || !infoStr.includes('`')) {
            let cur = lineEnd === -1 ? len : lineEnd + 1;
            let closedEnd = len;
            while (cur < len) {
              const nextNl = source.indexOf('\n', cur);
              const line = nextNl === -1 ? source.slice(cur) : source.slice(cur, nextNl);
              const closeMatch = /^ {0,3}(`{3,}|~{3,})[ \t]*\r?$/.exec(line);
              if (closeMatch && closeMatch[1][0] === ch && closeMatch[1].length >= fenceLen) {
                closedEnd = nextNl === -1 ? len : nextNl + 1;
                break;
              }
              cur = nextNl === -1 ? len : nextNl + 1;
            }
            out += stash(source.slice(i, closedEnd));
            i = closedEnd;
            atLineStart = true;
            continue;
          }
        }
      }
    }

    const ch = source[i];

    // Track escaped characters so \` or \[ don't open protected spans erroneously.
    if (ch === '\\' && i + 1 < len) {
      out += source.slice(i, i + 2);
      atLineStart = false;
      i += 2;
      continue;
    }

    // 2. Inline code span: N backticks matched by exact N backticks.
    if (ch === '`') {
      let tickEnd = i;
      while (tickEnd < len && source[tickEnd] === '`') tickEnd++;
      const tickLen = tickEnd - i;
      let search = tickEnd;
      let matchEnd = -1;
      while (search < len) {
        const nextTick = source.indexOf('`', search);
        if (nextTick === -1) break;
        let runEnd = nextTick;
        while (runEnd < len && source[runEnd] === '`') runEnd++;
        if (runEnd - nextTick === tickLen) {
          matchEnd = runEnd;
          break;
        }
        search = runEnd;
      }
      if (matchEnd !== -1) {
        out += stash(source.slice(i, matchEnd));
        i = matchEnd;
        atLineStart = false;
        continue;
      }
      out += source.slice(i, tickEnd);
      i = tickEnd;
      atLineStart = false;
      continue;
    }

    // 3. Inline link / image destination & optional title: ](destination "title")
    if (ch === ']' && source[i + 1] === '(') {
      let j = i + 2;
      let parenDepth = 1;
      let inAngle = false;
      let quote = '';
      while (j < len && parenDepth > 0) {
        const c = source[j];
        if (c === '\\' && j + 1 < len) {
          j += 2;
          continue;
        }
        if (quote) {
          if (c === quote) quote = '';
          j++;
          continue;
        }
        if (inAngle) {
          if (c === '>') inAngle = false;
          else if (c === '\n') { parenDepth = -1; break; }
          j++;
          continue;
        }
        if (c === '<' && j === i + 2) {
          inAngle = true;
          j++;
          continue;
        }
        if (c === '"' || c === "'") {
          quote = c;
          j++;
          continue;
        }
        if (c === '(') parenDepth++;
        else if (c === ')') parenDepth--;
        j++;
      }
      if (parenDepth === 0) {
        out += ']' + stash(source.slice(i + 1, j));
        i = j;
        atLineStart = false;
        continue;
      }
    }

    out += ch;
    atLineStart = ch === '\n';
    i++;
  }

  return { masked: out, masks };
}

function configureSafeMarkdownIt(markdownIt) {
  if (!markdownIt) return null;
  let instance;
  if (typeof markdownIt === 'function') {
    instance = markdownIt({ html: false, linkify: false, typographer: false });
  } else {
    if (typeof markdownIt.render !== 'function') {
      throw new TypeError('Expected markdownIt instance with render() or factory function.');
    }
    if (Boolean(markdownIt.options?.html)) {
      if (typeof markdownIt.set === 'function') {
        markdownIt.set({ html: false });
      } else {
        throw new Error('Refusing markdownIt instance with html enabled.');
      }
    }
    instance = markdownIt;
  }
  if (Boolean(instance.options?.html)) {
    throw new Error('Refusing markdownIt instance with html enabled.');
  }
  instance.validateLink = (url) => isSafeMarkdownHref(url);
  return instance;
}

function renderInlineMathPlaceholders(markdownSource, renderMathFn, splitMathFn, nonce) {
  const htmlByToken = new Map();
  const delimiters = [
    { left: '$$', right: '$$', display: true },
    { left: '\\[', right: '\\]', display: true },
    { left: '\\(', right: '\\)', display: false },
    { left: '$', right: '$', display: false },
  ];

  const { masked, masks } = maskProtectedMarkdownRegions(markdownSource, nonce);
  const segments = typeof splitMathFn === 'function'
    ? splitMathFn(masked, delimiters)
    : [{ type: 'text', data: masked }];

  let seq = 0;
  let replaced = '';
  for (const seg of segments) {
    if (seg.type !== 'math') {
      replaced += seg.data;
      continue;
    }
    const token = `${nonce}MATH${seq++}END`;
    htmlByToken.set(token, renderMathFn(seg.data, { displayMode: Boolean(seg.display) }));
    replaced += token;
  }

  // Restore protected Markdown regions (fenced code, inline code, link/image destinations) before markdown-it runs.
  if (masks.size > 0) {
    const maskRe = new RegExp(`${nonce}MASK\\d+END`, 'g');
    replaced = replaced.replace(maskRe, (m) => masks.get(m) ?? m);
  }

  return { source: replaced, htmlByToken };
}

export function createDocumentRenderer({
  markdownIt = null,
  katex = null,
  mathSplit = null,
  mermaid = null,
  pdfjs = null,
  workerSrc = '/static/vendor/dist/pdf.worker.mjs',
} = {}) {
  const safeWorkerSrc = assertSafeStaticScriptUrl(workerSrc);
  const safeMarkdownIt = configureSafeMarkdownIt(markdownIt);
  let mermaidInitialized = false;
  let mermaidSeq = 0;

  function renderMath(tex, { displayMode = false, macros = null, output = null, throwOnError = false } = {}) {
    if (typeof tex !== 'string') {
      throw new TypeError('Expected TeX source string.');
    }
    if (!katex || typeof katex.renderToString !== 'function') {
      throw new Error('KaTeX renderer is not configured.');
    }
    return katex.renderToString(tex, {
      displayMode: Boolean(displayMode),
      throwOnError: Boolean(throwOnError),
      strict: 'ignore',
      trust: false,
      maxSize: 20,
      maxExpand: 500,
      ...(output === 'html' || output === 'mathml' || output === 'htmlAndMathml' ? { output } : {}),
      ...(macros && typeof macros === 'object' ? { macros: { ...macros } } : {}),
    });
  }

  function renderMarkdown(source, { allowMath = true } = {}) {
    if (typeof source !== 'string') {
      throw new TypeError('Expected Markdown source string.');
    }
    if (!safeMarkdownIt) {
      throw new Error('markdown-it renderer is not configured.');
    }
    if (Boolean(safeMarkdownIt.options?.html)) {
      throw new Error('Refusing to render Markdown with html enabled.');
    }

    if (allowMath && katex && typeof katex.renderToString === 'function' && typeof mathSplit === 'function') {
      const nonce = makeUniqueNonce(source);
      const { source: prepared, htmlByToken } = renderInlineMathPlaceholders(source, renderMath, mathSplit, nonce);
      const rendered = safeMarkdownIt.render(prepared);
      if (htmlByToken.size === 0) {
        return rendered;
      }
      const placeholderRe = new RegExp(`${nonce}MATH\\d+END`, 'g');
      return rendered.replace(placeholderRe, (match) => htmlByToken.get(match) ?? match);
    }

    return safeMarkdownIt.render(source);
  }

  async function renderMermaidSvg(diagram, { id } = {}) {
    if (typeof diagram !== 'string') {
      throw new TypeError('Expected Mermaid diagram source string.');
    }
    if (!mermaid || typeof mermaid.render !== 'function') {
      throw new Error('Mermaid renderer is not configured.');
    }
    if (!mermaidInitialized && typeof mermaid.initialize === 'function') {
      mermaid.initialize({
        startOnLoad: false,
        theme: 'dark',
        securityLevel: 'strict',
        htmlLabels: false,
        flowchart: { htmlLabels: false },
      });
      mermaidInitialized = true;
    }
    const diagramId = typeof id === 'string' && /^[A-Za-z][A-Za-z0-9_-]*$/.test(id)
      ? id
      : `mp-mermaid-${++mermaidSeq}`;
    const result = await mermaid.render(diagramId, diagram);
    const rawSvg = typeof result === 'string' ? result : result?.svg;
    if (typeof rawSvg !== 'string') {
      throw new Error('Mermaid renderer did not return SVG markup.');
    }
    return sanitizeSvgMarkup(rawSvg);
  }

  function loadPdfDocument(source) {
    if (source === null || source === undefined) {
      throw new TypeError('Expected PDF source data or URL.');
    }
    if (!pdfjs || typeof pdfjs.getDocument !== 'function') {
      throw new Error('PDF.js loader is not configured.');
    }
    // pdf.js 4.x exposes GlobalWorkerOptions as a class with a static workerSrc; an ES module
    // namespace cannot be assigned to, so only plain test doubles may lack it.
    const options = pdfjs.GlobalWorkerOptions;
    if (!options || (typeof options !== 'object' && typeof options !== 'function')) {
      throw new Error('PDF.js GlobalWorkerOptions is unavailable.');
    }
    options.workerSrc = safeWorkerSrc;

    let normalized;
    if (typeof source === 'string') {
      normalized = { url: source, isEvalSupported: false };
    } else if (
      typeof source === 'object' &&
      !ArrayBuffer.isView(source) &&
      !(source instanceof ArrayBuffer) &&
      (Object.getPrototypeOf(source) === Object.prototype || Object.getPrototypeOf(source) === null)
    ) {
      normalized = { isEvalSupported: false, ...source };
    } else {
      normalized = { data: source, isEvalSupported: false };
    }
    return pdfjs.getDocument(normalized);
  }

  return {
    renderMarkdown,
    renderMath,
    renderMermaidSvg,
    loadPdfDocument,
  };
}
