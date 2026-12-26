// Isolated visual drag-and-preview Layout Studio modal + Stage 2 floating preview bar.
// Zero external dependencies, zero innerHTML writes; mutations stay inside draft until preview/save.

import {
  DEFAULT_UI_PREFS,
  MAIN_PANES,
  PANE_META,
  cloneUiPrefs,
  describeLayoutNotes,
  normalizeKeybarMode,
  normalizeLayoutMode,
  normalizePopoutMode,
  normalizePreviewMode,
  normalizeUiPrefs,
  reorderItem,
} from '../shared/layout-prefs.js';
import { mountReorder } from '../shared/pointer-ui.js';
import { reconcileKeyed } from '../shared/ui.js';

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
    getSaved,
    getWidths,
    getDevicePrefs,
    onDevicePrefsChange,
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
  let saving = null;
  let saved = {
    prefs: cloneUiPrefs(DEFAULT_UI_PREFS),
    rev: 0,
    fileLabel: 'workspace-ui.yaml · 私有配置',
  };
  let draft = cloneUiPrefs(DEFAULT_UI_PREFS);
  let devicePrefs = {
    layoutMode: 'auto', keybarMode: 'auto', popoutMode: 'auto', previewMode: 'auto',
    autoNarrow: false, autoPopoutVisible: true,
  };
  let statusText = '';
  let statusError = false;
  let dragging = null;
  const stageCards = new WeakMap();

  const cleanups = [];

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

  function readDevicePrefs() {
    const raw = typeof getDevicePrefs === 'function' ? getDevicePrefs() : null;
    if (!raw || typeof raw !== 'object') return devicePrefs;
    return {
      layoutMode: normalizeLayoutMode(raw.layoutMode),
      keybarMode: normalizeKeybarMode(raw.keybarMode),
      popoutMode: normalizePopoutMode(raw.popoutMode),
      previewMode: normalizePreviewMode(raw.previewMode),
      autoNarrow: Boolean(raw.autoNarrow),
      autoPopoutVisible: Boolean(raw.autoPopoutVisible ?? true),
    };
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

  // Stage 0: Per-browser display modes
  const deviceSection = makeEl(doc, 'section', 'ls-section ls-device-section');
  deviceSection.appendChild(makeEl(doc, 'h3', 'ls-section-title', '显示设置'));
  const deviceGrid = makeEl(doc, 'div', 'ls-sys-grid');

  function addDeviceMode(key, id, name, choices, note = null) {
    const group = makeEl(doc, 'div', 'ls-sys-group');
    group.appendChild(makeEl(doc, 'span', 'ls-subtitle', name));
    const seg = makeEl(doc, 'div', 'ls-seg');
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', name);
    if (note) seg.setAttribute('aria-describedby', note.id);
    const buttons = new Map();
    for (const [val, label, title] of choices) {
      const btn = makeButton(doc, label, 'ls-seg-btn', {
        [`data-device-${id}`]: val,
        'aria-pressed': 'false',
        title,
      });
      listen(btn, 'click', () => {
        if (saving) return;
        const patch = { [key]: val };
        devicePrefs = { ...readDevicePrefs(), ...patch };
        onDevicePrefsChange?.(patch);
        renderDevicePrefs();
      });
      buttons.set(val, btn);
      seg.appendChild(btn);
    }
    group.appendChild(seg);
    if (note) group.appendChild(note);
    deviceGrid.appendChild(group);
    return buttons;
  }

  const popoutAutoNote = makeEl(doc, 'span', 'ls-muted-tag');
  popoutAutoNote.id = 'ls-popout-auto-note';
  const deviceModeButtons = {
    layoutMode: addDeviceMode('layoutMode', 'layout', '工作台模式', [
      ['auto', '自动', '跟随屏幕宽度与横竖屏自动切换单栏 / 多栏'],
      ['single', '单栏', '强制单栏标签页模式'],
      ['multi', '多栏', '强制多栏并排模式'],
    ]),
    keybarMode: addDeviceMode('keybarMode', 'keybar', '终端按键条', [
      ['auto', '自动', '窄屏或触屏时自动显示终端按键条'],
      ['show', '显示', '始终显示终端按键条'],
      ['hide', '隐藏', '始终隐藏终端按键条'],
    ]),
    popoutMode: addDeviceMode('popoutMode', 'popout', '面板放出键', [
      ['auto', '自动'],
      ['show', '显示', '始终显示面板放出键'],
      ['hide', '隐藏', '始终隐藏面板放出键'],
    ], popoutAutoNote),
    previewMode: addDeviceMode('previewMode', 'preview', '预览模式', [
      ['auto', '自动', '跟随文档上次阅读模式，宽屏 PDF 自动双语并列'],
      ['src', '原文', '已译或跨端恢复的文档默认停在原文'],
      ['zh', '译文', '已开启或恢复译文时默认单栏译文，不自动升并列'],
      ['both', '并列', '已开启或恢复译文时优先双语并列，窄屏或非 PDF 自动退回译文'],
    ]),
  };

  deviceSection.appendChild(deviceGrid);
  body.appendChild(deviceSection);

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

  const STAGES = [
    {
      orderKey: 'main_order', stage: mainStage, cardClass: 'ls-card',
      label: (id) => PANE_META[id]?.label ?? id,
      flexGrow: (id, ctx) => String(Math.max(120, Math.round(ctx.widths[id] ?? 240))),
      isHiddenDefault: (id) => Boolean(PANE_META[id]?.toggleable && draft.layout.default_open[id] === false),
      wireframe: (id) => buildWireframe(doc, id, id === 'term' ? { sysDock: draft.layout.sys_shell_dock } : null),
      footer(id) {
        const bottom = makeEl(doc, 'div', 'ls-card-bottom');
        if (!PANE_META[id]?.toggleable) { bottom.appendChild(makeEl(doc, 'span', 'ls-muted-tag', '主栏 · 弹性')); return bottom; }
        const label = makeEl(doc, 'label', 'ls-toggle'), check = doc.createElement('input');
        check.setAttribute('type', 'checkbox'); check.setAttribute('data-default-open', id); check.type = 'checkbox';
        check.checked = draft.layout.default_open[id] !== false;
        check.addEventListener('change', () => { draft.layout.default_open[id] = Boolean(check.checked); setStatus(''); renderAll(); });
        label.append(check, makeEl(doc, 'span', '', '默认展开')); bottom.appendChild(label);
        return bottom;
      },
    },
    {
      orderKey: 'pop_order', stage: popStage, swap: popSwapBtn, cardClass: 'ls-card ls-card-compact',
      label: (id) => POP_LABELS[id] ?? PANE_META[id]?.label ?? id,
      flexGrow: (id) => (id === 'preview' ? '2' : '1'),
      isHiddenDefault: (id) => id === 'files' && draft.layout.default_open.pop_files === false,
      wireframe: (id) => buildWireframe(doc, id),
      afterRender: () => { popOpenCheck.checked = draft.layout.default_open.pop_files !== false; },
    },
    {
      orderKey: 'both_order', stage: bothStage, swap: bothSwapBtn, cardClass: 'ls-card ls-card-compact',
      label: (id) => PANE_META[id]?.label ?? id, flexGrow: () => '1', wireframe: (id) => buildWireframe(doc, id),
    },
    {
      orderKey: 'mobile_tab_order', stage: mobileStage, cardClass: 'ls-card ls-card-pill', pill: true,
      label: (id) => PANE_META[id]?.label ?? id,
      beforeRender: () => { const f = draft.layout.mobile_tab_order === 'follow'; mobileFollowCheck.checked = f; mobileStage.hidden = f; return !f; },
    },
  ];

  function applyOrder(spec, order) {
    draft.layout[spec.orderKey] = order;
    setStatus('');
    renderStage(spec, null, { orderOnly: true });
    renderNotes();
  }

  const reorderers = STAGES.map((spec) => {
    const { stage, orderKey, swap } = spec;
    const paneId = (node) => node.getAttribute('data-pane');
    const apply = (nodes, activePane = null) => {
      dragging = activePane ? { stage, paneId: activePane } : null;
      applyOrder(spec, nodes.map(paneId));
    };
    listen(swap, 'click', () => {
      if (!saving) applyOrder(spec, draft.layout[orderKey].slice().reverse());
    });
    return mountReorder({
      container: stage, handleSelector: '.ls-grip', focusKey: paneId,
      items: () => modalOpen && !saving && !stage.hidden ? stage.children : [],
      onPreview: (order, { key }) => apply(order, key),
      onCommit: (order) => apply(order),
      onCancel: (order) => apply(order),
    });
  });

  function endDrag() { for (const reorder of reorderers) reorder.cancel(); }

  function buildStageCard(spec, paneId) {
    const card = makeEl(doc, 'div', spec.cardClass);
    card.setAttribute('data-pane', paneId);
    const grip = makeEl(doc, 'span', 'ls-grip', '⋮⋮');
    grip.setAttribute('tabindex', '0');
    grip.setAttribute('role', 'group');
    grip.setAttribute('aria-label', `移动${spec.label(paneId)}`);
    grip.setAttribute('aria-keyshortcuts', 'ArrowLeft ArrowRight');
    const moves = makeEl(doc, 'div', 'ls-card-moves');
    const buttons = [['←', -1, '向左移动'], ['→', 1, '向右移动']].map(([glyph, delta, aria]) => {
      const b = makeButton(doc, glyph, 'ls-move-btn', { 'data-move': String(delta), 'aria-label': aria });
      b.addEventListener('click', () => {
        if (saving || b.disabled) return;
        const order = draft.layout[spec.orderKey];
        const index = order.indexOf(paneId);
        applyOrder(spec, reorderItem(order, index, index + delta));
      });
      moves.appendChild(b);
      return b;
    });
    const top = spec.pill ? card : makeEl(doc, 'div', 'ls-card-top');
    top.append(grip, makeEl(doc, 'span', 'ls-card-title', spec.label(paneId)), moves);
    if (top !== card) card.appendChild(top);
    stageCards.set(card, { buttons, top });
    return card;
  }

  function renderStage(spec, ctx, { orderOnly = false } = {}) {
    const show = !spec.beforeRender || spec.beforeRender();
    const order = show ? draft.layout[spec.orderKey] : [];
    reconcileKeyed(spec.stage, order.map((id, index) => ({ id, index })), {
      create: ({ id }) => buildStageCard(spec, id),
      patch(card, { id, index }) {
        const { buttons, top } = stageCards.get(card);
        buttons[0].disabled = index === 0;
        buttons[1].disabled = index === order.length - 1;
        card.classList.toggle('is-dragging', dragging?.stage === spec.stage && dragging.paneId === id);
        if (orderOnly || spec.pill) return;
        if (spec.flexGrow) card.style.flexGrow = spec.flexGrow(id, ctx);
        card.classList.toggle('is-hidden-default', Boolean(spec.isHiddenDefault?.(id)));
        while (card.lastChild !== top) card.lastChild.remove();
        const wire = spec.wireframe?.(id);
        const footer = spec.footer?.(id);
        for (const part of [wire, footer]) if (part) card.appendChild(part);
      },
    });
    spec.afterRender?.();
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
    body.inert = modalSaveBtn.disabled = barSaveBtn.disabled = previewBtn.disabled = resetBtn.disabled = Boolean(saving);
  }

  function renderDevicePrefs() {
    devicePrefs = readDevicePrefs();
    for (const [key, buttons] of Object.entries(deviceModeButtons)) {
      for (const [val, btn] of buttons) {
        const on = devicePrefs[key] === val;
        btn.classList.toggle('is-active', on);
        btn.setAttribute('aria-pressed', String(on));
      }
    }
    deviceModeButtons.layoutMode.get('auto').setAttribute(
      'title',
      `跟随屏幕宽度与横竖屏自动切换（当前识别：${devicePrefs.autoNarrow ? '单栏' : '多栏'}）`,
    );
    const autoPopoutHint = `自动（当前${devicePrefs.autoPopoutVisible ? '显示' : '隐藏'}）：主屏 WebApp 或手机窄屏隐藏`;
    popoutAutoNote.textContent = autoPopoutHint;
    deviceModeButtons.popoutMode.get('auto').setAttribute('title', autoPopoutHint);
  }

  function renderSysShellPrefs() {
    for (const [val, btn] of sysDockBtnMap) {
      const on = draft.layout.sys_shell_dock === val;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', String(on));
    }
  }

  function renderAll() {
    filePill.textContent = saved.fileLabel;
    renderDevicePrefs();
    const ctx = { widths: readWidths() };
    for (const spec of STAGES) renderStage(spec, ctx);
    renderSysShellPrefs();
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
    if (disposed || saving || (!modalOpen && !previewing)) return;
    endDrag();
    const submission = { prefs: cloneUiPrefs(draft), rev: saved.rev };
    saving = submission;
    const isCurrent = () => saving === submission;
    setStatus('正在保存配置…');

    let res;
    try {
      res = onSave ? await onSave(submission.prefs, submission.rev, isCurrent) : { ok: true };
    } catch (err) {
      res = { ok: false, error: err?.message };
    }
    if (!isCurrent()) return;
    saving = null;
    if (res?.ok) {
      saved = {
        prefs: normalizeUiPrefs(res.prefs ?? submission.prefs),
        rev: res.rev !== undefined ? res.rev : submission.rev,
        fileLabel: typeof res.fileLabel === 'string' && res.fileLabel.trim()
          ? (res.fileLabel.includes('私有配置') ? res.fileLabel.trim() : `${res.fileLabel.trim()} · 私有配置`)
          : saved.fileLabel,
      };
      draft = cloneUiPrefs(saved.prefs);
      close({ revert: false });
      notify?.('布局配置已保存');
      return;
    }

    modalOpen = true;
    const errMsg = res?.error
      || (res?.status === 409 ? '配置已被其他窗口更新，请重新打开或重试保存' : '保存配置失败，请重试');
    setStatus(errMsg, true);
    syncVisibility();
    renderAll();
  }

  function open() {
    if (disposed || modalOpen || saving) return;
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
    saving = null;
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
    if (e.key !== 'Escape' || e.defaultPrevented || !modalOpen || saving) return;
    e.preventDefault();
    if (dragging) endDrag();
    else close({ revert: true });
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
    saving = null;
    for (const reorder of reorderers) reorder.dispose();
    for (const off of cleanups.splice(0)) off();
    modal.remove();
    previewBar.remove();
  }

  return {
    open,
    close,
    refreshDevicePrefs: renderDevicePrefs,
    isOpen: () => modalOpen || previewing,
    isPreviewing: () => previewing,
    getDraft: () => cloneUiPrefs(draft),
    dispose,
  };
}
