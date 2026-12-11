// Isolated visual drag-and-preview Layout Studio modal + Stage 2 floating preview bar.
// Zero external dependencies, zero innerHTML writes; mutations stay inside draft until preview/save.

import {
  BOTH_PANES,
  DEFAULT_UI_PREFS,
  LAYOUT_PRESETS,
  MAIN_PANES,
  PANE_META,
  POP_PANES,
  cloneUiPrefs,
  describeLayoutNotes,
  normalizeUiPrefs,
  reorderItem,
} from '../shared/layout-prefs.js';

const DEFAULT_WIDTHS = Object.freeze({
  files: 224,
  term: 560,
  explain: 380,
  preview: 340,
});

const POP_LABELS = Object.freeze({
  files: '文件栏',
  preview: '预览栏',
});

const INTERACTIVE_TAGS = new Set(['BUTTON', 'INPUT', 'LABEL', 'SELECT', 'TEXTAREA', 'A']);

function makeEl(doc, tag, className, text) {
  const el = doc.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function makeButton(doc, label, className, attrs = {}) {
  const btn = makeEl(doc, 'button', className, label);
  btn.setAttribute('type', 'button');
  for (const [key, val] of Object.entries(attrs)) {
    if (val !== undefined && val !== null) btn.setAttribute(key, String(val));
  }
  return btn;
}

function clearChildren(node) {
  if (!node) return;
  if (typeof node.replaceChildren === 'function') {
    node.replaceChildren();
    return;
  }
  while (node.firstChild) node.removeChild(node.firstChild);
}

function arraysMatch(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function presetMatchesDraft(preset, draft) {
  const pl = preset?.layout;
  const dl = draft?.layout;
  if (!pl || !dl) return false;
  return (
    arraysMatch(pl.main_order, dl.main_order)
    && arraysMatch(pl.pop_order, dl.pop_order)
    && arraysMatch(pl.both_order, dl.both_order)
  );
}

function isInteractiveTarget(target, boundary) {
  let cur = target;
  while (cur && cur !== boundary) {
    if (INTERACTIVE_TAGS.has(cur.tagName)) return true;
    cur = cur.parentNode;
  }
  return false;
}

function buildWireframe(doc, paneId, extra = null) {
  const wire = makeEl(doc, 'div', `ls-wire ls-wire-${paneId}`);
  wire.setAttribute('aria-hidden', 'true');
  if (paneId === 'files') {
    for (const cls of ['w-80', 'w-65 indent', 'w-75 indent', 'w-55 indent', 'w-70']) {
      wire.appendChild(makeEl(doc, 'span', `ls-wire-line ${cls}`));
    }
  } else if (paneId === 'term') {
    const topbar = makeEl(doc, 'div', 'ls-wire-topbar');
    topbar.appendChild(makeEl(doc, 'span', 'ls-wire-dot'));
    topbar.appendChild(makeEl(doc, 'span', 'ls-wire-dot'));
    topbar.appendChild(makeEl(doc, 'span', 'ls-wire-bar'));
    wire.appendChild(topbar);
    const dock = extra?.sysDock || 'bottom';
    const split = makeEl(doc, 'div', `ls-wire-term-split is-dock-${dock}`);
    const body = makeEl(doc, 'div', 'ls-wire-prompt');
    body.appendChild(makeEl(doc, 'span', 'ls-wire-line w-60'));
    body.appendChild(makeEl(doc, 'span', 'ls-wire-line w-85'));
    body.appendChild(makeEl(doc, 'span', 'ls-wire-line w-45'));
    const sys = makeEl(doc, 'div', 'ls-wire-sys');
    sys.appendChild(makeEl(doc, 'span', 'ls-wire-sys-lbl', 'Shell'));
    split.appendChild(body);
    split.appendChild(sys);
    wire.appendChild(split);
  } else if (paneId === 'explain') {
    wire.appendChild(makeEl(doc, 'div', 'ls-wire-bubble is-q'));
    wire.appendChild(makeEl(doc, 'div', 'ls-wire-bubble is-a'));
    wire.appendChild(makeEl(doc, 'div', 'ls-wire-bubble is-a short'));
  } else if (paneId === 'preview') {
    const cols = makeEl(doc, 'div', 'ls-wire-split');
    const left = makeEl(doc, 'div', 'ls-wire-col');
    left.appendChild(makeEl(doc, 'span', 'ls-wire-line w-90'));
    left.appendChild(makeEl(doc, 'span', 'ls-wire-line w-70'));
    left.appendChild(makeEl(doc, 'span', 'ls-wire-line w-80'));
    const right = makeEl(doc, 'div', 'ls-wire-col');
    right.appendChild(makeEl(doc, 'span', 'ls-wire-line w-85'));
    right.appendChild(makeEl(doc, 'span', 'ls-wire-line w-65'));
    right.appendChild(makeEl(doc, 'span', 'ls-wire-line w-75'));
    cols.appendChild(left);
    cols.appendChild(right);
    wire.appendChild(cols);
  } else if (paneId === 'original' || paneId === 'translation') {
    wire.appendChild(makeEl(doc, 'span', 'ls-wire-line w-85'));
    wire.appendChild(makeEl(doc, 'span', 'ls-wire-line w-65'));
    wire.appendChild(makeEl(doc, 'span', 'ls-wire-line w-75'));
  }
  return wire;
}

export function createLayoutStudio(options = {}) {
  const {
    document: doc,
    window: win,
    getSaved,
    getWidths,
    onPreviewApply,
    onPreviewRevert,
    onSave,
    notify,
  } = options;

  if (!doc?.body) {
    throw new TypeError('createLayoutStudio requires a document with a body.');
  }

  let disposed = false;
  let modalOpen = false;
  let previewing = false;
  let saving = false;
  let saved = {
    prefs: cloneUiPrefs(DEFAULT_UI_PREFS),
    rev: 0,
    fileLabel: 'workspace-ui.yaml · 私有配置',
  };
  let draft = cloneUiPrefs(DEFAULT_UI_PREFS);
  let statusText = '';
  let statusError = false;
  let dragState = null;

  const cleanups = [];
  const handledPointerEvents = new WeakSet();

  function listen(target, type, fn, opts) {
    if (!target?.addEventListener) return () => {};
    target.addEventListener(type, fn, opts);
    const off = () => target.removeEventListener?.(type, fn, opts);
    cleanups.push(off);
    return off;
  }

  function readSaved() {
    const raw = typeof getSaved === 'function' ? getSaved() : null;
    const prefs = normalizeUiPrefs(raw?.prefs);
    const rev = Number.isFinite(raw?.rev) ? raw.rev : (raw?.rev ?? 0);
    const rawLabel = typeof raw?.fileLabel === 'string' && raw.fileLabel.trim()
      ? raw.fileLabel.trim()
      : 'workspace-ui.yaml · 私有配置';
    const fileLabel = rawLabel.includes('私有配置') ? rawLabel : `${rawLabel} · 私有配置`;
    return { prefs, rev, fileLabel };
  }

  function readWidths() {
    const raw = typeof getWidths === 'function' ? getWidths() : null;
    const out = { ...DEFAULT_WIDTHS };
    if (raw && typeof raw === 'object') {
      for (const pane of MAIN_PANES) {
        const val = Number(raw[pane]);
        if (Number.isFinite(val) && val > 0) out[pane] = val;
      }
    }
    return out;
  }

  function getGroupOrder(group) {
    if (group === 'main') return draft.layout.main_order;
    if (group === 'pop') return draft.layout.pop_order;
    if (group === 'both') return draft.layout.both_order;
    if (group === 'mobile') {
      return Array.isArray(draft.layout.mobile_tab_order)
        ? draft.layout.mobile_tab_order
        : draft.layout.main_order.slice();
    }
    return [];
  }

  function setGroupOrder(group, nextOrder) {
    if (group === 'main') draft.layout.main_order = nextOrder;
    else if (group === 'pop') draft.layout.pop_order = nextOrder;
    else if (group === 'both') draft.layout.both_order = nextOrder;
    else if (group === 'mobile') draft.layout.mobile_tab_order = nextOrder;
  }

  function setStatus(text = '', isError = false) {
    statusText = text;
    statusError = Boolean(isError && text);
    renderStatus();
  }

  // --- Root 1: Modal (#layout-studio) ---
  const modal = makeEl(doc, 'div', 'ws-layout-studio');
  modal.id = 'layout-studio';
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');
  modal.setAttribute('aria-label', '布局与面板顺序');
  modal.hidden = true;

  const panel = makeEl(doc, 'div', 'ls-panel');
  modal.appendChild(panel);

  // Header
  const header = makeEl(doc, 'div', 'ls-header');
  const titleWrap = makeEl(doc, 'div', 'ls-title-wrap');
  const titleEl = makeEl(doc, 'h2', 'ls-title', '布局与面板顺序');
  const filePill = makeEl(doc, 'span', 'ls-file-pill', saved.fileLabel);
  titleWrap.appendChild(titleEl);
  titleWrap.appendChild(filePill);
  const closeBtn = makeButton(doc, '×', 'ls-close', {
    'aria-label': '关闭',
    'data-action': 'close',
  });
  header.appendChild(titleWrap);
  header.appendChild(closeBtn);
  panel.appendChild(header);

  // Body
  const body = makeEl(doc, 'div', 'ls-body');
  panel.appendChild(body);

  // Presets row
  const presetsRow = makeEl(doc, 'div', 'ls-presets');
  const presetButtons = new Map();
  for (const preset of LAYOUT_PRESETS) {
    const btn = makeButton(doc, '', 'ls-preset', { 'data-preset': preset.id });
    btn.appendChild(makeEl(doc, 'span', 'ls-preset-name', preset.name));
    btn.appendChild(makeEl(doc, 'span', 'ls-preset-desc', preset.desc));
    listen(btn, 'click', () => {
      draft.layout.main_order = preset.layout.main_order.slice();
      draft.layout.pop_order = preset.layout.pop_order.slice();
      draft.layout.both_order = preset.layout.both_order.slice();
      setStatus('');
      renderAll();
    });
    presetButtons.set(preset.id, btn);
    presetsRow.appendChild(btn);
  }
  body.appendChild(presetsRow);

  // Stage 1: Main workspace 4 panes
  const mainSection = makeEl(doc, 'section', 'ls-section');
  mainSection.appendChild(makeEl(doc, 'h3', 'ls-section-title', '主工作台四栏'));
  const mainStage = makeEl(doc, 'div', 'ls-stage');
  mainStage.setAttribute('data-group', 'main');
  mainSection.appendChild(mainStage);
  const notesEl = makeEl(doc, 'ul', 'ls-notes');
  mainSection.appendChild(notesEl);
  body.appendChild(mainSection);

  // Stage 2: Preview subgrid (Popout + Bilingual Both)
  const subSection = makeEl(doc, 'section', 'ls-section');
  subSection.appendChild(makeEl(doc, 'h3', 'ls-section-title', '预览界面面板'));
  const subgrid = makeEl(doc, 'div', 'ls-subgrid');

  // Popout box
  const popBox = makeEl(doc, 'div', 'ls-subbox');
  const popHead = makeEl(doc, 'div', 'ls-subhead');
  popHead.appendChild(makeEl(doc, 'span', 'ls-subtitle', '独立预览窗口（Popout）'));
  const popSwapBtn = makeButton(doc, '左右互换', 'ls-swap-btn', { 'data-swap': 'pop' });
  popHead.appendChild(popSwapBtn);
  popBox.appendChild(popHead);
  const popStage = makeEl(doc, 'div', 'ls-stage');
  popStage.setAttribute('data-group', 'pop');
  popBox.appendChild(popStage);
  const popOpenLabel = makeEl(doc, 'label', 'ls-toggle ls-pop-toggle');
  const popOpenCheck = doc.createElement('input');
  popOpenCheck.setAttribute('type', 'checkbox');
  popOpenCheck.setAttribute('data-default-open', 'pop_files');
  popOpenCheck.type = 'checkbox';
  popOpenLabel.appendChild(popOpenCheck);
  popOpenLabel.appendChild(makeEl(doc, 'span', '', '默认展开文件栏'));
  popBox.appendChild(popOpenLabel);
  subgrid.appendChild(popBox);

  // Both box
  const bothBox = makeEl(doc, 'div', 'ls-subbox');
  const bothHead = makeEl(doc, 'div', 'ls-subhead');
  bothHead.appendChild(makeEl(doc, 'span', 'ls-subtitle', '双语并列阅读'));
  const bothSwapBtn = makeButton(doc, '左右互换', 'ls-swap-btn', { 'data-swap': 'both' });
  bothHead.appendChild(bothSwapBtn);
  bothBox.appendChild(bothHead);
  const bothStage = makeEl(doc, 'div', 'ls-stage');
  bothStage.setAttribute('data-group', 'both');
  bothBox.appendChild(bothStage);
  subgrid.appendChild(bothBox);

  subSection.appendChild(subgrid);
  body.appendChild(subSection);

  // Stage 2b: Independent Shell dock preferences (icon-only controls with tooltips)
  const SVG_NS = 'http://www.w3.org/2000/svg';
  function makeDockIcon(kind) {
    const svg = typeof doc.createElementNS === 'function' ? doc.createElementNS(SVG_NS, 'svg') : doc.createElement('svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', '15');
    svg.setAttribute('height', '15');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.4');
    svg.setAttribute('aria-hidden', 'true');
    const frame = typeof doc.createElementNS === 'function' ? doc.createElementNS(SVG_NS, 'rect') : doc.createElement('rect');
    frame.setAttribute('x', '1.8');
    frame.setAttribute('y', '2.4');
    frame.setAttribute('width', '12.4');
    frame.setAttribute('height', '11.2');
    frame.setAttribute('rx', '1.5');
    const fill = typeof doc.createElementNS === 'function' ? doc.createElementNS(SVG_NS, 'rect') : doc.createElement('rect');
    fill.setAttribute('fill', 'currentColor');
    fill.setAttribute('stroke', 'none');
    if (kind === 'left') {
      fill.setAttribute('x', '2.2'); fill.setAttribute('y', '2.8'); fill.setAttribute('width', '4.4'); fill.setAttribute('height', '10.4');
    } else if (kind === 'right') {
      fill.setAttribute('x', '9.4'); fill.setAttribute('y', '2.8'); fill.setAttribute('width', '4.4'); fill.setAttribute('height', '10.4');
    } else {
      fill.setAttribute('x', '2.2'); fill.setAttribute('y', '9.2'); fill.setAttribute('width', '11.6'); fill.setAttribute('height', '4');
    }
    svg.appendChild(frame);
    svg.appendChild(fill);
    return svg;
  }

  const sysSection = makeEl(doc, 'section', 'ls-section ls-sys-section');
  sysSection.appendChild(makeEl(doc, 'h3', 'ls-section-title', '独立 Shell 停靠'));
  const sysGrid = makeEl(doc, 'div', 'ls-sys-grid');

  const sysDockWrap = makeEl(doc, 'div', 'ls-sys-group');
  sysDockWrap.appendChild(makeEl(doc, 'span', 'ls-subtitle', '默认打开位置'));
  const sysDockBtns = makeEl(doc, 'div', 'ls-seg');
  const sysDockBtnMap = new Map();
  for (const [val, tip] of [['left', '默认停靠左侧'], ['bottom', '默认停靠底部'], ['right', '默认停靠右侧']]) {
    const b = makeButton(doc, '', 'ls-seg-btn ls-seg-icon', {
      'data-sys-default-dock': val,
      title: tip,
      'aria-label': tip,
    });
    b.appendChild(makeDockIcon(val));
    listen(b, 'click', () => {
      draft.layout.sys_shell_dock = val;
      setStatus('');
      renderAll();
    });
    sysDockBtnMap.set(val, b);
    sysDockBtns.appendChild(b);
  }
  sysDockWrap.appendChild(sysDockBtns);
  sysGrid.appendChild(sysDockWrap);

  const sysSideWrap = makeEl(doc, 'div', 'ls-sys-group');
  sysSideWrap.appendChild(makeEl(doc, 'span', 'ls-subtitle', '一键侧边落位'));
  const sysSideBtns = makeEl(doc, 'div', 'ls-seg');
  const sysSideBtnMap = new Map();
  for (const [val, tip] of [['left', '侧边优先左侧'], ['right', '侧边优先右侧']]) {
    const b = makeButton(doc, '', 'ls-seg-btn ls-seg-icon', {
      'data-sys-side': val,
      title: tip,
      'aria-label': tip,
    });
    b.appendChild(makeDockIcon(val));
    listen(b, 'click', () => {
      draft.layout.sys_shell_side = val;
      setStatus('');
      renderAll();
    });
    sysSideBtnMap.set(val, b);
    sysSideBtns.appendChild(b);
  }
  sysSideWrap.appendChild(sysSideBtns);
  sysGrid.appendChild(sysSideWrap);

  sysSection.appendChild(sysGrid);
  body.appendChild(sysSection);

  // Stage 3: Mobile tab order
  const mobileSection = makeEl(doc, 'section', 'ls-section ls-mobile-row');
  const mobileHead = makeEl(doc, 'div', 'ls-subhead');
  mobileHead.appendChild(makeEl(doc, 'h3', 'ls-section-title', '手机底栏顺序'));
  const mobileFollowLabel = makeEl(doc, 'label', 'ls-toggle ls-mobile-follow');
  const mobileFollowCheck = doc.createElement('input');
  mobileFollowCheck.setAttribute('type', 'checkbox');
  mobileFollowCheck.setAttribute('data-mobile-follow', 'true');
  mobileFollowCheck.type = 'checkbox';
  mobileFollowLabel.appendChild(mobileFollowCheck);
  mobileFollowLabel.appendChild(makeEl(doc, 'span', '', '跟随主工作台顺序'));
  mobileHead.appendChild(mobileFollowLabel);
  mobileSection.appendChild(mobileHead);
  const mobileStage = makeEl(doc, 'div', 'ls-stage ls-stage-pills');
  mobileStage.setAttribute('data-group', 'mobile');
  mobileStage.hidden = true;
  mobileSection.appendChild(mobileStage);
  body.appendChild(mobileSection);

  // Status line
  const statusEl = makeEl(doc, 'div', 'ls-status');
  statusEl.setAttribute('role', 'status');
  statusEl.hidden = true;
  panel.appendChild(statusEl);

  // Footer
  const footer = makeEl(doc, 'div', 'ls-footer');
  const resetBtn = makeButton(doc, '恢复默认', 'ls-btn ls-btn-ghost', { 'data-action': 'reset' });
  const footerRight = makeEl(doc, 'div', 'ls-footer-right');
  const cancelBtn = makeButton(doc, '取消', 'ls-btn', { 'data-action': 'cancel' });
  const previewBtn = makeButton(doc, '试看效果', 'ls-btn ls-btn-secondary', { 'data-action': 'preview' });
  const modalSaveBtn = makeButton(doc, '保存写入配置', 'ls-btn ls-btn-primary', { 'data-action': 'save' });
  footerRight.appendChild(cancelBtn);
  footerRight.appendChild(previewBtn);
  footerRight.appendChild(modalSaveBtn);
  footer.appendChild(resetBtn);
  footer.appendChild(footerRight);
  panel.appendChild(footer);

  // --- Root 2: Floating Preview Bar (#layout-preview-bar) ---
  const previewBar = makeEl(doc, 'div', 'ws-layout-preview-bar');
  previewBar.id = 'layout-preview-bar';
  previewBar.setAttribute('role', 'region');
  previewBar.setAttribute('aria-label', '布局试看操作栏');
  previewBar.hidden = true;

  const previewBarLabel = makeEl(doc, 'span', 'ls-preview-label', '正在试看新布局（尚未保存）');
  const previewBarActions = makeEl(doc, 'div', 'ls-preview-actions');
  const resumeBtn = makeButton(doc, '继续调整', 'ls-btn', { 'data-action': 'resume' });
  const revertBtn = makeButton(doc, '取消还原', 'ls-btn', { 'data-action': 'revert' });
  const barSaveBtn = makeButton(doc, '保存写入配置', 'ls-btn ls-btn-primary', { 'data-action': 'save' });
  previewBarActions.appendChild(resumeBtn);
  previewBarActions.appendChild(revertBtn);
  previewBarActions.appendChild(barSaveBtn);
  previewBar.appendChild(previewBarLabel);
  previewBar.appendChild(previewBarActions);

  doc.body.appendChild(modal);
  doc.body.appendChild(previewBar);

  const stageByGroup = {
    main: mainStage,
    pop: popStage,
    both: bothStage,
    mobile: mobileStage,
  };

  // --- Pointer drag engine (isolated to modal stages) ---
  function endDrag() {
    if (!dragState) return;
    const prev = dragState;
    dragState = null;
    if (prev.stage && prev.pointerId !== undefined) {
      try { prev.stage.releasePointerCapture?.(prev.pointerId); } catch {}
    }
    if (prev.winOff) prev.winOff();
    renderGroup(prev.group);
  }

  function handlePointerMove(event) {
    if (!dragState) return;
    if (handledPointerEvents.has(event)) return;
    handledPointerEvents.add(event);
    if (dragState.pointerId !== undefined && event.pointerId !== undefined && event.pointerId !== dragState.pointerId) {
      return;
    }
    const x = Number(event.clientX);
    if (!Number.isFinite(x)) return;
    const { group, paneId, stage } = dragState;
    const order = getGroupOrder(group);
    const currentIndex = order.indexOf(paneId);
    if (currentIndex < 0) return;

    const cards = Array.from(stage.children ?? []).filter((n) => n.classList?.contains('ls-card'));
    let targetIndex = currentIndex;
    for (let i = 0; i < cards.length; i += 1) {
      if (i === currentIndex) continue;
      const rect = cards[i].getBoundingClientRect?.();
      if (!rect || !(rect.width > 0)) continue;
      const mid = rect.left + rect.width / 2;
      if (i > currentIndex && x > mid) targetIndex = i;
      if (i < currentIndex && x < mid) {
        targetIndex = i;
        break;
      }
    }

    if (targetIndex !== currentIndex) {
      setGroupOrder(group, reorderItem(order, currentIndex, targetIndex));
      setStatus('');
      renderAll();
    }
  }

  function handlePointerEnd(event) {
    if (!dragState) return;
    if (handledPointerEvents.has(event)) return;
    handledPointerEvents.add(event);
    if (dragState.pointerId !== undefined && event.pointerId !== undefined && event.pointerId !== dragState.pointerId) {
      return;
    }
    endDrag();
  }

  function beginDrag(group, paneId, stage, event) {
    if (saving || disposed) return;
    if (event.button !== undefined && event.button !== 0) return;
    if (isInteractiveTarget(event.target, stage)) return;
    endDrag();
    const pointerId = event.pointerId;
    if (pointerId !== undefined) {
      try { stage.setPointerCapture?.(pointerId); } catch {}
    }
    let winOff = null;
    if (win?.addEventListener) {
      win.addEventListener('pointermove', handlePointerMove);
      win.addEventListener('pointerup', handlePointerEnd);
      win.addEventListener('pointercancel', handlePointerEnd);
      winOff = () => {
        win.removeEventListener?.('pointermove', handlePointerMove);
        win.removeEventListener?.('pointerup', handlePointerEnd);
        win.removeEventListener?.('pointercancel', handlePointerEnd);
      };
    }
    dragState = { group, paneId, stage, pointerId, winOff };
    event.preventDefault?.();
    renderGroup(group);
  }

  for (const stage of Object.values(stageByGroup)) {
    listen(stage, 'pointermove', handlePointerMove);
    listen(stage, 'pointerup', handlePointerEnd);
    listen(stage, 'pointercancel', handlePointerEnd);
  }

  // --- Rendering helpers ---
  function moveInGroup(group, index, delta) {
    const order = getGroupOrder(group);
    const nextIndex = index + delta;
    if (nextIndex < 0 || nextIndex >= order.length) return;
    setGroupOrder(group, reorderItem(order, index, nextIndex));
    setStatus('');
    renderAll();
  }

  function buildMoveControls(group, index, length) {
    const wrap = makeEl(doc, 'div', 'ls-card-moves');
    const leftBtn = makeButton(doc, '←', 'ls-move-btn', {
      'data-move': '-1',
      'aria-label': '向左移动',
    });
    leftBtn.disabled = index === 0;
    leftBtn.addEventListener('click', (e) => {
      e.stopPropagation?.();
      moveInGroup(group, index, -1);
    });
    const rightBtn = makeButton(doc, '→', 'ls-move-btn', {
      'data-move': '1',
      'aria-label': '向右移动',
    });
    rightBtn.disabled = index === length - 1;
    rightBtn.addEventListener('click', (e) => {
      e.stopPropagation?.();
      moveInGroup(group, index, 1);
    });
    wrap.appendChild(leftBtn);
    wrap.appendChild(rightBtn);
    return wrap;
  }

  function renderMainStage() {
    clearChildren(mainStage);
    const widths = readWidths();
    const order = draft.layout.main_order;
    const defaultOpen = draft.layout.default_open;

    for (let i = 0; i < order.length; i += 1) {
      const paneId = order[i];
      const meta = PANE_META[paneId];
      const isHiddenDefault = meta.toggleable && defaultOpen[paneId] === false;
      const card = makeEl(doc, 'div', 'ls-card');
      card.setAttribute('data-pane', paneId);
      card.style.flexGrow = String(Math.max(120, Math.round(widths[paneId] ?? 240)));
      if (isHiddenDefault) card.classList.add('is-hidden-default');
      if (dragState?.group === 'main' && dragState.paneId === paneId) {
        card.classList.add('is-dragging');
      }

      const top = makeEl(doc, 'div', 'ls-card-top');
      top.appendChild(makeEl(doc, 'span', 'ls-grip', '⋮⋮'));
      top.appendChild(makeEl(doc, 'span', 'ls-card-title', meta.label));
      top.appendChild(buildMoveControls('main', i, order.length));
      card.appendChild(top);

      card.appendChild(buildWireframe(doc, paneId, paneId === 'term' ? { sysDock: draft.layout.sys_shell_dock } : null));

      const bottom = makeEl(doc, 'div', 'ls-card-bottom');
      if (meta.toggleable) {
        const label = makeEl(doc, 'label', 'ls-toggle');
        const check = doc.createElement('input');
        check.setAttribute('type', 'checkbox');
        check.setAttribute('data-default-open', paneId);
        check.type = 'checkbox';
        check.checked = defaultOpen[paneId] !== false;
        check.addEventListener('change', () => {
          draft.layout.default_open[paneId] = Boolean(check.checked);
          setStatus('');
          renderAll();
        });
        label.appendChild(check);
        label.appendChild(makeEl(doc, 'span', '', '默认展开'));
        bottom.appendChild(label);
      } else {
        bottom.appendChild(makeEl(doc, 'span', 'ls-muted-tag', '主栏 · 弹性'));
      }
      card.appendChild(bottom);

      card.addEventListener('pointerdown', (e) => beginDrag('main', paneId, mainStage, e));
      mainStage.appendChild(card);
    }
  }

  function renderPopStage() {
    clearChildren(popStage);
    const order = draft.layout.pop_order;
    const popFilesHidden = draft.layout.default_open.pop_files === false;
    for (let i = 0; i < order.length; i += 1) {
      const paneId = order[i];
      const card = makeEl(doc, 'div', 'ls-card ls-card-compact');
      card.setAttribute('data-pane', paneId);
      card.style.flexGrow = paneId === 'preview' ? '2' : '1';
      if (paneId === 'files' && popFilesHidden) card.classList.add('is-hidden-default');
      if (dragState?.group === 'pop' && dragState.paneId === paneId) {
        card.classList.add('is-dragging');
      }

      const top = makeEl(doc, 'div', 'ls-card-top');
      top.appendChild(makeEl(doc, 'span', 'ls-grip', '⋮⋮'));
      top.appendChild(makeEl(doc, 'span', 'ls-card-title', POP_LABELS[paneId] ?? PANE_META[paneId]?.label ?? paneId));
      top.appendChild(buildMoveControls('pop', i, order.length));
      card.appendChild(top);
      card.appendChild(buildWireframe(doc, paneId));

      card.addEventListener('pointerdown', (e) => beginDrag('pop', paneId, popStage, e));
      popStage.appendChild(card);
    }
    popOpenCheck.checked = draft.layout.default_open.pop_files !== false;
  }

  function renderBothStage() {
    clearChildren(bothStage);
    const order = draft.layout.both_order;
    for (let i = 0; i < order.length; i += 1) {
      const paneId = order[i];
      const meta = PANE_META[paneId];
      const card = makeEl(doc, 'div', 'ls-card ls-card-compact');
      card.setAttribute('data-pane', paneId);
      card.style.flexGrow = '1';
      if (dragState?.group === 'both' && dragState.paneId === paneId) {
        card.classList.add('is-dragging');
      }

      const top = makeEl(doc, 'div', 'ls-card-top');
      top.appendChild(makeEl(doc, 'span', 'ls-grip', '⋮⋮'));
      top.appendChild(makeEl(doc, 'span', 'ls-card-title', meta?.label ?? paneId));
      top.appendChild(buildMoveControls('both', i, order.length));
      card.appendChild(top);
      card.appendChild(buildWireframe(doc, paneId));

      card.addEventListener('pointerdown', (e) => beginDrag('both', paneId, bothStage, e));
      bothStage.appendChild(card);
    }
  }

  function renderMobileStage() {
    const isFollow = draft.layout.mobile_tab_order === 'follow';
    mobileFollowCheck.checked = isFollow;
    mobileStage.hidden = isFollow;
    clearChildren(mobileStage);
    if (isFollow) return;

    const order = draft.layout.mobile_tab_order;
    for (let i = 0; i < order.length; i += 1) {
      const paneId = order[i];
      const meta = PANE_META[paneId];
      const card = makeEl(doc, 'div', 'ls-card ls-card-pill');
      card.setAttribute('data-pane', paneId);
      if (dragState?.group === 'mobile' && dragState.paneId === paneId) {
        card.classList.add('is-dragging');
      }
      card.appendChild(makeEl(doc, 'span', 'ls-grip', '⋮⋮'));
      card.appendChild(makeEl(doc, 'span', 'ls-card-title', meta?.label ?? paneId));
      card.appendChild(buildMoveControls('mobile', i, order.length));
      card.addEventListener('pointerdown', (e) => beginDrag('mobile', paneId, mobileStage, e));
      mobileStage.appendChild(card);
    }
  }

  function renderPresets() {
    for (const preset of LAYOUT_PRESETS) {
      const btn = presetButtons.get(preset.id);
      if (!btn) continue;
      btn.classList.toggle('is-active', presetMatchesDraft(preset, draft));
    }
  }

  function renderNotes() {
    clearChildren(notesEl);
    for (const note of describeLayoutNotes(draft)) {
      notesEl.appendChild(makeEl(doc, 'li', 'ls-note', note));
    }
  }

  function renderStatus() {
    statusEl.textContent = statusText;
    statusEl.hidden = !statusText;
    statusEl.classList.toggle('is-error', statusError);
    modalSaveBtn.disabled = saving;
    barSaveBtn.disabled = saving;
    previewBtn.disabled = saving;
    resetBtn.disabled = saving;
  }

  function renderGroup(group) {
    if (group === 'main') renderMainStage();
    else if (group === 'pop') renderPopStage();
    else if (group === 'both') renderBothStage();
    else if (group === 'mobile') renderMobileStage();
  }

  function renderSysShellPrefs() {
    for (const [val, btn] of sysDockBtnMap) {
      const on = draft.layout.sys_shell_dock === val;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', String(on));
    }
    for (const [val, btn] of sysSideBtnMap) {
      const on = draft.layout.sys_shell_side === val;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', String(on));
    }
  }

  function renderAll() {
    filePill.textContent = saved.fileLabel;
    renderPresets();
    renderMainStage();
    renderPopStage();
    renderBothStage();
    renderSysShellPrefs();
    renderMobileStage();
    renderNotes();
    renderStatus();
  }

  function syncVisibility() {
    modal.hidden = !modalOpen;
    previewBar.hidden = !(previewing && !modalOpen);
  }

  // --- Actions ---
  function startPreview() {
    if (disposed || saving) return;
    endDrag();
    previewing = true;
    modalOpen = false;
    setStatus('');
    syncVisibility();
    onPreviewApply?.(cloneUiPrefs(draft));
  }

  function resumeFromPreview() {
    if (disposed || saving) return;
    modalOpen = true;
    syncVisibility();
    renderAll();
  }

  async function saveDraft() {
    if (disposed || saving) return;
    endDrag();
    saving = true;
    setStatus('正在保存配置…', false);

    try {
      const res = typeof onSave === 'function'
        ? await onSave(cloneUiPrefs(draft), saved.rev)
        : { ok: true, prefs: cloneUiPrefs(draft), rev: saved.rev };

      if (disposed) return;

      if (res && res.ok) {
        saved = {
          prefs: normalizeUiPrefs(res.prefs ?? draft),
          rev: res.rev !== undefined ? res.rev : saved.rev,
          fileLabel: typeof res.fileLabel === 'string' && res.fileLabel.trim()
            ? (res.fileLabel.includes('私有配置') ? res.fileLabel.trim() : `${res.fileLabel.trim()} · 私有配置`)
            : saved.fileLabel,
        };
        draft = cloneUiPrefs(saved.prefs);
        saving = false;
        previewing = false;
        modalOpen = false;
        setStatus('');
        syncVisibility();
        notify?.('布局配置已保存');
        return;
      }

      saving = false;
      modalOpen = true;
      const errMsg = res?.error
        || (res?.status === 409 ? '配置已被其他窗口更新，请重新打开或重试保存' : '保存配置失败，请重试');
      setStatus(errMsg, true);
      syncVisibility();
      renderAll();
    } catch (err) {
      if (disposed) return;
      saving = false;
      modalOpen = true;
      setStatus(err?.message || '保存配置失败，请重试', true);
      syncVisibility();
      renderAll();
    }
  }

  function open() {
    if (disposed) return;
    if (previewing) {
      resumeFromPreview();
      return;
    }
    saved = readSaved();
    draft = cloneUiPrefs(saved.prefs);
    modalOpen = true;
    setStatus('');
    renderAll();
    syncVisibility();
  }

  function close({ revert = true } = {}) {
    if (disposed) return;
    endDrag();
    const wasPreviewing = previewing;
    modalOpen = false;
    previewing = false;
    saving = false;
    setStatus('');
    syncVisibility();
    if (revert && wasPreviewing) {
      onPreviewRevert?.(cloneUiPrefs(saved.prefs));
    }
  }

  // --- Wire UI events ---
  listen(modal, 'click', (e) => {
    if (e.target === modal && !saving) {
      close({ revert: true });
    }
  });

  listen(doc, 'keydown', (e) => {
    if (e.key === 'Escape' && modalOpen && !saving) {
      e.preventDefault?.();
      close({ revert: true });
    }
  });

  listen(closeBtn, 'click', () => {
    if (!saving) close({ revert: true });
  });

  listen(cancelBtn, 'click', () => {
    if (!saving) close({ revert: true });
  });

  listen(resetBtn, 'click', () => {
    if (saving) return;
    draft = cloneUiPrefs(DEFAULT_UI_PREFS);
    setStatus('');
    renderAll();
  });

  listen(previewBtn, 'click', () => startPreview());
  listen(modalSaveBtn, 'click', () => { void saveDraft(); });

  listen(resumeBtn, 'click', () => resumeFromPreview());
  listen(revertBtn, 'click', () => {
    if (!saving) close({ revert: true });
  });
  listen(barSaveBtn, 'click', () => { void saveDraft(); });

  listen(popSwapBtn, 'click', () => {
    draft.layout.pop_order = [draft.layout.pop_order[1] ?? POP_PANES[1], draft.layout.pop_order[0] ?? POP_PANES[0]];
    setStatus('');
    renderAll();
  });

  listen(bothSwapBtn, 'click', () => {
    draft.layout.both_order = [draft.layout.both_order[1] ?? BOTH_PANES[1], draft.layout.both_order[0] ?? BOTH_PANES[0]];
    setStatus('');
    renderAll();
  });

  listen(popOpenCheck, 'change', () => {
    draft.layout.default_open.pop_files = Boolean(popOpenCheck.checked);
    setStatus('');
    renderAll();
  });

  listen(mobileFollowCheck, 'change', () => {
    if (mobileFollowCheck.checked) {
      draft.layout.mobile_tab_order = 'follow';
    } else {
      draft.layout.mobile_tab_order = draft.layout.main_order.slice();
    }
    setStatus('');
    renderAll();
  });

  function dispose() {
    if (disposed) return;
    endDrag();
    disposed = true;
    modalOpen = false;
    previewing = false;
    saving = false;
    for (const off of cleanups.splice(0)) off();
    modal.remove();
    previewBar.remove();
  }

  return {
    open,
    close,
    isOpen: () => modalOpen || previewing,
    isPreviewing: () => previewing,
    getDraft: () => cloneUiPrefs(draft),
    dispose,
  };
}
