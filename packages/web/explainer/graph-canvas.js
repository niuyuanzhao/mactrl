import { isElementVisible } from '../shared/clipboard.js';
import { loadClassicScript, resolveStaticAssetUrl } from '../shared/render.js';
import { T } from './strings.js';

// Parse a deliberately small grammar into arithmetic closures; no JavaScript evaluation.
const math = new Map(Object.entries({ abs: Math.abs, sqrt: Math.sqrt, sin: Math.sin, cos: Math.cos,
  tan: Math.tan, asin: Math.asin, acos: Math.acos, atan: Math.atan, sinh: Math.sinh, cosh: Math.cosh,
  tanh: Math.tanh, exp: Math.exp, ln: Math.log, log: Math.log, floor: Math.floor, ceil: Math.ceil, sign: Math.sign }));
const constants = new Map([['pi', Math.PI], ['e', Math.E]]);
const token = /\s*(?:(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[A-Za-z][A-Za-z0-9_]*|\*\*|[+*/^()-])/y;

export function compileSafeMathFn(expr, parameters, coordinates = 'x') {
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
    if (value === coordinates[0]) return (x) => x;
    if (coordinates.length > 1 && value === coordinates[1]) return (_x, y) => y;
    if (constants.has(value)) { const n = constants.get(value); return () => n; }
    if (value && /^[.\d]/.test(value) && Number.isFinite(Number(value))) {
      const n = Number(value);
      return () => n;
    }
    if (math.has(value)) {
      require('(');
      const arg = sum(), fn = math.get(value);
      require(')');
      return (x, y) => fn(arg(x, y));
    }
    if (parameters?.has(value)) return () => parameters.get(value).value;
    throw new SyntaxError('Unsupported identifier in arithmetic expression.');
  }
  function unary() {
    if (take('+')) return unary();
    if (take('-')) { const operand = unary(); return (x, y) => -operand(x, y); }
    const base = primary();
    if (!take('^')) return base;
    const exponent = unary();
    return (x, y) => base(x, y) ** exponent(x, y);
  }
  function binary(term, operators) {
    let fn = term();
    while (tok !== null && Object.hasOwn(operators, tok)) {
      const op = operators[tok];
      tok = next();
      const left = fn, right = term();
      fn = (x, y) => op(left(x, y), right(x, y));
    }
    return fn;
  }
  const product = () => binary(unary, { '*': (a, b) => a * b, '/': (a, b) => a / b });
  const sum = () => binary(product, { '+': (a, b) => a + b, '-': (a, b) => a - b });
  const evaluate = sum();
  if (tok !== null) throw new SyntaxError('Unexpected trailing token.');
  return evaluate;
}

const G = T.compute.graphControls;
const VIEW_ANGLE = [0.78, 0.62];
const VENDOR = '/static/vendor/dist/jsxgraphcore.js';
const PALETTE = ['#20b568', '#648bef', '#cb67aa'];
const DASHES = [[], [6, 4], [2, 4], [8, 3, 2, 3]];
const finite = Number.isFinite;
const fmt = (n) => finite(n) ? String(Number(n.toPrecision(4))) : '—';
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const validRange = (min, max, fallback) => finite(min) && finite(max) && max - min >= 1e-9
  && max - min <= 1e10 && Math.abs(min) <= 1e12 && Math.abs(max) <= 1e12 ? [min, max] : fallback;
const axisStyle = { strokeColor: '#515355', strokeWidth: 1, firstArrow: false, lastArrow: false, highlight: false,
  ticks: { minorTicks: 0, majorHeight: 0, label: { fontSize: 10, strokeColor: '#8c95a3', cssDefaultStyle: 'font-family: monospace' } } };
const axis3dStyle = { strokeColor: '#737a86', label: { strokeColor: '#b8bec8', fontSize: 10 } };

function parseParameters(params) {
  const parameters = new Map();
  for (const param of Array.isArray(params) ? params : []) {
    if (parameters.size === 6) break;
    const { name, min, max, value, step } = param ?? {};
    if (typeof name !== 'string' || !/^[A-Za-z][A-Za-z0-9_]*$/.test(name) || name === 'x'
      || math.has(name) || constants.has(name) || parameters.has(name)) continue;
    if (![min, max, value, step].every(finite)) continue;
    const span = max - min;
    if (!finite(span) || min >= max || value < min || value > max
      || step <= 0 || step / span > 1 + 8 * Number.EPSILON) continue;
    parameters.set(name, { min, max, value, step });
  }
  return parameters;
}

function preparePlots(graph, parameters) {
  if (!Array.isArray(graph.curves)) return [];
  return graph.curves.slice(0, 8).flatMap((curve, i) => {
    try {
      const type = curve.type ?? 'function';
      const compile = (expr, vars) => compileSafeMathFn(expr, parameters, vars);
      let parents;
      switch (type) {
        case 'function': parents = [compile(curve.expr, 'x')]; break;
        case 'implicit': case 'surface': parents = [compile(curve.expr, 'xy')]; break;
        case 'parametric': parents = [compile(curve.x, 't'), compile(curve.y, 't'), ...validRange(curve.tMin, curve.tMax, [0, 2 * Math.PI])]; break;
        case 'vector': parents = [[compile(curve.dx, 'xy'), compile(curve.dy, 'xy')]]; break;
        default: return [];
      }
      const dash = Array.isArray(curve.dash) ? curve.dash.slice(0, 8).filter((d) => finite(d) && d > 0 && d < 40) : [];
      const color = /^#[0-9a-f]{6}$/i.test(curve.color || '') ? curve.color : PALETTE[i] ?? '#929ba8';
      return [{ type, parents, color, label: String(curve.label || curve.short || curve.expr || type).slice(0, 120),
        short: String(curve.short || `y${i + 1}`).slice(0, 24), dash: dash.length ? dash : DASHES[curve.dashed ? 1 : Math.min(i, 3)] }];
    } catch { return []; }
  });
}

function mountParameters({ kit, host, board, parameters, win }) {
  const list = kit.el('div', 'cp-graph-params');
  const doc = kit.doc, motion = win.matchMedia?.('(prefers-reduced-motion: reduce)');
  const playing = new Map(), playButtons = [];
  let frame = null;
  const stopAll = () => { for (const active of playing.values()) active.stop(); };
  const hide = () => {
    if (!doc.hidden && isElementVisible(host)) return;
    stopAll();
    if (frame !== null) { win.cancelAnimationFrame(frame); frame = null; }
  };
  const reduce = () => {
    if (motion?.matches) stopAll();
    for (const button of playButtons) button.disabled = Boolean(motion?.matches);
  };
  const schedule = () => {
    if (frame !== null) return;
    frame = win.requestAnimationFrame(() => { frame = null; if (host.isConnected) board.update(); });
  };
  for (const [name, param] of parameters) {
    const { min, max, step } = param;
    const slider = board.create('htmlslider', [[0, 0], [min, param.value, max]], { name, step, withLabel: false, clip: false });
    const { rendNode: row, rendNodeForm: form, rendNodeRange: range, rendNodeOut: value, rendNodeLabel: label } = slider;
    row.classList.add('cp-graph-param');
    label.textContent = name;
    label.title = name;
    value.type = 'number'; value.min = range.min; value.max = range.max; value.step = range.step;
    value.setAttribute('aria-label', G.number(name));
    range.setAttribute('aria-label', name);
    // The library form's input handler redraws synchronously. Use its native controls,
    // but publish and update this board once per frame, not once per pointer event.
    form.addEventListener('input', (event) => {
      event.stopImmediatePropagation();
      if (event.target === range) { stop(); publish(); schedule(); }
    }, true);
    form.addEventListener('submit', (event) => event.preventDefault());
    range.addEventListener('pointerdown', () => stop());
    value.addEventListener('focus', () => stop());
    value.addEventListener('blur', commit);
    value.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== 'Escape') return;
      event.preventDefault();
      if (event.key === 'Escape') value.value = range.value;
      value.blur();
    });
    const play = kit.iconButton(['M6 3.5 12 8l-6 4.5z'], 'cp-chip cp-graph-param-play', G.play(name), toggle);
    const playIcon = play.firstChild, pauseIcon = kit.icon(['M6 4v8', 'M10 4v8']);
    const clock = board.create('point', [0, 0], { visible: false, name: '', fixed: true });
    playButtons.push(play);
    row.appendChild(play);
    list.appendChild(row);
    publish();

    function publish() { param.value = range.valueAsNumber; value.value = range.value; }
    function commit() {
      if (finite(value.valueAsNumber)) range.valueAsNumber = clamp(value.valueAsNumber, min, max);
      publish();
      schedule();
    }
    function showPlaying(active) {
      const text = active ? G.pause(name) : G.play(name);
      play.title = text;
      play.setAttribute('aria-label', text);
      play.classList.toggle('is-active', active);
      play.replaceChildren(active ? pauseIcon : playIcon);
    }
    function stop() {
      if (!playing.delete(clock)) return;
      showPlaying(false);
      if (!playing.size) board.stopAllAnimation();
    }
    function toggle() {
      if (playing.has(clock)) { stop(); return; }
      if (motion?.matches || doc.hidden || !isElementVisible(host)) return;
      const start = (param.value - min) / (max - min);
      const active = { stop };
      playing.set(clock, active);
      clock.moveAlong((elapsed) => {
        if (playing.get(clock) !== active) return NaN;
        if (doc.hidden || motion?.matches || !isElementVisible(host)) { stop(); return NaN; }
        const progress = (start + elapsed / 3000) % 2;
        range.valueAsNumber = clamp(min + (max - min) * (1 - Math.abs(1 - progress)), min, max);
        publish();
        if (frame !== null) { win.cancelAnimationFrame(frame); frame = null; }
        return [0, 0];
      });
      showPlaying(true);
    }
  }
  host.appendChild(list);
  doc.addEventListener('visibilitychange', hide);
  motion?.addEventListener?.('change', reduce);
  reduce();
  return { hide, dispose() {
    stopAll();
    if (frame !== null) win.cancelAnimationFrame(frame);
    doc.removeEventListener('visibilitychange', hide);
    motion?.removeEventListener?.('change', reduce);
  } };
}

export function renderGraphCanvas({ kit, graph, window: win = kit.doc.defaultView, registerCleanup } = {}) {
  if (!graph) return null;
  const parameters = parseParameters(graph.params);
  const plots = preparePlots(graph, parameters);
  if (!plots.length) return null;
  const is3d = plots.every((curve) => curve.type === 'surface');
  const series = plots.filter((curve) => is3d || curve.type !== 'surface');
  const samples = series.filter((curve) => curve.type === 'function');
  const [xMin, xMax] = validRange(graph.xMin, graph.xMax, [-5, 5]);
  const [yMin, yMax] = validRange(graph.yMin, graph.yMax, [-4, 4]);
  const zRange = validRange(graph.zMin, graph.zMax, [-4, 4]);
  const bounds = is3d ? [-4, 3, 4, -3] : [xMin, yMax, xMax, yMin];
  const host = kit.el('section', 'cp-grapher');
  host.setAttribute('data-role', 'compute-graph');
  const wrap = kit.el('div', 'cp-graph-wrap');
  const plot = kit.el('div', 'cp-graph-plot');
  plot.setAttribute('tabindex', '0');
  plot.setAttribute('aria-label', G.label(graph.title, series.map((c) => c.label).join('、'), is3d));
  const hud = kit.el('div', 'cp-graph-hud');
  const legend = kit.el('div', 'cp-graph-legend');
  for (const curve of series) {
    const item = kit.el('span', 'cp-legend-item');
    const mark = kit.el('span', `cp-legend-mark${curve.dash.length ? ' dashed' : ''}`);
    mark.style.color = curve.color;
    item.append(mark, kit.el('span', '', curve.label));
    legend.appendChild(item);
  }
  let board, vendor, view, controlState, observer, disposed = false;
  const controls = kit.el('div', 'cp-graph-controls');
  const reset = () => { board?.setBoundingBox(bounds); view?.setView(...VIEW_ANGLE); };
  for (const [label, title, act] of [['+', G.zoomIn, () => board?.zoomIn()], ['−', G.zoomOut, () => board?.zoomOut()],
    ['↺', G.reset, reset]]) {
    const button = kit.button(label, 'cp-chip cp-graph-button', title, act);
    button.setAttribute('aria-label', title);
    controls.appendChild(button);
  }
  hud.append(legend, controls);
  const readout = kit.el('div', 'cp-graph-readout', is3d ? G.rotate : G.drag);
  plot.addEventListener('keydown', (event) => {
    if (!board || event.target !== plot) return;
    const actions = { '+': 'zoomIn', '=': 'zoomIn', '-': 'zoomOut',
      ...(!is3d && { ArrowLeft: 'clickLeftArrow', ArrowRight: 'clickRightArrow', ArrowUp: 'clickUpArrow', ArrowDown: 'clickDownArrow' }) };
    if (event.key === 'Home') reset();
    else if (Object.hasOwn(actions, event.key)) board[actions[event.key]]();
    else return;
    event.preventDefault();
    event.stopPropagation();
  });
  wrap.append(plot, hud, readout);
  host.appendChild(wrap);
  const coordinates = samples.length ? kit.el('details', 'cp-graph-coordinates') : null;
  const table = coordinates ? kit.el('table') : null;
  if (coordinates) {
    coordinates.append(kit.el('summary', '', G.samples), table);
    coordinates.addEventListener('toggle', paintCoordinates);
    if (!parameters.size) host.appendChild(coordinates);
  }

  function paintCoordinates() {
    if (!coordinates?.open) return;
    const [a, , b] = board?.getBoundingBox() ?? bounds;
    const thead = kit.el('thead'), tbody = kit.el('tbody'), head = kit.el('tr');
    head.append(kit.el('th', '', 'x'), ...samples.map((c) => kit.el('th', '', c.short)));
    thead.appendChild(head);
    for (const x of [a, (a + b) / 2, b]) {
      const row = kit.el('tr');
      row.append(kit.el('td', '', fmt(x)), ...samples.map((c) => kit.el('td', '', fmt(c.parents[0](x)))));
      tbody.appendChild(row);
    }
    table.replaceChildren(thead, tbody);
  }
  function dispose() {
    if (disposed) return;
    disposed = true;
    observer?.disconnect();
    controlState?.dispose();
    if (board) { board.stopAllAnimation(); vendor.JSXGraph.freeBoard(board); board = null; }
  }
  registerCleanup?.(dispose);
  function mount(JXG) {
    if (disposed || !host.isConnected) return;
    vendor = JXG;
    board = JXG.JSXGraph.initBoard(plot, { boundingBox: bounds, axis: !is3d, showCopyright: false,
      showNavigation: false, showLogo: false, showInfobox: false, renderer: 'svg',
      pan: { enabled: !is3d, needShift: false }, zoom: { needShift: false },
      defaultAxes: { x: axisStyle, y: axisStyle }, grid: is3d ? false : { majorStep: 'auto', minorElements: 0,
        major: { strokeColor: '#fff', strokeOpacity: .065, strokeWidth: 1 } }, animationDelay: 32 });
    board.suspendUpdate();
    if (is3d) {
      view = board.create('view3d', [[-2, -2], [4, 4], [[xMin, xMax], [yMin, yMax], zRange]],
        { axesPosition: 'center', trackball: { enabled: true }, xAxis: axis3dStyle, yAxis: axis3dStyle, zAxis: axis3dStyle,
          xPlaneRear: { visible: false }, yPlaneRear: { visible: false }, zPlaneRear: { visible: false },
          az: { slider: { visible: false, start: VIEW_ANGLE[0] } }, el: { slider: { visible: false, start: VIEW_ANGLE[1] } },
          bank: { slider: { visible: false } } });
    }
    for (const curve of series) {
      const style = { strokeColor: curve.color, strokeWidth: 2, highlight: false, fixed: true };
      let element;
      switch (curve.type) {
        // Functiongraph constructs an internal JessieCode identity; use callbacks for both coordinates.
        case 'function': element = board.create('curve', [(x) => x, ...curve.parents], style); break;
        case 'implicit': element = board.create('implicitcurve', curve.parents, style); break;
        case 'parametric': element = board.create('curve', curve.parents, style); break;
        case 'vector': element = board.create('vectorfield', [...curve.parents, [xMin, 16, xMax], [yMin, 10, yMax]],
          { ...style, strokeWidth: 1.3, scale: 0.2 }); break;
        case 'surface': element = view.create('functiongraph3d', [...curve.parents, [xMin, xMax], [yMin, yMax]],
          { ...style, strokeWidth: .8, stepsU: 18, stepsV: 18 }); break;
      }
      if (curve.dash.length) (element.element2D ?? element).rendNode?.style.setProperty('stroke-dasharray', curve.dash.join(' '));
    }
    if (!is3d) {
      if (finite(graph.shadeFromX)) {
        const edge = (i) => () => board.getBoundingBox()[i];
        const left = () => { const [a, , b] = board.getBoundingBox(); return clamp(graph.shadeFromX, a, b); };
        board.create('polygon', [[left, edge(1)], [edge(2), edge(1)], [edge(2), edge(3)], [left, edge(3)]],
          { fillColor: '#22dd66', fillOpacity: .065, highlight: false, fixed: true, layer: 0, hasInnerPoints: false,
            withLines: false, vertices: { visible: false } });
      }
      const witness = graph.witness;
      if (witness && [witness.x, witness.y1, witness.y2].every(finite)) {
        const point = { size: 3, fixed: true, name: '', fillColor: '#f26d6d', strokeColor: '#141619', highlight: false };
        const a = board.create('point', [witness.x, witness.y1], point), b = board.create('point', [witness.x, witness.y2], point);
        board.create('segment', [a, b], { strokeColor: '#f26d6d', strokeWidth: 1.4, highlight: false, dash: 2 });
        board.create('text', [witness.x, (witness.y1 + witness.y2) / 2, String(witness.label || `x=${fmt(witness.x)}`).slice(0, 48)],
          { display: 'internal', parse: false, fontSize: 10, strokeColor: '#e6e8ec', offset: [8, 0], highlight: false, fixed: true });
      }
      if (samples.length) {
        plot.addEventListener('pointermove', (event) => {
          if (!board) return;
          const [, x] = new JXG.Coords(JXG.COORDS_BY_SCREEN, board.getMousePosition(event), board).usrCoords;
          readout.textContent = [`x=${fmt(x)}`, ...samples.map((c) => `${c.short}=${fmt(c.parents[0](x))}`)].join(' · ');
        });
        plot.addEventListener('pointerleave', () => { readout.textContent = G.drag; });
      }
    }
    if (parameters.size) controlState = mountParameters({ kit, host, board, parameters, win });
    if (coordinates) host.appendChild(coordinates);
    board.on('update', paintCoordinates);
    board.unsuspendUpdate();
    if (typeof win.MutationObserver === 'function') {
      observer = new win.MutationObserver(() => { if (!host.isConnected) dispose(); else controlState?.hide(); });
      for (let child = host; child.parentElement; child = child.parentElement) {
        observer.observe(child.parentElement, { childList: true, attributes: Boolean(controlState), attributeFilter: controlState ? ['hidden', 'style', 'inert'] : undefined });
      }
    }
  }
  if (win?.JXG || win?.location?.protocol?.startsWith('http')) {
    const ready = win.JXG ? Promise.resolve(win.JXG)
      : loadClassicScript(resolveStaticAssetUrl(VENDOR, win), { document: kit.doc, globalName: 'JXG' });
    ready.then(mount).catch((error) => {
      if (!disposed && host.isConnected) { dispose(); plot.textContent = G.failed; console.error('Unable to initialize JSXGraph.', error); }
    });
  }
  return host;
}
