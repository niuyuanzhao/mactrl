"""Static script, style, and page blobs that sub-port proxies inject into upstream responses.

Every blob is an ASCII constant without interpolation points, so injection cannot carry
request data into a page. Messages posted to the parent workspace page are fixed strings;
the parent verifies the source window, not an origin string. User-visible page and reply
text (legacy wording) lives in this package's ``messages.json``, rendered through ``CATALOG``.
"""

from __future__ import annotations

import json

from mpcore.catalog import MessageCatalog

CATALOG = MessageCatalog("mpworkspace.proxy")

# --- Bifrost narrow-viewport fix -----------------------------------------------------------
# Bifrost's time-range popover lays its preset buttons out in a horizontal scroller below
# 768px while each button is full width, so only the first preset is reachable on phones.
# These rules restore the desktop column layout on narrow viewports. Pure CSS; a fixed
# upstream renders identically with or without it.
BIFROST_NARROW_CSS = b"""<style id="ws-narrow-fix">
@media (max-width: 767px) {
  [data-radix-popper-content-wrapper] .flex-row.overflow-x-auto {
    flex-direction: column !important; overflow-x: visible !important; }
  [data-radix-popper-content-wrapper] > * { max-width: 100vw !important; }
  [data-radix-popper-content-wrapper] .flex-row.items-center { flex-wrap: wrap !important; }
}
</style>"""

# --- code-server title-bar buttons ---------------------------------------------------------
# Close / take-over-again / pop-out buttons placed inside VS Code's own 35px title bar (the
# iframe is cross-origin to the workspace page, so only the proxy can add them). When focus
# is inside the editor, keyboard events never reach the parent page, so these buttons are the
# only way out; if the title bar cannot be found the buttons fall back to fixed corner badges.
# - pointerdown/mousedown are bound in the capture phase: the title bar captures the pointer
#   on pointerdown for window dragging, so pointerup/click never reach the button.
# - position:relative + z-index on every button is required for mouse hits; without them the
#   drag region receives the events.
# - The button flashes red before posting, which separates "event reached the button" from
#   "parent did not act" on devices without a console.
CODE_CLOSE_JS = b"""<script id="ws-code-close">
(function () {
  var MSG = 'ws-code-close';
  function isCoarse() {
    try { return !!(window.matchMedia && matchMedia('(pointer: coarse)').matches); }
    catch (e) { return false; }
  }
  function flash(b) {
    b.style.background = '#e51400';
    b.style.color = '#fff';
    b.style.opacity = '1';
    setTimeout(function () {
      b.style.background = ''; b.style.color = ''; b.style.opacity = '.55';
    }, 350);
  }
  // glyph/msg/cls/title default to the close button; the reload button reuses the rest.
  function mk(side, glyph, msg, cls, title) {
    var b = document.createElement('div');
    b.className = cls || 'ws-code-x';
    b.textContent = glyph || '\\u2715';
    b.title = title || '\\u5173\\u95ed';
    b.setAttribute('role', 'button');
    b.style.cssText = 'width:35px;height:35px;line-height:35px;text-align:center;' +
      'cursor:pointer;opacity:.55;font-size:13px;-webkit-user-select:none;user-select:none;' +
      // position + z-index make the button the hit target instead of the drag region.
      'flex:0 0 auto;position:relative;z-index:10;';
    b.style.webkitTapHighlightColor = 'transparent';
    b.onmouseenter = function () { b.style.opacity = '1'; };
    b.onmouseleave = function () { b.style.opacity = '.55'; };
    // Touch and mouse; deduplicated because pointerup is followed by a synthetic click.
    // Visual feedback fires before postMessage on purpose.
    var last = 0;
    function fire(ev) {
      var now = Date.now();
      if (now - last < 600) return;
      last = now;
      if (ev && ev.preventDefault) ev.preventDefault();
      if (ev && ev.stopPropagation) ev.stopPropagation();
      flash(b);
      if (!msg && window.parent === window) {
        try { window.postMessage('ws-code-top-close', '*'); } catch (e) {}
      } else {
        try { parent.postMessage(msg || MSG, '*'); } catch (e) {}
      }
    }
    b.addEventListener('pointerdown', fire, true);
    b.addEventListener('mousedown', fire, true);
    b.addEventListener('click', fire);
    b.addEventListener('touchend', fire, { passive: false });
    b.dataset.side = side;
    return b;
  }
  // Take over again: the parent rebuilds the iframe, which performs a fresh claim.
  function mkReload() {
    return mk('right', '\\u21bb', 'ws-code-reload', 'ws-code-r', '\\u91cd\\u65b0\\u63a5\\u7ba1');
  }
  // Pop out: on desktop asks the parent to open the standalone code window; on touch opens a
  // top-level tab with rel="noopener" so the browser gives it an isolated content process.
  // Hidden inside the popped-out shell (popHidden) or when already top-level.
  var popHidden = false;
  var parentBar = false;
  var obs = null;
  var ro = null;
  var watched = [];
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    var r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    for (var n = el; n && n.nodeType === 1; n = n.parentElement) {
      var cs = getComputedStyle(n);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    }
    return true;
  }
  function clearBtns() {
    var list = document.querySelectorAll('.ws-code-x,.ws-code-r,.ws-code-p');
    for (var i = 0; i < list.length; i++) list[i].remove();
  }
  function popPaint() {
    var hide = popHidden || window.parent === window;
    var coarse = isCoarse();
    var ttl = coarse
      ? '\\u5728\\u65b0\\u6807\\u7b7e\\u9875\\u4e2d\\u6253\\u5f00'
      : '\\u5728\\u72ec\\u7acb\\u7a97\\u53e3\\u4e2d\\u6253\\u5f00';
    var list = document.querySelectorAll('.ws-code-p');
    for (var i = 0; i < list.length; i++) {
      list[i].style.display = hide ? 'none' : '';
      list[i].title = ttl;
      if (list[i].tagName === 'A') list[i].href = location.href;
    }
    var step = coarse ? 44 : 35;
    var rlist = document.querySelectorAll('.ws-code-r');
    for (var j = 0; j < rlist.length; j++) {
      if (rlist[j].dataset.corner === '1') {
        rlist[j].style.right = step + 'px';
      }
    }
    var plist = document.querySelectorAll('.ws-code-p');
    for (var k = 0; k < plist.length; k++) {
      if (plist[k].dataset.corner === '1') {
        plist[k].style.right = (step * 2) + 'px';
      }
    }
  }
  function mkPop() {
    var b = document.createElement('a');
    b.className = 'ws-code-p';
    b.textContent = '\\u29c9';
    b.href = location.href;
    b.target = '_blank';
    b.rel = 'noopener noreferrer';
    b.setAttribute('role', 'button');
    b.style.cssText = 'display:inline-block;text-decoration:none;color:inherit;' +
      'width:35px;height:35px;line-height:35px;text-align:center;' +
      'cursor:pointer;opacity:.55;font-size:13px;-webkit-user-select:none;user-select:none;' +
      'flex:0 0 auto;position:relative;z-index:10;';
    b.style.webkitTapHighlightColor = 'transparent';
    b.onmouseenter = function () { b.style.opacity = '1'; };
    b.onmouseleave = function () { b.style.opacity = '.55'; };
    var last = 0;
    function deskFire(ev) {
      var now = Date.now();
      if (now - last < 600) return;
      last = now;
      if (ev && ev.preventDefault) ev.preventDefault();
      if (ev && ev.stopPropagation) ev.stopPropagation();
      flash(b);
      try { parent.postMessage('ws-code-popout', '*'); } catch (e) {}
    }
    b.addEventListener('pointerdown', function (ev) {
      if (!isCoarse()) { deskFire(ev); return; }
      if (ev && ev.stopPropagation) ev.stopPropagation();
      b.href = location.href;
      flash(b);
    }, true);
    b.addEventListener('mousedown', function (ev) {
      if (!isCoarse()) { deskFire(ev); return; }
      if (ev && ev.stopPropagation) ev.stopPropagation();
    }, true);
    b.addEventListener('click', function (ev) {
      if (!isCoarse()) { deskFire(ev); return; }
      if (ev && ev.stopPropagation) ev.stopPropagation();
      b.href = location.href;
      // Let the native link open the isolated tab, then ask the parent to close the iframe.
      setTimeout(function () { try { parent.postMessage(MSG, '*'); } catch (e) {} }, 0);
    });
    b.addEventListener('touchend', function (ev) {
      if (!isCoarse()) deskFire(ev);
    }, { passive: false });
    b.dataset.side = 'right';
    setTimeout(popPaint, 0);
    return b;
  }
  function corner(side, b, off) {
    var sz = isCoarse() ? 44 : 35;
    b = b || mk(side);
    b.dataset.corner = '1';
    b.style.position = 'fixed';
    b.style.top = 'env(safe-area-inset-top, 0px)';
    b.style[side] = off || '0';
    b.style.width = sz + 'px';
    b.style.height = sz + 'px';
    b.style.lineHeight = sz + 'px';
    b.style.background = 'rgba(37,37,38,.9)';
    b.style.color = '#ddd';
    b.style.zIndex = '2147483647';
    b.style.opacity = '.9';
    document.body.appendChild(b);
    return b;
  }
  function watchTitlebar() {
    var tb = document.querySelector('.part.titlebar');
    if (!tb) return;
    var targets = [tb];
    for (var n = tb.parentElement; n && n !== document.body; n = n.parentElement) {
      targets.push(n);
      if (n.classList && n.classList.contains('split-view-view')) break;
    }
    var changed = targets.length !== watched.length;
    for (var i = 0; !changed && i < targets.length; i++) {
      if (targets[i] !== watched[i]) changed = true;
    }
    if (!changed) return;
    if (obs) obs.disconnect();
    if (ro) ro.disconnect();
    watched = targets;
    if (window.MutationObserver) {
      obs = new MutationObserver(function () { syncMount(false); });
      for (var j = 0; j < targets.length; j++) {
        obs.observe(targets[j], { attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
      }
    }
    if (window.ResizeObserver) {
      ro = new ResizeObserver(function () { syncMount(false); });
      ro.observe(tb);
    }
  }
  function mountCorners() {
    if (document.querySelector('.ws-code-x[data-corner="1"]')) {
      popPaint();
      return;
    }
    clearBtns();
    var step = isCoarse() ? 44 : 35;
    corner('left');
    corner('right', mkPop(), (step * 2) + 'px');
    corner('right', mkReload(), step + 'px');
    corner('right');
    popPaint();
  }
  function syncMount(allowCorner) {
    if (window.parent !== window && parentBar) {
      clearBtns();
      return true;
    }
    var dr = document.documentElement ? document.documentElement.getBoundingClientRect() : null;
    if (window.innerWidth <= 0 || window.innerHeight <= 0 || !dr || dr.width <= 0 || dr.height <= 0) {
      return false;
    }
    var l = document.querySelector('.part.titlebar .titlebar-left');
    var r = document.querySelector('.part.titlebar .titlebar-right');
    if (l && r) watchTitlebar();
    if (isVisible(l) && isVisible(r)) {
      var lx = l.querySelector('.ws-code-x');
      var rx = r.querySelector('.ws-code-x');
      if (!lx || !rx) {
        clearBtns();
        var bl = mk('left');
        var bp = mkPop();
        var br = mkReload();
        var bx = mk('right');
        if (isCoarse()) {
          bl.style.width = '44px'; bp.style.width = '44px';
          br.style.width = '44px'; bx.style.width = '44px';
        }
        l.insertBefore(bl, l.firstChild);
        r.appendChild(bp); r.appendChild(br); r.appendChild(bx);
      }
      popPaint();
      return true;
    }
    if (allowCorner || document.querySelector('.ws-code-x:not([data-corner="1"])')) {
      mountCorners();
      return true;
    }
    return false;
  }
  addEventListener('message', function (e) {
    if (e.source === parent && e.data && e.data.ws === 'code-host') {
      popHidden = !!e.data.win;
      parentBar = !!e.data.bar;
      syncMount(false);
    }
  });
  if (window.parent !== window) {
    try { parent.postMessage({ ws: 'code-ready' }, '*'); } catch (e) {}
  }
  if (window.matchMedia) {
    try { window.matchMedia('(pointer: coarse)').addEventListener('change', function () { syncMount(false); }); } catch (e) {}
  }
  var popT = 0;
  addEventListener('resize', function () {
    if (popT) return;
    popT = setTimeout(function () { popT = 0; syncMount(false); }, 180);
  });
  var tries = 0;
  var hiddenTries = 0;
  (function place() {
    if (window.parent !== window && parentBar) {
      clearBtns();
      return;
    }
    if (syncMount(false)) return;
    var hasTb = !!document.querySelector('.part.titlebar');
    if (hasTb) {
      hiddenTries++;
      if (hiddenTries >= 8) {
        syncMount(true);
        return;
      }
    }
    if (++tries > 60) {
      syncMount(true);
      return;
    }
    setTimeout(place, 250);
  })();
})();
</script>"""

# --- code-server exclusive takeover --------------------------------------------------------
# One VS Code instance at a time: every page load claims ownership through /__ws/code/claim,
# inherits the previous owner's workspace UI state, and the previous instance leaves.
# - Terminals and file edits survive on the server (ptyHost reattach, autoSave). Open editors,
#   cursors, and panel layout live in the browser's IndexedDB "vscode-web-state-db-*"
#   ItemTable, so the owner uploads that table periodically and on handover.
# - The DB name depends on the entry host, so the inherited rows are written into whichever
#   workspace DB VS Code opens: IDBFactory.open is wrapped and a readwrite transaction is
#   queued on the success event before VS Code's own handler runs. Pairing uses
#   pathname + folder, and the same browser never re-seeds its own (newer) state.
# - The proxy rewrites the workbench module tag to data-ws-gated; this script re-inserts it
#   after the claim answers (6s cap) so VS Code starts with the seeded DB.
# - After a successful claim every WebSocket URL carries ws_code_inst; the proxy refuses
#   sockets of displaced instances with close code 4409 and strips the parameter upstream.
# - Displacement is detected by a long poll on /__ws/code/owner (field "displaced") and on
#   visibility/focus/online; the displaced page hands over its last state and leaves.
CODE_TAKEOVER_JS = b"""<script id="ws-code-takeover">
(function () {
  var BASE = '/__ws/code/';
  var STATE = 'vscode-web-state-db-', GLOBAL = 'vscode-web-state-db-global';
  var MARKER = '__$__isNewStorageMarker';
  var inst = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
  var embedded = window.parent !== window;
  var q = new URLSearchParams(location.search);
  // Which folder this window shows. Unlike the DB name it does not depend on the
  // host the page came in through, so two machines agree on it.
  var key = location.pathname + '|' + (q.get('folder') || q.get('workspace') || '');
  var browser = '';
  try {
    browser = localStorage.getItem('ws-code-browser') || '';
    if (!browser) {
      browser = Math.random().toString(36).slice(2, 12);
      localStorage.setItem('ws-code-browser', browser);
    }
  } catch (e) {}
  var s = { db: null, owned: false, evicted: false, last: '', booted: false, snap: null, tuned: false };
  function tell(m) { try { if (embedded) parent.postMessage(m, '*'); } catch (e) {} }
  tell({ ws: 'code-inst', inst: inst });

  // Touch devices share a tight content-process memory cap. Before workbench.js reads
  // #vscode-workbench-web-configuration, inject lightweight configurationDefaults (no
  // client WebWorker extension host, no minimap/stickyScroll/breadcrumbs, at most 3 open
  // editor models). Desktop browsers and the on-disk settings remain untouched.
  function applyTouchDefaults() {
    if (s.tuned) return;
    var coarse = false;
    try { coarse = !!(window.matchMedia && matchMedia('(pointer: coarse)').matches); } catch (e) {}
    if (!coarse) return;
    var el = document.getElementById('vscode-workbench-web-configuration');
    if (!el) return;
    var raw = el.getAttribute('data-settings');
    if (!raw) return;
    try {
      var cfg = JSON.parse(raw);
      var defs = {
        'extensions.webWorker': false,
        'editor.minimap.enabled': false,
        'editor.stickyScroll.enabled': false,
        'breadcrumbs.enabled': false,
        'workbench.editor.limit.enabled': true,
        'workbench.editor.limit.value': 3,
        'workbench.editor.enablePreview': true,
        'editor.occurrencesHighlight': 'off',
        'editor.selectionHighlight': false,
        'editor.renderWhitespace': 'none',
        'editor.guides.bracketPairs': false,
        'editor.codeLens': false,
        'editor.lightbulb.enabled': 'off',
        'workbench.tips.enabled': false,
        'window.commandCenter': false
      };
      // Hide layoutControl only when embedded (the workspace provides its own bar on touch).
      // Top-level touch tabs keep VS Code's title bar so the injected buttons sit cleanly.
      if (embedded) defs['workbench.layoutControl.enabled'] = false;
      cfg.configurationDefaults = Object.assign(defs, cfg.configurationDefaults || {});
      el.setAttribute('data-settings', JSON.stringify(cfg));
      s.tuned = true;
    } catch (e) {}
  }
  applyTouchDefaults();

  // Our sockets say who we are, but only after the claim went through: a page
  // whose claim failed stays anonymous.
  var RawWS = window.WebSocket;
  function TaggedWS(url, protocols) {
    if (s.owned && typeof url === 'string') {
      url += (url.indexOf('?') < 0 ? '?' : '&') + 'ws_code_inst=' + inst;
    }
    return protocols === undefined ? new RawWS(url) : new RawWS(url, protocols);
  }
  TaggedWS.prototype = RawWS.prototype;
  ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) { TaggedWS[k] = RawWS[k]; });
  try { window.WebSocket = TaggedWS; } catch (e) {}

  // Seed the inherited state at the moment VS Code opens its workspace DB: our
  // success listener is registered before its onsuccess, so our readwrite
  // transaction is created first and its first read waits for it. That way the
  // seed lands in whatever DB it opens, whichever host we came in through.
  var rawOpen = IDBFactory.prototype.open;
  function seedInto(req, snap) {
    req.addEventListener('success', function () {
      var db = req.result;
      if (!db.objectStoreNames.contains('ItemTable')) return;
      var st = db.transaction('ItemTable', 'readwrite').objectStore('ItemTable');
      var kr = st.getAllKeys();
      kr.onsuccess = function () {
        kr.result.forEach(function (k) { if (k !== MARKER) st.delete(k); });
        snap.rows.forEach(function (r) { if (r[0] !== MARKER) st.put(r[1], r[0]); });
      };
    });
  }
  try {
    IDBFactory.prototype.open = function (name) {
      var req = rawOpen.apply(this, arguments);
      if (!s.db && typeof name === 'string' && name.indexOf(STATE) === 0 && name.indexOf(GLOBAL) !== 0) {
        s.db = name;
        if (s.snap) seedInto(req, s.snap);
        s.snap = null;
      }
      return req;
    };
  } catch (e) {}
  function readRows(name) {
    return new Promise(function (ok, no) {
      var r = rawOpen.call(indexedDB, name);
      r.onerror = function () { no(r.error); };
      r.onsuccess = function () {
        var db = r.result;
        if (!db.objectStoreNames.contains('ItemTable')) { db.close(); return ok([]); }
        var st = db.transaction('ItemTable', 'readonly').objectStore('ItemTable');
        var ks = st.getAllKeys(), vs = st.getAll();
        vs.onsuccess = function () {
          var rows = [];
          for (var i = 0; i < ks.result.length; i++) rows.push([ks.result[i], vs.result[i]]);
          db.close(); ok(rows);
        };
        vs.onerror = function () { db.close(); no(vs.error); };
      };
    });
  }
  function post(path, body, keepalive) {
    return fetch(BASE + path, { method: 'POST', credentials: 'same-origin', keepalive: !!keepalive,
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.json(); });
  }

  // The gate: VS Code starts only after the claim has answered (or 6s, whichever
  // comes first -- VS Code must always come up).
  var ready = new Promise(function (ok) {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ok);
    else ok();
  });
  function boot() {
    if (s.booted) return;
    s.booted = true;
    ready.then(function () {
      applyTouchDefaults();
      var tag = document.querySelector('script[data-ws-gated]');
      if (!tag) return;                         // not gated: VS Code starts by itself
      var sc = document.createElement('script');
      sc.type = 'module';
      sc.src = tag.getAttribute('data-ws-gated');
      tag.parentNode.insertBefore(sc, tag.nextSibling);
    });
  }
  function claim(n) {
    return post('claim', { inst: inst }).catch(function (e) {
      if (n <= 1) throw e;
      return new Promise(function (ok) { setTimeout(ok, 700); }).then(function () { return claim(n - 1); });
    });
  }
  var gate = setTimeout(boot, 6000);
  claim(3).then(function (j) {
    s.owned = true;
    var snap = j && j.snapshot;
    // Same browser: our own IndexedDB already holds that state or newer.
    if (snap && snap.key === key && snap.browser !== browser && snap.rows && snap.rows.length &&
        !s.db) s.snap = snap;
  }, function () {}).then(function () {
    clearTimeout(gate);
    boot();
    if (s.owned) watch();
  });

  // While we own it: keep a fresh copy of our workspace state on the server.
  function snapshot(final) {
    if (!s.db || !s.owned) return Promise.resolve();
    return readRows(s.db).then(function (rows) {
      var body = JSON.stringify(rows);
      if (!final && body === s.last) return;
      s.last = body;
      return post('state', { inst: inst, key: key, browser: browser, db: s.db, rows: rows,
                             final: !!final });
    }).catch(function () {});
  }
  var codeVisible = true;
  setInterval(function () {
    if (!s.evicted && !document.hidden && codeVisible) snapshot(false);
  }, 10000);
  function handover() {
    return snapshot(true)
      .then(function () { return post('released', { inst: inst }, true); })
      .catch(function () {});
  }

  // Someone else claimed: hand over the last state, then go. The workspace page
  // removes this iframe; if nobody does within 1.5s (no parent, or an old one),
  // leave by ourselves -- the timer dies with the document when the parent acts.
  function evicted() {
    if (s.evicted) return;
    s.evicted = true;
    handover().then(function () {
      tell('ws-code-evicted');
      setTimeout(function () { location.replace(BASE + 'evicted'); }, embedded ? 1500 : 0);
    });
  }
  // VS Code's own leave prompt would block that self-navigation.
  window.addEventListener('beforeunload', function (e) {
    if (s.evicted) e.stopImmediatePropagation();
  }, true);
  // The parent is about to replace us (reload button): hand over first.
  addEventListener('message', function (e) {
    if (embedded && e.source === parent && e.data && typeof e.data === 'object' && e.data.t === 'ws-code-vis') {
      var prev = codeVisible;
      codeVisible = !!e.data.open;
      if (prev && !codeVisible && !s.evicted) snapshot(false);
      return;
    }
    if (embedded && e.source === parent && e.data === 'ws-code-handover') {
      handover().then(function () { tell('ws-code-handed'); });
      return;
    }
    // Standalone top-level tab clicked X: hand over state, try window.close(), and fall back
    // to the release page so the browser unloads the editor and frees its memory.
    if (!embedded && e.source === window && e.data === 'ws-code-top-close') {
      if (s.evicted) return;
      s.evicted = true;
      handover().then(function () {
        try { window.close(); } catch (err) {}
        setTimeout(function () { location.replace(BASE + 'evicted?closed=1'); }, 150);
      });
    }
  });
  // Any other unload (VS Code reloading itself): say so, or the next claim waits
  // for a release that can never come.
  addEventListener('pagehide', function () {
    if (s.owned && !s.evicted) { try { post('released', { inst: inst }, true).catch(function () {}); } catch (e) {} }
  });
  function ask(now) {
    return fetch(BASE + 'owner?inst=' + inst + (now ? '&now=1' : ''),
                 { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; });
  }
  function watch() {
    if (s.evicted) return;
    ask(false).then(function (j) {
      if (j && j.owner === false) return evicted();
      setTimeout(watch, j ? 0 : 3000);
    }, function () { setTimeout(watch, 3000); });
  }
  // A page back from sleep may have missed the news; ask right away.
  function check() {
    if (s.owned && !s.evicted) {
      ask(true).then(function (j) { if (j && j.owner === false) evicted(); }, function () {});
    }
  }
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden') { if (!s.evicted) snapshot(false); }
    else check();
  });
  addEventListener('online', check);
  addEventListener('focus', check);
})();
</script>"""

# The workbench module tag in code-server's page; only this exact shape is gated.
CODE_WORKBENCH_TAG_PATTERN = rb'<script type="module" src="([^"]*/workbench/workbench\.js)"></script>'
CODE_WORKBENCH_CONFIG_MARKER = b"vscode-workbench-web-configuration"

# --- Service reload bridge (Bifrost / CPA / AIStudio2API pages) ----------------------------
# The parent cannot reload a cross-origin iframe without losing its route and query, so the
# page reloads itself on the parent's 'ws-svc-reload' message. It also reports every
# path/query change so the parent can restore the last route after an upstream error page.
# Only messages from the parent window are honoured.
SVC_RELOAD_NAMES = frozenset({"bifrost", "cpa", "a2a"})
SVC_RELOAD_JS = b"""<script id="ws-svc-reload">
(function () {
  if (window.parent === window) return;
  function report() {
    try {
      window.parent.postMessage({ ws: 'svc-href', href: location.pathname + location.search + location.hash }, '*');
    } catch (e) {}
  }
  ['pushState', 'replaceState'].forEach(function (k) {
    var orig = history[k];
    history[k] = function () {
      var r = orig.apply(this, arguments);
      report();
      return r;
    };
  });
  window.addEventListener('popstate', report);
  window.addEventListener('hashchange', report);
  window.addEventListener('message', function (e) {
    if (e.source !== window.parent || e.data !== 'ws-svc-reload') return;
    try { window.parent.postMessage('ws-svc-reloading', '*'); } catch (x) {}
    setTimeout(function () { location.reload(); }, 0);
  });
  report();
})();
</script>"""
SVC_RELOAD_TOKEN = b'id="ws-svc-reload"'

# --- Bifrost dashboard auto-refresh (pinned upstream build only) ---------------------------
# The shell routes below serve one SPA shell. The shell bytes, the entry tag, and the
# dashboard chunk are pinned by SHA-256; any other upstream build is relayed unchanged.
BIFROST_DASHBOARD_SHELLS = frozenset({"", "/login", "/workspace", "/workspace/dashboard"})
BIFROST_DASHBOARD_HTML_SHA256 = "8f54ac0db7e1779eb310cdc3642cda425a3bf230460a1ba53b7137aef6ec4fe0"
BIFROST_ENTRY_CHUNK = "/assets/index-C99PhBy1.js"
BIFROST_ENTRY_TAG = b'<script type="module" crossorigin src="' + BIFROST_ENTRY_CHUNK.encode() + b'"></script>'
BIFROST_DASHBOARD_CHUNK = "/assets/layout-Rx6RWnab.js"
BIFROST_DASHBOARD_PATCH_URL = BIFROST_DASHBOARD_CHUNK + "?ws-dashboard-refresh=1"
BIFROST_DASHBOARD_SHA256 = "c37059536e0217f69dc0fe20f9c792c928ae532fd525b7d38703b4973fc3f83a"
BIFROST_DASHBOARD_IMPORTMAP = (
    b'<script type="importmap">'
    + json.dumps({"imports": {BIFROST_DASHBOARD_CHUNK: BIFROST_DASHBOARD_PATCH_URL}}).encode()
    + b"</script>\n\t\t"
)
BIFROST_DASHBOARD_SPLICES = (
    # The useQuery arguments of each native dashboard query group (not PDF-export lazy queries).
    (b"Me(c,(0,J.useMemo)(()=>({skip:!t}),[t])),[f]=ie()",
     b"Me(c,(0,J.useMemo)(()=>({skip:!t}),[t]));wsDashboardRefresh(wsRefresh&&t,"
     b'[["getDimensionRankings",c]]);let [f]=ie()'),
    (b"fe(l,u),[_]=Se()",
     b'fe(l,u);wsDashboardRefresh(wsRefresh&&t,[["getMCPHistogram",l],["getMCPCostHistogram",l],'
     b'["getMCPTopTools",l]]);let [_]=Se()'),
    (b"Le(o,l),[m]=ue()",
     b'Le(o,l);wsDashboardRefresh(wsRefresh&&t,[["getModelRankings",s],["getLogsModelHistogram",o]]);let [m]=ue()'),
    (b"Te(C,w),[fe]=be()",
     b'Te(C,w);wsDashboardRefresh(wsRefresh&&t,[["getLogsHistogram",C],["getLogsTokenHistogram",C],'
     b'["getLogsCostHistogram",C],["getLogsModelHistogram",C],["getLogsLatencyHistogram",C],'
     b'["getLogsThroughputHistogram",C],["getLogsStats",C]]);let [fe]=be()'),
    (b"we(x,S),[re]=ge()",
     b'we(x,S);wsDashboardRefresh(wsRefresh&&t,[["getLogsProviderCostHistogram",x],["getLogsProviderTokenHistogram",x],'
     b'["getLogsProviderLatencyHistogram",x],["getLogsProviderThroughputHistogram",x]]);let [re]=ge()'),
)
BIFROST_DASHBOARD_PROPS_SPLICE = (b"{filters:e,active:t,", b"{filters:e,active:t,wsRefresh,")
BIFROST_DASHBOARD_PROPS_COUNT = 5
BIFROST_DASHBOARD_TABS = (b"overview", b"provider-usage", b"rankings", b"mcp", b"team-rankings",
                          b"customer-rankings", b"bu-rankings", b"project-rankings",
                          b"user-rankings", b"virtual-key-rankings", b"app-rankings")

# Refreshes the active dashboard subscriptions every 30s through the store's public
# RTK Query API, reusing the original arguments and cache keys (filters, charts, and scroll
# state are unchanged). Runs only for the 1h period on a visible dashboard route.
BIFROST_DASHBOARD_REFRESH_JS = rb'''
import {l as wsUseStore} from "./react-redux-DzaoOZyh.js";
import {t as wsBifrostApi} from "./baseApi-_k4QwxSu.js";
function wsDashboardRefresh(active, queries) {
    const store = wsUseStore();
    // RTK serializes these arguments by value too. Do not restart the timer on every render.
    const key = active && queries.every(([, arg]) => arg.filters?.period === "1h" &&
        !("start_time" in arg.filters) && !("end_time" in arg.filters)) ? JSON.stringify(queries) : "";
    (0, J.useLayoutEffect)(() => {
        if (!key) return;
        const specs = JSON.parse(key);
        let timer, paused = false, disposed = false;
        const owned = new Set();
        const visible = () => !document.hidden && !paused && !disposed &&
            /^\/workspace\/dashboard\/?$/.test(location.pathname);
        function stop() {
            clearTimeout(timer);
            // Never abort native requests; only cancel the ones started through initiate().
            for (const req of owned) req.abort();
        }
        function schedule() {
            clearTimeout(timer);
            if (visible() && !owned.size) timer = setTimeout(tick, 30000);
        }
        async function tick() {
            if (!visible() || owned.size) return;
            try {
                const entries = specs.map(([name, arg]) => [wsBifrostApi.endpoints[name], arg]);
                const state = store.getState();
                const ready = entries.map(([api, arg]) => api.select(arg)(state));
                // Skip while a query is loading, switching filters, or refreshing natively.
                if (ready.some(q => q.isLoading || q.isUninitialized)) return;
                for (const [api, arg] of entries) {
                    const req = store.dispatch(api.initiate(arg, {subscribe: false, forceRefetch: true}));
                    owned.add(req);
                }
            } finally {
                await Promise.allSettled(owned);
                owned.clear();
                schedule();
            }
        }
        function visibility() { if (visible()) schedule(); else stop(); }
        function leave() { paused = true; stop(); }
        function resume() { paused = false; schedule(); }
        document.addEventListener("visibilitychange", visibility);
        window.addEventListener("pagehide", leave);
        window.addEventListener("pageshow", resume);
        schedule();
        return () => {
            disposed = true;
            stop();
            document.removeEventListener("visibilitychange", visibility);
            window.removeEventListener("pagehide", leave);
            window.removeEventListener("pageshow", resume);
        };
    }, [store, key]);
}
'''

# --- CPA management auto-login ---------------------------------------------------------------
# The CPA management SPA only trusts its own client-side login state (stored with a key
# derived from host and user agent), so the proxy hands the management key to the page and
# lets the page fill and submit its own login form. Polls up to 30s (600 x 50ms) because the
# single-file bundle renders slowly in embedded web views, then stops after one attempt.
# React-controlled inputs need the prototype value setter plus an input event; the click is
# deferred one tick so the button is enabled. The button match covers the upstream UI's
# Chinese and English labels.
CPA_LOGIN_SEED_HEAD = b"<script>(function(){var K="
CPA_LOGIN_SEED_TAIL = (
    b";var n=0,done=false;"
    b"var t=setInterval(function(){"
    b"if(done||++n>600){clearInterval(t);return;}"
    b"var pw=document.querySelector('input[type=password]');"
    b"if(!pw)return;"
    b"done=true;clearInterval(t);"
    b"try{"
    b"var d=Object.getOwnPropertyDescriptor(pw.constructor.prototype,'value').set;"
    b"d.call(pw,K);"
    b"pw.dispatchEvent(new Event('input',{bubbles:true}));"
    b"var cb=document.querySelector('input[type=checkbox]');"
    b"if(cb&&!cb.checked)cb.click();"
    b"var b=[].slice.call(document.querySelectorAll('button'))"
    b".filter(function(x){return /\\u767b\\u5f55|\\u767b\\u5165|Login/.test(x.textContent);})[0];"
    b"if(b)setTimeout(function(){b.click();},60);"
    b"}catch(_){}"
    b"},50);})();</script>"
)
