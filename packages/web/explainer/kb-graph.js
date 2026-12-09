// Knowledge-base relationship graph: force-directed layout (repulsion + springs + centering) drawn
// with SVG nodes. Drag nodes, pan, wheel-zoom, hover highlights neighbours; auto-fit until the user
// takes over the view. Built only with createElementNS + textContent.
import { T } from './strings.js';
import { GRAPHITI_ENTITY_CATEGORY } from './wire.js';

const GROUP_COUNT = 8;

export function graphNoteText(data, query) {
  if (typeof data?.graphiti_error === 'string' && data.graphiti_error) return T.graphitiFailed(data.graphiti_error);
  if (data?.graphiti_active !== true) return '';
  if (data.graphiti_queried !== true) return T.graphitiNotQueried;
  const q = data.graphiti_query || query;
  const entities = (data.nodes || []).filter((n) => n?.category === GRAPHITI_ENTITY_CATEGORY).length;
  const facts = (data.edges || []).filter((e) => e && e.fact).length;
  if (!entities && !facts) return T.graphitiNoNew(q);
  return T.graphitiSummary(q, entities, facts);
}

export function buildGraphModel(data) {
  const nodes = (Array.isArray(data?.nodes) ? data.nodes : []).filter((n) => n && n.id !== undefined).map((n, i) => {
    const angle = i * 2.39996;
    const radius = 14 * Math.sqrt(i + 1);
    return { ...n, x: radius * Math.cos(angle), y: radius * Math.sin(angle), vx: 0, vy: 0, fixed: false };
  });
  const index = new Map(nodes.map((n, i) => [n.id, i]));
  const edges = (Array.isArray(data?.edges) ? data.edges : [])
    .filter((e) => e && index.has(e.source) && index.has(e.target))
    .map((e) => ({ s: index.get(e.source), t: index.get(e.target) }));
  const neighbors = nodes.map(() => new Set());
  for (const e of edges) {
    neighbors[e.s].add(e.t);
    neighbors[e.t].add(e.s);
  }
  const groupKey = (n) => String(n.id || '').split('/')[0] || n.category || '';
  const groups = [...new Set(nodes.map(groupKey))];
  for (const n of nodes) n.group = groups.indexOf(groupKey(n)) % GROUP_COUNT;
  return { nodes, edges, neighbors };
}

// One simulation tick; returns the decayed alpha.
export function stepForceLayout(model, alpha, random = Math.random) {
  const { nodes, edges } = model;
  for (let i = 0; i < nodes.length; i++) {
    const a = nodes[i];
    for (let j = i + 1; j < nodes.length; j++) {
      const b = nodes[j];
      let dx = a.x - b.x;
      let dy = a.y - b.y;
      let d2 = dx * dx + dy * dy;
      if (d2 < 1) {
        dx = random() - 0.5;
        dy = random() - 0.5;
        d2 = 1;
      }
      if (d2 > 160000) continue;
      const f = (2200 / d2) * alpha;
      const d = Math.sqrt(d2);
      a.vx += (dx / d) * f;
      a.vy += (dy / d) * f;
      b.vx -= (dx / d) * f;
      b.vy -= (dy / d) * f;
    }
  }
  for (const e of edges) {
    const a = nodes[e.s];
    const b = nodes[e.t];
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const d = Math.sqrt(dx * dx + dy * dy) || 1;
    const f = (d - 110) * 0.03 * alpha;
    a.vx += (dx / d) * f;
    a.vy += (dy / d) * f;
    b.vx -= (dx / d) * f;
    b.vy -= (dy / d) * f;
  }
  for (const a of nodes) {
    a.vx -= a.x * 0.006 * alpha;
    a.vy -= a.y * 0.006 * alpha;
    if (a.fixed) {
      a.vx = 0;
      a.vy = 0;
      continue;
    }
    a.vx *= 0.62;
    a.vy *= 0.62;
    a.x += a.vx;
    a.y += a.vy;
  }
  return alpha * 0.982;
}

export function mountKbGraph({
  container, data, kit, query = '', currentId = null, onOpenNote, onOpenProfile,
  requestFrame = (fn) => setTimeout(fn, 16), cancelFrame = (id) => clearTimeout(id), ResizeObserver: RO = globalThis.ResizeObserver ?? null,
}) {
  container.replaceChildren();
  const note = graphNoteText(data, query);
  if (note) container.appendChild(kit.el('div', 'ob-graph-note', note));
  const model = buildGraphModel(data);
  if (!model.nodes.length) {
    container.appendChild(kit.el('div', 'ob-empty-t', T.graphEmpty));
    return { stop() {}, svg: null, model };
  }
  const { nodes, edges, neighbors } = model;
  const svg = kit.svg('svg', { class: 'ob-gsvg', role: 'img', 'aria-label': T.graph });
  const g = kit.svg('g');
  const gEdges = kit.svg('g');
  const gNodes = kit.svg('g');
  g.append(gEdges, gNodes);
  svg.appendChild(g);
  container.appendChild(svg);
  const lines = edges.map(() => gEdges.appendChild(kit.svg('line', { class: 'ob-gedge' })));
  const nodeEls = nodes.map((n, i) => {
    const kind = n.node_type === 'thread' ? ' thread' : n.node_type === 'concept' ? ' concept' : '';
    const ng = kit.svg('g', { class: `ob-gnode g${n.group}${kind}${n.id === currentId ? ' cur' : ''}`, 'data-i': i, 'data-node-id': String(n.id) });
    const size = Math.sqrt(n.degree || 0) * 1.8;
    ng.appendChild(kit.svg('circle', { r: (3.5 + size).toFixed(1) }));
    const label = kit.svg('text', { class: 'ob-glabel', y: (14 + size).toFixed(1), 'text-anchor': 'middle' });
    label.textContent = String(n.title || '').slice(0, 24);
    ng.appendChild(label);
    gNodes.appendChild(ng);
    return ng;
  });

  let k = 1;
  let boxW = container.clientWidth || 400;
  let boxH = container.clientHeight || 400;
  let tx = boxW / 2;
  let ty = boxH / 2;
  let userView = false;
  let frame = 0;
  let alpha = 1;
  let raf = 0;
  let stopped = false;
  const applyView = () => {
    g.setAttribute('transform', `translate(${tx},${ty}) scale(${k})`);
    svg.classList.toggle('zoomed', k >= 1.3);
  };
  applyView();
  const autoFit = () => {
    if (userView) return;
    let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
    for (const a of nodes) {
      x0 = Math.min(x0, a.x); y0 = Math.min(y0, a.y); x1 = Math.max(x1, a.x); y1 = Math.max(y1, a.y);
    }
    const pad = 90;
    k = Math.min(1.8, Math.max(0.3, Math.min(boxW / (x1 - x0 + pad * 2), boxH / (y1 - y0 + pad * 2))));
    tx = boxW / 2 - ((x0 + x1) / 2) * k;
    ty = boxH / 2 - ((y0 + y1) / 2) * k;
    applyView();
  };
  const observer = typeof RO === 'function' ? new RO(() => {
    if (container.clientWidth > 0) boxW = container.clientWidth;
    if (container.clientHeight > 0) boxH = container.clientHeight;
  }) : null;
  observer?.observe(container);

  const paint = () => {
    edges.forEach((e, i) => {
      const a = nodes[e.s];
      const b = nodes[e.t];
      lines[i].setAttribute('x1', a.x.toFixed(1));
      lines[i].setAttribute('y1', a.y.toFixed(1));
      lines[i].setAttribute('x2', b.x.toFixed(1));
      lines[i].setAttribute('y2', b.y.toFixed(1));
    });
    nodes.forEach((a, i) => nodeEls[i].setAttribute('transform', `translate(${a.x.toFixed(1)},${a.y.toFixed(1)})`));
  };
  const tick = () => {
    if (stopped) return;
    alpha = stepForceLayout(model, alpha);
    paint();
    if (++frame % 6 === 0) autoFit();
    raf = alpha > 0.015 ? requestFrame(tick) : 0;
  };
  const reheat = (value) => {
    alpha = Math.max(alpha, value);
    if (!raf && !stopped) raf = requestFrame(tick);
  };
  paint();
  raf = requestFrame(tick);

  const toSim = (cx, cy) => {
    const rect = svg.getBoundingClientRect?.() ?? { left: 0, top: 0 };
    return { x: (cx - rect.left - tx) / k, y: (cy - rect.top - ty) / k };
  };
  let lastHover = -1;
  const setHover = (i) => {
    if (i === lastHover) return;
    lastHover = i;
    svg.classList.toggle('focus', i >= 0);
    nodeEls.forEach((el, j) => el.classList.toggle('hl', i >= 0 && (j === i || neighbors[i].has(j))));
    lines.forEach((ln, j) => ln.classList.toggle('hl', i >= 0 && (edges[j].s === i || edges[j].t === i)));
  };
  const nodeIndexOf = (target) => {
    const ng = target?.closest?.('.ob-gnode');
    return ng ? Number(ng.getAttribute('data-i')) : -1;
  };
  let drag = null;
  const handlers = {
    pointerdown(event) {
      svg.setPointerCapture?.(event.pointerId);
      const i = nodeIndexOf(event.target);
      if (i >= 0) {
        drag = { kind: 'node', i, sx: event.clientX, sy: event.clientY, moved: false };
        nodes[i].fixed = true;
      } else {
        drag = { kind: 'pan', sx: event.clientX, sy: event.clientY, tx0: tx, ty0: ty, moved: false };
      }
    },
    pointermove(event) {
      if (!drag) {
        setHover(nodeIndexOf(event.target));
        return;
      }
      if (Math.hypot(event.clientX - drag.sx, event.clientY - drag.sy) > 3) {
        drag.moved = true;
        userView = true;
      }
      if (drag.kind === 'node') {
        const p = toSim(event.clientX, event.clientY);
        nodes[drag.i].x = p.x;
        nodes[drag.i].y = p.y;
        reheat(0.25);
      } else {
        tx = drag.tx0 + (event.clientX - drag.sx);
        ty = drag.ty0 + (event.clientY - drag.sy);
        applyView();
      }
    },
    pointerup() {
      if (!drag) return;
      const current = drag;
      drag = null;
      if (current.kind !== 'node') return;
      const nd = nodes[current.i];
      nd.fixed = false;
      if (current.moved) return;
      if (nd.node_type === 'concept' || nd.node_type === 'thread') onOpenProfile?.();
      else onOpenNote?.(nd.id);
    },
    pointerleave() {
      if (!drag) setHover(-1);
    },
    wheel(event) {
      event.preventDefault?.();
      userView = true;
      const rect = svg.getBoundingClientRect?.() ?? { left: 0, top: 0 };
      const mx = event.clientX - rect.left;
      const my = event.clientY - rect.top;
      const nk = Math.min(4, Math.max(0.25, k * Math.exp(-event.deltaY * 0.0015)));
      tx = mx - ((mx - tx) * nk) / k;
      ty = my - ((my - ty) * nk) / k;
      k = nk;
      applyView();
    },
  };
  handlers.pointercancel = handlers.pointerup;
  for (const [type, fn] of Object.entries(handlers)) svg.addEventListener(type, fn, type === 'wheel' ? { passive: false } : undefined);

  return {
    svg,
    model,
    stop() {
      stopped = true;
      if (raf) cancelFrame(raf);
      raf = 0;
      observer?.disconnect?.();
    },
  };
}
