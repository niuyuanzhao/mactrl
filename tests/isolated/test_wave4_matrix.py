"""Disabled-vs-enabled isolated integration matrix and cutover rehearsal for Waves 1-4."""

from __future__ import annotations

import ast
import asyncio
from http.cookies import SimpleCookie
import json
from pathlib import Path
from urllib.parse import urlencode

import yaml
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcli.main import run_check, run_doctor, run_plan
from mpcli.manifest import load_profile
from mpcore.evidence import EvidenceStore
from mpcore.process import ProcessResult
from mpdocuments.translation import TranslationCacheStore
from mpexplainer.handoff import ConceptHandoffCoordinator, HandoffWitness
from mpclaude.titles import tail_title_pair
from mpknowledge.vault import KnowledgeVault
from mptranscripts.store import TranscriptStore
from mpvoice.drafts import VoiceHub
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig, hash_password

_REWRITE_ROOT = Path(__file__).resolve().parents[3]
_PLATFORM_ROOT = _REWRITE_ROOT / "platform"
_TAP_ROOT = _REWRITE_ROOT / "homebrew-tap"
_CONFIG_ROOT = _REWRITE_ROOT / "config-private"
_ORIGIN = "https://workspace.example.invalid"
_PASSWORD = "isolated-matrix-passphrase"
_OPTIONAL_MODULES = frozenset({
    "mptranscripts",
    "mpknowledge",
    "mpexplainer",
    "mpdocuments",
    "mpvoice",
    "mpnotifications",
    "mpclaude",
    "mpcanvas",
    "mpcolab",
    "mpsearchrag",
    "vpnbox",
    "tailscale_lanproxy",
    "rime_rerank",
    "macos_pdf_tools",
})


def _make_config(tmp_path: Path, *, require_password: bool = True) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    kwargs: dict = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        kwargs = {
            "require_password": True,
            "password_salt": salt,
            "password_hash": digest,
            "cookie_secret": b"m" * 32,
        }
    return WorkspaceConfig(
        docs_root=docs,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        allowed_origins={_ORIGIN},
        tmux_socket=f"matrix-{tmp_path.name}",
        **kwargs,
    )


def _stub_empty_runner(argv):
    return ProcessResult(argv=tuple(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)


def test_disabled_matrix_zero_routes_zero_databases_zero_optional_plan(tmp_path: Path) -> None:
    """When optional modules are disabled, zero optional routes, DBs, or plans exist."""
    config = _make_config(tmp_path, require_password=False)

    async def run() -> None:
        app = create_workspace_app(config)
        server = HTTPServer(app)
        sockets = bind_sockets(0, "127.0.0.1")
        server.add_sockets(sockets)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        try:
            ver = await http.fetch(
                base + "/api/version",
                headers={"Sec-Fetch-Site": "same-origin"},
                raise_error=False,
            )
            assert ver.code == 200
            for path in (
                "/api/opt/transcripts/handoff",
                "/api/opt/kb/query",
                "/api/opt/tr/cache",
                "/api/opt/voice/draft",
                "/api/opt/push/dispatch",
            ):
                resp = await http.fetch(
                    base + path,
                    headers={"Sec-Fetch-Site": "same-origin"},
                    raise_error=False,
                )
                assert resp.code == 404
        finally:
            http.close()
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)

    asyncio.run(run())

    # Only the core reading SQLite database (plus WAL/SHM companions) may exist in state_dir.
    state_files = {p.name for p in config.state_dir.iterdir() if p.is_file()}
    assert state_files <= {
        "reading.sqlite3",
        "reading.sqlite3-wal",
        "reading.sqlite3-shm",
        ".reading.sqlite3.init.lock",
    }

    # Minimal declarative profile schedules zero optional modules in macctl plan/check.
    minimal_profile = load_profile(_CONFIG_ROOT / "profiles" / "minimal.yaml")
    assert minimal_profile.enabled_modules == []
    plan = run_plan(_CONFIG_ROOT / "profiles" / "minimal.yaml", runner=_stub_empty_runner)
    check = run_check(_CONFIG_ROOT / "profiles" / "minimal.yaml", runner=_stub_empty_runner)
    assert "plans" in plan and "converged" in check


def test_enabled_matrix_cross_package_composition_and_security_gates(tmp_path: Path) -> None:
    """Enabled opt-in bundles compose across Wave 4 packages behind IngressGuard + SessionAuth."""
    config = _make_config(tmp_path, require_password=True)
    transcript_file = tmp_path / "session-1.jsonl"
    transcript_file.write_text(
        "\n".join([
            json.dumps({"type": "ai-title", "aiTitle": "Auto Title"}),
            json.dumps({"type": "custom-title", "customTitle": "Matrix Session"}),
            json.dumps({
                "sessionId": "s1",
                "uuid": "t1",
                "type": "user",
                "message": {"role": "user", "content": "Explain spectral radius in detail."},
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    real_tmp = tmp_path.resolve()
    vault_dir = real_tmp / "vault"
    vault_dir.mkdir()
    assets_dir = real_tmp / "assets"
    assets_dir.mkdir()
    evidence = EvidenceStore()
    transcripts = TranscriptStore(real_tmp / "opt-state" / "transcripts.sqlite3", assets_dir)
    transcripts.index_session("s1", transcript_file.resolve())
    handoff = ConceptHandoffCoordinator(evidence)
    vault = KnowledgeVault(vault_dir, real_tmp / "opt-state" / "knowledge.sqlite3")
    vault.write_note("linear.md", "# Spectral Radius\nLargest absolute eigenvalue.", approved_write=True, if_absent=True)
    vault.write_note("secret-draft.md", "# Spectral Radius\nExcluded private draft.", approved_write=True, if_absent=True)
    vault.sync_from_vault()
    tr_cache = TranslationCacheStore(real_tmp / "opt-state" / "translation.sqlite3")
    voice_hub = VoiceHub(evidence)

    assert tail_title_pair(transcript_file) == ("Matrix Session", True)

    class _MatrixOptBundle:
        name = "wave4-matrix"

        def __init__(self) -> None:
            self.closed = False

        def routes(self, ctx: BundleContext):
            class _HandoffHandler(ctx.base_handler):
                def post(self):
                    body = self._json()
                    ticket = handoff.authorize_from_transcript(
                        transcripts, body["session_id"], body["turn_id"], body["concept"],
                    )
                    if ticket is None:
                        self.set_status(403)
                        self.write({"allowed": False})
                        return
                    decision = handoff.consume_for_dispatch(
                        ticket.ticket_id,
                        HandoffWitness(ticket.witness.session_id, ticket.witness.turn_id, ticket.witness.concept_hash),
                        body["dedup_key"],
                    )
                    replay = handoff.consume_for_dispatch(ticket.ticket_id, ticket.witness, body["dedup_key"])
                    self.write({"allowed": decision.allowed, "replay_allowed": replay.allowed})

            class _KnowledgeHandler(ctx.base_handler):
                def post(self):
                    body = self._json()
                    hits = vault.query_notes(body["query"], exclude_ids=body.get("exclude_ids", ()))
                    self.write({"ids": [hit.note.id for hit in hits]})

            class _TranslationHandler(ctx.base_handler):
                def post(self):
                    body = self._json()
                    stored = tr_cache.put_many([(body["src"], body["key"], json.dumps(body["envelope"]))])[1] == 1
                    self.write({"stored": stored})

            class _VoiceDraftHandler(ctx.base_handler):
                def post(self):
                    body = self._json()
                    draft_id, readback = voice_hub.stage_draft(
                        "message", body["target"], body["summary"], body["payload"],
                    )
                    # Validate readback JSON round-trip and required fields.
                    parsed = json.loads(json.dumps(readback))
                    dispatched: list[tuple] = []
                    voice_hub.confirm_draft(
                        draft_id,
                        fresh_target_ref=body["target"],
                        dispatcher=lambda k, t, p: dispatched.append((k, t, p)),
                    )
                    replayed = False
                    try:
                        voice_hub.confirm_draft(
                            draft_id,
                            fresh_target_ref=body["target"],
                            dispatcher=lambda k, t, p: dispatched.append((k, t, p)),
                        )
                    except PermissionError:
                        replayed = False
                    else:
                        replayed = True
                    wire_ok = (
                        parsed.get("type") == "draft.staged"
                        and parsed.get("draft_id") == draft_id
                        and isinstance(parsed.get("expires_at_ms"), int)
                    )
                    self.write({"wire_ok": wire_ok, "dispatch_count": len(dispatched), "replayed": replayed})

            return [
                (r"/api/opt/transcripts/handoff", _HandoffHandler),
                (r"/api/opt/kb/query", _KnowledgeHandler),
                (r"/api/opt/tr/cache", _TranslationHandler),
                (r"/api/opt/voice/draft", _VoiceDraftHandler),
            ]

        def close(self) -> None:
            transcripts.close()
            vault.close()
            tr_cache.close()
            self.closed = True

    bundle = _MatrixOptBundle()

    async def run() -> None:
        app = create_workspace_app(config, bundles=[bundle])
        server = HTTPServer(app)
        sockets = bind_sockets(0, "127.0.0.1")
        server.add_sockets(sockets)
        http = AsyncHTTPClient(force_instance=True)
        base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        try:
            # 1. Cross-site blocked with 403 BEFORE auth; unauthenticated blocked with 401.
            xsite = await http.fetch(
                base + "/api/opt/kb/query",
                method="POST",
                body=b"{}",
                headers={"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
                raise_error=False,
            )
            assert xsite.code == 403
            unauth = await http.fetch(
                base + "/api/opt/kb/query",
                method="POST",
                body=b"{}",
                headers={"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
                raise_error=False,
            )
            assert unauth.code == 401

            # 2. Authenticate once and exercise every enabled optional module end-to-end.
            login = await http.fetch(
                base + "/login",
                method="POST",
                body=urlencode({"username": "workspace", "password": _PASSWORD, "next": "/"}).encode(),
                headers={
                    "Sec-Fetch-Site": "same-origin",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                follow_redirects=False,
                raise_error=False,
            )
            assert login.code == 302
            cookie = SimpleCookie(login.headers["Set-Cookie"])["workspace_user"].value
            auth_headers = {
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json",
                "Cookie": f"workspace_user={cookie}",
            }

            async def post_json(path: str, payload: dict) -> dict:
                resp = await http.fetch(
                    base + path,
                    method="POST",
                    body=json.dumps(payload).encode(),
                    headers=auth_headers,
                    raise_error=False,
                )
                assert resp.code == 200, resp.body
                return json.loads(resp.body)

            # Transcript -> Concept handoff witness + single-use consume
            hf = await post_json("/api/opt/transcripts/handoff", {
                "session_id": "s1",
                "turn_id": "t1",
                "concept": "spectral radius",
                "dedup_key": "s1:spectral",
            })
            assert hf == {"allowed": True, "replay_allowed": False}

            # Knowledge exclusion before ranking
            kb = await post_json("/api/opt/kb/query", {
                "query": "spectral",
                "exclude_ids": ["secret-draft.md"],
            })
            assert kb == {"ids": ["linear.md"]}

            # Translation non-regressing Stage-2 dominance. Echo envelopes are stored as-is, like legacy:
            # the browser owns echo detection and reference blocks legitimately stay English.
            src_prose = (
                "Spectral radius bounds asymptotic matrix powers cleanly across repeated linear transformations "
                "and governs iterative convergence."
            )
            good = await post_json("/api/opt/tr/cache", {
                "key": "k1",
                "src": "paper.pdf",
                "envelope": {"v": 5, "s2v": 6, "en": src_prose, "zh": "谱半径刻画了矩阵高次幂的渐近界。"},
            })
            assert good == {"stored": True}
            downgrade = await post_json("/api/opt/tr/cache", {
                "key": "k1",
                "src": "paper.pdf",
                "envelope": {"v": 5, "s2v": 0, "en": src_prose, "zh": ""},
            })
            assert downgrade == {"stored": False}
            echo = await post_json("/api/opt/tr/cache", {
                "key": "k2",
                "src": "paper.pdf",
                "envelope": {"v": 5, "s2v": 6, "en": src_prose, "zh": src_prose},
            })
            assert echo == {"stored": True}

            # Voice draft staging + cross-platform wire validation + single-use confirm
            voice = await post_json("/api/opt/voice/draft", {
                "target": "pane:%1",
                "summary": "Send build command",
                "payload": {"cmd": "status"},
            })
            assert voice == {"wire_ok": True, "dispatch_count": 1, "replayed": False}
        finally:
            http.close()
            server.stop()
            await server.close_all_connections()
            close_workspace_app(app)

    asyncio.run(run())
    assert bundle.closed is True


def test_cutover_rehearsal_doctor_dependency_direction_and_tap_boundaries(tmp_path: Path) -> None:
    """Verify isolated cutover doctor check, strict core->optional import isolation, and tap split."""
    # Rehearse full-example profile against isolated local temp directories (never touching real host paths).
    full_data = yaml.safe_load((_CONFIG_ROOT / "profiles" / "full-example.yaml").read_text(encoding="utf-8"))
    full_data["state_dir"] = str(tmp_path / "isolated-state")
    full_data["cache_dir"] = str(tmp_path / "isolated-cache")
    rehearsal_profile = tmp_path / "rehearsal.yaml"
    rehearsal_profile.write_text(yaml.safe_dump(full_data), encoding="utf-8")
    doctor = run_doctor(rehearsal_profile)
    assert doctor["ok"] is True, doctor

    # Core packages (mpcore, mpcli) must NEVER import any optional package; mpworkspace may only
    # reference optional integrations inside guarded try/except ImportError handlers.
    for core_dir in (
        _PLATFORM_ROOT / "packages" / "core" / "src",
        _PLATFORM_ROOT / "packages" / "cli" / "src",
    ):
        for py_file in core_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".", 1)[0] not in _OPTIONAL_MODULES, f"{py_file} imports {alias.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".", 1)[0] not in _OPTIONAL_MODULES, f"{py_file} imports {node.module}"

    # Verify single-monorepo Homebrew tap formula has no heavy runtime dependencies.
    base_formula = (_TAP_ROOT / "Formula" / "mactrl.rb").read_text(encoding="utf-8").lower()
    for banned in ("docker", "orbstack", "tesseract", "libreoffice", "mactex", "poppler", "qpdf", "graphiti", "xcode"):
        assert f'depends_on "{banned}"' not in base_formula
    for retired_formula in (
        "macos-platform.rb",
        "macos-platform-gateway.rb",
        "macos-platform-documents.rb",
        "macos-platform-integrations.rb",
    ):
        assert not (_TAP_ROOT / "Formula" / retired_formula).exists()
