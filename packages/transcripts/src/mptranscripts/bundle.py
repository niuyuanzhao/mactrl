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
    auth_mixin: Any
    write_json: Any


BUNDLE_NAME = "transcripts"


class TranscriptsSettings(BaseModel):
    """``bundle_settings.transcripts``: where Claude Code keeps sessions and which cwds stay private."""

    model_config = ConfigDict(extra="forbid")

    claude_config_dir: Path | None = None
    sessions_root: Path | None = None
    excluded_cwds: list[Path] = Field(default_factory=list)


def load_transcripts_settings(config: _WorkspaceConfigProto) -> TranscriptsSettings:
    """Validate ``bundle_settings.transcripts`` from the workspace configuration."""
    raw = (getattr(config, "bundle_settings", None) or {}).get(BUNDLE_NAME, {})
    return TranscriptsSettings.model_validate(dict(raw or {}))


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
        settings = load_transcripts_settings(config)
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

        class _LegacyTurnsHandler(context.base_handler):
            """Legacy ``/api/transcript/turns``: one page of a session or subagent chat projection."""

            async def get(self) -> None:
                sid = self.get_query_argument("sid", "").strip()
                if not sid:
                    self.set_status(400)
                    self.finish({"error": "bad_request", "detail": "sid required"})
                    return
                if view is None:
                    self.set_status(503)
                    self.finish({"error": "transcripts_unconfigured"})
                    return
                agent_id = self.get_query_argument("agent_id", "").strip() or None
                raw_offset = self.get_query_argument("offset", "")
                offset = int(raw_offset) if raw_offset.isdigit() else None
                limit = min(max(_parse_int_query(self, "limit", 30), 1), 200)
                around = self.get_query_argument("around", "").strip() or None
                query = self.get_query_argument("q", "").strip() or None
                result = await self._run(lambda: view.get_turns(
                    sid, agent_id=agent_id, offset=offset, limit=limit, around_uuid=around, query=query,
                ))
                if result is None:
                    self.set_status(404)
                    self.finish({"error": "not_found"})
                    return
                self.set_header("Cache-Control", "no-store")
                self.finish(result)

        class _LegacyAssetHandler(context.base_handler):
            async def get(self, name: str) -> None:
                if view is None:
                    raise web.HTTPError(404)
                got = await self._run(view.read_asset, name)
                if got is None:
                    raise web.HTTPError(404)
                data, mime = got
                self.set_header("Content-Type", mime)
                self.set_header("Cache-Control", "private, max-age=86400")
                self.set_header("X-Content-Type-Options", "nosniff")
                self.finish(data)

        class _TurnsHandler(context.base_handler):
            async def get(self) -> None:
                session_id = self.get_query_argument("session_id")
                turn_id = self.get_query_argument("turn_id", None)
                offset = _parse_int_query(self, "offset", 0)
                limit = _parse_int_query(self, "limit", 50)
                turns = await self._run(
                    lambda: store.get_turns(session_id, offset=offset, limit=limit, turn_id=turn_id)
                )
                self.write({"turns": [asdict(turn) for turn in turns]})

        class _SearchHandler(context.base_handler):
            async def get(self) -> None:
                session_id = self.get_query_argument("session_id")
                query = self.get_query_argument("q", "")
                offset = _parse_int_query(self, "offset", 0)
                limit = _parse_int_query(self, "limit", 50)
                turns = await self._run(
                    lambda: store.search_turns(session_id, query, offset=offset, limit=limit)
                )
                self.write({"turns": [asdict(turn) for turn in turns]})

        class _AssetHandler(context.base_handler):
            async def get(self) -> None:
                rel_path = self.get_query_argument("rel", strip=False)
                data = await self._run(store.read_asset, rel_path)
                media_type = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
                self.set_header("Content-Type", media_type)
                self.set_header("Content-Security-Policy", "sandbox; default-src 'none'")
                self.write(data)

        return (
            (r"/api/transcript/turns/?", _LegacyTurnsHandler),
            (r"/api/transcript/asset/(.*)", _LegacyAssetHandler),
            (r"/api/transcripts/turns/?", _TurnsHandler),
            (r"/api/transcripts/search/?", _SearchHandler),
            (r"/api/transcripts/asset/?", _AssetHandler),
        )

    def close(self) -> None:
        """Close the owned TranscriptStore during application teardown."""
        if self._owns_store:
            self._store.close()
