"""Mutation cases for isolated gateway routing, accounting, and offload assertions."""

from runner import Manifest, MutationCase

MANIFEST = Manifest(
    name="gateway_routing_offload",
    target_roots=("packages/gateway/src", "packages/gateway-harness/src", "packages/gateway-offload/src"),
    cases=(
        MutationCase(
            "alias_inherits_target_fallbacks",
            "packages/gateway/src/mpgateway/config.py",
            "        queue = list(self.fallbacks.get(model) or [])",
            "        queue = list(self.fallbacks.get(self._target(model)) or [])",
            ("packages/gateway/tests/test_wave8_gateway_routing.py::test_route_document_expands_routes_fallbacks_aliases_and_direct",),
        ),
        MutationCase(
            "effort_uses_default_column",
            "packages/gateway/src/mpgateway/config.py",
            "    tier = normalize_tier(client_tier)",
            "    tier = EFFORT_DEFAULT_TIER",
            ("packages/gateway/tests/test_wave8_gateway_routing.py::test_effort_cells_are_looked_up_not_inferred",),
        ),
        MutationCase(
            "transient_retry_precedes_other_healthy_candidates",
            "packages/gateway/src/mpgateway/routing.py",
            "        specs.insert(insert_at, (route_name, candidate.id, True))",
            "        specs.insert(next_index, (route_name, candidate.id, True))",
            ("packages/gateway/tests/test_wave8_gateway_routing.py::test_soft_failure_is_retried_once_after_the_other_healthy_candidates",),
        ),
        MutationCase(
            "latch_release_requires_candidate_clear",
            "packages/gateway/src/mpgateway/health.py",
            "            released = set(breakers) if candidates is None else set(breakers).intersection(release_channels or ())",
            "            released = set(breakers) if candidates is None else set(breakers).intersection((release_channels or ()) if target else ())",
            ("packages/gateway/tests/test_agy_safety_sentinel.py::test_disabled_account_latch_cannot_be_downgraded_and_survives_restart",),
        ),
        MutationCase(
            "sentinel_total_excludes_observe_only_hits",
            "packages/gateway/src/mpgateway/agy_safety_sentinel.py",
            "                        self._total_hits += 1",
            "                        self._total_hits += int(verdict in trip_set)",
            ("packages/gateway/tests/test_agy_safety_sentinel.py::SentinelBehaviorTests::test_observe_only_introspection_counts_without_tripping",),
        ),
        MutationCase(
            "pricing_tries_bare_name_before_served_id",
            "packages/gateway/src/mpgateway/pricing.py",
            '    add(served)\n    if "/" in served:\n        add(served.split("/", 1)[1])',
            '    if "/" in served:\n        add(served.split("/", 1)[1])\n    add(served)',
            ("packages/gateway/tests/test_wave8_ops_bifrost.py::test_pricing_candidates_try_served_name_before_tier_and_alias_forms",),
        ),
        MutationCase(
            "cache_creation_defaults_to_output_rate",
            "packages/gateway/src/mpgateway/pricing.py",
            "            cache_creation_rate = rate.cache_creation if rate.cache_creation is not None else rate.input",
            "            cache_creation_rate = rate.cache_creation if rate.cache_creation is not None else rate.output",
            ("packages/gateway/tests/test_wave8_ops_bifrost.py::test_compute_cost_uses_disjoint_buckets_cache_fallback_and_never_fabricates",),
        ),
        MutationCase(
            "explicit_unknown_cost_is_repriced",
            "packages/gateway/src/mpgateway/bifrost_logs.py",
            '    if pricing is None or "cost" in record.model_fields_set:',
            "    if pricing is None or record.cost is not None:",
            ("packages/gateway/tests/test_wave8_ops_bifrost.py::test_sink_prices_rows_only_when_the_producer_left_cost_unset",),
        ),
        MutationCase(
            "surrogate_repair_uses_wrong_replacement_character",
            "packages/gateway/src/mpgateway/integrity.py",
            r'            repaired[match.start():match.end()] = b"\\ufffd"',
            r'            repaired[match.start():match.end()] = b"\\u25a1"',
            ("packages/gateway/tests/test_gateway_core.py::test_surrogates_are_repaired_without_changing_offsets",),
        ),
        MutationCase(
            "client_disconnect_charges_offload_failure_streak",
            "packages/gateway/src/mpgateway/offload_wiring.py",
            "        except ClientDisconnect:\n            return fastapi.Response(status_code=499)",
            '        except ClientDisconnect as exc:\n            self._failed("disconnect", exc)\n            return fastapi.Response(status_code=499)',
            ("packages/gateway/tests/test_wave8_offload_wiring.py::test_offload_wiring_disconnect_vs_failure_streak_and_cool_off",),
        ),
        MutationCase(
            "harness_indices_advance_by_two",
            "packages/gateway-harness/src/mpgateway_harness/stream_buffer.py",
            "        self._out_next_index += 1",
            "        self._out_next_index += 2",
            ("packages/gateway-harness/tests/test_harness_stream_integrity.py::StreamIntegrityTests::test_thinking_budget_flushes_in_wire_order_and_keeps_open_indices",),
        ),
        MutationCase(
            "system_compiler_reports_no_op_as_compiled",
            "packages/gateway-harness/src/mpgateway_harness/agy_compiler.py",
            '        "compiled": blocks_compiled > 0,',
            '        "compiled": bool(out_list),',
            ("packages/gateway-harness/tests/test_agy_compiler.py::SystemXmlCompilerTests::"
             "test_compile_main_21337_system_to_pure_agy_xml_preserving_cache_control_and_user_append",),
        ),
        MutationCase(
            "auxiliary_role_framing_overwrites_cache_metadata",
            "packages/gateway-harness/src/mpgateway_harness/route_profiles.py",
            '                        nb["text"] = _insert_after_identity(blk["text"], aux_clause)',
            '                        nb["text"] = _insert_after_identity(blk["text"], aux_clause)\n'
            '                        nb["cache_control"] = None',
            ("packages/gateway-harness/tests/test_agy_compiler.py::FeatureSnapshotTests::"
             "test_specialized_auxiliary_role_keeps_xml_identity_leading_and_intact",),
        ),
        MutationCase(
            "recitation_minimum_rejects_valid_quotation",
            "packages/gateway-offload/src/mpgateway_offload/offload_policy.py",
            "RECITED_MIN_QUOTE = 12",
            "RECITED_MIN_QUOTE = 40",
            ("packages/gateway-offload/tests/test_offload_core.py::test_parse_decision_recitation_fencing_and_fingerprints",),
        ),
        MutationCase(
            "observe_only_journal_reports_hypothetical_handoff_as_applied",
            "packages/gateway-offload/src/mpgateway_offload/offload_runtime.py",
            '        "fell_back_to_original": fell_back, "applied": bool(apply and not decision["body_unchanged"]),',
            '        "fell_back_to_original": fell_back, "applied": not decision["body_unchanged"],',
            ("packages/gateway-offload/tests/test_offload_pipeline.py::test_runtime_handoff_route_error_fallback_and_observe_mode",),
        ),
        MutationCase(
            "failed_handoff_fallback_is_not_reported",
            "packages/gateway-offload/src/mpgateway_offload/offload_runtime.py",
            "                 fell_back=served_fallback, timings=timings)",
            "                 fell_back=False, timings=timings)",
            ("packages/gateway/tests/test_wave8_offload_wiring.py::test_offload_wiring_handoff_fallback_ledger_and_views",),
        ),
    ),
)
