"""Opt-in Tornado workspace bundle exposing read-only transcript turns, search, and assets."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
import mimetypes
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field
from tornado import web

from mptranscripts.sessions import SessionLocator
from mptranscripts.store import TranscriptStore
from mptranscripts.view import TranscriptView


class _WorkspaceConfigProto(Protocol):
    state_dir: Path
    cache_dir: Path
    bundle_settings: Any


class _BundleContextProto(Protocol):
    config: Any
    base_handler: Any
    route_factory: Any


class TranscriptsSettings(BaseModel):
    """``bundle_settings.transcripts``: where Claude Code keeps sessions and which cwds stay private."""

    model_config = ConfigDict(extra="forbid")

    claude_config_dir: Path | None = None
    sessions_root: Path | None = None
    excluded_cwds: list[Path] = Field(default_factory=list)


def build_session_locator(config: _WorkspaceConfigProto, settings: TranscriptsSettings) -> SessionLocator:
    """Build the session locator from bundle_settings.transcripts, config.sessions_root, or ~/.claude/projects."""
    raw_sessions = settings.sessions_root or getattr(config, "sessions_root", None)
    if settings.claude_config_dir is not None:
        config_dir = settings.claude_config_dir.expanduser()
        sessions_root = raw_sessions.expanduser() if raw_sessions is not None else config_dir / "projects"
    elif raw_sessions is not None:
        sessions_root = raw_sessions.expanduser()
        config_dir = sessions_root.parent
    else:
        config_dir = Path("~/.claude").expanduser()
        sessions_root = config_dir / "projects"
    excluded = {str(config.cache_dir / "explain-cwd"), *(str(p.expanduser()) for p in settings.excluded_cwds)}
    return SessionLocator(sessions_root, config_dir, excluded_cwds=frozenset(excluded))


def _parse_int_query(handler: Any, name: str, default: int) -> int:
    raw = handler.get_query_argument(name, None)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise web.HTTPError(400) from None


class TranscriptsBundle:
    """OptionalBundle mounting read-only transcript lookup, search, and scoped asset routes."""

    name = "transcripts"

    def __init__(self, store: TranscriptStore, *, owns_store: bool = True, view: TranscriptView | None = None) -> None:
        self._store = store
        self._owns_store = owns_store
        self._view = view

    @classmethod
    def from_workspace_config(
        cls,
        config: _WorkspaceConfigProto,
        *,
        db_path: Path | None = None,
        asset_root: Path | None = None,
    ) -> TranscriptsBundle:
        """Create a TranscriptsBundle from ``bundle_settings.transcripts`` and workspace state paths."""
        raw = (getattr(config, "bundle_settings", None) or {}).get(cls.name, {})
        settings = TranscriptsSettings.model_validate(dict(raw or {}))
        locator = build_session_locator(config, settings)
        resolved_db = db_path if db_path is not None else config.state_dir / "transcripts.sqlite3"
        resolved_assets = asset_root if asset_root is not None else config.state_dir / "transcript-assets"
        resolved_assets.mkdir(parents=True, exist_ok=True)
        store = TranscriptStore(resolved_db, resolved_assets.resolve(), locator=locator)
        view = TranscriptView(locator, resolved_assets.resolve()) if locator is not None else None
        return cls(store, owns_store=True, view=view)

    @property
    def view(self) -> TranscriptView | None:
        """Return the chat projection view, or None when session discovery is not configured."""
        return self._view

    @property
    def store(self) -> TranscriptStore:
        """Return the underlying TranscriptStore instance."""
        return self._store

    def routes(self, context: _BundleContextProto) -> Sequence[tuple]:
        """Return authenticated Tornado routes subclassing context.base_handler."""
        store = self._store
        view = self._view
        make_route = context.route_factory
        base = context.base_handler

        async def _legacy_turns(h: Any) -> Any:
            sid = h.get_query_argument("sid", "").strip()
            if not sid:
                return 400, {"error": "bad_request", "detail": "sid required"}
            if view is None:
                return 503, {"error": "transcripts_unconfigured"}
            raw_offset = h.get_query_argument("offset", "")
            result = await h._run(lambda: view.get_turns(
                sid,
                agent_id=h.get_query_argument("agent_id", "").strip() or None,
                offset=int(raw_offset) if raw_offset.isdigit() else None,
                limit=min(max(_parse_int_query(h, "limit", 30), 1), 200),
                around_uuid=h.get_query_argument("around", "").strip() or None,
                query=h.get_query_argument("q", "").strip() or None,
            ))
            return (404, {"error": "not_found"}) if result is None else (200, result, {"Cache-Control": "no-store"})

        async def _turns(h: Any) -> dict[str, Any]:
            turns = await h._run(lambda: store.get_turns(
                h.get_query_argument("session_id"),
                offset=_parse_int_query(h, "offset", 0),
                limit=_parse_int_query(h, "limit", 50),
                turn_id=h.get_query_argument("turn_id", None),
            ))
            return {"turns": [asdict(turn) for turn in turns]}

        async def _search(h: Any) -> dict[str, Any]:
            turns = await h._run(lambda: store.search_turns(
                h.get_query_argument("session_id"),
                h.get_query_argument("q", ""),
                offset=_parse_int_query(h, "offset", 0),
                limit=_parse_int_query(h, "limit", 50),
            ))
            return {"turns": [asdict(turn) for turn in turns]}

        async def _asset(h: Any, name: str | None = None) -> tuple[int, bytes, dict[str, str]]:
            if name is not None:
                got = await h._run(view.read_asset, name) if view is not None else None
                if got is None:
                    raise web.HTTPError(404)
                data, mime = got
                return 200, data, {"Content-Type": mime, "Cache-Control": "private, max-age=86400",
                                   "X-Content-Type-Options": "nosniff",
                                   "Content-Security-Policy": "sandbox; default-src 'none'"}
            rel_path = h.get_query_argument("rel", strip=False)
            data = await h._run(store.read_asset, rel_path)
            mime = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
            return 200, data, {"Content-Type": mime, "Content-Security-Policy": "sandbox; default-src 'none'"}

        return (
            (r"/api/transcript/turns/?", make_route(base, get=_legacy_turns, name="_LegacyTurnsHandler")),
            (r"/api/transcript/asset/(.*)", make_route(base, get=_asset, name="_LegacyAssetHandler")),
            (r"/api/transcripts/turns/?", make_route(base, get=_turns, name="_TurnsHandler")),
            (r"/api/transcripts/search/?", make_route(base, get=_search, name="_SearchHandler")),
            (r"/api/transcripts/asset/?", make_route(base, get=_asset, name="_AssetHandler")),
        )

    def close(self) -> None:
        """Close the owned TranscriptStore during application teardown."""
        if self._owns_store:
            self._store.close()
