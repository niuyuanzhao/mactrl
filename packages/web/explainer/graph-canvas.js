// Parse a deliberately small grammar into arithmetic closures; no JavaScript evaluation.
const math = new Map(Object.entries({ abs: Math.abs, sqrt: Math.sqrt, sin: Math.sin, cos: Math.cos,
  tan: Math.tan, asin: Math.asin, acos: Math.acos, atan: Math.atan, sinh: Math.sinh, cosh: Math.cosh,
  tanh: Math.tanh, exp: Math.exp, ln: Math.log, log: Math.log, floor: Math.floor, ceil: Math.ceil, sign: Math.sign }));
const token = /\s*(?:(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[A-Za-z][A-Za-z0-9_]*|\*\*|[+*/^()-])/y;

export function compileSafeMathFn(expr) {
  const source = String(expr ?? '').trim();
  if (!source || source.length > 1024) throw new SyntaxError('Expected a short arithmetic expression.');
  let pos = 0;
  function next() {
    if (pos === source.length) return null;
    token.lastIndex = pos;
    const match = token.exec(source);
    if (!match) throw new SyntaxError('Unsupported token in arithmetic expression.');
    pos = token.lastIndex;
    const value = match[0].trim();
    return value === '**' ? '^' : value;
  }
  let tok = next();
  const take = (expected) => {
    if (tok !== expected) return false;
    tok = next();
    return true;
  };
  const require = (expected) => { if (!take(expected)) throw new SyntaxError(`Expected ${expected}.`); };
  function primary() {
    if (take('(')) { const value = sum(); require(')'); return value; }
    const value = tok;
    tok = next();
    if (value === 'x') return (x) => x;
    if (value === 'pi') return () => Math.PI;
    if (value === 'e') return () => Math.E;
    if (value && /^[.\d]/.test(value) && Number.isFinite(Number(value))) {
      const n = Number(value);
      return () => n;
    }
    if (math.has(value)) {
      require('(');
      const arg = sum(), fn = math.get(value);
      require(')');
      return (x) => fn(arg(x));
    }
    throw new SyntaxError('Unsupported identifier in arithmetic expression.');
  }
  function unary() {
    if (take('+')) return unary();
    if (take('-')) { const operand = unary(); return (x) => -operand(x); }
    const base = primary();
    if (!take('^')) return base;
    const exponent = unary();
    return (x) => base(x) ** exponent(x);
  }
  function binary(term, operators) {
    let fn = term();
    while (tok !== null && Object.hasOwn(operators, tok)) {
      const op = operators[tok];
      tok = next();
      const left = fn, right = term();
      fn = (x) => op(left(x), right(x));
    }
    return fn;
  }
  const product = () => binary(unary, { '*': (a, b) => a * b, '/': (a, b) => a / b });
  const sum = () => binary(product, { '+': (a, b) => a + b, '-': (a, b) => a - b });
  const evaluate = sum();
  if (tok !== null) throw new SyntaxError('Unexpected trailing token.');
  return evaluate;
}

const PALETTE = ['#20b568', '#648bef', '#cb67aa'];
const DASHES = [[], [6, 4], [2, 4], [8, 3, 2, 3]];
const SURFACE = '#141619';
const finite = Number.isFinite;
const fmt = (n) => finite(n) ? String(Number(n.toPrecision(4))) : '—';
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

export function renderGraphCanvas({ kit, graph, window: win = kit.doc.defaultView, registerCleanup } = {}) {
  if (!Array.isArray(graph?.curves)) return null;
  const curves = graph.curves.slice(0, 8).flatMap((curve, i) => {
    try {
      const fn = compileSafeMathFn(curve.expr);
      const dash = Array.isArray(curve.dash) ? curve.dash.slice(0, 8).filter((d) => finite(d) && d > 0 && d < 40) : [];
      const color = /^#[0-9a-f]{6}$/i.test(curve.color || '') ? curve.color : PALETTE[i] ?? '#929ba8';
      return [{ fn, color, label: String(curve.label || curve.short || curve.expr).slice(0, 120),
        short: String(curve.short || `y${i + 1}`).slice(0, 24), dash: dash.length ? dash : DASHES[curve.dashed ? 1 : Math.min(i, 3)] }];
    } catch { return []; }
  });
  if (!curves.length) return null;
  const range = (a, b, fallback) => finite(a) && finite(b) && b - a >= 1e-9 && b - a <= 1e10 && Math.abs(a) <= 1e12 && Math.abs(b) <= 1e12 ? [a, b] : fallback;
  const initial = [...range(graph.xMin, graph.xMax, [-5, 5]), ...range(graph.yMin, graph.yMax, [-4, 4])];
  let bounds = initial, hover = null, drag = null;
  const host = kit.el('section', 'cp-grapher');
  host.setAttribute('data-role', 'compute-graph');
  const wrap = kit.el('div', 'cp-graph-wrap');
  const canvas = kit.el('canvas', 'cp-graph-canvas');
  canvas.setAttribute('tabindex', '0');
  canvas.setAttribute('aria-label', `${graph.title || '交互式函数图像'}：${curves.map((c) => c.label).join('、')}。方向键平移，+ / − 缩放，Home 重置。`);
  const hud = kit.el('div', 'cp-graph-hud');
  const legend = kit.el('div', 'cp-graph-legend');
  for (const curve of curves) {
    const item = kit.el('span', 'cp-legend-item');
    const mark = kit.el('span', `cp-legend-mark${curve.dash.length ? ' dashed' : ''}`);
    mark.style.color = curve.color;
    item.append(mark, kit.el('span', '', curve.label));
    legend.appendChild(item);
  }
  const controls = kit.el('div', 'cp-graph-controls');
  const reset = () => { bounds = initial; hover = null; paintCoordinates(); draw(); };
  for (const [label, title, action] of [['+', '放大', () => zoom(.75)], ['−', '缩小', () => zoom(4 / 3)], ['↺', '重置视图', reset]]) {
    const button = kit.button(label, 'cp-chip cp-graph-button', title, action);
    button.setAttribute('aria-label', title);
    controls.appendChild(button);
  }
  hud.append(legend, controls);
  const readout = kit.el('div', 'cp-graph-readout');
  const coordinates = kit.el('details', 'cp-graph-coordinates');
  const table = kit.el('table');
  coordinates.append(kit.el('summary', '', '查看取样坐标'), table);
  wrap.append(canvas, hud, readout);
  host.append(wrap, coordinates);
  const ctx = canvas.getContext?.('2d');

  function paintCoordinates() {
    if (!coordinates.open) return;
    const [a, b] = bounds;
    const thead = kit.el('thead'), tbody = kit.el('tbody'), head = kit.el('tr');
    head.append(kit.el('th', '', 'x'), ...curves.map((c) => kit.el('th', '', c.short)));
    thead.appendChild(head);
    for (const x of [a, (a + b) / 2, b]) {
      const row = kit.el('tr');
      row.append(kit.el('td', '', fmt(x)), ...curves.map((c) => kit.el('td', '', fmt(c.fn(x)))));
      tbody.appendChild(row);
    }
    table.replaceChildren(thead, tbody);
  }
  coordinates.addEventListener('toggle', paintCoordinates);

  function dimensions() { return [canvas.clientWidth || 360, canvas.clientHeight || 196]; }
  function draw() {
    const [xMin, xMax, yMin, yMax] = bounds;
    const [w, h] = dimensions();
    const dx = xMax - xMin, dy = yMax - yMin;
    const px = (x) => (x - xMin) * w / dx, py = (y) => (yMax - y) * h / dy;
    const wx = (x) => xMin + x * dx / w;
    readout.textContent = hover !== null ? [`x=${fmt(wx(hover))}`, ...curves.map((c) => `${c.short}=${fmt(c.fn(wx(hover)))}`)].join(' · ')
      : '拖拽平移 · 滚轮缩放';
    if (!ctx) return;
    const dpr = Math.min(win?.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(w * dpr)) canvas.width = Math.round(w * dpr);
    if (canvas.height !== Math.round(h * dpr)) canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = SURFACE;
    ctx.fillRect(0, 0, w, h);
    if (finite(graph.shadeFromX)) {
      const start = clamp(px(graph.shadeFromX), 0, w);
      ctx.fillStyle = 'rgba(34,221,102,.065)';
      ctx.fillRect(start, 0, w - start, h);
    }
    function ticks(min, max, desired) {
      const raw = (max - min) / desired, pow = 10 ** Math.floor(Math.log10(raw));
      const step = ([1, 2, 5, 10].find((value) => value >= raw / pow) ?? 10) * pow;
      const first = Math.ceil(min / step), last = Math.floor(max / step);
      return Array.from({ length: clamp(last - first + 1, 0, 30) }, (_, i) => (first + i) * step);
    }
    function line(x1, y1, x2, y2) { ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); }
    const vx = ticks(xMin, xMax, clamp(Math.floor(w / 54), 3, 12)), vy = ticks(yMin, yMax, 6);
    ctx.strokeStyle = 'rgba(255,255,255,.065)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (const x of vx) line(px(x), 0, px(x), h);
    for (const y of vy) line(0, py(y), w, py(y));
    ctx.stroke();
    ctx.strokeStyle = 'rgba(255,255,255,.26)';
    ctx.beginPath();
    if (xMin <= 0 && xMax >= 0) line(px(0), 0, px(0), h);
    if (yMin <= 0 && yMax >= 0) line(0, py(0), w, py(0));
    ctx.stroke();
    ctx.fillStyle = '#8c95a3';
    ctx.font = '10px ui-monospace, monospace';
    ctx.textAlign = 'center';
    for (const x of vx) if (x && px(x) > 14 && px(x) < w - 14) ctx.fillText(fmt(x), px(x), clamp(py(0) + 13, 14, h - 5));
    ctx.textAlign = 'right';
    for (const y of vy) if (y && py(y) > 16 && py(y) < h - 5) ctx.fillText(fmt(y), clamp(px(0) - 5, 28, w - 5), py(y) + 3);
    const n = clamp(Math.ceil(w * 1.25), 240, 1600);
    for (const curve of curves) {
      ctx.strokeStyle = curve.color;
      ctx.lineWidth = 2;
      ctx.setLineDash(curve.dash);
      ctx.beginPath();
      let previous = NaN;
      for (let i = 0; i <= n; i++) {
        const x = i * w / n, y = py(curve.fn(wx(x)));
        if (!finite(y) || Math.abs(y - h / 2) > 8 * h) { previous = NaN; continue; }
        if (!finite(previous) || Math.abs(previous - y) > h) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
        previous = y;
      }
      ctx.stroke();
    }
    function dot(x, y, color) {
      ctx.beginPath(); ctx.arc(x, y, 4, 0, 2 * Math.PI); ctx.fillStyle = color; ctx.fill();
      ctx.strokeStyle = SURFACE; ctx.lineWidth = 1.5; ctx.stroke();
    }
    const witness = graph.witness;
    if (witness && [witness.x, witness.y1, witness.y2].every(finite) && witness.x >= xMin && witness.x <= xMax) {
      const x = px(witness.x), y1 = py(witness.y1), y2 = py(witness.y2);
      ctx.strokeStyle = '#f26d6d'; ctx.lineWidth = 1.4; ctx.setLineDash([4, 3]);
      ctx.beginPath(); line(x, y1, x, y2); ctx.stroke(); ctx.setLineDash([]);
      dot(x, y1, '#f26d6d'); dot(x, y2, '#f26d6d');
      ctx.textAlign = x > w * .7 ? 'right' : 'left';
      ctx.fillStyle = '#e6e8ec';
      ctx.fillText(String(witness.label || `x=${fmt(witness.x)}`).slice(0, 48), x + (x > w * .7 ? -8 : 8), clamp((y1 + y2) / 2, 36, h - 8));
    }
    ctx.setLineDash([]);
    if (hover !== null) {
      ctx.strokeStyle = 'rgba(255,255,255,.22)'; ctx.lineWidth = 1; ctx.setLineDash([2, 3]);
      ctx.beginPath(); line(hover, 0, hover, h); ctx.stroke(); ctx.setLineDash([]);
      for (const curve of curves) {
        const y = py(curve.fn(wx(hover)));
        if (finite(y) && y >= 0 && y <= h) dot(hover, y, curve.color);
      }
    }
  }
  function apply(a, b, c, d) {
    if (![a, b, c, d].every((v) => finite(v) && Math.abs(v) <= 1e12) || b - a < 1e-9 || d - c < 1e-9 || b - a > 1e10 || d - c > 1e10) return;
    bounds = [a, b, c, d];
    paintCoordinates();
  }
  function zoom(factor, xRatio = .5, yRatio = .5) {
    const [a, b, c, d] = bounds, x = a + (b - a) * xRatio, y = d - (d - c) * yRatio;
    apply(x + (a - x) * factor, x + (b - x) * factor, y + (c - y) * factor, y + (d - y) * factor);
    draw();
  }
  canvas.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || drag) return;
    canvas.setPointerCapture?.(e.pointerId);
    drag = { x: e.clientX, y: e.clientY, id: e.pointerId, bounds };
  });
  canvas.addEventListener('pointermove', (e) => {
    const [w, h] = dimensions();
    hover = clamp(e.offsetX, 0, w);
    if (drag?.id === e.pointerId) {
      const [a, b, c, d] = drag.bounds;
      const dx = (e.clientX - drag.x) * (b - a) / w, dy = (e.clientY - drag.y) * (d - c) / h;
      apply(a - dx, b - dx, c + dy, d + dy);
    }
    draw();
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) canvas.addEventListener(type, () => { drag = null; });
  canvas.addEventListener('pointerleave', () => { hover = null; draw(); });
  canvas.addEventListener('wheel', (e) => {
    e.preventDefault();
    const [w, h] = dimensions();
    zoom(e.deltaY > 0 ? 1.15 : 1 / 1.15, clamp(e.offsetX / w, 0, 1), clamp(e.offsetY / h, 0, 1));
  }, { passive: false });
  canvas.addEventListener('keydown', (e) => {
    const [a, b, c, d] = bounds;
    const x = (b - a) * .1, y = (d - c) * .1;
    switch (e.key) {
      case '+': case '=': zoom(.75); break;
      case '-': zoom(4 / 3); break;
      case 'Home': reset(); break;
      case 'ArrowLeft': apply(a - x, b - x, c, d); break;
      case 'ArrowRight': apply(a + x, b + x, c, d); break;
      case 'ArrowDown': apply(a, b, c - y, d - y); break;
      case 'ArrowUp': apply(a, b, c + y, d + y); break;
      default: return;
    }
    e.preventDefault(); draw();
  });
  if (ctx && registerCleanup && typeof win?.ResizeObserver === 'function') {
    const observer = new win.ResizeObserver(draw);
    observer.observe(canvas);
    registerCleanup(() => observer.disconnect());
  } else if (ctx) win?.requestAnimationFrame?.(draw);
  draw();
  return host;
}
