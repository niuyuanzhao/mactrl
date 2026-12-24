"""Auto-mode HTTP surface: the yolonot permission-hook bridge, ``systemone``, safeguards decline, callbacks.

``POST /api/auto-mode-bridge`` receives Claude Code's PreToolUse/PostToolUse hook JSON
and runs ``yolonot hook --harness claude`` on it, except for calls that the vendor of their
model has reviewed itself (Claude, Codex): those pass through to the client, which acts on
that review. Models without a review of their own keep this independent one. yolonot calls back into this process
for its LLM judges through ``/internal-anthropic-shim/...``; those callbacks are only
accepted from loopback with a ticket minted for the live bridge request, and are revoked
when it finishes. Every failure (spawn error, timeout, non-zero exit, empty or non-JSON
output) returns the passthrough envelope, which makes Claude Code fall back to its own
permission prompt; nothing is ever auto-approved by a failure.

A hook that names its home folder (``X-Mactrl-Home``) can lend the scripts a command runs: when yolonot or
the model that judges needs one it cannot see, the reply is ``{"needFiles": [paths]}`` and the hook posts the
event again with their text (see ``mpgateway_offload.review_files``).
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import json
import logging
import os
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .plugins import GatewayPluginBundle, RunRoute

_LOGGER = logging.getLogger(__name__)
INTERNAL_PREFIX = "/internal-anthropic-shim"
LEASE_PREFIX = INTERNAL_PREFIX + "/_lease"
DEFAULT_YOLONOT_BINARY = "/usr/local/bin/yolonot"
HOUSEKEEP_INTERVAL_S = 12 * 3600
_DROP_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "content-length", "host"})


class TicketBook:
    """Single-process registry of callback tickets owned by in-flight bridge requests."""

    def __init__(self) -> None:
        self._live: set[str] = set()

    def mint(self) -> str:
        """Create a fresh unguessable ticket."""
        ticket = secrets.token_urlsafe(32)
        self._live.add(ticket)
        return ticket

    def revoke(self, ticket: str) -> None:
        """Invalidate a ticket once its bridge request ends."""
        self._live.discard(ticket)

    def valid(self, ticket: str | None) -> bool:
        """True while the ticket's bridge request is running."""
        return bool(ticket) and ticket in self._live

    def __len__(self) -> int:
        return len(self._live)


def _loopback(request: Request) -> bool:
    try:
        return ipaddress.ip_address((request.client.host if request.client else "") or "").is_loopback
    except ValueError:
        return False


def _header_ticket(request: Request) -> str:
    key = (request.headers.get("x-api-key") or "").strip()
    if key:
        return key
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _filtered_headers(request: Request) -> dict[str, str]:
    """Copy request headers excluding credentials, host, and content-length."""
    return {k: v for k, v in request.headers.items() if k.lower() not in _DROP_HEADERS}


async def _json_object(request: Request, *, strict: bool) -> dict[str, Any] | None:
    """Parse request JSON as an object; returns ``{}`` when permissive or ``None`` when strict and invalid."""
    try:
        payload = await request.json()
    except ValueError:
        return None if strict else {}
    return payload if isinstance(payload, dict) else (None if strict else {})


def build_automode_router(
    bundle: GatewayPluginBundle,
    *,
    run_route: RunRoute,
    data_dir: Path | str,
    callback_base_url: str,
    yolonot_binary: str = DEFAULT_YOLONOT_BINARY,
    trusted_host_patterns: tuple[str, ...] = (),
    trusted_path_patterns: tuple[str, ...] = (),
    yolonot_llm_timeout_s: float = 30.0,
    log_max_bytes: int | None = None,
    log_keep_lines: int | None = None,
    seed_config: bool = True,
    tickets: TicketBook | None = None,
    script_roots: tuple[str, ...] = (),
) -> APIRouter:
    """Router for ``/api/auto-mode-bridge``, ``/v1/systemone``, ``/v1/messages/evaluate_safeguards`` and callbacks.

    ``run_route(route, payload, headers, dialect, *, automode_protocol)`` runs the normal
    route loop; it is also bound into ``bundle`` for the native classifier path.
    ``data_dir`` holds yolonot's state (config and decision log live under ``.yolonot``) and is its
    ``HOME`` unless the hook names the person's; ``script_roots`` replaces the folders lent scripts go to.
    """
    yolonot = importlib.import_module("mpgateway_offload.yolonot")
    review_files = importlib.import_module("mpgateway_offload.review_files")
    shelf = review_files.FileShelf(script_roots or review_files.ROOTS)
    reviews: dict[str, Any] = {}
    seen_with: OrderedDict[tuple[str, str], str] = OrderedDict()
    trusted = importlib.import_module("mpgateway_offload.trusted_remote").TrustedRemotePolicy(
        trusted_host_patterns, trusted_path_patterns)
    home = Path(data_dir)
    base = callback_base_url.rstrip("/")
    llm_url = f"{base}{INTERNAL_PREFIX}/v1/messages"
    systemone_url = f"{base}{INTERNAL_PREFIX}/v1/systemone"
    tickets = tickets if tickets is not None else TicketBook()
    bundle.bind_route_runner(run_route)
    bundle.yolonot_timeout_s = float(yolonot_llm_timeout_s)
    stats: dict[str, int] = {}
    housekeeping: dict[str, Any] = {}

    def count(key: str) -> None:
        stats[key] = stats.get(key, 0) + 1

    if seed_config:
        yolonot.disable_verdict_cache(home)
        yolonot.seed_config(home, bundle.decision_config(), llm_url=llm_url, systemone_url=systemone_url,
                            model=bundle.automode_route, llm_timeout=int(yolonot_llm_timeout_s))

    async def housekeep_forever() -> None:
        limits = {k: v for k, v in (("max_bytes", log_max_bytes), ("keep_lines", log_keep_lines)) if v is not None}
        while True:
            try:
                rewritten, saved = await asyncio.to_thread(yolonot.housekeep_decision_log, home, **limits)
                housekeeping.update(rewritten=rewritten, bytes_saved=saved, error=None)
            except OSError as exc:
                housekeeping.update(error=type(exc).__name__)
                _LOGGER.warning("yolonot decision log housekeeping failed: %s", type(exc).__name__)
            await asyncio.sleep(HOUSEKEEP_INTERVAL_S)

    bundle.add_startup(housekeep_forever)
    router = APIRouter()

    def relax_trusted_remote(body: bytes, verdict: Any) -> dict[str, Any] | None:
        if not trusted.configured or not isinstance(verdict, dict):
            return None
        output = verdict.get("hookSpecificOutput") or {}
        if not isinstance(output, dict) or output.get("permissionDecision") != "ask":
            return None
        try:
            payload = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict):
            return None
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        command = tool_input.get("command") or ""
        decided = trusted.decide(str(payload.get("tool_name") or ""), command if isinstance(command, str) else "")
        if not decided:
            return None
        reason = decided[1]
        try:
            yolonot.record_decision(home, yolonot.trusted_remote_record(payload, command, reason))
        except OSError as exc:
            _LOGGER.warning("trusted remote decision not recorded: %s", type(exc).__name__)
        count("trusted_remote_allow")
        return yolonot.allow_envelope(reason)

    @router.post("/api/auto-mode-bridge")
    async def auto_mode_bridge(request: Request) -> Response:
        body, rounds = review_files.split_files(await request.body())
        event = yolonot.hook_event(body)
        count(f"event:{event}")
        if not rounds and await bundle.has_own_review(yolonot.hook_tool_use_id(body)):
            count("own_review")
            return JSONResponse(yolonot.passthrough_envelope(event))
        person = shelf.home(request.headers.get("x-mactrl-home"), home / ".yolonot")
        ticket = tickets.mint()
        tmp_dir = home / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env = {key: value for key, value in os.environ.items() if key in ("PATH", "LANG", "LC_ALL", "TZ")}
        env.update({"LLM_URL": f"{base}{LEASE_PREFIX}/{ticket}/v1/messages", "LLM_MODEL": bundle.automode_route,
                    "LLM_TIMEOUT": str(int(yolonot_llm_timeout_s)), "YOLONOT_PARENT_TICKET": ticket,
                    "YOLONOT_DIR": str(home / "yolonot"), "HOME": person or str(home), "TMPDIR": str(tmp_dir)})
        policy = await asyncio.to_thread(bundle.decision_config)
        timeout = float((policy.get("yolonot_systemone") or {}).get("bridge_timeout_s", 24.0))
        review = None
        if yolonot.hook_tool_use_id(body):
            review = review_files.ScriptReview(body, rounds, person or str(home), shelf.roots)
            if bound := review.session():
                seen_with[review.call] = bound
                while len(seen_with) > 1000:
                    seen_with.popitem(last=False)
        if review is not None and (session := seen_with.get(review.call)):
            # yolonot approves a command for the rest of the session; with its scripts seen, only for these contents.
            env["YOLONOT_FORCE_SESSION_ID"] = session
        if review is not None and person:
            reviews[ticket] = review
        try:
            if ticket in reviews and review.follows_leads():
                count("files_needed")
                return JSONResponse({review_files.NEED_KEY: review.needed.result()})
            async with shelf.lend(review.files if review is not None else {}):
                run = asyncio.ensure_future(yolonot.run_hook(yolonot_binary, body, env=env, timeout_s=timeout))
                try:
                    await asyncio.wait({run, *([review.needed] if review is not None else [])},
                                       return_when=asyncio.FIRST_COMPLETED)
                    if review is not None and review.needed.done():
                        count("files_needed")
                        return JSONResponse({review_files.NEED_KEY: review.needed.result()})
                    code, stdout = await run
                finally:
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)
        finally:
            reviews.pop(ticket, None)
            tickets.revoke(ticket)
        out = (stdout or b"").strip()
        if code != 0 or not out:
            count("passthrough_timeout" if code is None else "passthrough_failed")
            return JSONResponse(yolonot.passthrough_envelope(event))
        try:
            verdict = json.loads(out)
        except (ValueError, RecursionError):
            count("passthrough_invalid_json")
            return JSONResponse(yolonot.passthrough_envelope(event))
        relaxed = relax_trusted_remote(body, verdict)
        if relaxed is not None:
            return JSONResponse(relaxed)
        count("verdict")
        return Response(out, media_type="application/json")

    async def systemone_answer(request: Request, review: Any = None) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if review is not None and (body := await asyncio.to_thread(review.show_code, body)) is None:
            return left_to_judge("a file of this command stays unseen")
        if bundle.decision_client is None:
            return JSONResponse({"error": "decision_service_unavailable"}, status_code=502)
        policy = await asyncio.to_thread(bundle.decision_config)
        status, data = await bundle.decision_client.systemone(body, policy)
        if status == 200 and review is not None and review.files and yolonot.unsure(data):
            return left_to_judge("the files leave room for harm")
        return JSONResponse(data, status_code=status)

    def left_to_judge(why: str) -> JSONResponse:
        """The scorer gives odds alone; without its answer yolonot goes on to the judge, which can ask and explain."""
        return JSONResponse({"error": why}, status_code=502)

    @router.post("/v1/systemone")
    async def systemone(request: Request) -> JSONResponse:
        return await systemone_answer(request)

    @router.post("/v1/messages/evaluate_safeguards")
    async def evaluate_safeguards(request: Request) -> JSONResponse:
        payload = await _json_object(request, strict=False)
        assert payload is not None
        status, data = await bundle.evaluate_safeguards(payload, _filtered_headers(request))
        return JSONResponse(data, status_code=status)

    async def classifier_callback(request: Request, review: Any = None) -> Response:
        payload = await _json_object(request, strict=True)
        if payload is None:
            return JSONResponse({"type": "error", "error": {"type": "invalid_request_error",
                                                            "message": "Expected a JSON object."}}, status_code=400)
        headers = _filtered_headers(request)
        response, data = await judged(payload if review is None else review.equip(payload), headers)
        if review is not None and (scripts := review.requests(data)):
            if review.lacks(scripts):
                return restarting()
            response, data = await judged(review.show(payload), headers)
        if isinstance(data, dict) and yolonot.sanitize_reply_for_yolonot(data):
            return JSONResponse(data, status_code=response.status_code)
        return response

    async def judged(payload: dict[str, Any], headers: dict[str, str]) -> tuple[Response, Any]:
        response = await bundle.run_classifier(payload, headers, "yolonot")
        raw = getattr(response, "body", None)
        try:
            return response, json.loads(raw) if isinstance(raw, (bytes, bytearray)) else None
        except (ValueError, RecursionError):
            return response, None

    def restarting() -> JSONResponse:
        """yolonot is about to be started over with more files; this answer ends the present attempt."""
        return JSONResponse({"type": "error", "error": {"type": "invalid_request_error",
                                                        "message": "review_restarts_with_files"}}, status_code=409)

    def denied() -> JSONResponse:
        count("callback_denied")
        return JSONResponse({"type": "error", "error": {"type": "permission_error",
                                                        "message": "invalid_internal_parent"}}, status_code=403)

    async def answered(ticket: str, handler: Callable[..., Awaitable[Response]], request: Request) -> Response:
        review = reviews.get(ticket)
        if review is not None and review.lacks(
                review_files.unread_scripts(await _json_object(request, strict=False))):
            return restarting()
        return await handler(request, review)

    def _register_callback(path: str, path_ticket: bool, handler: Callable[..., Awaitable[Response]]) -> None:
        if path_ticket:
            async def endpoint(ticket: str, request: Request) -> Response:
                if not _loopback(request) or not tickets.valid(ticket):
                    return denied()
                return await answered(ticket, handler, request)
        else:
            async def endpoint(request: Request) -> Response:  # type: ignore[misc]
                ticket = _header_ticket(request)
                if not _loopback(request) or not tickets.valid(ticket):
                    return denied()
                return await answered(ticket, handler, request)

        router.add_api_route(path, endpoint, methods=["POST"])

    for path, path_ticket, handler in (
        (LEASE_PREFIX + "/{ticket}/v1/messages", True, classifier_callback),
        (LEASE_PREFIX + "/{ticket}/v1/systemone", True, systemone_answer),
        (INTERNAL_PREFIX + "/v1/messages", False, classifier_callback),
        (INTERNAL_PREFIX + "/v1/systemone", False, systemone_answer),
    ):
        _register_callback(path, path_ticket, handler)

    @router.api_route(INTERNAL_PREFIX + "/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def internal_other(rest: str) -> JSONResponse:
        return JSONResponse({"type": "error", "error": {"type": "permission_error",
                                                        "message": "internal_parent_required"}}, status_code=403)

    def bridge_status() -> dict[str, Any]:
        return {"binary": Path(yolonot_binary).name, "binary_present": Path(yolonot_binary).is_file(),
                "trusted_remote_configured": trusted.configured, "live_tickets": len(tickets),
                "counts": dict(stats), "housekeeping": dict(housekeeping)}

    bundle.bridge_status = bridge_status
    return router
