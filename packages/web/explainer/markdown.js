// Single Markdown adapter for the Explainer module over shared/md-dom.js (createMarkdownDom:
// token-stream DOM construction with KaTeX, Mermaid, wikilinks and embeds). Without the pinned
// markdown-it global it falls back to plain paragraphs. Never assigns innerHTML. Post-processing
// adds code-block copy headers, wikilinks for the plain fallback, and image zoom.
import { createMarkdownDom } from '../shared/md-dom.js';
import { T } from './strings.js';

const WIKI_RE = /(!?)\[\[([^\]\n|]+)(?:\|([^\]\n]+))?\]\]/g;
const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|svg|avif|bmp)$/i;
const ABSOLUTE_SRC_RE = /^(?:[a-z][a-z0-9+.-]*:|\/)/i;
const SKIP_WIKI_TAGS = new Set(['CODE', 'PRE', 'A', 'BUTTON', 'SCRIPT', 'STYLE']);

function collectTextNodes(node, out) {
  for (const child of Array.from(node.childNodes ?? [])) {
    if (child.nodeType === 3) out.push(child);
    else if (child.nodeType === 1 && !SKIP_WIKI_TAGS.has(child.tagName)) collectTextNodes(child, out);
  }
  return out;
}

export function createMarkdownRenderer({
  markdownDom = null,
  window: win = globalThis.window ?? null,
  kit,
  onImage = null,
  onCopy = null,
  onOpenFile = null,
} = {}) {
  if (!kit || typeof kit.el !== 'function') throw new TypeError('Expected a DOM kit.');
  const doc = kit.doc;
  let cachedMdDom = markdownDom;

  function resolveMarkdownDom() {
    if (cachedMdDom) return cachedMdDom;
    const markdownIt = win?.markdownit ?? globalThis.markdownit;
    if (typeof markdownIt === 'function') {
      cachedMdDom = createMarkdownDom({
        markdownIt,
        katex: win?.katex ?? globalThis.katex ?? null,
        document: doc,
      });
    }
    return cachedMdDom;
  }

  function plainNodes(source) {
    const frag = doc.createDocumentFragment();
    for (const para of source.split(/\n{2,}/)) {
      if (!para.trim()) continue;
      const p = kit.el('p', 'ex-plain');
      p.appendChild(doc.createTextNode(para));
      frag.appendChild(p);
    }
    return frag;
  }

  function linkWikis(container, { wiki, img }) {
    for (const textNode of collectTextNodes(container, [])) {
      const value = textNode.textContent ?? '';
      WIKI_RE.lastIndex = 0;
      if (!WIKI_RE.test(value)) continue;
      WIKI_RE.lastIndex = 0;
      const frag = doc.createDocumentFragment();
      let last = 0;
      let match;
      while ((match = WIKI_RE.exec(value)) !== null) {
        if (match.index > last) frag.appendChild(doc.createTextNode(value.slice(last, match.index)));
        const target = match[2].trim();
        const label = (match[3] || match[2]).trim();
        if (match[1] && typeof img === 'function' && IMAGE_EXT_RE.test(target)) {
          const image = kit.el('img', 'ex-embed');
          image.src = img(target);
          image.alt = label;
          frag.appendChild(image);
        } else if (typeof wiki === 'function') {
          const link = kit.button(label, 'ctl-xs cc-link ex-wikilink', target, wiki(target));
          link.setAttribute('data-wiki-target', target);
          frag.appendChild(link);
        } else {
          frag.appendChild(doc.createTextNode(match[0]));
        }
        last = match.index + match[0].length;
      }
      if (last < value.length) frag.appendChild(doc.createTextNode(value.slice(last)));
      const parent = textNode.parentNode;
      if (parent) {
        parent.insertBefore(frag, textNode);
        parent.removeChild(textNode);
      }
    }
  }

  function enhanceCode(container) {
    for (const pre of Array.from(container.querySelectorAll?.('pre') ?? [])) {
      if (pre.closest?.('.tp-mermaid') || pre.closest?.('.ex-code-wrap') || pre.classList?.contains?.('tp-ascii')) continue;
      const code = pre.querySelector?.('code');
      const langClass = Array.from(code?.classList?.toArray?.() ?? code?.classList ?? []).find((c) => String(c).startsWith('language-'));
      const lang = (pre.dataset?.lang || code?.dataset?.lang || (langClass ? String(langClass).slice(9) : '')).trim();
      const wrap = kit.el('div', 'ex-code-wrap');
      const head = kit.el('div', 'ex-code-hd');
      head.appendChild(kit.el('span', '', lang || T.codeLabel));
      head.appendChild(kit.button(T.copy, 'ctl-xs', T.copyCode, () => onCopy?.((code ?? pre).textContent ?? '', T.copiedCode)));
      pre.parentNode?.insertBefore(wrap, pre);
      wrap.append(head, pre);
    }
  }

  function wireImages(container, img) {
    for (const image of Array.from(container.querySelectorAll?.('img') ?? [])) {
      const src = image.getAttribute?.('src') ?? image.src ?? '';
      if (typeof img === 'function' && src && !ABSOLUTE_SRC_RE.test(src)) image.src = img(src);
      image.classList?.add?.('ex-zoomable');
      image.addEventListener?.('click', () => onImage?.(image.getAttribute?.('src') ?? image.src ?? '', image.alt || ''));
    }
  }

  function render(container, source, { wiki = null, img = null } = {}) {
    const value = typeof source === 'string' ? source : '';
    if (!value) return false;
    const mdDom = resolveMarkdownDom();
    let rich = false;
    if (mdDom && typeof mdDom.toNodes === 'function') {
      try {
        const href = typeof onOpenFile === 'function' ? (ref) => /^file:/i.test(ref) ? () => onOpenFile(ref) : null : undefined;
        container.appendChild(mdDom.toNodes(value, { doc: true, latexDelims: true, wiki: wiki || undefined, img: img || undefined, href }));
        rich = true;
        // md-dom settles every diagram itself (failed ones are marked data-mmd-state="err").
        if (typeof mdDom.renderDiagrams === 'function') void mdDom.renderDiagrams(container);
      } catch {
        rich = false; // Visible degradation: the source is shown as plain paragraphs below.
      }
    }
    if (!rich) {
      container.appendChild(plainNodes(value));
      linkWikis(container, { wiki, img });
    }
    enhanceCode(container);
    wireImages(container, img);
    return rich;
  }

  return { render };
}
