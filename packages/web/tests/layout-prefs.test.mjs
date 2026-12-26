import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  BOTH_PANES,
  DEFAULT_UI_PREFS,
  KEYBAR_MODES,
  LAYOUT_MODES,
  MAIN_PANES,
  NARROW_MEDIA_QUERY,
  PANE_META,
  POPOUT_MODES,
  POP_PANES,
  PREVIEW_MODES,
  cloneUiPrefs,
  computeBothPlan,
  computeMainGridPlan,
  computePopGridPlan,
  describeLayoutNotes,
  normalizeKeybarMode,
  normalizeLayoutMode,
  normalizePopoutMode,
  normalizePreviewMode,
  normalizeUiPrefs,
  reorderItem,
  resolveMobileTabOrder,
  resolveNarrowMode,
  resolvePopoutVisible,
  resolvePreviewTranslateMode,
} from '../shared/layout-prefs.js';
import { createLayoutStudio } from '../views/layout-studio.js';
import { createFakeDocument, createFakeWindow, findAll, tick } from './helpers/fake-dom.mjs';

function permutations(items) {
  if (items.length <= 1) return [items.slice()];
  const out = [];
  for (let i = 0; i < items.length; i += 1) {
    const head = items[i];
    const rest = items.slice(0, i).concat(items.slice(i + 1));
    for (const tail of permutations(rest)) {
      out.push([head, ...tail]);
    }
  }
  return out;
}

const EXPECTED_TRACK = {
  files: 'var(--files-track)',
  explain: 'var(--explain-track)',
  preview: 'var(--preview-track)',
  term: 'minmax(0, 1fr)',
};

const EXPECTED_GAP = {
  files: 'var(--files-gap)',
  explain: 'var(--explain-gap)',
  preview: 'var(--preview-gap)',
};

test('computeMainGridPlan holds exact invariants across all 24 permutations of MAIN_PANES', () => {
  const allPerms = permutations(MAIN_PANES);
  assert.equal(allPerms.length, 24);

  for (const perm of allPerms) {
    const plan = computeMainGridPlan(perm);
    assert.deepEqual(plan.order, perm);

    // 4 panes bijectively map onto {1, 3, 5, 7}
    const paneCols = MAIN_PANES.map((p) => plan.columns[p]).sort((a, b) => a - b);
    assert.deepEqual(paneCols, [1, 3, 5, 7]);
    for (let i = 0; i < perm.length; i += 1) {
      assert.equal(plan.columns[perm[i]], 2 * i + 1);
    }

    // 3 fixed-pane gutters bijectively map onto {2, 4, 6}
    const fixedPanes = ['files', 'explain', 'preview'];
    assert.equal('term' in plan.gutters, false);
    const gutterCols = fixedPanes.map((p) => plan.gutters[p].col).sort((a, b) => a - b);
    assert.deepEqual(gutterCols, [2, 4, 6]);

    // Every gutter sits adjacent to its pane on the side facing term, and direction matches side
    const termCol = plan.columns.term;
    for (const pane of fixedPanes) {
      const paneCol = plan.columns[pane];
      const { col, direction } = plan.gutters[pane];
      if (paneCol < termCol) {
        assert.equal(direction, 1, `pane ${pane} left of term in ${perm.join(',')}`);
        assert.equal(col, paneCol + 1, `gutter for ${pane} sits immediately right (toward term)`);
      } else {
        assert.equal(direction, -1, `pane ${pane} right of term in ${perm.join(',')}`);
        assert.equal(col, paneCol - 1, `gutter for ${pane} sits immediately left (toward term)`);
      }
    }

    // gridTemplateColumns has 7 exact tracks in column order 1..7
    const tracks = plan.gridTemplateColumns.split(/\s+/);
    // minmax(0, 1fr) contains an internal space — parse carefully by checking slot-by-slot reconstruction
    const expectedSlots = new Array(7);
    for (const pane of MAIN_PANES) {
      expectedSlots[plan.columns[pane] - 1] = EXPECTED_TRACK[pane];
    }
    for (const pane of fixedPanes) {
      expectedSlots[plan.gutters[pane].col - 1] = EXPECTED_GAP[pane];
    }
    assert.equal(plan.gridTemplateColumns, expectedSlots.join(' '));
    assert.equal(tracks.length, 8); // 6 single-token vars + 'minmax(0,' + '1fr)'

    // Adjacency flags
    const fi = perm.indexOf('files');
    const ti = perm.indexOf('term');
    const pi = perm.indexOf('preview');
    assert.equal(plan.filesLeftOfTerm, fi + 1 === ti);
    assert.equal(plan.filesAdjacentPreview, Math.abs(fi - pi) === 1);
  }
});

test('computeMainGridPlan filesLeftOfTerm respects visibleMap including hidden intermediate panes', () => {
  const order = ['files', 'preview', 'explain', 'term'];

  // Without visibleMap, files is not immediately left of term
  assert.equal(computeMainGridPlan(order).filesLeftOfTerm, false);

  // When both intermediate panes (preview & explain) are hidden, files immediately precedes term
  assert.equal(
    computeMainGridPlan(order, { files: true, preview: false, explain: false }).filesLeftOfTerm,
    true,
  );

  // If one intermediate pane remains visible, files does not immediately precede term
  assert.equal(
    computeMainGridPlan(order, { files: true, preview: false, explain: true }).filesLeftOfTerm,
    false,
  );

  // If files itself is hidden, filesLeftOfTerm is false
  assert.equal(
    computeMainGridPlan(order, { files: false, preview: false, explain: false }).filesLeftOfTerm,
    false,
  );

  // Term is always treated as visible even if visibleMap has term: false
  assert.equal(
    computeMainGridPlan(['files', 'term', 'explain', 'preview'], { files: true, term: false }).filesLeftOfTerm,
    true,
  );
});

test('computePopGridPlan, computeBothPlan, resolveMobileTabOrder and reorderItem', () => {
  assert.deepEqual(PANE_META.term.toggleable, false);
  assert.deepEqual(PANE_META.files.resizable, true);

  const popDefault = computePopGridPlan(['files', 'preview']);
  assert.deepEqual(popDefault, {
    order: ['files', 'preview'],
    filesFirst: true,
    gridTemplateColumns: 'var(--files-track) var(--files-gap) minmax(0, 1fr)',
    filesCol: 1,
    gutterCol: 2,
    previewCol: 3,
    filesDirection: 1,
    barReversed: false,
  });

  const popReversed = computePopGridPlan(['preview', 'files']);
  assert.deepEqual(popReversed, {
    order: ['preview', 'files'],
    filesFirst: false,
    gridTemplateColumns: 'minmax(0, 1fr) var(--files-gap) var(--files-track)',
    previewCol: 1,
    gutterCol: 2,
    filesCol: 3,
    filesDirection: -1,
    barReversed: true,
  });

  assert.deepEqual(computeBothPlan(['original', 'translation']), {
    order: ['original', 'translation'],
    reversed: false,
  });
  assert.deepEqual(computeBothPlan(['translation', 'original']), {
    order: ['translation', 'original'],
    reversed: true,
  });

  // resolveMobileTabOrder follows main_order or uses custom permutation
  const followPrefs = normalizeUiPrefs({
    layout: { main_order: ['preview', 'term', 'files', 'explain'], mobile_tab_order: 'follow' },
  });
  assert.deepEqual(resolveMobileTabOrder(followPrefs), ['preview', 'term', 'files', 'explain']);

  const customPrefs = normalizeUiPrefs({
    layout: {
      main_order: ['files', 'term', 'explain', 'preview'],
      mobile_tab_order: ['term', 'files', 'preview', 'explain'],
    },
  });
  assert.deepEqual(resolveMobileTabOrder(customPrefs), ['term', 'files', 'preview', 'explain']);

  // reorderItem clamping and immutability
  const src = ['a', 'b', 'c', 'd'];
  assert.deepEqual(reorderItem(src, 0, 2), ['b', 'c', 'a', 'd']);
  assert.deepEqual(reorderItem(src, 3, -5), ['d', 'a', 'b', 'c']);
  assert.deepEqual(reorderItem(src, 0, 99), ['b', 'c', 'd', 'a']);
  assert.deepEqual(reorderItem(src, 1, 1), ['a', 'b', 'c', 'd']);
  assert.deepEqual(reorderItem(src, -1, 2), ['a', 'b', 'c', 'd']);
  assert.deepEqual(src, ['a', 'b', 'c', 'd']);
});

test('normalizeUiPrefs recovers from malformed inputs', () => {
  assert.deepEqual(normalizeUiPrefs(null), cloneUiPrefs(DEFAULT_UI_PREFS));
  assert.deepEqual(normalizeUiPrefs('garbage'), cloneUiPrefs(DEFAULT_UI_PREFS));

  const recovered = normalizeUiPrefs({
    schema_version: 99,
    layout: {
      main_order: ['preview', 'bogus', 'preview', 123, 'files'],
      pop_order: ['preview', 'preview', 'nope'],
      both_order: ['translation', 'extra'],
      mobile_tab_order: ['files', 'term'], // invalid (not full permutation) -> falls back to 'follow'
      sys_shell_dock: 'top', // invalid -> 'bottom'
      sys_shell_side: 'left', // retired key -> dropped
      default_open: {
        files: 'yes', // non-boolean -> default true
        explain: true,
        preview: 0, // non-boolean -> default true
        pop_files: false,
      },
    },
  });

  assert.deepEqual(recovered, {
    schema_version: 1,
    layout: {
      main_order: ['preview', 'files', 'term', 'explain'],
      pop_order: ['preview', 'files'],
      both_order: ['translation', 'original'],
      mobile_tab_order: 'follow',
      sys_shell_dock: 'bottom',
      default_open: {
        files: true,
        explain: true,
        preview: true,
        pop_files: false,
      },
    },
  });


  // Notes reflect real layout properties
  const defaultNotes = describeLayoutNotes(DEFAULT_UI_PREFS);
  assert.ok(defaultNotes.length >= 5);
  assert.ok(defaultNotes.some((n) => n.includes('终端两侧')));
  assert.ok(defaultNotes.some((n) => n.includes('延伸至终端顶栏')));
  assert.ok(defaultNotes.some((n) => n.includes('文件栏在左')));
  assert.ok(defaultNotes.some((n) => n.includes('原文在左')));
  assert.ok(defaultNotes.some((n) => n === '独立 Shell：默认停靠底部'));

  const customNotes = describeLayoutNotes({
    layout: {
      main_order: ['files', 'preview', 'term', 'explain'],
      pop_order: ['preview', 'files'],
      both_order: ['translation', 'original'],
      sys_shell_dock: 'right',
      default_open: { files: true, preview: true, explain: false, pop_files: true },
    },
  });
  assert.ok(customNotes.some((n) => n.includes('相邻')));
  assert.ok(customNotes.some((n) => n.includes('保留在文件栏顶栏内')));
  assert.ok(customNotes.some((n) => n.includes('预览栏在左')));
  assert.ok(customNotes.some((n) => n.includes('译文在左')));
  assert.ok(customNotes.some((n) => n === '独立 Shell：默认停靠右侧'));
});

test('device display mode normalization and resolveNarrowMode cover portrait tablets and manual overrides', () => {
  assert.match(NARROW_MEDIA_QUERY, /\(max-width:\s*820px\)/);
  assert.match(NARROW_MEDIA_QUERY, /\(orientation:\s*portrait\)\s+and\s+\(max-width:\s*1180px\)/);
  assert.deepEqual(LAYOUT_MODES, ['auto', 'single', 'multi']);
  assert.deepEqual(KEYBAR_MODES, ['auto', 'show', 'hide']);
  assert.equal(normalizeLayoutMode('single'), 'single');
  assert.equal(normalizeLayoutMode('multi'), 'multi');
  assert.equal(normalizeLayoutMode('bogus'), 'auto');
  assert.equal(normalizeKeybarMode('show'), 'show');
  assert.equal(normalizeKeybarMode('hide'), 'hide');
  assert.equal(normalizeKeybarMode(null), 'auto');
  assert.equal(resolveNarrowMode('auto', true), true);
  assert.equal(resolveNarrowMode('auto', false), false);
  assert.equal(resolveNarrowMode('single', false), true);
  assert.equal(resolveNarrowMode('multi', true), false);
  assert.equal(resolveNarrowMode('invalid', true), true);
});

test('normalizePopoutMode and resolvePopoutVisible handle invalid preferences, auto detection, and overrides', () => {
  assert.deepEqual(POPOUT_MODES, ['auto', 'show', 'hide']);
  assert.equal(Object.isFrozen(POPOUT_MODES), true);
  for (const mode of POPOUT_MODES) assert.equal(normalizePopoutMode(mode), mode);
  for (const invalid of [null, undefined, true, ['show'], 'SHOW', '', 'single']) {
    assert.equal(normalizePopoutMode(invalid), 'auto');
  }
  assert.equal(resolvePopoutVisible(), true);
  assert.equal(resolvePopoutVisible('invalid', { phoneNarrow: true }), false);
  for (const standalonePwa of [false, true]) {
    for (const phoneNarrow of [false, true]) {
      const device = { standalonePwa, phoneNarrow };
      assert.equal(resolvePopoutVisible('auto', device), !standalonePwa && !phoneNarrow);
      assert.equal(resolvePopoutVisible('show', device), true);
      assert.equal(resolvePopoutVisible('hide', device), false);
    }
  }
});

test('normalizePreviewMode and resolvePreviewTranslateMode enforce per-device preview mode rules', () => {
  assert.deepEqual(PREVIEW_MODES, ['auto', 'src', 'zh', 'both']);
  assert.equal(Object.isFrozen(PREVIEW_MODES), true);
  for (const mode of PREVIEW_MODES) assert.equal(normalizePreviewMode(mode), mode);
  for (const invalid of [null, undefined, 42, 'BOTH', 'orig', '', 'single']) {
    assert.equal(normalizePreviewMode(invalid), 'auto');
  }
  // Auto preserves stored mode and promotes wide PDF zh -> both unless hand-picked.
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'src', bothAllowed: true }), 'src');
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'zh', bothAllowed: false }), 'zh');
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'zh', bothAllowed: true }), 'both');
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'both', bothAllowed: false }), 'zh');
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'zh', bothAllowed: true, handLayout: 'zh' }), 'zh');
  assert.equal(resolvePreviewTranslateMode('auto', { storedMode: 'zh', bothAllowed: true, handLayout: 'src' }), 'src');
  // Explicit per-device src overrides stored zh/both unless manually overridden on current doc.
  assert.equal(resolvePreviewTranslateMode('src', { storedMode: 'both', bothAllowed: true }), 'src');
  assert.equal(resolvePreviewTranslateMode('src', { storedMode: 'zh', bothAllowed: false }), 'src');
  assert.equal(resolvePreviewTranslateMode('src', { storedMode: 'both', bothAllowed: true, handLayout: 'zh' }), 'zh');
  assert.equal(resolvePreviewTranslateMode('src', { storedMode: 'zh', bothAllowed: true, handLayout: 'both' }), 'both');
  // Explicit per-device zh keeps single-column translation even on wide PDFs.
  assert.equal(resolvePreviewTranslateMode('zh', { storedMode: 'both', bothAllowed: true }), 'zh');
  assert.equal(resolvePreviewTranslateMode('zh', { storedMode: 'src', bothAllowed: true }), 'zh');
  assert.equal(resolvePreviewTranslateMode('zh', { storedMode: 'zh', bothAllowed: true }), 'zh');
  assert.equal(resolvePreviewTranslateMode('zh', { storedMode: 'zh', bothAllowed: true, handLayout: 'both' }), 'both');
  assert.equal(resolvePreviewTranslateMode('zh', { storedMode: 'zh', bothAllowed: true, handLayout: 'src' }), 'src');
  // Explicit per-device both promotes when wide PDF, degrades to zh when narrow/non-PDF.
  assert.equal(resolvePreviewTranslateMode('both', { storedMode: 'zh', bothAllowed: true }), 'both');
  assert.equal(resolvePreviewTranslateMode('both', { storedMode: 'src', bothAllowed: true }), 'both');
  assert.equal(resolvePreviewTranslateMode('both', { storedMode: 'both', bothAllowed: false }), 'zh');
  assert.equal(resolvePreviewTranslateMode('both', { storedMode: 'zh', bothAllowed: true, handLayout: 'zh' }), 'zh');
  assert.equal(resolvePreviewTranslateMode('both', { storedMode: 'zh', bothAllowed: true, handLayout: 'src' }), 'src');
});

test('createLayoutStudio end-to-end state machine, isolated drag, preview, save, error handling, and dispose', async () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  doc.defaultView = win;

  let savedState = {
    prefs: cloneUiPrefs(DEFAULT_UI_PREFS),
    rev: 7,
    fileLabel: 'workspace-ui.yaml',
  };

  const previewApplies = [];
  const previewReverts = [];
  const notifications = [];
  const saveCalls = [];
  const deviceChanges = [];
  let deviceState = {
    layoutMode: 'auto', keybarMode: 'auto', popoutMode: 'auto', previewMode: 'auto',
    autoNarrow: true, autoPopoutVisible: false,
  };
  let nextSaveResult = { ok: true };

  const studio = createLayoutStudio({
    document: doc,
    window: win,
    getSaved: () => savedState,
    getDevicePrefs: () => deviceState,
    onDevicePrefsChange: (patch) => {
      deviceState = { ...deviceState, ...patch };
      deviceChanges.push(patch);
    },
    getWidths: () => ({ files: 200, term: 600, explain: 360, preview: 320 }),
    onPreviewApply: (draft) => previewApplies.push(draft),
    onPreviewRevert: (prefs) => previewReverts.push(prefs),
    onSave: async (draft, expectedRev) => {
      saveCalls.push({ draft, expectedRev });
      return nextSaveResult;
    },
    notify: (msg) => notifications.push(msg),
  });

  const modal = doc.getElementById('layout-studio');
  const previewBar = doc.getElementById('layout-preview-bar');
  assert.ok(modal);
  assert.ok(previewBar);
  assert.equal(modal.hidden, true);
  assert.equal(previewBar.hidden, true);
  assert.equal(studio.isOpen(), false);
  assert.equal(studio.isPreviewing(), false);

  // Open modal
  studio.open();
  assert.equal(modal.hidden, false);
  assert.equal(previewBar.hidden, true);
  assert.equal(studio.isOpen(), true);
  assert.equal(studio.isPreviewing(), false);
  assert.equal(modal.querySelector('.ls-file-pill').textContent, 'workspace-ui.yaml · 私有配置');

  // Verify zero innerHTML writes anywhere in modal or previewBar
  for (const node of [...findAll(modal, () => true), ...findAll(previewBar, () => true)]) {
    assert.equal(node.innerHTMLWrites, 0);
  }

  // The studio offers no canned layouts; panes are arranged directly.
  assert.equal(modal.querySelector('.ls-presets'), null);
  assert.equal(modal.querySelector('[data-preset]'), null);
  assert.equal(modal.querySelector('.ls-local-pill'), null);

  // Per-device display controls apply immediately via onDevicePrefsChange and never mutate workspace-ui.yaml draft
  const draftBeforeDevice = studio.getDraft();
  const multiBtn = modal.querySelector('[data-device-layout="multi"]');
  const showKeybarBtn = modal.querySelector('[data-device-keybar="show"]');
  const [autoPopoutBtn, showPopoutBtn, hidePopoutBtn] = modal.querySelectorAll('[data-device-popout]');
  const previewBtns = modal.querySelectorAll('[data-device-preview]');
  assert.ok(multiBtn && showKeybarBtn);
  assert.equal(modal.querySelector('[data-device-layout="auto"]').getAttribute('aria-pressed'), 'true');
  assert.equal(autoPopoutBtn.parentNode.getAttribute('aria-label'), '面板放出键');
  assert.deepEqual([autoPopoutBtn, showPopoutBtn, hidePopoutBtn].map((btn) => btn.textContent), ['自动', '显示', '隐藏']);
  assert.equal(previewBtns[0].parentNode.getAttribute('aria-label'), '预览模式');
  assert.deepEqual(previewBtns.map((btn) => btn.textContent), ['自动', '原文', '译文', '并列']);
  assert.equal(previewBtns[0].getAttribute('aria-pressed'), 'true');
  assert.equal(autoPopoutBtn.getAttribute('aria-pressed'), 'true');
  const popoutNote = doc.getElementById(autoPopoutBtn.parentNode.getAttribute('aria-describedby'));
  assert.match(popoutNote.textContent, /自动（当前隐藏）/);
  deviceState.autoPopoutVisible = true;
  studio.refreshDevicePrefs();
  assert.match(popoutNote.textContent, /自动（当前显示）/);
  multiBtn.click();
  showKeybarBtn.click();
  hidePopoutBtn.click();
  previewBtns[2].click();
  assert.deepEqual(deviceChanges, [
    { layoutMode: 'multi' }, { keybarMode: 'show' }, { popoutMode: 'hide' }, { previewMode: 'zh' },
  ]);
  assert.equal(multiBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(showKeybarBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(hidePopoutBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(previewBtns[2].getAttribute('aria-pressed'), 'true');
  assert.deepEqual(studio.getDraft(), draftBeforeDevice, 'per-device overrides must not alter synced ui_prefs draft');
  assert.equal(previewApplies.length, 0);
  // Resetting synced draft does not revert per-device choices
  modal.querySelector('[data-action="reset"]').click();
  assert.equal(multiBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(showKeybarBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(hidePopoutBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(previewBtns[2].getAttribute('aria-pressed'), 'true');

  // Nudge 'preview' left twice from the default -> draft updates, live workspace untouched
  const mainStage = modal.querySelector('.ls-stage[data-group="main"]');
  const mainCard = (pane) => mainStage.children.find((c) => c.getAttribute('data-pane') === pane);
  mainCard('preview').querySelector('[data-move="-1"]').click();
  mainCard('preview').querySelector('[data-move="-1"]').click();
  assert.deepEqual(studio.getDraft().layout.main_order, ['files', 'preview', 'term', 'explain']);
  assert.equal(previewApplies.length, 0);

  // Nudge first main card ('files') right -> ['preview', 'files', 'term', 'explain']
  const firstCardRightBtn = mainStage.children[0].querySelector('[data-move="1"]');
  firstCardRightBtn.click();
  assert.deepEqual(studio.getDraft().layout.main_order, ['preview', 'files', 'term', 'explain']);
  assert.equal(previewApplies.length, 0);

  // Pointer drag: drag 'preview' (index 0) past index 2 midpoint -> moves to index 2
  const attachRects = (stage) => {
    stage.children.forEach((card, idx) => {
      card.getBoundingClientRect = () => ({
        left: idx * 100,
        right: (idx + 1) * 100,
        top: 0,
        bottom: 80,
        width: 100,
        height: 80,
        x: idx * 100,
        y: 0,
      });
    });
  };
  attachRects(mainStage);
  mainStage.dispatch('pointerdown', { target: mainStage.children[0].querySelector('.ls-grip'), button: 0, pointerId: 1, clientX: 50 });
  win.dispatch('pointermove', { pointerId: 1, clientX: 260 });
  assert.equal(mainCard('preview').classList.contains('is-dragging'), true);
  assert.deepEqual(studio.getDraft().layout.main_order, ['files', 'term', 'preview', 'explain']);
  win.dispatch('pointerup', { pointerId: 1, clientX: 260 });
  assert.equal(mainStage.children.some((c) => c.classList.contains('is-dragging')), false);
  assert.equal(previewApplies.length, 0);

  // Swap pop & both, toggle default_open for explain & pop_files, customize mobile tab order
  modal.querySelector('[data-swap="pop"]').click();
  modal.querySelector('[data-swap="both"]').click();
  assert.deepEqual(studio.getDraft().layout.pop_order, ['preview', 'files']);
  assert.deepEqual(studio.getDraft().layout.both_order, ['translation', 'original']);

  const explainCheck = modal.querySelector('[data-default-open="explain"]');
  explainCheck.checked = true;
  explainCheck.dispatch('change');
  assert.equal(studio.getDraft().layout.default_open.explain, true);

  const popFilesCheck = modal.querySelector('[data-default-open="pop_files"]');
  popFilesCheck.checked = false;
  popFilesCheck.dispatch('change');
  assert.equal(studio.getDraft().layout.default_open.pop_files, false);

  const mobileFollowCheck = modal.querySelector('[data-mobile-follow="true"]');
  mobileFollowCheck.checked = false;
  mobileFollowCheck.dispatch('change');
  const mobileStage = modal.querySelector('.ls-stage[data-group="mobile"]');
  assert.equal(mobileStage.hidden, false);
  mobileStage.children[0].querySelector('[data-move="1"]').click();
  assert.deepEqual(studio.getDraft().layout.mobile_tab_order, ['term', 'files', 'preview', 'explain']);
  assert.equal(previewApplies.length, 0);

  // Stage 2: click '试看效果' -> calls onPreviewApply once, hides modal, shows preview bar
  modal.querySelector('[data-action="preview"]').click();
  assert.equal(previewApplies.length, 1);
  assert.deepEqual(previewApplies[0], studio.getDraft());
  assert.equal(modal.hidden, true);
  assert.equal(previewBar.hidden, false);
  assert.equal(studio.isOpen(), true);
  assert.equal(studio.isPreviewing(), true);

  // Click '继续调整' -> reopens modal, hides preview bar, still previewing
  previewBar.querySelector('[data-action="resume"]').click();
  assert.equal(modal.hidden, false);
  assert.equal(previewBar.hidden, true);
  assert.equal(studio.isPreviewing(), true);

  // Back to preview bar and click '取消还原' -> calls onPreviewRevert with saved prefs
  modal.querySelector('[data-action="preview"]').click();
  assert.equal(previewApplies.length, 2);
  previewBar.querySelector('[data-action="revert"]').click();
  assert.equal(previewReverts.length, 1);
  assert.deepEqual(previewReverts[0], savedState.prefs);
  assert.equal(modal.hidden, true);
  assert.equal(previewBar.hidden, true);
  assert.equal(studio.isOpen(), false);
  assert.equal(studio.isPreviewing(), false);

  // Reopen, edit, test 409 error handling keeps modal open and shows error message
  studio.open();
  modal.querySelector('.ls-stage[data-group="main"]').children[0].querySelector('[data-move="1"]').click();
  nextSaveResult = { ok: false, status: 409, error: '版本冲突，请刷新重试' };
  modal.querySelector('[data-action="save"]').click();
  await tick();
  assert.equal(saveCalls.length, 1);
  assert.equal(saveCalls[0].expectedRev, 7);
  assert.equal(modal.hidden, false);
  assert.equal(studio.isOpen(), true);
  const statusEl = modal.querySelector('.ls-status');
  assert.equal(statusEl.hidden, false);
  assert.equal(statusEl.classList.contains('is-error'), true);
  assert.equal(statusEl.textContent, '版本冲突，请刷新重试');

  // Now succeed on save -> closes cleanly, updates saved rev, notifies
  const expectedDraft = studio.getDraft();
  nextSaveResult = { ok: true, prefs: expectedDraft, rev: 8 };
  modal.querySelector('[data-action="save"]').click();
  await tick();
  assert.equal(saveCalls.length, 2);
  assert.deepEqual(saveCalls[1].draft, expectedDraft);
  assert.equal(modal.hidden, true);
  assert.equal(previewBar.hidden, true);
  assert.equal(studio.isOpen(), false);
  assert.equal(studio.isPreviewing(), false);
  assert.equal(notifications.length, 1);

  // Dispose removes DOM nodes and leaves zero listeners on document/window/roots
  studio.dispose();
  assert.equal(doc.getElementById('layout-studio'), null);
  assert.equal(doc.getElementById('layout-preview-bar'), null);
  assert.equal(doc.listenerCount(), 0);
  assert.equal(win.listenerCount(), 0);
  assert.equal(modal.listenerCount(), 0);
  assert.equal(previewBar.listenerCount(), 0);
});
