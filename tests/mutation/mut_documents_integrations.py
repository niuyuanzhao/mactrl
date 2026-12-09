"""Regression mutations for document processing and isolated integrations."""

from runner import Manifest, MutationCase


MANIFEST = Manifest(
    name="documents_integrations",
    target_roots=(
        "packages/documents/src",
        "packages/integrations/canvas/src",
        "packages/integrations/search-rag/src",
        "packages/integrations/desktop/src",
    ),
    cases=(
        MutationCase(
            "epub_spine_reversed",
            "packages/documents/src/mpdocuments/conversion.py",
            "        for spine_id in spine:\n",
            "        for spine_id in reversed(spine):\n",
            ("packages/documents/tests/test_conversions.py::test_epub_conversion_reads_spine_order",),
        ),
        MutationCase(
            "translation_cache_rejects_stage2_upgrade",
            "packages/documents/src/mpdocuments/translation.py",
            "                if new_ver is not None and old_ver is not None and new_ver < old_ver:\n",
            "                if new_ver is not None and old_ver is not None and new_ver[:2] <= old_ver[:2]:\n",
            ("packages/documents/tests/test_translation.py::test_read_back_returns_stage1_then_stage2_and_never_regresses",),
        ),
        MutationCase(
            "tex_ignores_changed_pretex_fingerprint",
            "packages/documents/src/mpdocuments/tex.py",
            "                if previous != fingerprint:\n",
            "                if previous is None:\n",
            ("packages/documents/tests/test_tex.py::test_pretex_fingerprint_forces_rebuild_only_when_changed",),
        ),
        MutationCase(
            "raw_view_rejects_scoped_asset_subdirectories",
            "packages/documents/src/mpdocuments/live_ops.py",
            '            if ext not in RAW_MIME:\n'
            '                raise LiveOpError(403, "forbidden", "disallowed asset extension")\n',
            '            if ext not in RAW_MIME or target.parent != entry.parent:\n'
            '                raise LiveOpError(403, "forbidden", "disallowed asset extension")\n',
            ("packages/documents/tests/test_routes.py::test_view_and_raw_isolation_headers_helper_and_confinement",),
        ),
        MutationCase(
            "raw_view_blocks_all_embedded_resources",
            "packages/documents/src/mpdocuments/bundle.py",
            "                csp = RAW_SANDBOX_CSP\n",
            '                csp = RAW_SANDBOX_CSP + "; default-src \'none\'"\n',
            ("packages/documents/tests/test_routes.py::test_view_and_raw_isolation_headers_helper_and_confinement",),
        ),
        MutationCase(
            "view_reports_a_version_other_than_the_issued_version",
            "packages/documents/src/mpdocuments/bundle.py",
            '                self.set_header("X-Doc-Ver", issued["ver"])\n',
            '                self.set_header("X-Doc-Ver", "pending")\n',
            ("packages/documents/tests/test_routes.py::test_view_and_raw_isolation_headers_helper_and_confinement",),
        ),
        MutationCase(
            "icloud_materialization_reports_exception_type_only",
            "packages/documents/src/mpdocuments/icloud.py",
            "        except (OSError, RuntimeError) as exc:\n"
            "            return str(exc)\n",
            "        except (OSError, RuntimeError) as exc:\n"
            "            return type(exc).__name__\n",
            ("packages/documents/tests/test_icloud.py::test_ensure_local_fetches_only_placeholders_and_reports_failures",),
        ),
        MutationCase(
            "canvas_pagination_hides_truncation",
            "packages/integrations/canvas/src/mpcanvas/client.py",
            "            if pages >= limit:\n"
            "                truncated = True\n",
            "            if pages >= limit:\n"
            "                truncated = False\n",
            ("packages/integrations/canvas/tests/test_canvas.py::test_pagination_merges_pages_and_reports_truncation",),
        ),
        MutationCase(
            "canvas_download_reports_sha512_as_sha256",
            "packages/integrations/canvas/src/mpcanvas/client.py",
            "        hasher, total = hashlib.sha256(), 0\n",
            "        hasher, total = hashlib.sha512(), 0\n",
            ("packages/integrations/canvas/tests/test_canvas.py::test_download_strips_bearer_on_cross_host_redirect_and_never_overwrites",),
        ),
        MutationCase(
            "canvas_private_store_loses_owner_write_permission",
            "packages/integrations/canvas/src/mpcanvas/store.py",
            '    write_file_locked(path, content.encode("utf-8"), mode="atomic", file_mode=0o600)\n',
            '    write_file_locked(path, content.encode("utf-8"), mode="atomic", file_mode=0o400)\n',
            ("packages/integrations/canvas/tests/test_canvas.py::test_save_token_verifies_and_stores_private_files",),
        ),
        MutationCase(
            "search_first_page_skips_grounding",
            "packages/integrations/search-rag/src/mpsearchrag/server.py",
            '        if pageno > 1 or (categories and categories.lower() not in ("general", "it", "science")):\n',
            '        if pageno >= 1 or (categories and categories.lower() not in ("general", "it", "science")):\n',
            ("packages/integrations/search-rag/tests/test_search_rag.py::test_search_grounds_fetches_embeds_reranks_and_reports_legacy_shape",),
        ),
        MutationCase(
            "rerank_orders_scores_ascending",
            "packages/integrations/search-rag/src/mpsearchrag/server.py",
            "        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_n]\n",
            "        order = sorted(range(len(scores)), key=lambda i: scores[i])[:top_n]\n",
            ("packages/integrations/search-rag/tests/test_search_rag.py::test_rerank_endpoint_orders_falls_back_and_validates",),
        ),
        MutationCase(
            "embeddings_reject_recoverable_stale_cached_vectors",
            "packages/integrations/search-rag/src/mpsearchrag/documents.py",
            "            fresh.update(await self._embed_indices(client, texts, stale, model, batch_size))\n",
            '            raise RuntimeError("embedding vectors have mixed dimensions")\n',
            ("packages/integrations/search-rag/tests/test_search_rag_resilience.py::test_cached_vectors_of_a_stale_dimension_are_reembedded_not_mixed",),
        ),
        MutationCase(
            "vpnbox_second_cooldown_exceeds_ladder",
            "packages/integrations/vpnbox/src/vpnbox/daemon.py",
            "DIAL_COOLDOWN_LADDER = (60, 300, 900)\n",
            "DIAL_COOLDOWN_LADDER = (60, 600, 900)\n",
            ("packages/integrations/vpnbox/tests/test_vpnbox.py::test_cooldown_ladder_climbs_caps_and_resets",),
        ),
        MutationCase(
            "vpnbox_requires_extra_uptime_before_redial",
            "packages/integrations/vpnbox/src/vpnbox/daemon.py",
            "        if lived < REDIAL_MIN_UP:\n",
            "        if lived < REDIAL_MIN_UP + REDIAL_GRACE:\n",
            ("packages/integrations/vpnbox/tests/test_vpnbox.py::test_redial_only_after_a_session_that_lived_long_enough",),
        ),
    ),
)
