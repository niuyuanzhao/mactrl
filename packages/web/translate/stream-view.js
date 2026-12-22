// Immersive single-stream view: translations are interleaved into the original reading flow
// (no split panes). Text units show their source above the translation; a PDF page shows one block
// per stage-1 block with the Chinese Markdown first and its English beneath. Pages render in four
// states (unreachable / stage 1 failed / stage 2 failed with English shown / translated with
// yellow fallback blocks). Markdown always goes through md-dom; no HTML string is ever assigned.
// Figure, asset band and figure-placement rendering are hooks for the figure renderer.
import { cancelInlineConfirmation, confirmInline } from '../shared/ui.js';
import {
  FIG_ANY, composePage, contClean, neighbour, pageBlocks, pairListItems, stripListMarker,
} from './stages.js';

export const STREAM_STRINGS = Object.freeze({
  pending: '…',
  pageMark: (n) => `第 ${n} 页`,
  unreachable: '翻译服务未启动',
  failed: '翻译失败 · 重试',
  pageReadFailed: '读取页面失败 · 重试',
  pageEmpty: '本页未解析出内容 · 重试',
  pageUntranslated: '本页未翻译 · 重试翻译',
  stageTwoIncomplete: '译文未完成 · 重试翻译',
  retryStageTwo: '重新翻译本页第二段',
  retryBlock: '重新翻译此段',
  retryingBlock: '正在重新翻译…',
  retryBlockFailed: '重试失败 · 重试',
  oldProtocol: '无法识别响应格式（可能为旧协议）· 请重新加载页面',
  pauseGlyph: '⏸',
  resumeGlyph: '▶',
  pause: '暂停翻译',
  resume: '继续翻译',
  progress: (done, total) => `${done}/${total}`,
  askContinue: '继续',
  askCancel: '取消',
});

const CJK_EDGE = /[　-〿㐀-䶿一-鿿豈-﫿＀-￯]/;
const STRUCTURE_TAGS = new Set(['TABLE', 'UL', 'OL', 'PRE', 'IMG', 'CANVAS']);
const TABLE_RULE = /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/m;

function hasStructure(el) {
  for (const child of Array.from(el.children ?? [])) {
    if (STRUCTURE_TAGS.has(child.tagName)) return true;
    if (child.classList?.contains('katex-display') || child.classList?.contains('tp-math-d')) return true;
    if (hasStructure(child)) return true;
  }
  return false;
}

const directChildren = (el, tag) => Array.from(el?.children ?? []).filter((c) => c.tagName === tag);

/**
 * Create the stream. `markdownDom` is the md-dom builder; `markdownHooks(unit)` returns md-dom
 * document-mode options for `mdDoc` units; `pages()` returns the ordered page units; `actions`
 * receives user retries: retryUnit(u, {dropCache}), retryStageTwo(u, zhEl, tip),
 * retryBlock(u, origIdx, button), togglePause(); `hooks` may provide renderFigure(u, holder),
 * renderAsset(u, box) and onPagePainted(u) for the figure renderer.
 */
export function createTranslationStream({
  document: doc, markdownDom = null, markdownHooks = () => ({ doc: true }), pages = () => [], actions = {}, hooks = {},
}) {
  if (!doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a document.');
  const S = STREAM_STRINGS;
  const clickHandlers = new WeakMap();
  const weldSpans = new WeakMap();
  const el = (tag, cls, text) => {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const root = el('div', 'tp-wrap');
  if (!doc.getElementById?.('tpwrap')) root.setAttribute('id', 'tpwrap');
  root.dataset.show = 'zh';
  const flow = el('div', 'tp-flow');
  if (!doc.getElementById?.('tpflow')) flow.setAttribute('id', 'tpflow');
  root.appendChild(flow);
  let bar = null;

  function setClick(node, fn) {
    const prev = clickHandlers.get(node);
    if (prev) node.removeEventListener('click', prev);
    if (fn) { node.addEventListener('click', fn); clickHandlers.set(node, fn); } else clickHandlers.delete(node);
  }

  function md(src, unit) {
    if (!markdownDom || typeof markdownDom.toNodes !== 'function') {
      const p = el('p');
      p.textContent = String(src || '');
      return p;
    }
    return markdownDom.toNodes(String(src || ''), unit?.mdDoc ? markdownHooks(unit) : undefined);
  }

  const zhOf = (u) => (u.el ? Array.from(u.el.children).find((c) => c.classList.contains('tp-zh')) ?? null : null);

  function setError(zh, text, onRetry) {
    zh.replaceChildren();
    zh.textContent = text;
    zh.classList.add('tp-err');
    setClick(zh, onRetry ? () => {
      setClick(zh, null);
      zh.textContent = S.pending;
      zh.classList.remove('tp-err');
      onRetry();
    } : null);
  }

  function indent(node, u) {
    if (u && u.depth > 0) node.style.setProperty('--tp-depth', String(u.depth));
    return node;
  }

  /** Rebuild the flow for `units` (assigns u.idx and u.el). `pageRatio` sizes untranslated page shells. */
  function render(units, { srcKind = 'text', pageRatio = 1.414 } = {}) {
    flow.replaceChildren();
    const shellH = units.some((x) => x.kind === 'page') ? Math.round((flow.clientWidth || 600) * pageRatio) : 0;
    let lastPage = 0;
    let figRow = null;
    units.forEach((u, i) => {
      u.idx = i;
      if (srcKind === 'pdf' && u.page !== lastPage) {
        lastPage = u.page;
        flow.appendChild(el('div', 'tp-page-mark', S.pageMark(u.page)));
      }
      if (u.kind !== 'fig') figRow = null;
      if (u.kind === 'asset') {
        const a = el('div', 'tp-assetbox');
        a.dataset.i = String(u.idx);
        flow.appendChild(a);
        u.el = a;
        hooks.renderAsset?.(u, a);
        return;
      }
      if (u.kind === 'raw') {
        const r = indent(el('div', 'tp-raw'), u);
        r.dataset.i = String(u.idx);
        r.appendChild(md(u.md, u));
        flow.appendChild(r);
        u.el = r;
        return;
      }
      if (u.kind === 'fig') {
        const box = el('div', 'tp-raw tp-fig');
        box.dataset.i = String(u.idx);
        if (typeof hooks.renderFigure === 'function') hooks.renderFigure(u, box);
        else box.appendChild(md(u.md, u));
        u.el = box;
        const prev = units[i - 1];
        if (figRow && figRow.children.length < 3) figRow.appendChild(box);
        else if (prev && prev.kind === 'fig' && prev.el && prev.el.parentNode === flow) {
          figRow = el('div', 'tp-figrow');
          prev.el.replaceWith(figRow);
          figRow.append(prev.el, box);
        } else {
          figRow = null;
          flow.appendChild(box);
        }
        return;
      }
      const d = indent(el('div', u.kind === 'note' ? 'tp-note' : 'tp-unit'), u);
      if (u.cap) d.classList.add('tp-cap');
      d.dataset.i = String(u.idx);
      if (u.kind !== 'page') {
        const src = el('div', 'tp-src');
        if (u.md) src.appendChild(md(u.md, u));
        else src.textContent = u.text;
        d.appendChild(src);
        if (d.classList.contains('tp-unit')) d.classList.add('has-src');
      }
      const zh = el('div', 'tp-zh', S.pending);
      if (u.kind === 'page') zh.style.minHeight = `${shellH}px`;
      d.appendChild(zh);
      flow.appendChild(d);
      u.el = d;
    });
  }

  function paintBlocks(u, zh, blocks, enOnly) {
    zh.classList.remove('tp-err');
    zh.style.minHeight = '';
    setClick(zh, null);
    zh.replaceChildren();
    for (const b of blocks) {
      const blk = el('div', 'tp-blk');
      if (b.fallback || enOnly) blk.classList.add('tp-fallback');
      const items = enOnly ? null : pairListItems(b);
      if (items) {
        const ul = el('ul', 'tp-list');
        for (const it of items) {
          const li = el('li');
          li.appendChild(md(stripListMarker(it.md)));
          const enTxt = stripListMarker(it.en).replace(FIG_ANY, '').trim();
          if (enTxt) {
            const s = el('div', 'tp-src');
            s.appendChild(md(enTxt));
            li.appendChild(s);
          }
          ul.appendChild(li);
        }
        blk.appendChild(ul);
        zh.appendChild(blk);
        continue;
      }
      blk.appendChild(md(b.md));
      const zhIsTable = /^\s*\|/m.test(b.md) && TABLE_RULE.test(b.md);
      const pieces = b.en ? String(b.en).split(FIG_ANY) : [''];
      const en = pieces.map((s) => s.trim()).filter(Boolean).join('\n\n');
      if ((en || pieces.length > 1) && !enOnly) {
        const src = el('div', zhIsTable ? 'tp-src tp-src-table' : 'tp-src');
        if (!en) src.classList.add('tp-src-figonly');
        pieces.forEach((s, k) => {
          if (k) src.appendChild(el('div', 'tp-figslot'));
          if (s.trim()) src.appendChild(md(s.trim()));
        });
        blk.appendChild(src);
        blk.classList.add('has-src');
      }
      if (b.fallback && !enOnly && u && Number.isInteger(b.origIdx)) {
        const btn = el('button', 'tp-blk-retry', S.retryBlock);
        btn.type = 'button';
        setClick(btn, () => actions.retryBlock?.(u, b.origIdx, btn));
        blk.appendChild(btn);
      }
      zh.appendChild(blk);
    }
  }

  // Move the head paragraph of the continuation block into the previous page's last paragraph.
  function weldBlocks(prevLast, curFirst, tag) {
    if (!prevLast || !curFirst) return false;
    const tailP = directChildren(prevLast, 'P').pop() ?? null;
    const src = String(tag ?? '');
    if (curFirst.dataset.tpJoined === '1') {
      const sp = weldSpans.get(curFirst);
      if (!sp || sp.isConnected || !tailP) return false;
      tailP.appendChild(sp);
      return true;
    }
    if (tailP) for (const old of directChildren(tailP, 'SPAN')) if (old.dataset.weldSrc === src) old.remove();
    const headP = directChildren(curFirst, 'P')[0] ?? null;
    if (!tailP || !headP || prevLast.classList.contains('tp-fallback') || curFirst.classList.contains('tp-fallback')) return false;
    if (hasStructure(tailP) || hasStructure(headP)) return false;
    const lastCh = (tailP.textContent || '').slice(-1);
    const firstCh = (headP.textContent || '').trim().slice(0, 1);
    const span = el('span', 'tp-weld');
    span.dataset.weldSrc = src;
    if (lastCh && firstCh && !CJK_EDGE.test(lastCh) && !CJK_EDGE.test(firstCh)) span.appendChild(doc.createTextNode(' '));
    while (headP.firstChild) span.appendChild(headP.firstChild);
    tailP.appendChild(span);
    weldSpans.set(curFirst, span);
    headP.remove();
    curFirst.dataset.tpJoined = '1';
    if (!curFirst.textContent.trim() && !hasStructure(curFirst)) curFirst.style.display = 'none';
    return true;
  }

  // Visually stitch a sentence split across pages (both directions around `u`).
  function joinPages(u) {
    const list = pages();
    const blocksOf = (p) => Array.from(zhOf(p)?.children ?? []).filter((c) => c.classList.contains('tp-blk'));
    const apply = (prev, cur) => {
      if (!prev || !cur || !cur.cont || !prev.el || !cur.el) return;
      const prevBlks = blocksOf(prev);
      const curBlks = blocksOf(cur);
      const curFirst = curBlks[cur.contIdx >= 0 ? cur.contIdx : 0];
      if (!prevBlks.length || !curFirst) return;
      const prevLast = prevBlks[prev.tailIdx >= 0 ? prev.tailIdx : prevBlks.length - 1] || prevBlks[prevBlks.length - 1];
      prevLast.classList.add('tp-join-end');
      curFirst.classList.add('tp-join-start');
      const siblings = Array.from(cur.el.parentNode?.children ?? []);
      const mark = siblings[siblings.indexOf(cur.el) - 1];
      if (mark && mark.classList.contains('tp-page-mark')) mark.classList.add('tp-join-mark');
      weldBlocks(prevLast, curFirst, cur.page);
    };
    apply(neighbour(list, u, -1), u);
    apply(u, neighbour(list, u, 1));
  }

  function retryPage(u, zh, label, dropCache) {
    setError(zh, label, () => actions.retryUnit?.(u, { dropCache }));
  }

  function repaintPage(p) {
    if (!p || !p.el || !p.en || !p.zh || !p.cont || p.ovTaken) return;
    p.ovTaken = true;
    paintPage(p, { ok: true, en: p.en, zh: p.zh });
  }

  function repaintOpen(prev, cur) {
    if (!prev || !prev.ovOpen || prev.ovOpenDone) return;
    if (!prev.el || !prev.en || !prev.zh || !cur || !cur.zh) return;
    prev.ovOpenDone = true;
    paintPage(prev, { ok: true, en: prev.en, zh: prev.zh });
    if (cur.el && cur.en) paintPage(cur, { ok: true, en: cur.en, zh: cur.zh });
  }

  /** Paint a page result: {ok,en,zh} | {ok:false, stage, error, en?} | {ok:false, error}. */
  function paintPage(u, res) {
    if (!u.el) return;
    const zh = zhOf(u);
    if (!zh) return;
    if (res.en !== undefined || res.stage) {
      if (!res.ok && res.error === 'unreachable') { setError(zh, S.unreachable, null); return; }
      if (!res.ok && res.stage === 2 && res.en) {
        u.en = res.en;
        u.zh = '';
        u.cont = false;
        u.contIdx = -1;
        u.tailIdx = -1;
        u.ovSplit = '';
        u.ovOpen = false;
        paintBlocks(u, zh, pageBlocks(u, res.en).map((e) => ({ en: '', md: contClean(e) })), true);
        const tip = el('div', 'tp-zh tp-err tp-retry2', res.error === 'untranslated' ? S.pageUntranslated : S.stageTwoIncomplete);
        setClick(tip, () => actions.retryStageTwo?.(u, zh, tip));
        zh.appendChild(tip);
        return;
      }
      if (!res.ok) { retryPage(u, zh, S.pageReadFailed, true); return; }
      const composed = composePage(pages(), u, res);
      if (composed.status === 'empty') { retryPage(u, zh, S.pageEmpty, true); return; }
      if (composed.status === 'untranslated') {
        paintPage(u, { ok: false, stage: 2, error: 'untranslated', en: res.en });
        return;
      }
      paintBlocks(u, zh, composed.merged, false);
      if (composed.merged.some((b) => b.fallback)) {
        const tip = el('button', 'tp-retry2 tp-page-retry2', S.retryStageTwo);
        tip.type = 'button';
        setClick(tip, () => actions.retryStageTwo?.(u, zh, tip));
        zh.appendChild(tip);
      }
      u.zh = res.zh;
      u.en = res.en;
      joinPages(u);
      hooks.onPagePainted?.(u);
      const list = pages();
      if (u.ovSplit) repaintPage(neighbour(list, u, 1));
      repaintOpen(neighbour(list, u, -1), u);
      return;
    }
    if (!res.ok) {
      setError(zh, res.error === 'unreachable' ? S.unreachable : S.failed,
        res.error === 'unreachable' ? null : () => actions.retryUnit?.(u, { dropCache: false }));
      return;
    }
    setError(zh, S.oldProtocol, null);
  }

  /** Paint a text unit result ({ok, text} | {ok:false, error}); the translation renders as Markdown. */
  function paintResult(u, res) {
    if (!u.el) return;
    const zh = zhOf(u);
    if (!zh) return;
    if (res.ok) {
      setClick(zh, null);
      zh.replaceChildren(md(res.text));
      zh.classList.remove('tp-err');
      u.zh = res.text;
      hooks.onUnitPainted?.(u);
    } else if (res.error === 'unreachable') {
      setError(zh, S.unreachable, null);
    } else {
      setError(zh, S.failed, () => actions.retryUnit?.(u, { dropCache: false }));
    }
  }

  /** Bottom progress bar with the pause button; removed when off or nothing is translatable. */
  function paintBar({ done, total, paused, on }) {
    if (!on || !total) {
      bar?.remove();
      bar = null;
      return;
    }
    if (!bar) {
      bar = el('div', 'tp-bar');
      const btn = el('button', 'tp-bar-btn');
      btn.type = 'button';
      setClick(btn, () => actions.togglePause?.());
      bar.append(el('div', 'tp-bar-fill'), el('span', 'tp-bar-txt'), btn);
      root.appendChild(bar);
    }
    const [fill, txt, btn] = bar.children;
    fill.style.width = `${total ? Math.round(done * 100 / total) : 0}%`;
    txt.textContent = S.progress(done, total);
    btn.textContent = paused ? S.resumeGlyph : S.pauseGlyph;
    btn.title = paused ? S.resume : S.pause;
    bar.classList.toggle('done', done >= total);
  }

  /** Inline confirmation bar backed by shared confirmInline; resolves true on OK, false on cancel/replace/detach. */
  function ask(message, okText = S.askContinue) {
    const promise = confirmInline(root, { message, confirmLabel: okText, cancelLabel: S.askCancel });
    const dialog = root.lastChild;
    if (dialog?.classList?.contains?.('inline-confirmation')) {
      dialog.classList.add('tp-ask');
      const [title, confirmBtn, cancelBtn] = dialog.children;
      if (cancelBtn && confirmBtn) {
        cancelBtn.classList.add('ghost');
        dialog.replaceChildren(title, cancelBtn, confirmBtn);
      }
    }
    return promise;
  }

  return {
    root, flow, render, paintPage, paintResult, paintBlocks, paintBar, ask, zhOf, setError,
    setShow(mode) { root.dataset.show = mode; },
    clear() { cancelInlineConfirmation(root); flow.replaceChildren(); bar?.remove(); bar = null; },
  };
}
