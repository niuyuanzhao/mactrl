// ZIP export of translated documents (Markdown + vector SVGs / raster PNG assets).
// Posts `{name, files}` to POST /api/export/zip and downloads the returned one-time
// `/api/export/get?t=...` URL. Prompts via the inline confirmation bar when untranslated units remain.
import {
  CONT_ANY, FIG_ANY, PAGE_CONT, checkPageProse, parseEnBlocks, parseZhBlocks, replaceDupeHead, trimOverlap,
} from './stages.js';
import { texResolveStr } from './tex-build.js';

export const EXPORT_STRINGS = Object.freeze({
  confirmUnfinished: (left, total) => `还有 ${left}/${total} 未翻译，未翻译部分为原文。`,
  confirmExportOk: '导出',
  packing: '正在打包…',
  failedHttp: (status) => `导出失败：服务端 ${status}`,
  failedNoUrl: '导出失败：服务端未返回下载地址',
  exported: (base) => `已导出 ${base}.zip`,
  failedError: (name) => `导出失败：${name}`,
});

const EXPORT_ZIP_PATH = '/api/export/zip';
const EXPORT_TIMEOUT_MS = 90000;

/** Base64-encode an ArrayBuffer / Uint8Array in chunks (safe for multi-MB assets). */
export function encodeBase64Bytes(buf) {
  const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  if (typeof Buffer === 'function') return Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength).toString('base64');
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(s);
}

/**
 * Assemble Markdown and asset list `{md, assets}` for a PDF translation using the same stage-2
 * pairing, reference mask, overfill split, and figure ordering as the screen renderer.
 */
export function exportPdfMd(units) {
  const out = [];
  const assets = [];
  const pages = (units ?? []).filter((x) => x.kind === 'page');
  for (const u of units ?? []) {
    if (u.kind !== 'page') continue;
    out.push(`\n<!-- p${u.page} -->\n`);
    if (!u.zh) {
      out.push(u.text || '');
      continue;
    }
    let blocks;
    if (u.en) {
      const enB = parseEnBlocks(u.en);
      const { en: enX, keep, mergedAway, zhMap } = checkPageProse(pages, u, enB, parseZhBlocks(u.zh), u.refplan);
      const pairs = [];
      enB.forEach((e, i) => {
        if (mergedAway.has(i + 1)) return;
        const z = zhMap.get(i + 1);
        const en = keep.has(i) ? '' : (enX[i] || e);
        pairs.push({ en, md: z || en });
      });
      trimOverlap(u, pairs);
      const contRe = new RegExp(CONT_ANY.source);
      let ci = -1;
      for (let i = 0; i < pairs.length; i++) {
        if (contRe.test(pairs[i].md) || contRe.test(pairs[i].en || '')) { ci = i; break; }
      }
      if (ci >= 0 && !keep.has(enB.findIndex((e) => PAGE_CONT.test(e)))) {
        const pi = pages.indexOf(u);
        replaceDupeHead({ cont: true, contIdx: ci }, pairs, pi > 0 ? pages[pi - 1] : null);
      }
      blocks = pairs.map((p) => p.md);
    } else {
      blocks = [String(u.zh)];
    }
    blocks = blocks.map((md) => String(md)
      .replace(CONT_ANY, '')
      .replace(/\[\[CONT\]\]\s*/g, '')
      .replace(/^\s+/, ''));

    const pageAssets = (units ?? [])
      .filter((x) => x.kind === 'asset' && x.page === u.page && x.el && x.filled)
      .sort((a, b) => a.top - b.top);
    let k = 0;
    blocks = blocks.map((md) => md.replace(FIG_ANY, () => {
      const a = pageAssets[k];
      k++;
      if (!a) return '';
      const name = `assets/p${u.page}-k${k}.${a.vector ? 'svg' : 'png'}`;
      assets.push({ unit: a, name });
      return `![](${name})`;
    }));
    out.push(blocks.join('\n\n'));
  }
  return { md: out.join('\n'), assets };
}

/**
 * Assemble Markdown `{md, assets: []}` for a plain-text file by walking `textSrc` blocks so fenced
 * code, indented code, tables, and untranslatable paragraphs are preserved verbatim.
 */
export function exportTextMd(units, textSrc) {
  const done = new Map();
  for (const u of units ?? []) if (u.zh) done.set(u.text, u.zh);
  const out = [];
  let fence = false;
  for (const blk of String(textSrc || '').split(/\n\s*\n/)) {
    const lines = blk.split('\n');
    const ticks = lines.filter((l) => /^\s*```/.test(l)).length;
    const inside = fence;
    if (ticks % 2) fence = !fence;
    if (inside || ticks) { out.push(blk); continue; }
    const t = blk.replace(/\s+/g, ' ').trim();
    out.push(done.has(t) ? done.get(t) : blk);
  }
  return { md: out.join('\n\n'), assets: [] };
}

/**
 * Assemble Markdown and asset list `{md, assets}` for `.tex`, `.md`, or HTML/MHTML/ipynb units
 * (unit-complete sources). Resolves TeX reference/citation keys when `texRefs` is supplied.
 */
export function exportTexMd(units, texRefs = null) {
  const out = [];
  const assets = [];
  let figN = 0;
  for (const u of units ?? []) {
    if (u.kind === 'note') {
      const body = String(u.zh || u.text || '').split('\n').map((l) => `> ${l}`).join('\n');
      out.push(body);
      continue;
    }
    if (u.kind === 'raw') { out.push(texResolveStr(u.md || '', texRefs)); continue; }
    if (u.kind === 'fig') {
      const name = `assets/fig-${++figN}.${u.vector ? 'svg' : 'png'}`;
      assets.push({ unit: u, name });
      out.push(`![](${name})`);
      continue;
    }
    out.push(texResolveStr(u.zh || u.md || u.text || '', texRefs));
  }
  return { md: out.join('\n\n'), assets };
}

function canvasToBlob(cv) {
  return new Promise((resolve) => {
    if (!cv || typeof cv.toBlob !== 'function') { resolve(null); return; }
    try { cv.toBlob((b) => resolve(b), 'image/png'); } catch { resolve(null); }
  });
}

/**
 * Build the ZIP file entries `{base, files}`, prompting via `ask` when untranslated units remain,
 * POST to `/api/export/zip`, and trigger download of the returned `/api/export/get?...` URL.
 * Returns `{ok, url?, aborted?, error?}`.
 */
export async function exportZip({
  units,
  srcKind,
  srcPath = '',
  textSrc = '',
  texRefs = null,
  progress = null,
  ask = async () => true,
  notify = () => {},
  api = null,
  fetch: fetchImpl = globalThis.fetch,
  download = null,
  window: win = globalThis.window ?? null,
} = {}) {
  const S = EXPORT_STRINGS;
  if (!Array.isArray(units) || !units.length) return { ok: false, error: 'empty' };
  const prog = progress ?? (() => {
    let done = 0;
    let total = 0;
    for (const u of units) {
      if (!u.ckey) continue;
      total++;
      if (u.zh || u.hit) done++;
    }
    return { done, total };
  })();
  if (prog.done < prog.total) {
    const left = prog.total - prog.done;
    const confirmed = await ask(S.confirmUnfinished(left, prog.total), S.confirmExportOk);
    if (!confirmed) return { ok: false, aborted: true };
  }

  const built = srcKind === 'pdf' ? exportPdfMd(units)
    : srcKind === 'text' ? exportTextMd(units, textSrc)
      : exportTexMd(units, texRefs);
  const rawName = String(srcPath || '').split('/').pop() || 'translated';
  const base = rawName.replace(/\.[^.]+$/, '') || 'translated';
  const files = [{ path: `${base}.md`, text: built.md }];

  for (const a of built.assets) {
    if (a.unit.vector && a.unit.vecSvg) {
      const bytes = new TextEncoder().encode(a.unit.vecSvg);
      files.push({ path: a.name, b64: encodeBase64Bytes(bytes) });
      continue;
    }
    const host = a.unit.el;
    const cv = host && (host.querySelector?.('canvas.tp-asset') || host.querySelector?.('canvas'));
    if (cv) {
      const blob = await canvasToBlob(cv);
      if (blob) files.push({ path: a.name, b64: encodeBase64Bytes(await blob.arrayBuffer()) });
      continue;
    }
    const img = host && host.querySelector?.('img');
    if (img && img.src && typeof fetchImpl === 'function') {
      try {
        const res = await fetchImpl(img.src);
        if (res.ok) files.push({ path: a.name, b64: encodeBase64Bytes(await res.arrayBuffer()) });
      } catch { /* unreadable asset: keep the Markdown image link */ }
    }
  }

  notify(S.packing);
  try {
    let url = '';
    if (api && typeof api.postJson === 'function') {
      const res = await api.postJson(EXPORT_ZIP_PATH, { name: base, files }, { timeoutMs: EXPORT_TIMEOUT_MS });
      if (!res?.ok) {
        const msg = S.failedHttp(res?.status || 0);
        notify(msg);
        return { ok: false, error: msg };
      }
      url = typeof res.data?.url === 'string' ? res.data.url : '';
    } else if (typeof fetchImpl === 'function') {
      const r = await fetchImpl(EXPORT_ZIP_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: base, files }),
      });
      if (!r.ok) {
        const msg = S.failedHttp(r.status);
        notify(msg);
        return { ok: false, error: msg };
      }
      const d = await r.json();
      url = typeof d?.url === 'string' ? d.url : '';
    } else {
      const msg = S.failedError('Error');
      notify(msg);
      return { ok: false, error: msg };
    }
    if (!url) {
      notify(S.failedNoUrl);
      return { ok: false, error: S.failedNoUrl };
    }
    if (typeof download === 'function') download(url);
    else if (win?.location) win.location.href = url;
    notify(S.exported(base));
    return { ok: true, url };
  } catch (e) {
    const msg = S.failedError(e?.name || 'Error');
    notify(msg);
    return { ok: false, error: msg };
  }
}
