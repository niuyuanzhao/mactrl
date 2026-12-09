// Lifelong learning profile page (mental models, open threads, preferences, manual records),
// Graphiti facts (queried only with a search term), memory timeline and RAG recall toggles.
import { T } from './strings.js';
import { explainRoutes, resultDetail } from './wire.js';

const LIST_SECTIONS = Object.freeze([
  ['style_preferences', T.profileStyle],
  ['implicit_signals', T.profileSignals],
  ['notation_preferences', T.profileNotation],
]);
const MEMORY_KINDS = Object.freeze([
  ['style_preference', T.memoryKindStyle],
  ['mental_model', T.memoryKindModel],
  ['open_thread', T.memoryKindThread],
  ['notation_preference', T.memoryKindNotation],
]);

export function createKbProfile({ api, kit, notify, onNotesChanged, onRepaint }) {
  let profile = null;
  let profileError = '';
  let timeline = [];
  let facts = [];
  let graphitiActive = false;
  let graphitiQueried = false;
  let graphitiQuery = '';
  let graphitiError = '';
  let memoryLoaded = false;
  let memoryPending = null;
  let memorySeq = 0;
  let memoryLastQ = null;

  function setProfile(next, error) {
    profile = next || null;
    profileError = !next && error ? String(error) : '';
  }

  function setProfileError(error) {
    profileError = String(error || '');
  }

  async function refreshMemory(query, force = false) {
    const q = String(query || '').trim();
    if (!force && memoryPending) return memoryPending;
    if (memoryLoaded && !force && q === memoryLastQ) return null;
    const seq = ++memorySeq;
    const url = q ? `${explainRoutes.kbMemory}?q=${encodeURIComponent(q)}` : explainRoutes.kbMemory;
    const run = (async () => {
      const res = await api.getJson(url, { cache: 'no-store' });
      if (seq !== memorySeq) return res;
      if (res.ok && res.data) {
        const d = res.data;
        timeline = Array.isArray(d.timeline) ? d.timeline : [];
        graphitiActive = Boolean(d.graphiti_active);
        graphitiQueried = d.graphiti_queried === true;
        graphitiError = typeof d.graphiti_error === 'string' ? d.graphiti_error : '';
        graphitiQuery = graphitiQueried || graphitiError ? q : '';
        facts = graphitiQueried && !graphitiError ? (d.graphiti_facts || []) : [];
        if (d.profile) setProfile(d.profile, '');
        else if (d.profile_error) setProfile(null, d.profile_error);
        memoryLastQ = q;
        memoryLoaded = true;
      } else if (res.data?.error === 'profile_unreadable') {
        setProfile(null, res.data.detail || T.profileUnreadable);
        graphitiQueried = false;
        graphitiError = '';
        graphitiQuery = '';
        facts = [];
        memoryLastQ = null;
      } else {
        notify(resultDetail(res, T.memoryLoadFailed), 'alert');
      }
      onRepaint?.();
      return res;
    })();
    memoryPending = run;
    try {
      return await run;
    } finally {
      if (memoryPending === run) memoryPending = null;
    }
  }

  function errorBanner(detail, inProfile) {
    const box = kit.el('div', `ob-profile-err${inProfile ? ' in-page' : ''} is-alert`);
    box.setAttribute('role', 'alert');
    box.textContent = inProfile ? T.profileErrorInPage(detail) : T.profileError(detail);
    return box;
  }

  function ragControl(docType, id, excluded, applied) {
    const b = kit.button(excluded ? T.ragRestore : T.ragExclude, 'ctl-xs', T.ragTitle, async () => {
      b.disabled = true;
      const res = await api.postJson(explainRoutes.kbContext, { doc_type: docType, source_id: id, excluded: !excluded });
      b.disabled = false;
      if (!res.ok || !res.data?.ok) {
        notify(resultDetail(res, T.ragFailed), 'alert');
        return;
      }
      applied(res.data.excluded);
      notify(res.data.excluded ? T.ragExcluded : T.ragRestored);
    });
    b.setAttribute('data-action', excluded ? 'rag-restore' : 'rag-exclude');
    return b;
  }

  async function removeEntry(payload) {
    const res = await api.postJson(explainRoutes.kbProfileRemove, payload);
    if (res.ok && res.data?.profile) {
      profile = res.data.profile;
      notify(payload.action === 'resolve' ? T.threadResolved : T.removed);
      await onNotesChanged?.();
    } else {
      notify(resultDetail(res, T.actionFailed), 'alert');
      onRepaint?.();
    }
    return res;
  }

  function item(text, quote) {
    const li = kit.el('li', 'ob-prof-item');
    const span = kit.el('span', 'ob-prof-text', text);
    if (quote) span.title = T.evidenceQuote(quote);
    li.appendChild(span);
    return li;
  }

  function removeButton(title, payload, label = '×') {
    const b = kit.button(label, 'ctl-xs ob-prof-rm', title, async () => {
      b.disabled = true;
      await removeEntry(payload);
    });
    b.setAttribute('aria-label', title);
    return b;
  }

  function render(view) {
    const page = kit.el('article', 'ob-page');
    page.appendChild(kit.el('h1', 'ob-title', T.profileTitle));
    page.appendChild(kit.el('div', 'ob-lede', T.profileLede));
    if (profileError && !profile) {
      page.appendChild(errorBanner(profileError, true));
      view.appendChild(page);
      return;
    }
    const p = profile || {};
    const evidence = p.profile_meta?.evidence || {};
    page.appendChild(kit.el('h2', '', T.profileModels));
    const models = Object.entries(p.mental_models || {});
    if (!models.length) page.appendChild(kit.el('div', 'ob-none', T.profileModelsEmpty));
    else {
      const ul = kit.el('ul', 'ob-prof-list');
      for (const [concept, info] of models) {
        const m = info && typeof info === 'object' ? info : {};
        const links = Array.isArray(m.links_to) && m.links_to.length ? T.profileLinks(m.links_to.join('、')) : '';
        const li = item(`${concept}${m.domain ? ` (${m.domain})` : ''}: ${m.summary || ''}${links}`, m.evidence_quote);
        li.appendChild(removeButton(T.removeModel, { mental_model_key: concept }));
        ul.appendChild(li);
      }
      page.appendChild(ul);
    }
    page.appendChild(kit.el('h2', '', T.profileThreads));
    const threads = Array.isArray(p.open_threads) ? p.open_threads : [];
    const open = threads.filter((t) => t?.status === 'open');
    const resolved = threads.filter((t) => t?.status === 'resolved');
    if (!open.length && !resolved.length) page.appendChild(kit.el('div', 'ob-none', T.profileThreadsEmpty));
    else {
      const ul = kit.el('ul', 'ob-prof-list');
      for (const t of open) {
        const li = item(`○ ${t.thread}${t.domain ? ` (${t.domain})` : ''}`, t.evidence_quote);
        li.appendChild(removeButton(T.markResolved, { action: 'resolve', thread_id: t.id, resolution: T.resolvedInWorkbench }, '✓'));
        li.appendChild(removeButton(T.removeThread, { thread_id: t.id }));
        ul.appendChild(li);
      }
      for (const t of resolved.slice(-10).reverse()) {
        const li = item(`● ${t.thread} → ${t.resolution || T.resolved}`, t.evidence_quote);
        li.appendChild(removeButton(T.removeRecord, { thread_id: t.id }));
        ul.appendChild(li);
      }
      page.appendChild(ul);
    }
    const sections = [...LIST_SECTIONS];
    if (Array.isArray(p.learning_gaps) && p.learning_gaps.length) sections.push(['learning_gaps', T.profileGaps]);
    for (const [kind, title] of sections) {
      page.appendChild(kit.el('h2', '', title));
      const values = Array.isArray(p[kind]) ? p[kind] : [];
      if (!values.length) {
        page.appendChild(kit.el('div', 'ob-none', T.none));
        continue;
      }
      const ul = kit.el('ul', 'ob-prof-list');
      for (const value of values) {
        const li = item(value, evidence[value]?.quote);
        li.appendChild(removeButton(T.removeRecord, { kind, item: value }));
        ul.appendChild(li);
      }
      page.appendChild(ul);
    }
    const mastery = Object.entries(p.mastery || {});
    if (mastery.length) {
      page.appendChild(kit.el('h2', '', T.profileMastery));
      const ul = kit.el('ul', 'ob-prof-list');
      for (const [key, value] of mastery) {
        const info = value && typeof value === 'object' ? value : {};
        const li = item(`${key}: ${info.level || ''}${info.domain ? ` (${info.domain})` : ''}`, evidence[`mastery:${key}`]?.quote);
        li.appendChild(removeButton(T.removeRecord, { mastery_key: key }));
        ul.appendChild(li);
      }
      page.appendChild(ul);
    }
    page.appendChild(renderAddMemory());
    renderGraphiti(page);
    renderTimeline(page);
    view.appendChild(page);
  }

  function renderAddMemory() {
    const row = kit.el('div', 'ex-cfg-row ob-addpref');
    const kindSel = kit.el('select', 'ws-input ctl-sm');
    kindSel.setAttribute('data-role', 'memory-kind');
    for (const [value, label] of MEMORY_KINDS) kindSel.appendChild(kit.option(value, label));
    const input = kit.el('input', 'ws-input ctl-sm');
    input.type = 'text';
    input.placeholder = T.memoryPlaceholder;
    input.setAttribute('data-role', 'memory-text');
    const save = kit.button(T.remember, 'ctl-sm is-active', '', async () => {
      const value = String(input.value || '').trim();
      if (!value) return;
      let payload;
      if (kindSel.value === 'mental_model') {
        const parts = value.split(/[\uFF1A:]/, 2);
        payload = { operations: [{ op: 'UPSERT_MENTAL_MODEL', concept: parts[0].trim(), summary: (parts[1] || parts[0]).trim(), evidence_quote: value }] };
      } else if (kindSel.value === 'open_thread') {
        payload = { operations: [{ op: 'OPEN_THREAD', thread: value, evidence_quote: value }] };
      } else {
        payload = { kind: kindSel.value, content: value, title: T.memoryExplicitTitle, evidence_quote: value };
      }
      save.disabled = true;
      const res = await api.postJson(explainRoutes.kbMemory, payload);
      save.disabled = false;
      if (res.ok) {
        notify(T.remembered);
        input.value = '';
        await onNotesChanged?.();
      } else {
        notify(resultDetail(res, T.saveFailed), 'alert');
      }
    });
    save.setAttribute('data-action', 'memory-save');
    row.append(kindSel, input, save);
    return row;
  }

  function renderGraphiti(page) {
    // Only draw facts after a real query; never imply "no facts" when nothing was asked.
    if (graphitiActive && !graphitiQueried && !graphitiError) page.appendChild(kit.el('div', 'ob-none', T.graphitiQueryHint));
    if (!graphitiQueried && !graphitiError) return;
    page.appendChild(kit.el('h2', '', T.graphitiFactsTitle(graphitiQuery)));
    if (graphitiError) {
      page.appendChild(kit.el('div', 'ob-none ob-graphiti-err', T.graphitiFailed(graphitiError)));
      return;
    }
    if (!facts.length) {
      page.appendChild(kit.el('div', 'ob-none', T.graphitiNoFacts(graphitiQuery)));
      return;
    }
    const ul = kit.el('ul', 'ob-prof-list');
    for (const fact of facts.slice(0, 20)) {
      const valid = fact.valid_at ? ` [${String(fact.valid_at).slice(0, 10)}]` : '';
      const invalid = fact.invalid_at ? ` [${T.updatedOn(String(fact.invalid_at).slice(0, 10))}]` : '';
      ul.appendChild(item(`${fact.name ? `${fact.name}: ` : ''}${fact.fact || ''}${valid}${invalid}`));
    }
    page.appendChild(ul);
  }

  function renderTimeline(page) {
    if (!timeline.length) return;
    const det = kit.el('details', 'ob-sec');
    det.appendChild(kit.el('summary', '', T.timelineTitle(timeline.length)));
    const ul = kit.el('ul', 'ob-tl-list');
    for (const ev of timeline.slice(0, 20)) {
      const prev = ev.previous ? ` [${T.supersedes(String(ev.previous).slice(0, 60))}]` : '';
      const ts = String(ev.ts || '').slice(0, 16).replace('T', ' ');
      const li = kit.el('li', 'ob-tl-item');
      li.appendChild(kit.el('span', 'ob-tl-text', `[${ev.op_type || 'ADD'} · ${ts}] ${ev.title || ev.kind}: ${ev.content}${prev}`));
      if (ev.id && typeof ev.rag_excluded === 'boolean') {
        let control;
        const make = () => ragControl('memory', ev.id, ev.rag_excluded, (value) => {
          ev.rag_excluded = value;
          const fresh = make();
          control.replaceWith(fresh);
          control = fresh;
        });
        control = make();
        li.appendChild(control);
      }
      ul.appendChild(li);
    }
    det.appendChild(ul);
    page.appendChild(det);
  }

  return {
    get profileError() { return profileError; },
    get hasProfile() { return Boolean(profile); },
    setProfile, setProfileError, refreshMemory, errorBanner, ragControl, removeEntry, render,
  };
}
