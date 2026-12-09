"""Claude settings ownership, picker exits, CPA reconciliation, and tmux lifecycle mutations."""

from runner import Manifest, MutationCase


MANIFEST = Manifest(
    name="claude_tmux_hooks",
    target_roots=("packages/integrations/claude/src", "packages/host/src"),
    cases=(
        MutationCase(
            "hook_ownership_matches_only_the_executable_not_the_endpoint",
            "packages/integrations/claude/src/mpclaude/settings.py",
            '            and any(marker in (inner.get("command") or "") for marker in markers))',
            '            and any(marker in (inner.get("command") or "").partition(" ")[0] for marker in markers))',
            ("packages/integrations/claude/tests/test_claude_settings.py::"
             "test_installer_cli_applies_everything_idempotently_and_cleans_opt_out_artifacts",),
        ),
        MutationCase(
            "unchanged_settings_are_rewritten",
            "packages/integrations/claude/src/mpclaude/settings.py",
            "        if changed and write:\n            save_settings(",
            "        if write:\n            save_settings(",
            ("packages/integrations/claude/tests/test_claude_settings.py::"
             "test_reconciler_writes_once_with_backups_and_stays_byte_identical",),
        ),
        MutationCase(
            "uninstall_leaves_empty_hooks_object",
            "packages/integrations/claude/src/mpclaude/settings.py",
            '            data.pop("hooks", None)',
            '            data["hooks"] = {}',
            ("packages/integrations/claude/tests/test_claude_settings.py::"
             "test_installer_cli_applies_everything_idempotently_and_cleans_opt_out_artifacts",),
        ),
        MutationCase(
            "retired_agent_cleanup_ignores_relative_dangling_links",
            "packages/integrations/claude/src/mpclaude/claude_setup.py",
            '    if len(parts) >= 3 and parts[-3:] == ("claude", "agents", name):',
            '    if raw_path.is_absolute() and len(parts) >= 3 and parts[-3:] == ("claude", "agents", name):',
            ("packages/integrations/claude/tests/test_wave8_audit_fixes.py::"
             "test_retired_subagent_symlinks_are_cleaned_without_touching_user_files",),
        ),
        MutationCase(
            "settings_check_writes_instead_of_projecting",
            "packages/integrations/claude/src/mpclaude/settings.py",
            "        if check:\n            return self._project(uninstall=uninstall, write=False)",
            "        if check and uninstall:\n            return self._project(uninstall=uninstall, write=False)",
            ("packages/integrations/claude/tests/test_claude_settings.py::"
             "test_reconciler_writes_once_with_backups_and_stays_byte_identical",),
        ),
        MutationCase(
            "tui_signal_exit_is_reported_as_success",
            "packages/integrations/claude/src/mpclaude/tui.py",
            "self.exit(return_code=128 + int(sig))",
            "self.exit(return_code=0)",
            ("packages/integrations/claude/tests/test_tui_parity.py::"
             "test_signal_in_a_real_terminal_exits_with_signal_code_and_cleans_up",),
        ),
        MutationCase(
            "picker_retries_detach_instead_of_exiting_on_failure",
            "packages/integrations/claude/src/mpclaude/select_picker.py",
            '            elif mode == "once" or not ctx.tmux.ok("detach-client"):\n                return 0',
            '            elif mode == "once" or not (ctx.tmux.ok("detach-client") or ctx.tmux.ok("detach-client")):\n'
            "                return 0",
            ("packages/integrations/claude/tests/test_select_cli_parity.py::"
             "test_run_picker_loop_exits_when_detach_fails",),
        ),
        MutationCase(
            "cpa_auth_policy_trusts_http_success_without_disk_readback",
            "packages/integrations/claude/src/mpclaude/cpa_auth_policy.py",
            "                ok = all(type(doc.get(k)) is type(v) and doc.get(k) == v for k, v in fields.items())",
            "                ok = isinstance(doc, dict)",
            ("packages/integrations/claude/tests/test_cpa.py::"
             "test_auth_policy_rejects_bad_fields_and_verifies_disk_readback",),
        ),
        MutationCase(
            "cpa_overrides_accept_unlisted_headers",
            "packages/integrations/claude/src/mpclaude/cpa_overrides.py",
            '        if key not in channel["header_allowlist"]:\n            raise Invalid("header_not_allowed")\n',
            "",
            ("packages/integrations/claude/tests/test_cpa.py::test_override_validation_rejects_unsafe_declarations",),
        ),
        MutationCase(
            "cpa_sync_rewrites_unchanged_status",
            "packages/integrations/claude/src/mpclaude/cpa_sync.py",
            '    if path.exists() and path.read_text(encoding="utf-8") == text:\n        return False\n',
            "",
            ("packages/integrations/claude/tests/test_cpa.py::test_cpa_sync_writes_in_place_0600_and_runs_auth_policy",),
        ),
        MutationCase(
            "cpa_key_setter_claims_foreign_prefixed_groups",
            "packages/integrations/claude/src/mpclaude/cpa_keys.py",
            '    return desc.get("name") == profile.group_name or desc.get("prefix") == profile.prefix',
            '    return desc.get("name") == profile.group_name or bool(desc.get("prefix"))',
            ("packages/integrations/claude/tests/test_cpa.py::test_key_setters_and_vertex_route_wiring",),
        ),
        MutationCase(
            "unavailable_catalog_is_reported_as_model_removals",
            "packages/integrations/claude/src/mpclaude/claude_audit.py",
            '        notes.append(catalog_error + "; upstream not checked (baseline unchanged)")\n'
            "        return findings, notes",
            "        catalog = []",
            ("packages/integrations/claude/tests/test_claude_audit.py::"
             "test_unreachable_or_empty_catalog_never_touches_the_baseline",),
        ),
        MutationCase(
            "steady_catalog_rewrites_model_baseline",
            "packages/integrations/claude/src/mpclaude/claude_audit.py",
            "    if old != catalog:",
            "    if old is not catalog:",
            ("packages/integrations/claude/tests/test_claude_audit.py::"
             "test_first_run_only_creates_the_baseline_and_unchanged_runs_do_not_write",),
        ),
        MutationCase(
            "standalone_shell_loses_its_second_status_row",
            "packages/integrations/claude/src/mpclaude/web_shell.py",
            '    ctx.tmux.ok("set-option", "-t", f"={shell}:", "status", "2")',
            '    ctx.tmux.ok("set-option", "-t", f"={shell}:", "status", "1")',
            ("packages/integrations/claude/tests/test_select_cli_parity.py::test_shell_toggle_back_and_exit_for_a_plain_client",),
        ),
        MutationCase(
            "keeper_boots_out_retired_anchor_with_live_tmux_descendants",
            "packages/host/src/mphost/keeper.py",
            "            inside = list(descendants(anchor))\n            if inside:",
            "            inside = list(descendants(anchor))\n            if inside and live_tmux_owner is not None:",
            ("packages/host/tests/test_anchors_keeper.py::"
             "test_keeper_refuses_to_bootout_retired_anchor_hosting_live_tmux_with_zero_escaped_dependents",),
        ),
    ),
)
