// Translation unit model. A unit is one row of the immersive stream:
//   page  one PDF page (stage 1 + stage 2), key = page number + neighbour hashes + text layer
//   asset a figure/table band of a PDF page (geometry only; cropped by the figure renderer)
//   flow  one plain-text paragraph (stage 0 batch), key = the collapsed paragraph text
//   tex   one translatable Markdown block, key = 'md:' + block source
//   raw   a block that is rendered but never translated (code, table, HTML, display math)
//   fig   an image block (rendered by the figure hook)
// Units carrying `ckey` are translated; everything else only renders. Extraction is pure.
import { CTX_CHARS, ctxClean } from './stages.js';
import {
  decideColumns, detectColumns, extractEquationLabels, extractPage, pageTailFromTc, pageTextFromTc, rawItems, referenceLines,
} from './pdf-extract.js';
import { TRANSLATE_TARGET, hashText } from './cache.js';

export const UNIT_STRINGS = Object.freeze({
  nothingToTranslate: '此文件没有可翻译的内容',
  unsupportedKind: '不支持翻译',
});

const MD_PROSE = new Set(['paragraph_open', 'heading_open', 'blockquote_open', 'bullet_list_open', 'ordered_list_open']);
const PROBE_PAGES = 6;
const META_BATCH = 6;
const TEXTLAYER_MAX = 20000;

/**
 * Whether a text block needs translation: not already Chinese (kana marks Japanese) and enough
 * letters for its script (12 for dense CJK/kana/Hangul text, 24 otherwise).
 */
export function translatable(t) {
  const s = String(t || '');
  if (!s) return false;
  const kana = (s.match(/[぀-ヿ]/g) || []).length;
  const cjk = (s.match(/[一-鿿]/g) || []).length;
  if (!kana && cjk / s.length > 0.3) return false;
  const letters = (s.match(/[\p{L}\p{M}]/gu) || []).length;
  const dense = (kana + cjk + (s.match(/[가-힣]/g) || []).length) > letters * 0.5;
  return letters - (kana ? 0 : cjk) >= (dense ? 12 : 24);
}

/** Source kind by artifact kind and extension: 'pdf' | 'md' | 'tex' | 'doc' | 'text' (no content sniffing). */
export function sourceKindFor(artifact) {
  if (!artifact || typeof artifact !== 'object') return null;
  if (artifact.kind === 'pdf') return 'pdf';
  if (artifact.kind === 'frame' || artifact.kind === 'doc') {
    return typeof artifact.text === 'string' ? 'doc' : null;
  }
  if (artifact.kind !== 'text' || typeof artifact.text !== 'string') return null;
  const rel = String(artifact.rel || artifact.name || '');
  if (/\.tex$/i.test(rel)) return 'tex';
  if (/\.(x?html?|mhtml?|ipynb)$/i.test(rel)) return 'doc';
  if (/\.(md|markdown|epub)$/i.test(rel)) return 'md';
  return 'text';
}

/**
 * Plain text to flow units: blank-line paragraphs, skipping fenced code (fence parity per
 * paragraph), indented code, Markdown tables (majority of `|` lines) and non-translatable text.
 */
export function extractText(txt, firstOnly = false) {
  const out = [];
  let fence = false;
  for (const blk of String(txt || '').split(/\n\s*\n/)) {
    const lines = blk.split('\n');
    let ticks = 0;
    for (const line of lines) if (/^\s*```/.test(line)) ticks++;
    const insideFence = fence;
    if (ticks % 2) fence = !fence;
    if (insideFence || ticks) continue;
    if (lines.every((l) => /^(\s{4,}|\t)/.test(l) || !l.trim())) continue;
    const body = lines.filter((l) => l.trim());
    const bars = body.filter((l) => /^\s*\|/.test(l)).length;
    if (bars && bars >= body.length * 0.5) continue;
    const t = blk.replace(/\s+/g, ' ').trim();
    if (!translatable(t)) continue;
    out.push({ page: 1, kind: 'flow', text: t, ckey: t, left: 0, top: 0, width: 100, height: 0 });
    if (firstOnly) return out;
  }
  return out;
}

function headingWorthy(plain) {
  const cjk = (plain.match(/[一-鿿]/g) || []).length;
  return /\p{L}{3,}/u.test(plain) && cjk / Math.max(1, plain.length) <= 0.3;
}

/**
 * Markdown (CommonMark document mode) to units: every top-level block becomes a unit so nothing is
 * dropped. Prose blocks worth translating are `tex` units, HTML blocks and the rest are `raw`,
 * standalone images are `fig`. Requires markdownDom.blocksAndRefs (the md-dom port).
 * Returns {units, refs}.
 */
export function extractMarkdown(txt, { markdownDom, firstOnly = false, dir = '' } = {}) {
  const units = [];
  if (!markdownDom || typeof markdownDom.blocksAndRefs !== 'function') return { units, refs: null };
  const { blocks, refs } = markdownDom.blocksAndRefs(String(txt || ''), { doc: true });
  const joinDir = (d, ref) => (d ? `${d.replace(/\/+$/, '')}/` : '') + ref;
  const decode = (s) => { try { return decodeURIComponent(s); } catch { return s; } };
  for (const b of blocks) {
    const src = String(b.src || '');
    const img = /^!\[([^\]]*)\]\(<?([^)\s>]+)>?(?:\s+"[^"]*")?\)$/.exec(src.trim());
    const base = { page: 1, left: 0, top: 0, width: 100, height: 0, mdDoc: true };
    if (img) {
      if (!firstOnly) {
        const alt = img[1];
        const ref = img[2];
        const figUnit = { ...base, kind: 'fig', md: src, alt, ref, src: alt || ref };
        if (/^data:image\//i.test(ref)) {
          figUnit.src = alt || '图';
          figUnit.data = ref;
        } else if (/^https?:\/\//i.test(ref)) {
          figUnit.url = ref;
        } else if (!/^[a-z]+:/i.test(ref)) {
          const p = joinDir(dir, decode(ref));
          if (dir.startsWith('/')) figUnit.url = `/api/file?abs=${encodeURIComponent(p)}`;
          else figUnit.path = p;
        }
        units.push(figUnit);
      }
      continue;
    }
    const heading = b.type === 'heading_open';
    const plain = src.replace(/[*_`#>[\]()\\-]/g, ' ');
    if (MD_PROSE.has(b.type) && (heading ? headingWorthy(plain) : translatable(plain)) && !/^\s*</.test(src)) {
      units.push({ ...base, kind: 'tex', text: src, md: src, ckey: 'md:' + src });
      if (firstOnly) return { units, refs };
    } else if (!firstOnly) {
      units.push({ ...base, kind: 'raw', md: src });
    }
  }
  return { units, refs };
}

/** Probe a document for the toggle: {ok, reason}. PDFs are translatable whenever they have pages. */
export function probeSource(srcKind, artifact, { markdownDom, unitSources = null } = {}) {
  const no = (reason) => ({ ok: false, reason });
  if (srcKind === 'pdf') return artifact?.doc?.numPages > 0 ? { ok: true } : no(UNIT_STRINGS.nothingToTranslate);
  if (srcKind === 'text') return extractText(artifact.text, true).length ? { ok: true } : no(UNIT_STRINGS.nothingToTranslate);
  if (srcKind === 'md') {
    if (!markdownDom) return no(UNIT_STRINGS.unsupportedKind);
    return extractMarkdown(artifact.text, { markdownDom, firstOnly: true }).units.some((u) => u.ckey)
      ? { ok: true } : no(UNIT_STRINGS.nothingToTranslate);
  }
  const external = unitSources?.[srcKind];
  if (typeof external?.probe === 'function') return external.probe(artifact);
  return no(UNIT_STRINGS.unsupportedKind);
}

/**
 * Build the PDF units of a document: one `page` unit per page (with its asset bands after it).
 * Reads each page's text content once (batches of 6); the column layout is voted over up to six
 * pages starting at page 2. `isCurrent()` aborts between awaits. `pageImage(pn)` renders the stage-1
 * image (base64 JPEG) and is captured by each unit's body(). Returns null when superseded.
 */
export async function buildPdfUnits({ pdfDoc, rel = '', isCurrent = () => true, pageImage, tcByPage = null }) {
  const numPages = pdfDoc?.numPages ?? 0;
  if (!numPages) return [];
  const pageCache = new Map();
  const loadPageMeta = async (pn) => {
    if (pageCache.has(pn)) return pageCache.get(pn);
    const entry = (async () => {
      const page = await pdfDoc.getPage(pn);
      const tc = await page.getTextContent();
      return { pn, page, tc, txt: pageTextFromTc(tc), tail: pageTailFromTc(tc) };
    })();
    pageCache.set(pn, entry);
    return entry;
  };
  const probePages = [];
  for (let pn = Math.min(2, numPages); pn <= numPages && probePages.length < PROBE_PAGES; pn++) probePages.push(pn);
  const probeEntries = await Promise.all(probePages.map(loadPageMeta));
  if (!isCurrent()) return null;
  const cols = decideColumns(probeEntries.map((m) => detectColumns(rawItems(m.tc), m.page.getViewport({ scale: 1 }).width)));
  const meta = new Array(numPages);
  for (let start = 1; start <= numPages; start += META_BATCH) {
    if (!isCurrent()) return null;
    const batch = [];
    for (let pn = start; pn < start + META_BATCH && pn <= numPages; pn++) batch.push(loadPageMeta(pn));
    for (const e of await Promise.all(batch)) meta[e.pn - 1] = e;
  }
  if (!isCurrent()) return null;
  const docFp = (pdfDoc.fingerprints && pdfDoc.fingerprints[0]) || rel || '';
  const units = [];
  for (let k = 0; k < meta.length; k++) {
    const m = meta[k];
    const txt = m.txt;
    // Neighbour text-layer hashes keep the key honest for stage 2 (its context and overfill come from
    // the neighbours); stage 1 itself reads this page only. prevTail is stage 2's fallback context.
    const tail = k > 0 ? meta[k - 1].tail : '';
    const nhead = k + 1 < meta.length ? ctxClean(meta[k + 1].txt).slice(0, CTX_CHARS) : '';
    const keyBody = txt || `[image-only:${docFp}]`;
    const viewport = m.page.getViewport({ scale: 1 });
    units.push({
      page: m.pn, kind: 'page', text: txt, refText: referenceLines(m.tc), prevTail: tail,
      equationLabels: extractEquationLabels(m.tc, viewport, cols),
      ckey: `p${m.pn}:${hashText(tail)}:${hashText(nhead)}:${keyBody}`,
      body: async () => ({ image: await pageImage(m.pn), mime: 'image/jpeg', textlayer: txt.slice(0, TEXTLAYER_MAX),
        target: TRANSLATE_TARGET }),
      left: 0, top: 0, width: 100, height: 0,
    });
    units.push(...extractPage(m.tc, viewport, m.pn, cols));
    if (tcByPage) tcByPage.set(m.pn, { tc: m.tc, H: viewport.height, W: viewport.width });
  }
  return units;
}
