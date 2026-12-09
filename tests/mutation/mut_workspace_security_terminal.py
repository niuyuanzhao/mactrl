"""Fail-closed ingress controls and terminal and policy integrity mutations."""

from runner import Manifest, MutationCase


MANIFEST = Manifest(
    name="workspace_security_terminal",
    target_roots=("packages/workspace/src", "packages/core/src", "packages/integrations/claude/src"),
    cases=(
        MutationCase(
            "loopback_hostname_becomes_case_sensitive",
            "packages/core/src/mpcore/http_guard.py",
            '        if name.lower() not in ("127.0.0.1", "localhost"):',
            '        if name not in ("127.0.0.1", "localhost"):',
            ("packages/core/tests/test_os_reconcile_http.py::test_loopback_host_header_accepts_local_authorities",),
        ),
        MutationCase(
            "top_level_get_navigation_rejected",
            "packages/core/src/mpcore/http_guard.py",
            '            if mode == "navigate" and dest == "document":',
            '            if mode == "navigate" and dest == "document" and upper_method == "HEAD":',
            ("packages/core/tests/test_os_reconcile_http.py::"
             "test_check_fetch_metadata_blocks_cross_site_and_allows_safe_paths",),
        ),
        MutationCase(
            "websocket_requires_raw_origin_to_equal_canonical_origin",
            "packages/core/src/mpcore/http_guard.py",
            '    if origin_canon not in allowed_set:\n'
            '        return GuardDecision(allowed=False, status_code=403, reason="WebSocket Origin not in allowlist")',
            '    if origin_canon not in allowed_set or origin_raw != origin_canon:\n'
            '        return GuardDecision(allowed=False, status_code=403, reason="WebSocket Origin not in allowlist")',
            ("packages/core/tests/test_os_reconcile_http.py::test_check_ws_origin_fails_closed_even_on_loopback",),
        ),
        MutationCase(
            "safe_redirect_query_rejected",
            "packages/core/src/mpcore/http_guard.py",
            "    if _is_safe_relative_url(next_url):",
            '    if _is_safe_relative_url(next_url) and "?" not in next_url:',
            ("packages/core/tests/test_os_reconcile_http.py::"
             "test_check_safe_next_url_accepts_relative_paths_and_sanitizes_bad_default",),
        ),
        MutationCase(
            "panel_freshness_window_too_short",
            "packages/workspace/src/mpworkspace/tmux_ops.py",
            "_PANEL_SKEW_SECONDS = 60",
            "_PANEL_SKEW_SECONDS = 15",
            ("packages/workspace/tests/test_wave8_workspace.py::test_panel_envelope_matches_legacy_signer",),
        ),
        MutationCase(
            "panel_delivery_requires_two_pages",
            "packages/integrations/claude/src/mpclaude/web_shell.py",
            "and isinstance(delivered, int) and delivered >= 1",
            "and isinstance(delivered, int) and delivered >= 2",
            ("packages/integrations/claude/tests/test_select_cli_parity.py::"
             "test_web_panel_signs_for_workspace_and_requires_delivery",),
        ),
        MutationCase(
            "hook_reconcile_reports_unchanged_entry_as_changed",
            "packages/integrations/claude/src/mpclaude/settings.py",
            "        if mine == [want]:\n            continue\n",
            "        if mine == [want]:\n            changed = True\n            continue\n",
            ("packages/integrations/claude/tests/test_claude_settings.py::"
             "test_merge_hooks_claims_retired_markers_and_keeps_foreign_inner_hooks",),
        ),
        MutationCase(
            "reattach_ignores_project_window_without_session_id",
            "packages/workspace/src/mpworkspace/tmux_ops.py",
            "        target = match_idx if match_idx is not None else proj_idx",
            "        target = match_idx",
            ("packages/workspace/tests/test_wave8_workspace.py::"
             "test_tmux_ops_legacy_shapes_sessions_and_reattach_without_duplicates",),
        ),
        MutationCase(
            "native_selection_ack_requires_stdout",
            "packages/workspace/src/mpworkspace/selection.py",
            "            ok = not res.timed_out and res.returncode == 0",
            "            ok = not res.timed_out and res.returncode == 0 and bool(res.stdout)",
            ("packages/workspace/tests/test_wave8_workspace.py::test_native_selection_bridge_legacy_protocol",),
        ),
        MutationCase(
            "terminal_replay_reverses_evicted_mode_order",
            "packages/workspace/src/mpworkspace/pty_bridge.py",
            "for mode, flag in self._trimmed_modes.items()",
            "for mode, flag in reversed(self._trimmed_modes.items())",
            ("packages/workspace/tests/test_wave8_workspace.py::test_replay_restores_evicted_modes_in_last_change_order",),
        ),
        MutationCase(
            "terminal_replay_caps_retained_scrollback_at_four_characters",
            "packages/workspace/src/mpworkspace/pty_bridge.py",
            "        self._replay_limit = _validate_replay_chars(replay_chars)",
            "        self._replay_limit = min(_validate_replay_chars(replay_chars), 4)",
            ("packages/workspace/tests/test_workspace_runnable.py::"
             "test_persistent_pty_session_split_utf8_bounds_and_clean_reap",),
        ),
        MutationCase(
            "selection_release_reports_failure_after_success",
            "packages/workspace/src/mpworkspace/terminal.py",
            "            self._selection_leases.pop(pane_id, None)\n            return True",
            "            self._selection_leases.pop(pane_id, None)\n            return False",
            ("packages/workspace/tests/test_workspace_core.py::test_chunked_limit_attach_cleanup_selection_and_links",),
        ),
        MutationCase(
            "terminal_lease_generation_advances_twice",
            "packages/core/src/mpcore/lease.py",
            "            self._generation += 1\n            grant = LeaseGrant(",
            "            self._generation += 2\n            grant = LeaseGrant(",
            ("packages/core/tests/test_watch_cache_lease.py::test_exclusive_lease_passive_takeover_and_stale_release",),
        ),
        MutationCase(
            "policy_validation_hides_consumer_rejection_reason",
            "packages/workspace/src/mpworkspace/control_panel/validators.py",
            "    except module.Invalid as exc:\n        raise PolicyInvalid(str(exc)[:300]) from None",
            '    except module.Invalid:\n        raise PolicyInvalid(f"{label} rejected by its consumer") from None',
            ("packages/workspace/tests/test_wave9_agy_safety_policy.py::"
             "test_real_policy_validator_and_metadata_delegate_to_gateway",),
        ),
        MutationCase(
            "reading_cas_conflict_reports_zero_instead_of_winning_version",
            "packages/workspace/src/mpworkspace/reading.py",
            '                result = {"ok": True, "stale": True, **_shared_position(current), "doc": document.doc}',
            '                result = {"ok": True, "stale": True, **_shared_position(current), "doc": document.doc, "t": 0}',
            ("packages/workspace/tests/test_wave8_reading.py::test_save_is_server_side_cas_on_base",),
        ),
    ),
)
