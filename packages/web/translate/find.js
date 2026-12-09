const copy = Object.freeze({ query: '在本文中搜索', previous: '上一个', next: '下一个', close: '关闭', none: '无' });
const HIT = 'tpfind';
const CURRENT = 'tpfind-cur';

function findHits(doc, flow, units, query) {
  const needle = query.trim();
  if (!needle) return [];
  const pattern = new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'giu');
  const hits = [];
  for (const unit of units) {
    const anchor = unit.el;
    if (!anchor || !flow.contains(anchor) || unit.kind === 'asset') continue;
    if (unit.kind === 'page' && !unit.hit && !unit.en && !unit.zh) {
      // The translation queue has not painted this page yet. Its extracted text is still searchable.
      for (const match of (unit.text || '').matchAll(pattern)) hits.push({ anchor, offset: match.index });
      continue;
    }
    let scopes = Array.from(anchor.querySelectorAll('.tp-blk, .tp-figcap'))
      .filter((node) => !node.parentNode?.closest?.('.tp-blk, .tp-figcap'));
    if (!scopes.length) scopes = [anchor];
    for (const scope of scopes) {
      const sides = Array.from(scope.children).filter((node) => node.classList?.contains('tp-src'));
      for (const root of [scope, ...sides]) {
        if (typeof doc.createTreeWalker !== 'function' || typeof doc.createRange !== 'function') {
          const text = root === scope && sides.length
            ? Array.from(root.childNodes).filter((node) => !sides.includes(node)).map((node) => node.textContent).join('')
            : root.textContent;
          for (const match of text.matchAll(pattern)) hits.push({ anchor: root, offset: match.index });
          continue;
        }
        const nodes = [];
        let text = '';
        const walker = doc.createTreeWalker(root, 4); // NodeFilter.SHOW_TEXT
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
          const parent = node.parentElement;
          if (!parent || parent.closest('canvas, svg, script, style, button, .katex-html, .tp-figslot')) continue;
          if (root === scope && sides.includes(parent.closest('.tp-src'))) continue;
          text += node.nodeValue;
          nodes.push({ node, end: text.length });
        }
        let first = 0;
        let last = 0;
        for (const match of text.matchAll(pattern)) {
          const at = match.index;
          const end = at + match[0].length;
          while (nodes[first]?.end <= at) first++;
          while (nodes[last]?.end < end) last++;
          const range = doc.createRange();
          range.setStart(nodes[first].node, at - (nodes[first - 1]?.end ?? 0));
          range.setEnd(nodes[last].node, end - (nodes[last - 1]?.end ?? 0));
          hits.push({ anchor: scope, range, offset: at });
        }
      }
    }
  }
  return hits;
}

/** Find in the active translation stream without adding wrappers to its document content. */
export function createTranslationFind({ document: doc, window: win, host, flow, getUnits, onNavigate, setTimer, clearTimer,
  isVisible = () => false }) {
  let bar = null;
  let input;
  let count;
  let timer = null;
  let hits = [];
  let index = -1;
  let marked;
  let query = '';
  const highlights = win?.CSS?.highlights;
  const Highlight = win?.Highlight;

  function paint() {
    marked?.classList.remove('tp-find-current');
    marked = null;
    const current = hits[index];
    highlights?.delete(HIT);
    highlights?.delete(CURRENT);
    const visibleRange = current?.range?.getBoundingClientRect?.();
    const hiddenRange = visibleRange && !visibleRange.width && !visibleRange.height;
    if (typeof Highlight === 'function' && highlights) {
      const others = new Highlight();
      for (const [i, hit] of hits.entries()) if (i !== index && hit.range) others.add(hit.range);
      if (others.size) highlights.set(HIT, others);
      if (current?.range && !hiddenRange) highlights.set(CURRENT, new Highlight(current.range));
    }
    if (current && (!current.range || hiddenRange || !highlights || typeof Highlight !== 'function')) {
      marked = current.anchor;
      marked.classList.add('tp-find-current');
    }
    if (count) count.textContent = query ? (hits.length ? `${index + 1}/${hits.length}` : copy.none) : '';
  }

  function go(delta) {
    if (!hits.length) return;
    index = (index + delta + hits.length) % hits.length;
    const { anchor, range } = hits[index];
    const rect = range?.getBoundingClientRect?.();
    const target = rect?.height || rect?.width ? rect : anchor.getBoundingClientRect();
    const viewport = flow.getBoundingClientRect();
    flow.scrollTop += target.top - viewport.top - viewport.height * 0.35;
    onNavigate?.();
    paint();
  }

  function update({ navigate = false } = {}) {
    if (!bar || (!navigate && timer !== null)) return;
    if (timer !== null) clearTimer(timer);
    timer = null;
    const next = input.value.trim();
    const previous = next === query ? hits[index] : null;
    query = next;
    hits = findHits(doc, flow, getUnits(), query);
    const retained = previous ? hits.findIndex(({ anchor, range, offset }) => anchor === previous.anchor
      && range?.startContainer === previous.range?.startContainer && offset === previous.offset) : -1;
    index = hits.length ? (retained < 0 ? Math.min(Math.max(index, 0), hits.length - 1) : retained) : -1;
    if (navigate && index >= 0) { index = 0; go(0); }
    else paint();
  }

  function close() {
    if (!bar) return;
    if (timer !== null) clearTimer(timer);
    timer = null;
    query = '';
    hits = [];
    index = -1;
    paint();
    bar.remove();
    bar = input = count = null;
  }

  function open() {
    if (bar) { input.focus(); input.select?.(); return; }
    bar = doc.createElement('div');
    bar.setAttribute('id', 'tpfindbar');
    bar.setAttribute('role', 'search');
    input = doc.createElement('input');
    for (const [name, value] of Object.entries({ type: 'search', placeholder: copy.query, 'aria-label': copy.query,
      autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false' })) input.setAttribute(name, value);
    count = doc.createElement('span');
    count.setAttribute('id', 'tpfindn');
    count.setAttribute('aria-live', 'polite');
    bar.append(input, count);
    for (const [symbol, label, run] of [['↑', copy.previous, () => go(-1)], ['↓', copy.next, () => go(1)], ['×', copy.close, close]]) {
      const button = doc.createElement('button');
      button.setAttribute('type', 'button');
      button.setAttribute('title', label);
      button.setAttribute('aria-label', label);
      button.textContent = symbol;
      button.addEventListener('click', run);
      bar.appendChild(button);
    }
    input.addEventListener('input', (event) => {
      if (event.isComposing) return;
      if (timer !== null) clearTimer(timer);
      timer = setTimer(() => update({ navigate: true }), 120);
    });
    input.addEventListener('keydown', (event) => {
      if (event.isComposing) return;
      if (event.key === 'Enter') {
        event.preventDefault();
        if (input.value.trim() !== query) update({ navigate: true });
        else go(event.shiftKey ? -1 : 1);
      } else if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close();
      }
    });
    host.appendChild(bar);
    input.focus();
  }

  function shortcut(event) {
    if (event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey ||
        (!event.ctrlKey && !event.metaKey) || event.key?.toLowerCase() !== 'f' || !isVisible()) return;
    event.preventDefault();
    open();
  }

  const keyboard = win?.addEventListener ? win : doc;
  keyboard?.addEventListener?.('keydown', shortcut);
  return { open, close, update, dispose() { close(); keyboard?.removeEventListener?.('keydown', shortcut); } };
}
