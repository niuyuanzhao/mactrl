"""UCP models page backend: live routes and cooldowns, scoped clear, catalog, perf, Bifrost perf and restart."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
import json
import math
import os
import re
import time
from typing import Any
from urllib.parse import urlencode

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.process import ProcessResult, run_argv
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, fail, ok
from mpworkspace.control_panel.policy_io import RoutesFile
from mpworkspace.control_panel.settings import RESTART_SERVICES, RestartTarget
from mpworkspace.control_panel.upstream import AdminClient

RestartRunner = Callable[[Sequence[str], float], ProcessResult]

_PERF_ENUMS = {"window": frozenset({"1h", "24h", "7d"}), "kind": frozenset({"request", "attempt"})}
_PERF_FILTERS = frozenset({"route", "channel", "candidate", "model", "role", "request_id"})
_PERF_DIMENSIONS = ("channel", "route", "candidate", "model")
_PERF_SUMMARY = ("samples", "success", "error", "cancelled", "partial", "attempts",
                 "requests_per_s", "output_tokens", "output_samples", "output_tokens_per_s")
_PERF_METRICS = ("total_ms", "first_content_ms", "first_text_ms", "output_tps")
_PERF_ROW = ("id", "request_id", "kind", "at", "path", *_PERF_DIMENSIONS, "effort", "role", "mode",
             "transport", "status", "http_status", "attempt_no", "attempts", "failures", "total_ms",
             "headers_ms", "first_content_ms", "first_text_ms", "last_content_ms", "terminal_ms",
             "output_tokens", "output_tps", "client_stream", "upstream_stream")
_SCALARS = (str, int, float, bool, type(None))

_BIFROST_WINDOWS = {"1h": 3600, "24h": 86400, "7d": 604800}
_UTC_SECONDS = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
_BIFROST_THROUGHPUT = {"tokens_per_second": False, "total_completion_tokens": True, "total_requests": True}
_BIFROST_LATENCY = {"avg_latency": False, "p90_latency": False, "p95_latency": False,
                    "p99_latency": False, "total_requests": True}

_CLEAR_FIELDS = {"all": {"scope"}, "models": {"scope", "names"}, "model": {"scope", "name"},
                 "channel": {"scope", "name"}}
_CLEAR_KEYS = ("cleared", "released_channels", "still_channel_blocked")


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _fields(doc: Any, keys: Sequence[str]) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ValueError("bad performance response")
    return {key: doc[key] for key in keys if key in doc and type(doc[key]) in _SCALARS}


def _public_summary(doc: Any) -> dict[str, Any]:
    fields = _fields(doc, _PERF_SUMMARY)
    metrics = doc.get("metrics")
    if type(fields.get("samples")) is not int or not isinstance(metrics, dict):
        raise ValueError("bad performance summary")
    fields["metrics"] = {key: _fields(metrics[key], ("n", "p50", "p90", "p95")) for key in _PERF_METRICS
                         if key in metrics}
    return fields


def _breakers(data: Any, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Project all valid breakers onto the panel wire shape; latched entries never carry a countdown."""
    if not isinstance(data, Mapping):
        return {}
    now = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    for name, raw in data.items():
        if not isinstance(raw, dict):
            continue
        latched = raw.get("latched") is True
        item = out[name] = {"latched": latched}
        if isinstance(raw.get("reason"), str):
            item["reason"] = raw["reason"]
        if latched:
            continue
        left = raw.get("remaining_seconds")
        if left is None:
            until = raw.get("until")
            if type(until) in (int, float) and math.isfinite(until):
                left = until - now
        if type(left) in (int, float) and math.isfinite(left):
            item["remaining_seconds"] = max(0, math.ceil(left))
    return out


def _cpa_status(rows: Any) -> list[dict[str, Any]]:
    out = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("scope") not in ("model", "credential"):
            continue
        item: dict[str, Any] = {"scope": row["scope"]}
        for key in ("label", "model_key", "reason"):
            value = row.get(key)
            item[key] = value if isinstance(value, str) else None
        left = row.get("remaining_seconds")
        finite = type(left) in (int, float) and math.isfinite(left)
        item["remaining_seconds"] = max(0, math.ceil(left)) if finite else None
        out.append(item)
    return out


def _parse_time(value: Any, suffix: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(_UTC_SECONDS + suffix, value):
        raise ValueError("bad timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _wire_time(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _buckets(series: Any, metrics: Mapping[str, bool], since: datetime, until: datetime, width: int) -> list[dict]:
    if not isinstance(series, dict):
        raise ValueError("bad series")
    series_width = series.get("bucket_size_seconds", width)
    if type(series_width) is not int or series_width != width:
        raise ValueError("bucket width mismatch")
    rows = series["buckets"]
    span = timedelta(seconds=width)
    if not isinstance(rows, list) or len(rows) > (until - since) // span + 2:
        raise ValueError("bad bucket list")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("bad bucket")
        stamp = _parse_time(row["timestamp"], r"(?:Z|\+00:00)")
        if stamp > until or since - stamp >= span:
            raise ValueError("bucket outside window")
        point: dict[str, Any] = {"timestamp": row["timestamp"]}
        for key, integer in metrics.items():
            value = row[key]
            if value is not None:
                if integer:
                    if type(value) is not int or not 0 <= value < 2**63:
                        raise ValueError("bad integer metric")
                elif type(value) not in (float, int) or value < 0 or not math.isfinite(value):
                    raise ValueError("bad metric")
            point[key] = value
        result.append(point)
    return result


def _project_bifrost(data: Any, since: datetime, until: datetime) -> tuple[int, list[dict], list[dict]]:
    if not isinstance(data, dict):
        raise ValueError("bad dashboard")
    meta, overview = data["meta"], data["overview"]
    if not isinstance(meta, dict) or not isinstance(overview, dict):
        raise ValueError("bad dashboard")
    for field_name, expected in (("start_time", since), ("end_time", until)):
        if _parse_time(meta[field_name], r"(?:Z|\+00:00)") != expected:
            raise ValueError("dashboard window mismatch")
    if "generated_at" in meta:
        _parse_time(meta["generated_at"], r"(?:\.[0-9]{1,9})?(?:Z|\+00:00)")
    throughput, latency = overview["throughput"], overview["latency"]
    if "bucket_size_seconds" in meta:
        width = meta["bucket_size_seconds"]
    else:
        width = throughput["bucket_size_seconds"]
        if latency["bucket_size_seconds"] != width:
            raise ValueError("bucket width mismatch")
    if type(width) is not int or not 0 < width <= (until - since).total_seconds():
        raise ValueError("bad bucket width")
    return (width, _buckets(throughput, _BIFROST_THROUGHPUT, since, until, width),
            _buckets(latency, _BIFROST_LATENCY, since, until, width))


_RELEASE_EVENTS = frozenset({"deployment_result", "deployment_blocked", "observer_stopped"})
_RESTART_OUTPUT_LIMIT = 4 * 1_048_576


def _default_restart_runner(argv: Sequence[str], timeout: float) -> ProcessResult:
    env = {k: v for k, v in os.environ.items() if k != "DOCKER_DATA_ROOT"}
    return run_argv(argv, timeout=timeout, env=env, max_output_bytes=_RESTART_OUTPUT_LIMIT)


def release_status_line(*streams: bytes) -> tuple[str, dict[str, Any] | None]:
    """Return the last release-controller event line (`deployment_result` and kin) and its object.

    The gateway release CLI prints one JSON object per line on stdout; `mactrl run docker up` relays
    them (on failure inside its stderr message). Streams are searched in order, newest line first.
    """
    decoder = json.JSONDecoder()
    for stream in streams:
        for line in reversed(stream.decode("utf-8", "replace").splitlines()):
            start = line.find("{")
            while start != -1:
                try:
                    obj, end = decoder.raw_decode(line, start)
                except ValueError:
                    obj, end = None, start
                if isinstance(obj, dict) and obj.get("event") in _RELEASE_EVENTS:
                    return line[start:end], obj
                start = line.find("{", start + 1)
    return "", None


class UcpPanel:
    """Adapter over the gateway admin endpoints (`/__routes`, `/__catalog`, `/__cpa/cooldowns`, `/__perf`)."""

    def __init__(
        self,
        admin: AdminClient,
        routes_file: RoutesFile,
        *,
        bifrost: AdminClient,
        bifrost_token: SecretRef | None,
        restart_targets: Mapping[str, RestartTarget],
        broker: CredentialBroker | None = None,
        restart_runner: RestartRunner = _default_restart_runner,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._admin = admin
        self._routes_file = routes_file
        self._bifrost = bifrost
        self._bifrost_token = bifrost_token
        self._targets = dict(restart_targets)
        self._broker = broker if broker is not None else CredentialBroker()
        self._restart_runner = restart_runner
        self._clock = clock
        self._restart_lock = asyncio.Lock()

    @property
    def admin(self) -> AdminClient:
        """Return the gateway admin client shared with the policy cards."""
        return self._admin

    async def routes_view(self) -> PanelReply:
        """Group live candidates by route with cooldown, channel breaker, CPA cooldown and context state."""
        cpa_budget = 2.0
        cpa_task = asyncio.ensure_future(self._admin.json_request("/__cpa/cooldowns", timeout=cpa_budget + 0.5))
        code, doc = await self._admin.json_request("/__routes")
        if code != 200:
            cpa_task.cancel()
            try:
                await cpa_task
            except asyncio.CancelledError:
                pass
            error = doc.get("error")
            return fail(503, error if error in ("bad_response", "upstream_unreachable") else f"upstream_{code}")
        try:
            cpa_code, cpa = await asyncio.wait_for(cpa_task, timeout=cpa_budget)
        except TimeoutError:
            cpa_code, cpa = 504, {"available": False, "error": "cpa_timeout"}
        cooldowns = doc.get("cooldowns") or {}
        routes = doc.get("routes") or {}
        context = doc.get("context") or {}
        ctx = context.get("candidates") or {}
        ctx_by_route = context.get("by_route") or {}
        now = self._clock()
        channel_breakers = _breakers(doc.get("channel_breakers"), now)
        by_candidate = cpa.get("by_candidate")
        cpa_available = cpa_code == 200 and cpa.get("available") is True and isinstance(by_candidate, dict)
        if not cpa_available:
            by_candidate = {}
        unknown_raw = cpa.get("unknown_channels") if cpa_available else None
        unknown = ({x.casefold() for x in unknown_raw if isinstance(x, str) and x}
                   if isinstance(unknown_raw, list) else set())
        raw_effs = await asyncio.to_thread(self._routes_file.routes_block)
        out = []
        for rname, cands in routes.items():
            raw_list = raw_effs.get(rname) if isinstance(raw_effs, dict) else None
            route_ctx_map = ctx_by_route.get(rname) if isinstance(ctx_by_route, dict) else None
            items = []
            for idx, cand in enumerate(cands or []):
                if not isinstance(cand, dict):
                    continue
                model = str(cand.get("model") or "")
                if not model:
                    continue
                eff_tbl = None
                raw_budget = None
                if isinstance(raw_list, list) and idx < len(raw_list) and isinstance(raw_list[idx], dict):
                    raw_e = raw_list[idx].get("efforts")
                    if isinstance(raw_e, dict) and raw_e:
                        eff_tbl = raw_e
                    rb = raw_list[idx].get("input_budget")
                    if isinstance(rb, int) and not isinstance(rb, bool) and rb > 0:
                        raw_budget = rb
                channel = cand.get("channel")
                base_ctx = ctx.get(model)
                row_ctx = dict(base_ctx) if isinstance(base_ctx, dict) else None
                rc = route_ctx_map.get(model) if isinstance(route_ctx_map, dict) else None
                if row_ctx is not None:
                    route_budget = rc.get("route_input_budget") if isinstance(rc, dict) else None
                    if route_budget is None and raw_budget is not None:
                        route_budget = raw_budget
                    if route_budget is not None or isinstance(rc, dict):
                        row_ctx["route_budget"] = route_budget
                    if isinstance(rc, dict) and "effective_budget" in rc:
                        row_ctx["effective_budget"] = rc.get("effective_budget")
                        row_ctx["effective_source"] = rc.get("effective_source")
                        row_ctx["low_tier_threshold"] = rc.get("low_tier_threshold")
                        row_ctx["low_tier_cap"] = rc.get("low_tier_cap")
                        row_ctx["classifier_default"] = rc.get("classifier_default")
                    elif route_budget is not None:
                        gb = row_ctx.get("budget")
                        row_ctx["effective_budget"] = route_budget if gb is None else min(gb, route_budget)
                        row_ctx["effective_source"] = "route" if (gb is None or route_budget <= gb) else "override"
                item = {
                    "model": model,
                    "order": cand.get("order"),
                    "provider": cand.get("provider"),
                    "channel": channel,
                    "channel_blocked": isinstance(channel, str) and channel in channel_breakers,
                    "cpa": _cpa_status(by_candidate.get(model)),
                    "cpa_unknown": isinstance(channel, str) and channel.casefold() in unknown,
                    "cooldown": max(0, int((cooldowns.get(model) or 0) - now)),
                    "ctx": row_ctx,
                    # Only an explicit false from the gateway means skipped; an older gateway omits the key.
                    "enabled": cand.get("enabled") is not False,
                }
                if eff_tbl is not None:
                    item["efforts"] = eff_tbl
                items.append(item)
            out.append({"route": rname, "models": items,
                        "cooling": sum(1 for x in items if x["cooldown"] and x["enabled"]),
                        "disabled": sum(1 for x in items if not x["enabled"])})
        out.sort(key=lambda r: 0 if r["cooling"] else 1)
        return ok({
            "routes": out,
            "total": len({x["model"] for r in out for x in r["models"]}),
            "cooldown_seconds": doc.get("cooldown_seconds"),
            "channel_breakers": channel_breakers,
            "cpa_available": cpa_available,
            "context_files": context.get("files"),
            "compaction": doc.get("compaction"),
        })

    async def clear(self, payload: dict[str, Any]) -> PanelReply:
        """Clear cooldowns for all, named candidates or one channel after checking names against live state."""
        scope = payload.get("scope")
        if scope not in _CLEAR_FIELDS:
            return bad_request("scope must be all|model|models|channel")
        if set(payload) - _CLEAR_FIELDS[scope]:
            return bad_request("unexpected fields for scope")
        if scope == "all":
            upstream: dict[str, Any] = {"all": True}
        else:
            name, names = payload.get("name"), payload.get("names")
            if scope == "models":
                if not _strings(names) or not 1 <= len(names) <= 128 or not all(names):
                    return bad_request(MSG.message("clear.names_range"))
                names = list(dict.fromkeys(names))
            elif not isinstance(name, str) or not name:
                return bad_request("name required")
            code, doc = await self._admin.json_request("/__routes")
            if code != 200:
                return fail(503, "routes_unavailable")
            if scope == "channel":
                breakers = doc.get("channel_breakers")
                if name not in _breakers(breakers, self._clock()):
                    return bad_request("unknown channel")
                upstream = {"channel": name}
            else:
                targets = names if scope == "models" else [name]
                routes = doc.get("routes")
                if not isinstance(routes, dict):
                    return fail(503, "bad_response")
                known = {c["model"]: c for rows in routes.values() if isinstance(rows, list)
                         for c in rows if isinstance(c, dict) and isinstance(c.get("model"), str)}
                missing = [n for n in targets if n not in known]
                if missing:
                    return bad_request("unknown model", unknown=missing)
                if any("channel" not in known[n] for n in targets):
                    return fail(503, "scoped_clear_unavailable")
                upstream = {"models": names} if scope == "models" else {"model": name}
        code, doc = await self._admin.json_request("/__routes/clear", payload=upstream, timeout=20)
        error = doc.get("error")
        if code == 400 and error in ("unknown_candidate", "unknown_channel", "ambiguous_scope"):
            result: dict[str, Any] = {"error": error}
            if _strings(doc.get("unknown")):
                result["unknown"] = doc["unknown"]
            return PanelReply(400, result)
        if code != 200:
            return fail(503, f"upstream_{code}")
        if doc.get("ok") is not True or not all(_strings(doc.get(key)) for key in _CLEAR_KEYS):
            return fail(502, "bad_response")
        return ok({"ok": True, **{key: doc[key] for key in _CLEAR_KEYS}})

    async def catalog(self) -> PanelReply:
        """Pass the gateway's live candidate catalog through unchanged; never synthesize one."""
        raw = await self._admin.request("/__catalog", timeout=30)
        if raw.status is None:
            return fail(503, "upstream_unreachable")
        if raw.status != 200:
            return fail(503, f"upstream_{raw.status}")
        try:
            doc = json.loads(raw.body)
        except (ValueError, RecursionError):
            return fail(503, "bad_response")
        if not isinstance(doc, dict):
            return fail(503, "bad_response")
        return ok(doc)

    async def perf(self, query: Mapping[str, Sequence[str]]) -> PanelReply:
        """Proxy `/__perf` with a validated query and project the response onto the public field set."""
        params: dict[str, str] = {}
        for key, values in query.items():
            if key not in _PERF_ENUMS and key != "limit" and key not in _PERF_FILTERS:
                return _unavailable(400, "invalid_query")
            if len(values) != 1 or not 1 <= len(values[0]) <= 256 or not values[0].isprintable():
                return _unavailable(400, "invalid_query")
            value = values[0]
            if key in _PERF_ENUMS and value not in _PERF_ENUMS[key]:
                return _unavailable(400, "invalid_query")
            if key == "limit" and not re.fullmatch(r"[1-9][0-9]?|100", value):
                return _unavailable(400, "invalid_query")
            params[key] = value
        raw = await self._admin.request("/__perf?" + urlencode(params), timeout=5, connect_timeout=2)
        if raw.status is None:
            return _unavailable(504, "timeout") if raw.failure == "timeout" else _unavailable(503, "upstream_unreachable")
        if raw.status in (408, 504):
            return _unavailable(504, "timeout")
        if raw.status != 200:
            if raw.status == 503:
                try:
                    failure = json.loads(raw.body)
                except (TypeError, ValueError):
                    failure = None
                if isinstance(failure, dict) and failure.get("available") is False \
                        and failure.get("error") in ("busy", "not_ready"):
                    retry_after = (raw.headers or {}).get("retry-after", "")
                    headers = {"Retry-After": retry_after} if re.fullmatch(r"[1-9][0-9]?", retry_after) else {}
                    return PanelReply(503, {"available": False, "error": failure["error"]}, headers)
            return _unavailable(503, "upstream_unavailable")
        try:
            doc = json.loads(raw.body)
            public = _fields(doc, ("available", "window", "kind", "since", "until", "recording_since"))
            if public.get("available") is not True:
                return _unavailable(503, "upstream_unavailable")
            public.update(
                summary=_public_summary(doc["summary"]),
                groups=[_fields(g, _PERF_DIMENSIONS) | _public_summary(g) for g in doc["groups"]],
                rows=[_fields(row, _PERF_ROW) for row in doc["rows"]],
                queue=_fields(doc.get("queue") or {}, ("depth", "pending", "capacity", "dropped")),
            )
        except (TypeError, ValueError, KeyError):
            return _unavailable(502, "bad_response")
        return ok(public)

    async def bifrost_perf(self, query: Mapping[str, Sequence[str]]) -> PanelReply:
        """Read the two native Bifrost dashboard series with the setup token, exposing only validated buckets."""
        try:
            if any(key not in {"window", "provider", "end_time"} or len(values) != 1 for key, values in query.items()):
                raise ValueError("bad query")
            window, provider = query["window"][0], query["provider"][0]
            if provider not in ("all", "cpa"):
                raise ValueError("bad provider")
            seconds = _BIFROST_WINDOWS[window]
            until = (_parse_time(query["end_time"][0], "Z") if "end_time" in query
                     else datetime.fromtimestamp(int(self._clock()), UTC))
            since = until - timedelta(seconds=seconds)
        except (ValueError, KeyError, OverflowError):
            return _unavailable(400, "invalid_query")
        token = self._broker.resolve(self._bifrost_token) if self._bifrost_token is not None else None
        if token is None:
            return _unavailable(503, "upstream_unavailable")
        start_time, end_time = _wire_time(since), _wire_time(until)
        params = {"start_time": start_time, "end_time": end_time}
        if provider == "cpa":
            params["providers"] = "cpa"
        raw = await self._bifrost.request(
            "/api/logs/dashboard?" + urlencode(params),
            headers={"X-Bifrost-Setup-Token": token.reveal()}, timeout=4, connect_timeout=1,
        )
        if raw.status is None:
            return _unavailable(504, "timeout") if raw.failure == "timeout" else _unavailable(503, "upstream_unreachable")
        if raw.status != 200:
            return _unavailable(503, "upstream_unavailable")
        try:
            width, throughput, latency = _project_bifrost(json.loads(raw.body), since, until)
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            return _unavailable(502, "bad_response")
        return ok({"available": True, "window": window, "provider": provider, "since": start_time,
                   "until": end_time, "bucket_size_seconds": width, "throughput": throughput, "latency": latency})

    async def restart(self, payload: dict[str, Any]) -> PanelReply:
        """Run the allowlisted release argv and report the release controller's final status line.

        Unknown names are 400 (legacy wording); a known service without a configured argv is 503.
        """
        name = payload.get("svc", payload.get("service"))
        known = sorted(set(RESTART_SERVICES) | set(self._targets))
        if not isinstance(name, str) or name not in known:
            return bad_request(f"svc must be one of {known}")
        target = self._targets.get(name)
        if target is None:
            return fail(503, "restart_not_configured",
                        f"{name} has no release command: set gateway.docker_bin/docker_config, gateway.mactrl, or restart.{name}.argv")
        if self._restart_lock.locked():
            return fail(409, "busy", "a restart is already running")
        async with self._restart_lock:
            try:
                result = await asyncio.to_thread(self._restart_runner, list(target.argv), target.timeout_s)
            except FileNotFoundError:
                return fail(503, "docker_not_found")
        if result.timed_out:
            return fail(504, "timeout")
        line, event = release_status_line(result.stdout, result.stderr)
        detail = line or (result.stdout + result.stderr)[-400:].decode("utf-8", "replace").strip()
        extra = {"deployment": event} if event is not None else {}
        if result.returncode != 0:
            return fail(502, "restart_failed", detail, **extra)
        return ok({"ok": True, "detail": detail, **extra})


def _unavailable(status: int, error: str) -> PanelReply:
    return PanelReply(status, {"available": False, "error": error})
