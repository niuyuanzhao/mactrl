// Pure zero-DOM layout preferences schema, normalization, grid plan computation, and presets.

function deepFreeze(value) {
  if (!value || typeof value !== 'object') return value;
  Object.freeze(value);
  for (const key of Object.keys(value)) {
    deepFreeze(value[key]);
  }
  return value;
}

export const MAIN_PANES = Object.freeze(['files', 'term', 'explain', 'preview']);
export const POP_PANES = Object.freeze(['files', 'preview']);
export const BOTH_PANES = Object.freeze(['original', 'translation']);
export const SYS_SHELL_DOCKS = Object.freeze(['bottom', 'right', 'left']);
export const SYS_SHELL_SIDES = Object.freeze(['right', 'left']);

export const PANE_META = deepFreeze({
  files: { id: 'files', label: '文件', short: '文件树与会话', resizable: true, toggleable: true },
  term: { id: 'term', label: '终端', short: '主终端 · 弹性主栏', resizable: false, toggleable: false },
  explain: { id: 'explain', label: '讲解', short: '概念讲解与知识库', resizable: true, toggleable: true },
  preview: { id: 'preview', label: '预览', short: '文档预览与双语阅读', resizable: true, toggleable: true },
  original: { id: 'original', label: '原文', short: '原文档视图' },
  translation: { id: 'translation', label: '译文', short: '译文流视图' },
});

export const DEFAULT_UI_PREFS = deepFreeze({
  schema_version: 1,
  layout: {
    main_order: ['files', 'term', 'explain', 'preview'],
    pop_order: ['files', 'preview'],
    both_order: ['original', 'translation'],
    mobile_tab_order: 'follow',
    sys_shell_dock: 'bottom',
    sys_shell_side: 'right',
    default_open: {
      files: true,
      explain: false,
      preview: true,
      pop_files: true,
    },
  },
});

export const LAYOUT_PRESETS = deepFreeze([
  {
    id: 'default',
    name: '默认四栏',
    desc: '文件 | 终端 | 讲解 | 预览',
    layout: {
      main_order: ['files', 'term', 'explain', 'preview'],
      pop_order: ['files', 'preview'],
      both_order: ['original', 'translation'],
    },
  },
  {
    id: 'reader-left',
    name: '阅读紧邻（左）',
    desc: '文件 | 预览 | 终端 | 讲解',
    layout: {
      main_order: ['files', 'preview', 'term', 'explain'],
      pop_order: ['files', 'preview'],
      both_order: ['original', 'translation'],
    },
  },
  {
    id: 'reader-right',
    name: '终端居左 + 右侧阅读',
    desc: '终端 | 讲解 | 文件 | 预览',
    layout: {
      main_order: ['term', 'explain', 'files', 'preview'],
      pop_order: ['files', 'preview'],
      both_order: ['original', 'translation'],
    },
  },
  {
    id: 'preview-center',
    name: '预览居中',
    desc: '文件 | 终端 | 预览 | 讲解',
    layout: {
      main_order: ['files', 'term', 'preview', 'explain'],
      pop_order: ['files', 'preview'],
      both_order: ['original', 'translation'],
    },
  },
]);

const TRACK_VAR = Object.freeze({
  files: 'var(--files-track)',
  explain: 'var(--explain-track)',
  preview: 'var(--preview-track)',
});

const GAP_VAR = Object.freeze({
  files: 'var(--files-gap)',
  explain: 'var(--explain-gap)',
  preview: 'var(--preview-gap)',
});

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function normalizeOrder(raw, canonical) {
  const allowed = new Set(canonical);
  const seen = new Set();
  const out = [];
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (typeof item === 'string' && allowed.has(item) && !seen.has(item)) {
        seen.add(item);
        out.push(item);
      }
    }
  }
  for (const item of canonical) {
    if (!seen.has(item)) {
      seen.add(item);
      out.push(item);
    }
  }
  return out;
}

function isPermutationOf(raw, canonical) {
  if (!Array.isArray(raw) || raw.length !== canonical.length) return false;
  const allowed = new Set(canonical);
  const seen = new Set();
  for (const item of raw) {
    if (typeof item !== 'string' || !allowed.has(item) || seen.has(item)) return false;
    seen.add(item);
  }
  return seen.size === canonical.length;
}

function arraysEqual(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

export function normalizeUiPrefs(raw) {
  const root = isPlainObject(raw) ? raw : {};
  const layout = isPlainObject(root.layout) ? root.layout : {};
  const rawOpen = isPlainObject(layout.default_open) ? layout.default_open : {};
  const defaultOpen = DEFAULT_UI_PREFS.layout.default_open;

  const mobileTabOrder = layout.mobile_tab_order === 'follow'
    ? 'follow'
    : isPermutationOf(layout.mobile_tab_order, MAIN_PANES)
      ? layout.mobile_tab_order.slice()
      : 'follow';

  const sysShellDock = typeof layout.sys_shell_dock === 'string' && SYS_SHELL_DOCKS.includes(layout.sys_shell_dock)
    ? layout.sys_shell_dock
    : 'bottom';
  const sysShellSide = typeof layout.sys_shell_side === 'string' && SYS_SHELL_SIDES.includes(layout.sys_shell_side)
    ? layout.sys_shell_side
    : 'right';

  return {
    schema_version: 1,
    layout: {
      main_order: normalizeOrder(layout.main_order, MAIN_PANES),
      pop_order: normalizeOrder(layout.pop_order, POP_PANES),
      both_order: normalizeOrder(layout.both_order, BOTH_PANES),
      mobile_tab_order: mobileTabOrder,
      sys_shell_dock: sysShellDock,
      sys_shell_side: sysShellSide,
      default_open: {
        files: typeof rawOpen.files === 'boolean' ? rawOpen.files : defaultOpen.files,
        explain: typeof rawOpen.explain === 'boolean' ? rawOpen.explain : defaultOpen.explain,
        preview: typeof rawOpen.preview === 'boolean' ? rawOpen.preview : defaultOpen.preview,
        pop_files: typeof rawOpen.pop_files === 'boolean' ? rawOpen.pop_files : defaultOpen.pop_files,
      },
    },
  };
}

export function cloneUiPrefs(prefs) {
  return normalizeUiPrefs(prefs ?? DEFAULT_UI_PREFS);
}

export function uiPrefsEqual(a, b) {
  const na = normalizeUiPrefs(a);
  const nb = normalizeUiPrefs(b);
  if (na.schema_version !== nb.schema_version) return false;
  if (!arraysEqual(na.layout.main_order, nb.layout.main_order)) return false;
  if (!arraysEqual(na.layout.pop_order, nb.layout.pop_order)) return false;
  if (!arraysEqual(na.layout.both_order, nb.layout.both_order)) return false;
  if (na.layout.sys_shell_dock !== nb.layout.sys_shell_dock) return false;
  if (na.layout.sys_shell_side !== nb.layout.sys_shell_side) return false;
  const ma = na.layout.mobile_tab_order;
  const mb = nb.layout.mobile_tab_order;
  if (ma === 'follow' || mb === 'follow') {
    if (ma !== mb) return false;
  } else if (!arraysEqual(ma, mb)) {
    return false;
  }
  const oa = na.layout.default_open;
  const ob = nb.layout.default_open;
  return (
    oa.files === ob.files
    && oa.explain === ob.explain
    && oa.preview === ob.preview
    && oa.pop_files === ob.pop_files
  );
}

export function reorderItem(list, fromIndex, toIndex) {
  if (!Array.isArray(list)) return [];
  const copy = list.slice();
  if (copy.length <= 1) return copy;
  if (!Number.isInteger(fromIndex) || fromIndex < 0 || fromIndex >= copy.length) return copy;
  if (typeof toIndex !== 'number' || !Number.isFinite(toIndex)) return copy;
  const clampedTo = Math.max(0, Math.min(copy.length - 1, Math.trunc(toIndex)));
  if (fromIndex === clampedTo) return copy;
  const [moved] = copy.splice(fromIndex, 1);
  copy.splice(clampedTo, 0, moved);
  return copy;
}

export function computeMainGridPlan(mainOrder, visibleMap = null) {
  const order = normalizeOrder(mainOrder, MAIN_PANES);
  const termIdx = order.indexOf('term');
  const columns = {};
  const gutters = {};
  const tracks = [];

  for (let i = 0; i < order.length; i += 1) {
    const pane = order[i];
    columns[pane] = 2 * i + 1;
    if (i < termIdx) {
      gutters[pane] = { col: 2 * i + 2, direction: 1 };
      tracks.push(TRACK_VAR[pane], GAP_VAR[pane]);
    } else if (i === termIdx) {
      tracks.push('minmax(0, 1fr)');
    } else {
      gutters[pane] = { col: 2 * i, direction: -1 };
      tracks.push(GAP_VAR[pane], TRACK_VAR[pane]);
    }
  }

  let filesLeftOfTerm;
  if (visibleMap && typeof visibleMap === 'object') {
    const visible = order.filter((pane) => pane === 'term' || visibleMap[pane] !== false);
    const filesIdx = visible.indexOf('files');
    const visTermIdx = visible.indexOf('term');
    filesLeftOfTerm = filesIdx !== -1 && filesIdx + 1 === visTermIdx;
  } else {
    filesLeftOfTerm = order.indexOf('files') + 1 === termIdx;
  }

  const filesAdjacentPreview = Math.abs(order.indexOf('files') - order.indexOf('preview')) === 1;

  return {
    order,
    columns,
    gutters,
    gridTemplateColumns: tracks.join(' '),
    filesLeftOfTerm,
    filesAdjacentPreview,
  };
}

export function computePopGridPlan(popOrder) {
  const order = normalizeOrder(popOrder, POP_PANES);
  const filesFirst = order[0] === 'files';
  if (filesFirst) {
    return {
      order,
      filesFirst: true,
      gridTemplateColumns: 'var(--files-track) var(--files-gap) minmax(0, 1fr)',
      filesCol: 1,
      gutterCol: 2,
      previewCol: 3,
      filesDirection: 1,
      barReversed: false,
    };
  }
  return {
    order,
    filesFirst: false,
    gridTemplateColumns: 'minmax(0, 1fr) var(--files-gap) var(--files-track)',
    previewCol: 1,
    gutterCol: 2,
    filesCol: 3,
    filesDirection: -1,
    barReversed: true,
  };
}

export function computeBothPlan(bothOrder) {
  const order = normalizeOrder(bothOrder, BOTH_PANES);
  return {
    order,
    reversed: order[0] === 'translation',
  };
}

export function resolveMobileTabOrder(prefs) {
  const normalized = normalizeUiPrefs(prefs);
  return normalized.layout.mobile_tab_order === 'follow'
    ? normalized.layout.main_order.slice()
    : normalized.layout.mobile_tab_order.slice();
}

export function describeLayoutNotes(prefs) {
  const normalized = normalizeUiPrefs(prefs);
  const { main_order: mainOrder, pop_order: popOrder, both_order: bothOrder, default_open: defaultOpen } = normalized.layout;
  const fullPlan = computeMainGridPlan(mainOrder);
  const openPlan = computeMainGridPlan(mainOrder, defaultOpen);
  const popPlan = computePopGridPlan(popOrder);
  const bothPlan = computeBothPlan(bothOrder);
  const notes = [];

  if (fullPlan.filesAdjacentPreview) {
    notes.push('文件栏与预览栏相邻，选择文件与对照阅读更连贯');
  } else {
    const fi = mainOrder.indexOf('files');
    const pi = mainOrder.indexOf('preview');
    const ti = mainOrder.indexOf('term');
    const termBetween = (fi < ti && ti < pi) || (pi < ti && ti < fi);
    if (termBetween) {
      notes.push('文件栏与预览栏分布在终端两侧，切换文件时需跨终端阅读');
    } else {
      notes.push('文件栏与预览栏之间隔有讲解栏，未紧邻排布');
    }
  }

  if (fullPlan.filesLeftOfTerm) {
    notes.push('文件栏紧邻终端左侧，目录路径面包屑将跨越延伸至终端顶栏');
  } else if (openPlan.filesLeftOfTerm) {
    notes.push('默认展开状态下文件栏紧邻终端左侧，面包屑延伸至终端顶栏（展开中间栏后收回文件栏内）');
  } else {
    notes.push('文件栏未紧邻终端左侧，目录路径面包屑将保留在文件栏顶栏内');
  }

  notes.push(
    popPlan.filesFirst
      ? '独立预览窗口：文件栏在左，预览栏在右'
      : '独立预览窗口：预览栏在左，文件栏在右',
  );

  notes.push(
    bothPlan.reversed
      ? '双语并列阅读：译文在左，原文在右'
      : '双语并列阅读：原文在左，译文在右',
  );

  const dockNames = { bottom: '底部', right: '右侧', left: '左侧' };
  const sideNames = { right: '右侧', left: '左侧' };
  notes.push(
    `独立 Shell：默认停靠${dockNames[normalized.layout.sys_shell_dock]}，一键切侧边优先落${sideNames[normalized.layout.sys_shell_side]}`,
  );

  return notes;
}
