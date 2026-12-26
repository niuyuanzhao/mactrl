/* Isolated-view frame helper. The documents bundle inlines this classic script into the <head> of
   converted HTML, MHTML and notebook documents that render inside the opaque-origin sandboxed
   preview iframe, where the parent page can neither read the scroll position nor intercept clicks.

   Responsibilities:
   1. Mark block-level elements with data-ws-b="<index>" (a notebook cell counts as one block).
   2. Report which block sits under the 35% anchor line while the document scrolls.
   3. Scroll to a block (by index or by content signature) when the parent asks.
   4. Intercept link clicks so the document cannot navigate the workspace.

   Every message this script posts is untrusted data for the parent: page scripts in the sandbox
   can forge the same messages, so the parent uses them only for visual scrolling.

   Wire protocol (identical to the legacy helper):
     frame -> parent  {ws:'fh', t, ...}: ready{blocks}, pos{b,rel,sig,source}, gesture{},
                      goto_ack{id,ok}, ext{url}, open{rel}, sel{text,rect}, selclear{},
                      boxstart{x,y}, boxtext_res{id,text}
     parent -> frame  {ws:'fh', t, ...}: goto{id,b|sig,rel}, measure{}, boxtext{id,rect} */
(function () {
  'use strict';
  if (window.parent === window) return;

  var ANCHOR = 0.35;
  var SIG_CHARS = 80;
  var SCROLL_THROTTLE_MS = 150;
  var SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'IFRAME']);
  var BLOCK = new Set(['P', 'DIV', 'SECTION', 'ARTICLE', 'MAIN', 'HEADER',
    'FOOTER', 'ASIDE', 'NAV', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'UL', 'OL', 'LI',
    'DL', 'DT', 'DD', 'PRE', 'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'FIGURE',
    'FIGCAPTION', 'BLOCKQUOTE', 'HR', 'DETAILS', 'SUMMARY', 'CENTER', 'ADDRESS',
    'CAPTION', 'IMG']);

  /* Loose comparison key: lowercase letters and digits of any script. It must match the parent's
     key so rendered block text and Markdown source text compare on the same scale. */
  function looseKey(s) {
    return String(s || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
  }

  /* Block indexes are only stable within this view; cross-view placement uses block text. */
  var blockCount = 0;
  function markBlocks(root) {
    for (var i = 0; i < root.children.length; i++) {
      var el = root.children[i];
      if (SKIP.has(el.tagName)) continue;
      if (el.classList && el.classList.contains('jp-Cell')) {
        if (!el.hasAttribute('data-ws-b')) el.setAttribute('data-ws-b', blockCount++);
        continue;
      }
      if (BLOCK.has(el.tagName) && !el.hasAttribute('data-ws-b')) {
        el.setAttribute('data-ws-b', blockCount++);
      }
      markBlocks(el);
    }
  }

  function findAnchor() {
    var y = window.innerHeight * ANCHOR;
    var el = document.elementFromPoint(window.innerWidth / 2, y);
    if (!el) return null;
    var block = el.closest('[data-ws-b]');
    if (!block) return null;
    var rect = block.getBoundingClientRect();
    var rel = rect.height > 0 ? Math.max(0, Math.min(1, (y - rect.top) / rect.height)) : 0;
    return {
      b: parseInt(block.getAttribute('data-ws-b'), 10),
      rel: rel,
      sig: (block.textContent || '').replace(/\s+/g, ' ').trim().slice(0, SIG_CHARS),
    };
  }

  /* Smallest marked block containing the signature key; block keys are computed once because
     the sandboxed document content does not change after load. */
  var blockKeys = null;
  function findBySig(sig) {
    var q = looseKey(sig).slice(0, 24);
    if (q.length < 6) return null;
    if (!blockKeys) {
      blockKeys = [];
      var marked = document.querySelectorAll('[data-ws-b]');
      for (var i = 0; i < marked.length; i++) blockKeys.push([marked[i], looseKey(marked[i].textContent)]);
    }
    var best = null;
    var bestLen = Infinity;
    var bestAt = 0;
    for (var j = 0; j < blockKeys.length; j++) {
      var at = blockKeys[j][1].indexOf(q);
      if (at >= 0 && blockKeys[j][1].length < bestLen) {
        best = blockKeys[j][0];
        bestLen = blockKeys[j][1].length;
        bestAt = at;
      }
    }
    return best ? { el: best, frac: bestLen ? bestAt / bestLen : 0 } : null;
  }

  var posSource = 'prog';

  function scrollToBlock(block, rel) {
    var r = block.getBoundingClientRect();
    var targetY = r.top + window.scrollY + r.height * (rel || 0) - window.innerHeight * ANCHOR;
    posSource = 'prog';
    window.scrollTo({ top: Math.max(0, targetY), behavior: 'instant' });
  }

  function post(type, payload) {
    try {
      window.parent.postMessage(Object.assign({ ws: 'fh', t: type }, payload), '*');
    } catch (e) { /* The parent may be gone during unload. */ }
  }

  var scrollRaf = null;
  var scrollLastAt = 0;
  var scrollTrail = null;

  function userGesture(e) {
    if (!e.isTrusted) return;
    posSource = 'user';
    post('gesture', {});
  }
  ['wheel', 'touchstart', 'pointerdown', 'keydown'].forEach(function (type) {
    window.addEventListener(type, userGesture, { passive: true, capture: true });
  });

  function postPos(source) {
    scrollLastAt = Date.now();
    var anchor = findAnchor();
    if (anchor) post('pos', Object.assign(anchor, { source: source || posSource }));
  }

  /* Report the final user position before the gesture ends so a late report is not echoed as user. */
  window.addEventListener('scrollend', function () {
    if (posSource === 'user') postPos();
    posSource = 'prog';
  });

  function schedulePos() {
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(function () {
      scrollRaf = null;
      postPos();
    });
  }

  window.addEventListener('scroll', function () {
    var wait = SCROLL_THROTTLE_MS - (Date.now() - scrollLastAt);
    if (wait <= 0) {
      if (scrollTrail) {
        clearTimeout(scrollTrail);
        scrollTrail = null;
      }
      schedulePos();
    } else if (!scrollTrail) {
      scrollTrail = setTimeout(function () {
        scrollTrail = null;
        schedulePos();
      }, wait);
    }
  }, { passive: true });

  /* Links never navigate this frame: in-page anchors pass, web links and relative documents go
     to the parent, and every other scheme is dropped. */
  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a') : null;
    if (!a || !a.href) return;
    var href = a.getAttribute('href') || '';
    if (href.startsWith('#')) return;
    e.preventDefault();
    e.stopPropagation();
    if (/^https?:\/\//i.test(href)) post('ext', { url: href });
    else if (!/^[a-z][a-z0-9+.-]*:/i.test(href) && !href.startsWith('//')) post('open', { rel: href });
  }, true);

  /* Selection text and geometry only; the parent derives any file reference itself. */
  var selReportTimer = null;
  function reportSelection() {
    if (selReportTimer) {
      clearTimeout(selReportTimer);
      selReportTimer = null;
    }
    selReportTimer = setTimeout(function () {
      selReportTimer = null;
      var sel = window.getSelection ? window.getSelection() : null;
      var txt = sel ? String(sel.toString() || '').trim() : '';
      if (!sel || sel.isCollapsed || !sel.rangeCount || txt.length < 2) return;
      try {
        var r = sel.getRangeAt(0).getBoundingClientRect();
        if (!r || (!r.width && !r.height)) return;
        post('sel', {
          text: txt.slice(0, 4000),
          rect: { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height },
        });
      } catch (e) { /* A detached range has no geometry. */ }
    }, 20);
  }

  document.addEventListener('pointerdown', function (e) {
    if (e.altKey && e.button === 0) {
      e.preventDefault();
      e.stopPropagation();
      post('boxstart', { x: e.clientX, y: e.clientY });
      return;
    }
    post('selclear', {});
  }, true);
  document.addEventListener('mouseup', reportSelection, true);
  document.addEventListener('touchend', reportSelection, true);

  function collectTextInRect(rect) {
    if (!rect || typeof rect !== 'object') return '';
    var left = Number(rect.left) || 0;
    var top = Number(rect.top) || 0;
    var right = rect.right !== undefined ? Number(rect.right) : left + (Number(rect.width) || 0);
    var bottom = rect.bottom !== undefined ? Number(rect.bottom) : top + (Number(rect.height) || 0);
    var out = [];
    try {
      var root = document.body || document.documentElement;
      if (!root) return '';
      var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      var node;
      while ((node = walker.nextNode())) {
        var val = node.nodeValue;
        if (!val || !val.trim()) continue;
        var parent = node.parentElement;
        if (parent && SKIP.has(parent.tagName)) continue;
        var range = document.createRange();
        range.selectNodeContents(node);
        var tr = range.getBoundingClientRect();
        if (tr.right >= left && tr.left <= right && tr.bottom >= top && tr.top <= bottom &&
            (tr.width > 0 || tr.height > 0)) {
          out.push(val.trim());
        }
      }
    } catch (e) { /* Partial text is still useful. */ }
    return out.join(' ').slice(0, 4000);
  }

  window.addEventListener('message', function (e) {
    if (e.source !== window.parent || !e.data || e.data.ws !== 'fh') return;
    var data = e.data;
    if (data.t === 'goto') {
      var hit = null;
      if (Number.isInteger(data.b) && data.b >= 0) {
        var el = document.querySelector('[data-ws-b="' + data.b + '"]');
        if (el) hit = { el: el, frac: 0 };
      } else if (typeof data.sig === 'string') {
        hit = findBySig(data.sig);
      }
      if (hit && document.documentElement.clientHeight > 0) {
        scrollToBlock(hit.el, hit.frac || (Number(data.rel) || 0));
        postPos('prog');
      } else {
        hit = null;
      }
      post('goto_ack', { id: data.id, ok: Boolean(hit) });
    } else if (data.t === 'measure') {
      postPos('prog');
    } else if (data.t === 'boxtext') {
      post('boxtext_res', { id: data.id, text: collectTextInRect(data.rect) });
    }
  });

  window.addEventListener('DOMContentLoaded', function () {
    markBlocks(document.body);
    post('ready', { blocks: blockCount });
  });
})();
