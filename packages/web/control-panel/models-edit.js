// Route editor of the UCP models page: two-line candidate rows (drag grip with the order number,
// model, move/remove, caps badge, inline per-tier effort dropdowns), the per-route effort matrix,
// and the grouped add/swap pickers. Order changes three ways that share one move: drag the grip,
// focus it and press ↑/↓, or the ↑/↓ buttons. Effort cells are native <select>s like the policy
// page's (no user-select:none ancestor here, so phone pickers open). Edits only touch the local
// draft; saving is the page's job.
import { mountReorder } from '../shared/pointer-ui.js';
import { splitCandidate, swapCandidate } from './models-catalog.js';
import { formatCompactTokens } from './panel.js';

export const EDIT_STRINGS = Object.freeze({
  missingTitle: (up) => `${up}：CPA 的模型列表中没有此模型，调用将返回 502`,
  swapTitle: '\n更换模型',
  moveUp: '上移一位（order 即尝试顺序）',
  moveDown: '下移一位',
  remove: '从此路由中移除',
  effortClamped: '强度 ⚠',
  effortTable: '强度 ⋯',
  effortClampNote: (tiers) => `\n⚠ ${tiers} 档将被 CPA 静默钳位`,
  effortOpenMatrix: '\n打开对齐强度矩阵',
  noThinking: '不思考',
  noThinkingTitle: '此模型不支持思考，强度值将被 CPA 丢弃',
  unset: '未设置 ⚠',
  unsetTitle: '此候选尚无强度表：将以无强度方式运行，保存将被拒绝。\n逐格设置',
  cellNoThinkingTitle: '此模型不支持思考，该值将被 CPA 丢弃',
  cellTitle: (tier, label) => `${tier} 档 → 发送 ${label}`,
  cellUnset: '（未设置）',
  cellClampTitle: (hit) => `\n⚠ 此模型上限为 ${hit},CPA 将静默钳位至该值`,
  back: '← 返回',
  matrixTitle: (route) => `${route} 的强度表`,
  matrixCorner: '候选 / 能力',
  matrixTip: '每格从下拉菜单选取值。有离散档位的模型列出档名，'
    + '仅支持预算的模型列出数字，均以该模型的能力为准。',
  cellAria: (tier) => `${tier} 档强度`,
  cellUnsetOption: '—',
  dragTitle: '拖动调整顺序（order 即尝试顺序）；选中后也可按 ↑/↓ 键',
  dragLabel: (n) => `第 ${n} 位：拖动或按上下方向键调整顺序`,
  noCatalog: '无法获取 CPA 模型列表',
  currentModel: '当前正在使用此模型\n',
  pickTitle: (id, text, title, provider, image) => `${id} (${text})\n${title}\nprovider=${provider} image=${image}`,
  swapHead: (n, base) => `更换第 ${n} 个候选：${base}`,
  keep: '不更换',
  offTag: '已停用',
  offTagTitle: '本路由已停用此候选（保存路由时原样保留；退出编辑后点「启用」恢复）',
});

/** Create the UCP route editor (candidate rows, vertical reorder, effort matrix, pickers). */
export function createRouteEditor(kit, st, repaint) {
  const { el, button } = kit;
  let activeList = null;
  let activeReorder = null;
  let dragShift = null;

  // One dropdown per tier: the model's own values, the current value first when it is outside them
  // (a clamped or legacy level), and a disabled "—" while unset so a choice is always explicit.
  function effCell(c, base, tier, inline) {
    const ix = st.index;
    const val = c.efforts ? String(c.efforts[tier] || '') : '';
    const hit = ix.clampedTo(base, val);
    const caps = ix.capsOf(base);
    const noThinking = Boolean(caps && caps.thinking === false);
    const shown = (id) => (inline ? id : ix.effortLabel(id));
    const clampText = hit ? (inline ? `${val}→${hit}` : `${val} → ${hit}`) : '';
    const sel = el('select', inline ? '' : 'ec');
    sel.setAttribute('aria-label', EDIT_STRINGS.cellAria(tier));
    const add = (value, text, disabled = false) => {
      const o = el('option', '', text);
      o.value = value;
      if (disabled) o.disabled = true;
      sel.appendChild(o);
    };
    const ids = (noThinking ? [] : ix.cellValues(base)).map((x) => String(x.id));
    if (!val) add('', EDIT_STRINGS.cellUnsetOption, true);
    else if (!ids.includes(val)) add(val, clampText || shown(val));
    ids.forEach((id) => add(id, id === val && clampText ? clampText : shown(id)));
    sel.value = val;
    const title = noThinking
      ? EDIT_STRINGS.cellNoThinkingTitle
      : EDIT_STRINGS.cellTitle(tier, val ? ix.effortLabel(val) : EDIT_STRINGS.cellUnset)
        + (hit ? EDIT_STRINGS.cellClampTitle(hit) : '');
    sel.disabled = noThinking;
    sel.addEventListener('change', () => {
      if (!sel.value || sel.value === val) return;
      if (!c.efforts) c.efforts = {};
      c.efforts[tier] = sel.value;
      repaint();
    });
    if (!inline) {
      sel.title = title;
      if (hit) sel.classList.add('clamp');
      return sel;
    }
    const cell = el('label', `ec-in${hit ? ' clamp' : ''}${val ? '' : ' unset'}`);
    cell.title = title;
    cell.append(el('span', 'ec-t', tier), sel);
    return cell;
  }

  // The single reorder used by the grip (drag or arrow keys) and the ↑/↓ buttons.
  function move(from, to, refocus = false) {
    const draft = st.draft;
    if (from === to || to < 0 || to >= draft.length) return;
    draft.splice(to, 0, draft.splice(from, 1)[0]);
    if (refocus) st.focusOrd = to;
    repaint();
  }

  function clearDragVisual() {
    if (!dragShift) return;
    const { li, others } = dragShift;
    dragShift = null;
    li.classList.remove('dragging');
    li.style.transform = '';
    for (const r of others) {
      r.classList.remove('shifting');
      r.style.transform = '';
    }
  }

  // Bind shared vertical reorder on a route's <ul> container (mouse, pen, touch, and ↑/↓ keys).
  function bindList(ul) {
    if (activeList === ul) return;
    activeReorder?.dispose();
    clearDragVisual();
    activeList = ul;
    if (!ul) { activeReorder = null; return; }
    const listRows = () => Array.from(ul.children ?? []).filter((n) => n.classList?.contains('r1e'));
    activeReorder = mountReorder({
      axis: 'vertical', container: ul, items: listRows, handleSelector: '.grip', focusKey: (li) => li.dataset.rowIdx,
      onPreview(_ordered, { from, to, delta }) {
        const rows = listRows(), li = rows[from];
        if (!li) return;
        if (!dragShift || dragShift.li !== li) {
          clearDragVisual();
          const others = rows.filter((r) => r !== li), own = li.getBoundingClientRect();
          const nb = rows[from + 1] || rows[from - 1];
          const step = nb ? Math.abs(nb.getBoundingClientRect().top - own.top) || own.height : own.height;
          li.classList.add('dragging');
          for (const r of others) r.classList.add('shifting');
          dragShift = { li, others, step };
        }
        li.style.transform = `translateY(${delta}px)`;
        dragShift.others.forEach((r, k) => {
          const was = k < from ? k : k + 1, now = k < to ? k : k + 1;
          r.style.transform = now === was ? '' : `translateY(${(now - was) * dragShift.step}px)`;
        });
      },
      onCommit: (_ordered, { from, to, input }) => { clearDragVisual(); move(from, to, input === 'keyboard'); },
      onCancel: clearDragVisual,
    });
  }

  function editRow(c, i) {
    const ix = st.index, draft = st.draft, li = el('li', 'r1e'), top = el('div', 'r1');
    li.dataset.rowIdx = String(i);
    const grip = el('span', 'ord grip', String(i + 1));
    grip.title = EDIT_STRINGS.dragTitle;
    grip.tabIndex = 0;
    grip.setAttribute('role', 'button');
    grip.setAttribute('aria-label', EDIT_STRINGS.dragLabel(i + 1));
    if (st.focusOrd === i) { st.focusOrd = null; queueMicrotask(() => { if (grip.isConnected) grip.focus(); }); }
    top.appendChild(grip);

    const sp = splitCandidate(c.upstream);
    const nm = el('span', 'nm', sp.base);
    nm.title = c.upstream;
    if (!ix.known(sp.base)) {
      // Flag but never block saving: a flaky CPA list must not lock the route editor.
      nm.classList.add('gone');
      nm.title = EDIT_STRINGS.missingTitle(c.upstream);
    }
    nm.classList.add('sw');
    nm.title += EDIT_STRINGS.swapTitle;
    nm.addEventListener('click', () => {
      st.swapIdx = i;
      st.effRoute = null;
      repaint();
    });
    top.appendChild(nm);

    const up = button('↑', '', EDIT_STRINGS.moveUp, () => move(i, i - 1));
    up.disabled = i === 0;
    const dn = button('↓', '', EDIT_STRINGS.moveDown, () => move(i, i + 1));
    dn.disabled = i === draft.length - 1;
    // A route without candidates would vanish (and the server rejects it).
    const rm = button('×', '', EDIT_STRINGS.remove, () => {
      draft.splice(i, 1);
      repaint();
    });
    rm.disabled = draft.length <= 1;

    const bot = el('div', 'r2 r2e');
    const caps = ix.capsOf(sp.base);
    const cm = ix.capMeta(caps);
    const capSpan = el('span', `cap-tag ${cm.cls}`, cm.text);
    capSpan.title = cm.title;
    bot.appendChild(capSpan);

    // Exactly one .eff per row: the matrix entry and its summary.
    const eb = button('', 'eff');
    if (c.efforts) {
      const clamped = ix.tiers().filter((t) => ix.clampedTo(sp.base, String(c.efforts[t])));
      eb.textContent = clamped.length ? EDIT_STRINGS.effortClamped : EDIT_STRINGS.effortTable;
      if (clamped.length) eb.classList.add('clamp');
      eb.title = ix.tiers().map((t) => `${t} → ${c.efforts[t]}`).join('\n')
        + (clamped.length ? EDIT_STRINGS.effortClampNote(clamped.join('/')) : '')
        + EDIT_STRINGS.effortOpenMatrix;
      eb.addEventListener('click', () => {
        st.effRoute = st.editing;
        repaint();
      });
    } else if (caps && caps.thinking === false) {
      eb.textContent = EDIT_STRINGS.noThinking;
      eb.disabled = true;
      eb.title = EDIT_STRINGS.noThinkingTitle;
      eb.classList.add('noth');
    } else {
      eb.textContent = EDIT_STRINGS.unset;
      eb.classList.add('warn');
      eb.title = EDIT_STRINGS.unsetTitle;
      eb.addEventListener('click', () => {
        st.effRoute = st.editing;
        repaint();
      });
    }
    top.append(up, dn, rm);
    if (Number.isInteger(c.input_budget) && c.input_budget > 0) {
      const bt = el('span', 'edit-ctx-tag', `窗口 ${formatCompactTokens(c.input_budget)}`);
      bt.title = `本路由独立窗口：${c.input_budget} token（保存路由时将原样保留；退出编辑后点击窗口芯片可修改或清除）`;
      bot.appendChild(bt);
    }
    if (c.enabled === false) {
      const offTag = el('span', 'edit-ctx-tag', EDIT_STRINGS.offTag);
      offTag.title = EDIT_STRINGS.offTagTitle;
      bot.appendChild(offTag);
    }
    bot.appendChild(eb);
    if (!(caps && caps.thinking === false)) {
      ix.tiers().forEach((tier) => bot.appendChild(effCell(c, sp.base, tier, true)));
    }
    li.append(top, bot);
    return li;
  }

  function effMatrix(sec, route) {
    const ix = st.index;
    const wrap = el('div', 'svc-eff');
    const hd = el('div', 'eff-hd');
    hd.appendChild(button(EDIT_STRINGS.back, 'eff-back', '', () => {
      st.effRoute = null;
      repaint();
    }));
    hd.appendChild(el('span', 'eff-t', EDIT_STRINGS.matrixTitle(route)));
    wrap.appendChild(hd);
    const grid = kit.renderGrid({
      kind: 'matrix',
      corner: EDIT_STRINGS.matrixCorner,
      columns: ix.tiers(),
      rows: st.draft,
      rowHeader: (c) => {
        const base = splitCandidate(c.upstream).base;
        const nm = el('span', 'en', base);
        const cm = ix.capMeta(ix.capsOf(base));
        nm.dataset.cap = cm.text;
        nm.title = `${c.upstream}\n${cm.text}: ${cm.title}`;
        if (!ix.known(base)) nm.classList.add('gone');
        return nm;
      },
      cell: (c, tier) => effCell(c, splitCandidate(c.upstream).base, tier, false),
    });
    for (const child of Array.from(grid.children)) wrap.appendChild(child);
    wrap.appendChild(el('div', 'eff-tip', EDIT_STRINGS.matrixTip));
    sec.appendChild(wrap);
  }

  function decoratePickBtn(b, m, isCur) {
    const cm = st.index.capMeta(m.caps);
    b.className = `pick-m ${cm.cls}${isCur ? ' cur' : ''}`;
    b.dataset.cap = cm.text;
    b.title = (isCur ? EDIT_STRINGS.currentModel : '')
      + EDIT_STRINGS.pickTitle(m.id, cm.text, cm.title, m.provider, m.image);
  }

  // Catalog grouped by channel prefix; provider/image defaults always come from the server.
  function fillPicker(pick, skip, onPick, currentBase) {
    let lastPfx = null;
    st.index.models.forEach((m) => {
      if (skip.has(m.id)) return;
      const pfx = m.prefix || m.id.split('/')[0] || 'other';
      if (pfx !== lastPfx) {
        lastPfx = pfx;
        pick.appendChild(el('div', 'pick-grp', `${pfx} · ${m.provider || '?'}`));
      }
      const isCur = currentBase !== undefined && m.id === currentBase;
      const b = button(isCur ? `● ${m.id}` : m.id, '', '', () => onPick(m));
      decoratePickBtn(b, m, isCur);
      pick.appendChild(b);
    });
  }

  function addPicker(sec) {
    const pick = el('div', 'svc-pick');
    if (!st.index.hasModels) {
      pick.appendChild(el('span', '', EDIT_STRINGS.noCatalog));
      sec.appendChild(pick);
      return;
    }
    const have = new Set(st.draft.map((c) => splitCandidate(c.upstream).base));
    fillPicker(pick, have, (m) => {
      st.draft.push({ upstream: m.id, provider: m.provider, image: m.image });
      repaint();
    });
    sec.appendChild(pick);
  }

  function swapPicker(sec, idx) {
    const cur = st.draft[idx] || {};
    const curBase = splitCandidate(cur.upstream).base;
    const head = el('div', 'svc-eff-h');
    head.appendChild(el('span', '', EDIT_STRINGS.swapHead(idx + 1, curBase)));
    head.appendChild(button(EDIT_STRINGS.keep, '', '', () => {
      st.swapIdx = null;
      repaint();
    }));
    sec.appendChild(head);

    const pick = el('div', 'svc-pick');
    if (!st.index.hasModels) {
      pick.appendChild(el('span', '', EDIT_STRINGS.noCatalog));
      sec.appendChild(pick);
      return;
    }
    // Other candidates of this route are excluded (duplicates); the current one stays visible.
    const others = new Set(st.draft.filter((_, j) => j !== idx).map((c) => splitCandidate(c.upstream).base));
    fillPicker(pick, others, (m) => {
      st.draft = swapCandidate(st.draft, idx, m, st.index.capsOf(m.id));
      st.swapIdx = null;
      repaint();
    }, curBase);
    sec.appendChild(pick);
  }

  return { bindList, editRow, effMatrix, addPicker, swapPicker, dispose: () => bindList(null) };
}
