// Shared test doubles for web unit tests: a minimal DOM, EventSource, WebSocket and timer queue.
// Not a test file itself (the runner only collects tests/*.test.mjs).

export const tick = () => new Promise((resolve) => setImmediate(resolve));
export const jsonResponse = (body, status = 200, headers = {}) => new Response(JSON.stringify(body), {
  status,
  headers: { 'Content-Type': 'application/json', ...headers },
});

export function createFakeClassList() {
  const classes = new Set();
  return {
    add(...names) { for (const n of names) if (n) classes.add(n); },
    remove(...names) { for (const n of names) classes.delete(n); },
    contains(name) { return classes.has(name); },
    toggle(name, force) {
      const next = force === undefined ? !classes.has(name) : Boolean(force);
      if (next) classes.add(name);
      else classes.delete(name);
      return next;
    },
    toArray() { return [...classes]; },
    get length() { return classes.size; },
  };
}

function matchesSimpleSelector(node, selector) {
  if (!node || node.nodeType !== 1) return false;
  const re = /([#.]?[A-Za-z_][\w-]*)|\[([\w-]+)(?:([~^$*|]?=)"?([^"\]]*)"?)?\]|(:not\(\[hidden\]\))/g;
  let matchedAny = false;
  let m;
  while ((m = re.exec(selector)) !== null) {
    matchedAny = true;
    if (m[5]) {
      if (node.hidden) return false;
      continue;
    }
    if (m[1]) {
      const tok = m[1];
      if (tok.startsWith('#')) {
        if (node.id !== tok.slice(1)) return false;
      } else if (tok.startsWith('.')) {
        if (!node.classList.contains(tok.slice(1))) return false;
      } else if (node.tagName !== tok.toUpperCase()) {
        return false;
      }
      continue;
    }
    const name = m[2];
    const op = m[3];
    const want = m[4];
    const have = name === 'hidden' ? (node.hidden ? '' : null) : node.getAttribute(name);
    if (have === null || have === undefined) return false;
    if (op === '=' && have !== want) return false;
    if (op === '^=' && !have.startsWith(want)) return false;
    if (op === '$=' && !have.endsWith(want)) return false;
    if (op === '*=' && !have.includes(want)) return false;
  }
  return matchedAny;
}

function matchesSelector(node, selector) {
  if (String(selector).includes(',')) return String(selector).split(',').some((one) => matchesSelector(node, one));
  const parts = String(selector).trim().split(/\s+/);
  if (!matchesSimpleSelector(node, parts[parts.length - 1])) return false;
  let cursor = node.parentNode;
  for (let i = parts.length - 2; i >= 0; i--) {
    while (cursor && !matchesSimpleSelector(cursor, parts[i])) cursor = cursor.parentNode;
    if (!cursor) return false;
    cursor = cursor.parentNode;
  }
  return true;
}

export function findAll(root, predicate) {
  const out = [];
  const stack = [root];
  while (stack.length > 0) {
    const cur = stack.shift();
    if (!cur) continue;
    if (predicate(cur)) out.push(cur);
    for (const child of cur.children ?? []) stack.push(child);
  }
  return out;
}

export function createFakeNode(tagName, ownerDocument) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  let innerHTMLWrites = 0;
  let innerHTMLValue = '';
  let ownText = '';
  const classList = createFakeClassList();
  const style = {
    setProperty(name, value) { style[name] = String(value); },
    removeProperty(name) { delete style[name]; },
    getPropertyValue(name) { return style[name] ?? ''; },
  };
  const dataset = new Proxy({}, {
    get(_t, key) {
      if (typeof key !== 'string') return undefined;
      const attr = `data-${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
      return attrs.has(attr) ? attrs.get(attr) : undefined;
    },
    set(_t, key, value) {
      const attr = `data-${String(key).replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
      attrs.set(attr, String(value));
      return true;
    },
    deleteProperty(_t, key) {
      attrs.delete(`data-${String(key).replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`);
      return true;
    },
  });

  const node = {
    nodeType: 1,
    tagName: String(tagName).toUpperCase(),
    nodeName: String(tagName).toUpperCase(),
    ownerDocument,
    parentNode: null,
    children,
    childNodes: children,
    id: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    checked: false,
    value: '',
    files: [],
    title: '',
    type: '',
    href: '',
    src: '',
    scrollTop: 0,
    scrollLeft: 0,
    clientHeight: 400,
    clientWidth: 600,
    scrollHeight: 600,
    scrollWidth: 600,
    offsetWidth: 600,
    offsetHeight: 400,
    blurred: 0,
    focused: 0,
    clicked: 0,
    classList,
    style,
    dataset,
    contentWindow: null,
    get isConnected() {
      let cur = node;
      while (cur.parentNode) cur = cur.parentNode;
      return cur === ownerDocument?.documentElement || cur === ownerDocument?.body || cur === ownerDocument?.head;
    },
    get firstChild() { return children[0] ?? null; },
    get lastChild() { return children[children.length - 1] ?? null; },
    get firstElementChild() { return children.find((c) => c.nodeType === 1) ?? null; },
    get nextSibling() {
      const siblings = node.parentNode?.children ?? [];
      return siblings[siblings.indexOf(node) + 1] ?? null;
    },
    get className() { return classList.toArray().join(' '); },
    set className(val) {
      for (const existing of classList.toArray()) classList.remove(existing);
      for (const token of String(val ?? '').split(/\s+/)) {
        if (token) classList.add(token);
      }
    },
    get textContent() {
      return ownText + children.map((c) => c.textContent ?? '').join('');
    },
    set textContent(val) {
      for (const existing of children.splice(0)) existing.parentNode = null;
      ownText = String(val ?? '');
    },
    get innerText() { return node.textContent; },
    get innerHTML() { return innerHTMLValue; },
    set innerHTML(val) {
      innerHTMLWrites++;
      innerHTMLValue = String(val ?? '');
    },
    get innerHTMLWrites() { return innerHTMLWrites; },
    setAttribute(name, value) {
      const str = String(value);
      attrs.set(name, str);
      if (name === 'id') node.id = str;
      if (name === 'class') node.className = str;
      if (name === 'hidden') node.hidden = true;
    },
    getAttribute(name) {
      if (name === 'id' && node.id) return node.id;
      if (name === 'class') return node.className || null;
      return attrs.has(name) ? attrs.get(name) : null;
    },
    hasAttribute(name) { return attrs.has(name) || (name === 'hidden' && node.hidden); },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'hidden') node.hidden = false;
    },
    get attributes() { return [...attrs.entries()].map(([name, value]) => ({ name, value })); },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = node;
      children.push(child);
      return child;
    },
    append(...items) {
      for (const item of items) {
        node.appendChild(typeof item === 'string' ? ownerDocument.createTextNode(item) : item);
      }
    },
    prepend(...items) {
      for (const item of items.reverse()) {
        const child = typeof item === 'string' ? ownerDocument.createTextNode(item) : item;
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = node;
        children.unshift(child);
      }
    },
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      const idx = ref ? children.indexOf(ref) : -1;
      child.parentNode = node;
      if (idx < 0) children.push(child);
      else children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) {
        children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    replaceChildren(...next) {
      for (const existing of children.splice(0)) existing.parentNode = null;
      ownText = '';
      for (const item of next) node.append(item);
    },
    replaceWith(other) {
      const parent = node.parentNode;
      if (!parent) return;
      parent.insertBefore(other, node);
      parent.removeChild(node);
    },
    remove() {
      if (node.parentNode) node.parentNode.removeChild(node);
    },
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === node) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    closest(selector) {
      let cur = node;
      while (cur && cur.nodeType === 1) {
        if (matchesSelector(cur, selector)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    matches(selector) { return matchesSelector(node, selector); },
    querySelector(selector) {
      return findAll(node, (n) => n !== node && matchesSelector(n, selector))[0] ?? null;
    },
    querySelectorAll(selector) {
      return findAll(node, (n) => n !== node && matchesSelector(n, selector));
    },
    getBoundingClientRect() {
      return { left: 0, top: 0, right: node.clientWidth, bottom: node.clientHeight, width: node.clientWidth, height: node.clientHeight, x: 0, y: 0 };
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      const evt = {
        type,
        target: node,
        currentTarget: node,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        stopImmediatePropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(evt);
      return evt;
    },
    dispatchEvent(evt) {
      for (const fn of [...(listeners.get(evt.type) ?? [])]) fn(evt);
      return !evt.defaultPrevented;
    },
    listenerCount(type) {
      if (type !== undefined) return listeners.get(type)?.size ?? 0;
      let total = 0;
      for (const set of listeners.values()) total += set.size;
      return total;
    },
    focus() { node.focused++; if (ownerDocument) ownerDocument.activeElement = node; },
    blur() { node.blurred++; if (ownerDocument?.activeElement === node) ownerDocument.activeElement = ownerDocument.body; },
    click() {
      node.clicked++;
      node.dispatch('click');
    },
    scrollTo(opts) {
      if (typeof opts === 'object' && opts) {
        if (typeof opts.top === 'number') node.scrollTop = opts.top;
        if (typeof opts.left === 'number') node.scrollLeft = opts.left;
      }
    },
    scrollIntoView() {},
  };
  return node;
}

export function createFakeTextNode(text, ownerDocument) {
  return {
    nodeType: 3,
    nodeName: '#text',
    ownerDocument,
    parentNode: null,
    children: [],
    textContent: String(text ?? ''),
    get data() { return this.textContent; },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
  };
}

export function createFakeDocument({ visibilityState = 'visible' } = {}) {
  const byId = new Map();
  const listeners = new Map();
  const doc = {
    visibilityState,
    get hidden() { return doc.visibilityState === 'hidden'; },
    activeElement: null,
    createElement(tag) {
      return createFakeNode(tag, doc);
    },
    createElementNS(_ns, tag) {
      return createFakeNode(tag, doc);
    },
    createTextNode(text) {
      return createFakeTextNode(text, doc);
    },
    createDocumentFragment() {
      return createFakeNode('#fragment', doc);
    },
    register(id, tag = 'div', extra = {}) {
      const node = createFakeNode(tag, doc);
      node.id = id;
      Object.assign(node, extra);
      byId.set(id, node);
      doc.body.appendChild(node);
      return node;
    },
    getElementById(id) {
      if (byId.has(id)) return byId.get(id);
      return findAll(doc.documentElement, (n) => n.id === id)[0] ?? null;
    },
    querySelector(selector) { return doc.documentElement.querySelector(selector); },
    querySelectorAll(selector) { return doc.documentElement.querySelectorAll(selector); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      const evt = { type, target: doc, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...event };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(evt);
      return evt;
    },
    listenerCount(type) {
      if (type !== undefined) return listeners.get(type)?.size ?? 0;
      let total = 0;
      for (const set of listeners.values()) total += set.size;
      return total;
    },
  };
  doc.documentElement = createFakeNode('html', doc);
  doc.head = createFakeNode('head', doc);
  doc.body = createFakeNode('body', doc);
  doc.documentElement.appendChild(doc.head);
  doc.documentElement.appendChild(doc.body);
  doc.activeElement = doc.body;
  return doc;
}

export function createFakeEventSource(url) {
  const listeners = new Map();
  const source = {
    url,
    readyState: 0,
    closed: false,
    onmessage: null,
    onerror: null,
    onopen: null,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    emit(type, payload = {}) {
      if (source.closed) return;
      if (type === 'open') source.readyState = 1;
      const evt = { type, ...payload };
      const handler = source[`on${type}`];
      if (typeof handler === 'function') handler(evt);
      for (const fn of [...(listeners.get(type) ?? [])]) fn(evt);
    },
    close() {
      source.closed = true;
      source.readyState = 2;
    },
  };
  return source;
}

export function createFakeWebSocket(url) {
  const sock = {
    url,
    readyState: 0,
    sent: [],
    closed: false,
    closeCode: null,
    binaryType: 'blob',
    onopen: null,
    onmessage: null,
    onclose: null,
    onerror: null,
    send(data) {
      if (sock.readyState !== 1) throw new Error('InvalidStateError: socket not open');
      sock.sent.push(data);
    },
    close(code = 1000) {
      if (sock.closed) return;
      sock.closed = true;
      sock.closeCode = code;
      sock.readyState = 3;
    },
    open() {
      sock.readyState = 1;
      sock.onopen?.({ type: 'open' });
    },
    receive(data) {
      sock.onmessage?.({ type: 'message', data });
    },
    serverClose(code = 1006) {
      sock.readyState = 3;
      sock.closed = true;
      sock.onclose?.({ type: 'close', code });
    },
  };
  return sock;
}

/** Deterministic timer queue: install() patches setTimeout/clearTimeout/setInterval/clearInterval/Date.now. */
export function createFakeTimers({ startMs = 1_000_000 } = {}) {
  let now = startMs;
  let seq = 0;
  const pending = new Map();
  const saved = {};
  const api = {
    get now() { return now; },
    setTimeout(fn, ms = 0, ...args) {
      const id = ++seq;
      pending.set(id, { at: now + Math.max(0, Number(ms) || 0), fn, args, interval: null });
      return id;
    },
    clearTimeout(id) { pending.delete(id); },
    setInterval(fn, ms = 0, ...args) {
      const id = ++seq;
      const every = Math.max(1, Number(ms) || 0);
      pending.set(id, { at: now + every, fn, args, interval: every });
      return id;
    },
    clearInterval(id) { pending.delete(id); },
    advance(ms) {
      const target = now + ms;
      for (;;) {
        let nextId = null;
        let next = null;
        for (const [id, entry] of pending) {
          if (entry.at <= target && (!next || entry.at < next.at)) {
            next = entry;
            nextId = id;
          }
        }
        if (!next) break;
        now = next.at;
        if (next.interval) next.at += next.interval;
        else pending.delete(nextId);
        next.fn(...next.args);
      }
      now = target;
    },
    get pendingCount() { return pending.size; },
    install() {
      saved.setTimeout = globalThis.setTimeout;
      saved.clearTimeout = globalThis.clearTimeout;
      saved.setInterval = globalThis.setInterval;
      saved.clearInterval = globalThis.clearInterval;
      saved.now = Date.now;
      globalThis.setTimeout = api.setTimeout;
      globalThis.clearTimeout = api.clearTimeout;
      globalThis.setInterval = api.setInterval;
      globalThis.clearInterval = api.clearInterval;
      Date.now = () => now;
      return api;
    },
    uninstall() {
      if (!saved.setTimeout) return;
      globalThis.setTimeout = saved.setTimeout;
      globalThis.clearTimeout = saved.clearTimeout;
      globalThis.setInterval = saved.setInterval;
      globalThis.clearInterval = saved.clearInterval;
      Date.now = saved.now;
    },
  };
  return api;
}

export function createFakeWindow({ document: doc = createFakeDocument(), origin = 'http://127.0.0.1:18850' } = {}) {
  const listeners = new Map();
  const url = new URL(origin);
  const win = {
    document: doc,
    location: { origin: url.origin, protocol: url.protocol, host: url.host, hostname: url.hostname, port: url.port, pathname: '/', search: '', hash: '', href: `${url.origin}/` },
    navigator: { userAgent: 'node-test', maxTouchPoints: 0, onLine: true },
    innerWidth: 1280,
    innerHeight: 800,
    devicePixelRatio: 1,
    localStorage: createFakeStorage(),
    sessionStorage: createFakeStorage(),
    matchMedia: (q) => ({ media: q, matches: false, addEventListener() {}, removeEventListener() {} }),
    getSelection: () => ({ toString: () => '', removeAllRanges() {}, rangeCount: 0 }),
    requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      const evt = { type, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...event };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(evt);
      return evt;
    },
    listenerCount(type) {
      if (type !== undefined) return listeners.get(type)?.size ?? 0;
      let total = 0;
      for (const set of listeners.values()) total += set.size;
      return total;
    },
  };
  return win;
}

export function createFakeStorage() {
  const map = new Map();
  return {
    getItem(key) { return map.has(key) ? map.get(key) : null; },
    setItem(key, value) { map.set(key, String(value)); },
    removeItem(key) { map.delete(key); },
    clear() { map.clear(); },
    key(i) { return [...map.keys()][i] ?? null; },
    get length() { return map.size; },
  };
}
