// Route editor of the UCP models page: two-line candidate rows (drag grip with the order number,
// model, move/remove, caps badge, inline per-tier effort dropdowns), the per-route effort matrix,
// and the grouped add/swap pickers. Order changes three ways that share one move: drag the grip,
// focus it and press ↑/↓, or the ↑/↓ buttons. Effort cells are native <select>s like the policy
// page's (no user-select:none ancestor here, so phone pickers open). Edits only touch the local
// draft; saving is the page's job.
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

// A drag only starts after this much vertical travel, so a tap on the grip never reorders.
const DRAG_START_PX = 4;

/** Final index of a dragged row: how many of the other rows' midpoints its centre has passed. */
export function dropIndex(otherMids, centerY) {
  return otherMids.reduce((n, mid) => n + (centerY > mid ? 1 : 0), 0);
}

export function createRouteEditor(kit, st, repaint) {
  const { el, button } = kit;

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

  // Pointer drag on the grip (mouse, pen and touch alike): the row follows the pointer, the rows it
  // passes slide into the vacated slot, and the draft changes once on release. Cancel restores.
  function beginDrag(e, li, grip, from) {
    if ((e.button ?? 0) !== 0 || st.draft.length < 2 || !li.parentNode) return;
    const rows = [...li.parentNode.children].filter((n) => n.classList?.contains('r1e'));
    const others = rows.filter((r) => r !== li);
    const own = li.getBoundingClientRect();
    const mids = others.map((r) => {
      const b = r.getBoundingClientRect();
      return b.top + b.height / 2;
    });
    const neighbour = rows[from + 1] || rows[from - 1];
    const step = neighbour ? Math.abs(neighbour.getBoundingClientRect().top - own.top) || own.height : own.height;
    const y0 = e.clientY;
    const mid0 = own.top + own.height / 2;
    let to = from;
    let active = false;
    try { grip.setPointerCapture?.(e.pointerId); } catch { /* synthetic or already released pointer */ }
    e.preventDefault?.();
    const shift = () => others.forEach((r, k) => {
      const was = k < from ? k : k + 1;
      const now = k < to ? k : k + 1;
      r.style.transform = now === was ? '' : `translateY(${(now - was) * step}px)`;
    });
    const onMove = (ev) => {
      const dy = ev.clientY - y0;
      if (!active && Math.abs(dy) < DRAG_START_PX) return;
      if (!active) {
        active = true;
        li.classList.add('dragging');
        others.forEach((r) => r.classList.add('shifting'));
      }
      li.style.transform = `translateY(${dy}px)`;
      const next = dropIndex(mids, mid0 + dy);
      if (next !== to) {
        to = next;
        shift();
      }
    };
    const finish = (commit) => {
      grip.removeEventListener('pointermove', onMove);
      grip.removeEventListener('pointerup', onUp);
      grip.removeEventListener('pointercancel', onCancel);
      try { grip.releasePointerCapture?.(e.pointerId); } catch { /* already released */ }
      li.classList.remove('dragging');
      li.style.transform = '';
      others.forEach((r) => {
        r.classList.remove('shifting');
        r.style.transform = '';
      });
      if (commit && active) move(from, to);
    };
    const onUp = () => finish(true);
    const onCancel = () => finish(false);
    grip.addEventListener('pointermove', onMove);
    grip.addEventListener('pointerup', onUp);
    grip.addEventListener('pointercancel', onCancel);
  }

  function editRow(c, i) {
    const ix = st.index;
    const draft = st.draft;
    const li = el('li', 'r1e');
    const top = el('div', 'r1');
    const grip = el('span', 'ord grip', String(i + 1));
    grip.title = EDIT_STRINGS.dragTitle;
    grip.tabIndex = 0;
    grip.setAttribute('role', 'button');
    grip.setAttribute('aria-label', EDIT_STRINGS.dragLabel(i + 1));
    grip.addEventListener('keydown', (e) => {
      const to = e.key === 'ArrowUp' ? i - 1 : e.key === 'ArrowDown' ? i + 1 : null;
      if (to === null) return;
      e.preventDefault?.();
      move(i, to, true);
    });
    grip.addEventListener('pointerdown', (e) => beginDrag(e, li, grip, i));
    if (st.focusOrd === i) {
      // Keyboard moves rebuild the list; the grip of the moved row keeps the focus.
      st.focusOrd = null;
      queueMicrotask(() => { if (grip.isConnected) grip.focus(); });
    }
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

    const head = el('div', 'er eh');
    head.appendChild(el('span', 'en', EDIT_STRINGS.matrixCorner));
    ix.tiers().forEach((tier) => head.appendChild(el('span', 'eh-col', tier)));
    wrap.appendChild(head);

    st.draft.forEach((c) => {
      const r = el('div', 'er');
      const base = splitCandidate(c.upstream).base;
      const nm = el('span', 'en', base);
      const cm = ix.capMeta(ix.capsOf(base));
      nm.dataset.cap = cm.text;
      nm.title = `${c.upstream}\n${cm.text}: ${cm.title}`;
      if (!ix.known(base)) nm.classList.add('gone');
      r.appendChild(nm);
      ix.tiers().forEach((tier) => r.appendChild(effCell(c, base, tier, false)));
      wrap.appendChild(r);
    });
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

  return { editRow, effMatrix, addPicker, swapPicker };
}
