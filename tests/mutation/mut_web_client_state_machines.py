"""Preview freshness, reading handoff, and browser state-machine mutations."""

from runner import Manifest, MutationCase


_FILES = ("packages/web/tests/files-actions.test.mjs",)
_READING = ("packages/web/tests/reading-parity.test.mjs",)
_TRANSLATE = ("packages/web/tests/translate-parity.test.mjs",)
_CLOSEOUT = ("packages/web/tests/closeout-parity.test.mjs",)
_EXPLAINER = ("packages/web/tests/explainer-parity.test.mjs",)
_CONTROL_PANEL = ("packages/web/tests/control-panel-parity.test.mjs",)


MANIFEST = Manifest(
    name="web_client_state_machines",
    target_roots=(
        "packages/web/preview", "packages/web/translate", "packages/web/explainer",
        "packages/web/control-panel", "packages/web/entries", "packages/web/terminal",
        "packages/workspace/src",
    ),
    cases=(
        MutationCase(
            "first_disk_probe_seeds_only_the_rendered_tab",
            "packages/web/preview/open-files.js",
            "      if (openIds.has(id) && id !== loading && !loaded.has(id) "
            "&& (state.status === 'ok' || state.status === 'dataless')) {",
            "      if (current?.id === id && openIds.has(id) && id !== loading && !loaded.has(id)\n"
            "          && (state.status === 'ok' || state.status === 'dataless')) {",
            _FILES, runner="node",
        ),
        MutationCase(
            "trailing_stat_uses_first_busy_call_instead_of_latest",
            "packages/web/preview/open-files.js",
            "      queuedStat ??= Promise.withResolvers();\n"
            "      Object.assign(queuedStat, { statBatchFn, loadingId });",
            "      queuedStat ??= { ...Promise.withResolvers(), statBatchFn, loadingId };",
            _FILES, runner="node",
        ),
        MutationCase(
            "accepted_snapshots_do_not_request_disk_probes",
            "packages/web/preview/open-files.js",
            "    publish();\n    for (const listener of statListeners) listener();\n    return true;",
            "    publish();\n    return true;",
            _FILES, runner="node",
        ),
        MutationCase(
            "fresh_read_drops_cached_sample_without_a_ttl_bypass",
            "packages/workspace/src/mpworkspace/files.py",
            "            deadlines[key] = now + self._stat_ttl",
            "            deadlines[key] = now",
            ("packages/workspace/tests/test_workspace_core.py::test_fresh_read_bypasses_stat_cache_for_one_ttl",),
        ),
        MutationCase(
            "reading_cas_treats_a_conflict_with_a_winner_as_success",
            "packages/web/preview/reading.js",
            "      if (d.stale) {\n        // A conflict only adopts the winner",
            "      if (d.stale && !d.pos) {\n        // A conflict only adopts the winner",
            _READING, runner="node",
        ),
        MutationCase(
            "reading_counts_non_gesture_scroll_as_user_progress",
            "packages/web/preview/reading.js",
            "    if (now() - gestureAt < DIRTY_WINDOW_MS) markUserScroll();",
            "    markUserScroll();",
            _READING, runner="node",
        ),
        MutationCase(
            "passive_cross_view_follow_can_switch_to_translation",
            "packages/web/preview/reading-geometry.js",
            "    const current = kind();\n    const page = Number.isFinite(at.page)",
            "    const current = kind();\n"
            "    if (pos.tp?.on && current !== 'tp') {\n"
            "      const result = await restoreTranslate(pos, canPlace);\n"
            "      if (result != null) return result;\n"
            "    }\n"
            "    const page = Number.isFinite(at.page)",
            _READING, runner="node",
        ),
        MutationCase(
            "popout_directory_sync_drops_current_document",
            "packages/web/preview/popout.js",
            "        if (cwd) query.set('dir', cwd);",
            "        query.delete('path');\n        query.delete('name');\n"
            "        if (cwd) query.set('dir', cwd);",
            _READING, runner="node",
        ),
        MutationCase(
            "main_window_does_not_acknowledge_preview_claim",
            "packages/web/preview/popout.js",
            "          if (!popped) enterPopped(null);\n          send({ t: 'yield' });",
            "          if (!popped) enterPopped(null);",
            _READING, runner="node",
        ),
        MutationCase(
            "pdf_sync_accepts_backward_pdf_anchors",
            "packages/web/translate/anchor.js",
            "      if (points[j][0] >= flowY || points[j][1] >= pdfY || lengths[j] + 1 <= lengths[i]) continue;",
            "      if (points[j][0] >= flowY || lengths[j] + 1 <= lengths[i]) continue;",
            _TRANSLATE, runner="node",
        ),
        MutationCase(
            "cross_page_paragraph_uses_local_node_instead_of_weld",
            "packages/web/translate/anchor.js",
            "      nodes.push({ src, node: i === joined ? weld : local, index: nodes.length });",
            "      nodes.push({ src, node: local, index: nodes.length });",
            _TRANSLATE, runner="node",
        ),
        MutationCase(
            "exact_paragraph_restore_falls_back_to_page",
            "packages/web/translate/anchor.js",
            "  if (exact && mark.paragraph) return false;\n",
            "",
            _TRANSLATE, runner="node",
        ),
        MutationCase(
            "echo_retry_resends_already_translated_blocks",
            "packages/web/translate/queue.js",
            "        const retryIds = check.allMissed ? ids : proseSendIds(check, check.echoed);",
            "        const retryIds = ids;",
            _TRANSLATE, runner="node",
        ),
        MutationCase(
            "translation_find_rejects_matches_across_formatted_runs",
            "packages/web/translate/find.js",
            "          while (nodes[last]?.end < end) last++;\n          const range = doc.createRange();",
            "          while (nodes[last]?.end < end) last++;\n"
            "          if (first !== last) continue;\n"
            "          const range = doc.createRange();",
            _CLOSEOUT, runner="node",
        ),
        MutationCase(
            "explainer_renders_retired_remediation_draft",
            "packages/web/explainer/notes.js",
            "    const proposal = ev.id ? state.inlineProposals[ev.id] : null;",
            "    if (ev.remediation_draft) turn.appendChild(kit.el('div', 'cc-sub', ev.remediation_draft));\n"
            "    const proposal = ev.id ? state.inlineProposals[ev.id] : null;",
            _EXPLAINER, runner="node",
        ),
        MutationCase(
            "explainer_renders_retired_held_verdict_reason",
            "packages/web/explainer/stream.js",
            "    det.appendChild(kit.el('summary', '', "
            "T.heldSummary(firstLine(userEv?.text || heldEv.question || '', 40) || T.thisQuestion)));",
            "    det.appendChild(kit.el('summary', '', "
            "T.heldSummary(firstLine(userEv?.text || heldEv.question || '', 40) || T.thisQuestion)));\n"
            "    if (heldEv.verdict_reason) det.appendChild(kit.el('div', 'cc-sub', heldEv.verdict_reason));",
            _EXPLAINER, runner="node",
        ),
        MutationCase(
            "draft_recovery_overwrites_new_composer_input",
            "packages/web/explainer/composer-state.js",
            "    if (saved.eid === eid && !draft && !pending) adopt(saved, { refreshPreview: true });",
            "    if (saved.eid === eid && !pending) adopt(saved, { refreshPreview: true });",
            _EXPLAINER, runner="node",
        ),
        MutationCase(
            "mobile_code_defers_underlying_resume_past_handover",
            "packages/web/control-panel/code-layer.js",
            "      onResumeUnderlying?.();\n    }\n    // Take focus back",
            "      queueMicrotask(() => onResumeUnderlying?.());\n    }\n    // Take focus back",
            _CONTROL_PANEL, runner="node",
        ),
        MutationCase(
            "mobile_code_close_can_clear_a_newer_frame_generation",
            "packages/web/control-panel/code-layer.js",
            "if (token === visibilityToken && root.hidden && frame === closing && !disposed) {",
            "if (root.hidden && frame === closing && !disposed) {",
            _CONTROL_PANEL, runner="node",
        ),
        MutationCase(
            "hosts_repaint_replaces_an_open_confirmation",
            "packages/web/control-panel/hosts.js",
            "if (!editing && !root.querySelector('.svc-ask')) paint();",
            # Keep the original guard available to the independent hosts mutation fixture.
            "if (!editing && !root.querySelector('.svc-ask')) paint();\n      else if (!editing) paint();",
            _CONTROL_PANEL, runner="node",
        ),
        MutationCase(
            "exit_layout_ignores_loaded_pdf_page_total",
            "packages/web/entries/app-lifecycle.js",
            "const pageCount = pdf?.numPages ?? artifact?.numPages ?? 0;",
            "const pageCount = artifact?.numPages ?? 0;",
            _CLOSEOUT, runner="node",
        ),
        MutationCase(
            "terminal_math_accepts_an_unfinished_delimiter_in_selection",
            "packages/web/terminal/math-preview.js",
            "else if (!PARTIAL.test(bare) && MATHY.test(bare)) {",
            "else if (MATHY.test(bare)) {",
            ("packages/web/tests/terminal-parity.test.mjs",), runner="node",
        ),
    ),
)
