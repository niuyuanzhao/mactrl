"""Regression mutations for isolated host operations and Colab control."""

from runner import Manifest, MutationCase


MANIFEST = Manifest(
    name="integrations_host_ops",
    target_roots=(
        "packages/cli/src",
        "packages/containers/src",
        "packages/integrations/colab/src",
        "packages/integrations/desktop/src",
        "packages/workspace/src",
    ),
    cases=(
        MutationCase(
            "brew_allows_empty_declaration_into_cleanup",
            "packages/cli/src/mpcli/brew.py",
            "    if declaration.entry_count() == 0:\n"
            "        # An empty Brewfile tells `bundle cleanup --force` to uninstall everything.\n"
            '        raise BrewError(f"{declaration_path(ctx)} declares nothing; refusing brew bundle cleanup --force.")\n',
            "",
            ("packages/cli/tests/test_machine_brew.py::test_empty_declaration_never_reaches_bundle_cleanup",),
        ),
        MutationCase(
            "brew_dry_run_executes_planned_steps",
            "packages/cli/src/mpcli/brew.py",
            '    actions.append(" ".join(argv))\n'
            "    if ctx.dry_run:\n"
            "        return None\n",
            '    actions.append(" ".join(argv))\n',
            ("packages/cli/tests/test_machine_brew.py::test_dry_run_executes_nothing",),
        ),
        MutationCase(
            "brew_restarts_unchanged_services",
            "packages/cli/src/mpcli/brew.py",
            "        if old is None or new is None or old == new:\n",
            "        if old is None or new is None:\n",
            ("packages/cli/tests/test_machine_brew.py::test_upgrade_restarts_changed_services_except_externally_restarted_ones",),
        ),
        MutationCase(
            "inkscape_sync_leaves_bytecode_in_app_bundle",
            "packages/integrations/macos-pdf-tools/src/macos_pdf_tools/inkscape_install.py",
            "    caches = [] if dry_run else remove_bundle_bytecode(app)\n",
            "    caches = []\n",
            ("packages/integrations/macos-pdf-tools/tests/test_inkscape_okular_mactex.py::test_inkscape_sync_installs_real_files_and_cleans_bundle_bytecode",),
        ),
        MutationCase(
            "rime_leaves_rotated_vendor_after_failed_promotion",
            "packages/integrations/rime-rerank/src/rime_rerank/rime_assets.py",
            "                problems = promotion.rollback()\n",
            "                problems = []\n",
            ("packages/integrations/rime-rerank/tests/test_rime_assets.py::test_failed_promotion_rolls_back_rotated_vendors",),
        ),
        MutationCase(
            "rime_mirrors_preserved_user_state",
            "packages/integrations/rime-rerank/src/rime_rerank/rime_deploy.py",
            "    return len(parts) == 1 and parts[0] not in rules.preserve and any(\n",
            "    return len(parts) == 1 and any(\n",
            ("packages/integrations/rime-rerank/tests/test_rime_deploy.py::test_plan_lists_exact_legacy_changes",),
        ),
        MutationCase(
            "rime_sends_etag_for_mismatched_bytes",
            "packages/integrations/rime-rerank/src/rime_rerank/rime.py",
            "            conditional = _valid_etag(etag) if previous_digest is not None and previous_digest == anchor else None\n",
            "            conditional = _valid_etag(etag) if previous_digest is not None else None\n",
            ("packages/integrations/rime-rerank/tests/test_rime_updater.py::test_unpinned_asset_ties_etag_to_recorded_digest",),
        ),
        MutationCase(
            "vpnbox_reports_last_failure_instead_of_first",
            "packages/integrations/vpnbox/src/vpnbox/daemon.py",
            "    for line in lines:\n"
            "        if _REQUEST_ECHO.match(line):\n",
            "    for line in reversed(lines):\n"
            "        if _REQUEST_ECHO.match(line):\n",
            ("packages/integrations/vpnbox/tests/test_vpnbox.py::test_failure_reason_is_the_first_error_line",),
        ),
        MutationCase(
            "vpnbox_force_waits_without_cancelling_in_flight_dial",
            "packages/integrations/vpnbox/src/vpnbox/daemon.py",
            '            log(f"[{self.p.name}] cancelling the in-flight dial for a new one (trigger: {why})")\n'
            '            self._docker("rm", "-f", self.p.container)\n',
            '            log(f"[{self.p.name}] waiting for the in-flight dial (trigger: {why})")\n',
            ("packages/integrations/vpnbox/tests/test_vpnbox.py::test_force_cancels_an_in_flight_dial",),
        ),
        MutationCase(
            "compose_fingerprint_uses_file_size_instead_of_bytes",
            "packages/containers/src/mpcontainers/fingerprint.py",
            '                with os.fdopen(child, "rb", closefd=False) as stream:\n'
            '                    records[key] = f"file:{stat.S_IMODE(mode):o}:{file_digest(stream, \'sha256\').hexdigest()}"\n',
            '                records[key] = f"file:{stat.S_IMODE(mode):o}:{os.fstat(child).st_size}"\n',
            ("packages/containers/tests/test_containers.py::test_fingerprint_covers_compose_context_and_dockerfile",),
        ),
        MutationCase(
            "container_cleanup_drops_unmigrated_owner_protection",
            "packages/containers/src/mpcontainers/prune.py",
            "            if owner and owner not in self.migrated_owners:\n"
            '                return f"legacy owner {owner} not yet migrated"\n',
            "",
            ("packages/containers/tests/test_lifecycle.py::test_cleanup_keeps_unmigrated_legacy_owner_and_rollback_images",),
        ),
        MutationCase(
            "container_data_dirs_rebase_external_bind_sources",
            "packages/containers/src/mpcontainers/datadirs.py",
            "                relative = Path(os.path.abspath(source)).relative_to(root)\n"
            "            except ValueError:\n"
            "                continue\n",
            "                relative = Path(os.path.abspath(source)).relative_to(root)\n"
            "            except ValueError:\n"
            "                relative = Path(source).relative_to(Path(source).anchor)\n",
            ("packages/containers/tests/test_lifecycle.py::test_sync_creates_data_dirs_from_compose_models_and_projects_secrets",),
        ),
        MutationCase(
            "colab_ignores_explicit_worker_slot",
            "packages/integrations/colab/src/mpcolab/dispatch.py",
            "            alias = None if slot is None else self.registry.resolve_slot(slot).account_id\n",
            "            alias = None\n",
            ("packages/integrations/colab/tests/test_colab_dispatch.py::test_slot_routes_to_exact_worker_and_rejects_old_account_selection",),
        ),
        MutationCase(
            "colab_stop_locks_on_request_alias_instead_of_endpoint",
            "packages/workspace/src/mpworkspace/control_panel/colab.py",
            "        lock = self._stop_locks.setdefault((slot, endpoint), asyncio.Lock())\n",
            "        lock = self._stop_locks.setdefault((slot, value), asyncio.Lock())\n",
            ("packages/workspace/tests/test_wave9_cp_hosts_vpn_colab.py::test_colab_stop_legacy_validation_account_compat_and_races",),
        ),
        MutationCase(
            "colab_history_drops_unscoped_rows_with_legacy_binding",
            "packages/integrations/colab/src/mpcolab/ccu_history.py",
            "            owner = account or legacy\n",
            "            owner = account\n",
            ("packages/integrations/colab/tests/test_colab_control.py::test_ccu_history_migration_binds_legacy_rows_and_backfills_logs",),
        ),
    ),
)
