"""Route declarations, candidate resolution, and per-tier effort tables.

Two document shapes are accepted and normalized into one ``RouteTable``:

- the operator route document (``routes:`` maps a route name to an ordered member
  list of ``{upstream, provider, image, efforts, enabled?}``, plus ``fallbacks``, ``aliases``,
  ``direct``, ``search``, ``vision``, ``cache`` and ``premium_routes`` blocks), where
  every member is served by one upstream base URL and credential reference supplied
  by the runtime;
- the explicit form (``routes:`` maps a route name to ``{name, candidates: [...]}``
  with full ``CandidateSpec`` entries), used for isolated deployments and tests.

Candidate identity is the species safe-name: the upstream id with any trailing
``(effort)`` suffix removed and ``/``, ``(``, ``)`` folded, so health and cooldown are
shared by every effort tier of one model.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mpcore.resource import ReloadPolicy, ResourceRevision, ResourceSpec, SnapshotLoader

CLIENT_EFFORT_TIERS = ("low", "medium", "high", "xhigh", "max")
EFFORT_DEFAULT_TIER = "high"
CPA_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
EFFORT_DIRECT_VOCAB = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
NATIVE_CLAUDE_SOURCES = frozenset({"claude", "claude-api"})
LEGACY_PROVIDERS = ("anthropic", "gemini", "openai")
DIRECT_PREFIX_PROVIDER = {
    "antigravity": "gemini", "claude": "anthropic", "claude-api": "anthropic", "aistudio": "anthropic",
    "gemini-web": "anthropic", "vertex-api": "anthropic", "codex": "openai", "openai-api": "openai",
    "opencode": "openai",
}
_SUFFIX_RE = re.compile(r"\(([^()]*)\)\s*$")
_SUFFIX_STRIP_RE = re.compile(r"\([^()]*\)\s*$")
_WIRE_FOR_PROVIDER = {"anthropic": "passthrough", "gemini": "openai_chat", "openai": "openai_chat"}

Provider = Literal["claude_native", "aistudio", "vertex", "openai", "generic", "anthropic", "gemini"]


def safe_name(upstream: str) -> str:
    """Fold an upstream id into a candidate key: ``a/b(x)`` -> ``a-b-x``."""
    return upstream.replace("/", "-").replace("(", "-").replace(")", "").strip("-")


def species_of(upstream: str) -> str:
    """Strip only a trailing parenthesized effort suffix; never strip effort-like name tails."""
    if not isinstance(upstream, str):
        return ""
    return _SUFFIX_STRIP_RE.sub("", upstream).strip()


def valid_effort_value(value: Any) -> str | None:
    """Return a CPA effort level or positive integer budget as a string, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.lower() in CPA_EFFORT_LEVELS:
        return text.lower()
    if text.isdigit() and int(text) > 0:
        return text
    return None


def suffix_of(upstream: Any) -> str | None:
    """Return the valid trailing ``(effort)`` suffix of an upstream id, if any."""
    if not isinstance(upstream, str):
        return None
    match = _SUFFIX_RE.search(upstream)
    return valid_effort_value(match.group(1)) if match else None


def normalize_tier(tier: Any) -> str:
    """Map a client effort tier to one of the five tiers; unknown values use the default column."""
    if isinstance(tier, str) and tier.strip().lower() in CLIENT_EFFORT_TIERS:
        return tier.strip().lower()
    return EFFORT_DEFAULT_TIER


def resolve_effort(client_tier: Any, member: Mapping[str, Any] | None) -> tuple[str | None, str]:
    """Look up one effort cell: ``(value, source)`` with source table/legacy_suffix/missing/invalid/none."""
    if not isinstance(member, Mapping):
        return None, "none"
    upstream = member.get("upstream")
    legacy = suffix_of(upstream) if isinstance(upstream, str) else None
    table = member.get("efforts")
    if not isinstance(table, Mapping) or not table:
        return (legacy, "legacy_suffix") if legacy else (None, "none")
    tier = normalize_tier(client_tier)
    if tier not in table:
        return None, "missing"
    resolved = valid_effort_value(table.get(tier))
    if resolved is None:
        return None, "invalid"
    return resolved, "table"


def member_effort_values(member: Mapping[str, Any]) -> list[str]:
    """Enumerate every effort value a member can send across the five client tiers."""
    out: list[str] = []
    for tier in CLIENT_EFFORT_TIERS:
        value, _ = resolve_effort(tier, member)
        if value and value not in out:
            out.append(value)
    return out


def member_enabled(member: Mapping[str, Any]) -> bool:
    """Whether a route member takes part in routing; only an explicit ``enabled: false`` turns it off."""
    return bool_setting(member.get("enabled"), True) if isinstance(member, Mapping) else True


def client_effort_from_body(body: Any) -> str | None:
    """Read the client tier from ``output_config.effort`` or ``reasoning_effort`` (five tiers only)."""
    if not isinstance(body, Mapping):
        return None
    output_config = body.get("output_config")
    effort = output_config.get("effort") if isinstance(output_config, Mapping) else None
    if isinstance(effort, str) and effort.strip().lower() in CLIENT_EFFORT_TIERS:
        return effort.strip().lower()
    reasoning = body.get("reasoning_effort")
    if isinstance(reasoning, str) and reasoning.strip().lower() in CLIENT_EFFORT_TIERS:
        return reasoning.strip().lower()
    return None


def client_effort_raw(body: Any) -> str | None:
    """Read the client effort string verbatim (stripped, lowercased) for direct passthrough."""
    if not isinstance(body, Mapping):
        return None
    output_config = body.get("output_config")
    effort = output_config.get("effort") if isinstance(output_config, Mapping) else None
    if isinstance(effort, str) and effort.strip():
        return effort.strip().lower()
    reasoning = body.get("reasoning_effort")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning.strip().lower()
    return None


def bool_setting(value: Any, default: bool) -> bool:
    """Interpret a loosely typed boolean setting (bool, number, or yes/no style string)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


class CandidateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(min_length=1)
    provider: Provider
    model: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    wire_dialect: Literal["passthrough", "openai_chat", "openai_responses", "gemini"] = "passthrough"
    channel: str = Field(default="default", min_length=1)
    effort: str | None = None
    efforts: dict[str, str | int] | None = None
    direct: bool = False
    upstream: str | None = None
    image: bool | None = None
    input_budget: int | None = Field(default=None, gt=0)
    secret_ref_name: str | None = None
    max_retries: int = Field(default=0, ge=0)
    is_fallback: bool = False
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def _no_url_credentials(cls, value: str) -> str:
        url = urlsplit(value)
        if url.username is not None or url.password is not None:
            raise ValueError("Candidate URLs must not contain credentials.")
        return value

    @property
    def native_claude(self) -> bool:
        """True for native CPA Claude sources (OAuth ``claude`` or console ``claude-api``)."""
        return self.channel in NATIVE_CLAUDE_SOURCES

    @property
    def species(self) -> str:
        """Upstream id without the effort suffix (the context-window and pricing key)."""
        return species_of(self.upstream) if self.upstream else self.model

    @property
    def supports_image(self) -> bool:
        """Explicit ``image`` flag, else native Claude sources and the gemini provider accept images."""
        if self.image is not None:
            return self.image
        if self.upstream is None:
            return True
        return self.native_claude or self.provider == "gemini"

    @property
    def uses_antigravity_gemini(self) -> bool:
        """True when an antigravity source is served through the gemini provider bucket."""
        return self.channel == "antigravity" and self.provider == "gemini"


class RouteSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1)
    candidates: list[CandidateSpec] = Field(min_length=1)
    default_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("candidates")
    @classmethod
    def _unique_candidate_ids(cls, candidates: list[CandidateSpec]) -> list[CandidateSpec]:
        if len({candidate.id for candidate in candidates}) != len(candidates):
            raise ValueError("Candidate IDs must be unique within a route.")
        return candidates


class GatewayConfig(BaseModel):
    """Explicit route form with full candidate declarations."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = 1
    routes: dict[str, RouteSpec] = Field(min_length=1)

    @field_validator("routes")
    @classmethod
    def _matching_route_names(cls, routes: dict[str, RouteSpec]) -> dict[str, RouteSpec]:
        if any(key != route.name for key, route in routes.items()):
            raise ValueError("Each route key must match its declared name.")
        return routes


class RoutesDocument(BaseModel):
    """Operator route document; unknown member keys are ignored exactly like the legacy cook step."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    routes: dict[str, list[Any] | None] = Field(min_length=1)
    fallbacks: dict[str, list[str] | None] = Field(default_factory=dict)
    aliases: dict[str, str] = Field(default_factory=dict)
    direct: dict[str, Any] = Field(default_factory=dict)
    search: dict[str, Any] = Field(default_factory=dict)
    vision: dict[str, Any] = Field(default_factory=dict)
    cache: dict[str, Any] = Field(default_factory=dict)
    premium_routes: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _null_blocks(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {key: value for key, value in data.items() if not (value is None and key != "routes")}
        return data


class RoutesFile(BaseModel):
    """Either accepted route document shape, validated before publication."""

    model_config = ConfigDict(hide_input_in_errors=True)

    document: RoutesDocument | None = None
    explicit: GatewayConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def _detect(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            raise ValueError("Route document must be a mapping.")
        if set(data) <= {"document", "explicit"} and data:
            return data
        routes = data.get("routes")
        explicit = isinstance(routes, Mapping) and bool(routes) and all(
            isinstance(value, Mapping) for value in routes.values()
        )
        return {"explicit": data} if explicit else {"document": data}


@dataclass(frozen=True)
class ResolvedCandidate:
    """Index entry: raw upstream id, provider bucket and the declaring member (if any)."""

    upstream: str
    provider: str
    entry: Mapping[str, Any]
    direct: bool = False


@dataclass
class RouteTable:
    """Published, read-only routing view built from one validated route document revision."""

    base_url: str
    secret_ref_name: str | None
    members: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    raw_members: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    explicit: dict[str, list[CandidateSpec]] = field(default_factory=dict)
    fallbacks: dict[str, list[str]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    direct: dict[str, dict[str, Any]] = field(default_factory=dict)
    search: dict[str, Any] = field(default_factory=dict)
    vision: dict[str, Any] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    premium_routes: list[str] = field(default_factory=list)
    index: dict[str, ResolvedCandidate] = field(default_factory=dict)
    route_order: list[str] = field(default_factory=list)

    def route_names(self) -> list[str]:
        """Return declared route names plus aliases resolving to a declared route."""
        names = list(self.route_order)
        names.extend(alias for alias, target in self.aliases.items() if alias not in names and self.is_route(target))
        return names

    def _target(self, name: str) -> str:
        if name in self.members or name in self.explicit:
            return name
        return self.aliases.get(name, name)

    def is_route(self, name: str) -> bool:
        """Whether a model name names a declared route (directly or through an alias)."""
        target = self._target(name)
        return target in self.members or target in self.explicit

    def route_candidate_ids(self, name: str, *, include_disabled: bool = False) -> list[str]:
        """Candidate keys of one route in declaration order (no fallbacks, duplicates removed).

        A candidate declared ``enabled: false`` (explicit form) or a member with ``enabled: false``
        (operator form) stays declared but is never offered for routing until it is enabled again.
        """
        target = self._target(name)
        out: list[str] = []
        if target in self.explicit:
            for candidate in self.explicit[target]:
                if (include_disabled or candidate.enabled) and candidate.id not in out:
                    out.append(candidate.id)
            return out
        for member in self.members.get(target, []):
            if not include_disabled and not member_enabled(member):
                continue
            key = safe_name(species_of(str(member["upstream"])))
            if key not in out:
                out.append(key)
        return out

    def expand(self, model: str) -> list[tuple[str, str]]:
        """Return ``(route, candidate)`` pairs for a model: the route then its fallback routes (BFS)."""
        if not self.is_route(model):
            return [(model, model)]
        seen: set[str] = set()
        out: list[tuple[str, str]] = []

        def add_route(route_name: str) -> None:
            if not self.is_route(route_name):
                if route_name not in seen:
                    seen.add(route_name)
                    out.append((route_name, route_name))
                return
            for candidate in self.route_candidate_ids(route_name):
                if candidate not in seen:
                    seen.add(candidate)
                    out.append((route_name, candidate))

        add_route(model)
        queue = list(self.fallbacks.get(model) or [])
        visited = {model}
        while queue:
            route_name = str(queue.pop(0))
            if route_name in visited:
                continue
            visited.add(route_name)
            add_route(route_name)
            queue.extend(self.fallbacks.get(route_name) or [])
        return out

    def ordered(self, model: str, is_cooling: Callable[[str], bool]) -> list[tuple[str, str]]:
        """Declaration order with cooling candidates moved after every healthy one."""
        pairs = self.expand(model)
        healthy = [pair for pair in pairs if not is_cooling(pair[1])]
        cooled = [pair for pair in pairs if is_cooling(pair[1])]
        return healthy + cooled

    def all_route_candidates(self) -> set[str]:
        """Every candidate declared on any route or fallback target, disabled ones included (for health views)."""
        names = set(self.members) | set(self.explicit) | set(self.fallbacks)
        names.update(str(t) for targets in self.fallbacks.values() for t in (targets or ()))
        return {candidate for name in names for candidate in self.route_candidate_ids(name, include_disabled=True)}

    def resolve(self, candidate: str) -> ResolvedCandidate | None:
        """Resolve a species key, literal upstream, direct key, effort alias or raw ``source/model``."""
        if not candidate:
            return None
        found = self.index.get(candidate) or self.index.get(safe_name(candidate))
        if found is not None:
            return found
        if "/" in candidate:
            species = species_of(candidate)
            if species and species != candidate:
                sp_found = self.index.get(safe_name(species))
                if sp_found is not None:
                    return ResolvedCandidate(candidate, sp_found.provider, sp_found.entry)
            prefix = candidate.split("/", 1)[0].strip().lower()
            provider = DIRECT_PREFIX_PROVIDER.get(prefix)
            if provider is not None:
                return ResolvedCandidate(candidate, provider, {})
        return None

    def route_member(self, route_name: str, candidate: str) -> Mapping[str, Any]:
        """The member of this route answering to the candidate; falls back to the global index entry."""
        target = self._target(route_name)
        for member in self.members.get(target, []):
            upstream = str(member["upstream"])
            if candidate in (safe_name(species_of(upstream)), safe_name(upstream)):
                return member
        resolved = self.resolve(candidate)
        return resolved.entry if resolved is not None else {}

    def candidate_spec(self, route_name: str, candidate: str) -> CandidateSpec | None:
        """Build the CandidateSpec for one candidate key as declared under one route."""
        target = self._target(route_name)
        for spec in self.explicit.get(target, []):
            if spec.id == candidate:
                return spec
        resolved = self.resolve(candidate)
        if resolved is None or resolved.provider not in LEGACY_PROVIDERS or not self.base_url:
            return None
        member = self.route_member(route_name, candidate) if self.is_route(route_name) else resolved.entry
        upstream = str(member.get("upstream") or resolved.upstream) if member else resolved.upstream
        channel = upstream.split("/", 1)[0].strip().lower() if "/" in upstream else "default"
        efforts = member.get("efforts") if isinstance(member, Mapping) else None
        image = member.get("image") if isinstance(member, Mapping) and "image" in member else None
        raw_budget = member.get("input_budget") if isinstance(member, Mapping) else None
        input_budget = (
            raw_budget
            if isinstance(raw_budget, int) and not isinstance(raw_budget, bool) and raw_budget > 0
            else None
        )
        return CandidateSpec(
            id=candidate if candidate in self.direct else (safe_name(species_of(upstream)) or candidate),
            provider=resolved.provider,  # type: ignore[arg-type]
            model=upstream,
            base_url=self.base_url,
            wire_dialect=_WIRE_FOR_PROVIDER[resolved.provider],  # type: ignore[arg-type]
            channel=channel or "default",
            efforts={str(k): v for k, v in efforts.items()} if isinstance(efforts, Mapping) and efforts else None,
            direct=resolved.direct,
            upstream=upstream,
            image=None if image is None else bool_setting(image, False),
            input_budget=input_budget,
            secret_ref_name=self.secret_ref_name,
        )

    def visible_models(self) -> list[str]:
        """Model names exposed by ``/v1/models``: species keys, then routes and aliases, then direct keys."""
        seen: list[str] = []
        for route in self.route_order:
            for candidate in self.route_candidate_ids(route):
                if candidate not in seen:
                    seen.append(candidate)
        preprocess = self.vision.get("preprocess_model")
        if preprocess:
            key = safe_name(species_of(str(preprocess)))
            if key not in seen:
                seen.append(key)
        for name in self.route_names():
            if name not in seen:
                seen.append(name)
        for name in self.direct:
            if name not in seen:
                seen.append(name)
        return seen

    def search_route(self) -> str | None:
        """The ``search.route`` name when it names a declared route."""
        name = str(self.search.get("route") or "").strip()
        return name if name and self.is_route(name) else None

    def vision_candidate(self) -> str | None:
        """Candidate key of the vision preprocessing model, if configured."""
        model = self.vision.get("preprocess_model")
        return safe_name(str(model)) if model else None


def _cook_index(doc: RoutesDocument) -> dict[str, ResolvedCandidate]:
    exact: dict[str, ResolvedCandidate] = {}
    aliases: dict[str, ResolvedCandidate] = {}
    species_meta: list[tuple[str, str, Mapping[str, Any], bool]] = []
    seen_species: set[str] = set()

    def note(species: str, provider: str, entry: Mapping[str, Any], direct: bool) -> None:
        if species and species not in seen_species:
            seen_species.add(species)
            species_meta.append((species, provider, entry, direct))

    for members in doc.routes.values():
        for member in members or []:
            if not (isinstance(member, Mapping) and member.get("upstream")):
                continue
            upstream = str(member["upstream"])
            provider = str(member.get("provider") or "unknown")
            entry = dict(member)
            species = species_of(upstream)
            exact.setdefault(safe_name(species), ResolvedCandidate(upstream, provider, entry))
            exact.setdefault(safe_name(upstream), ResolvedCandidate(upstream, provider, entry))
            note(species, provider, entry, False)
            for effort in member_effort_values(entry):
                aliases.setdefault(safe_name(f"{species}({effort})"),
                                   ResolvedCandidate(f"{species}({effort})", provider, entry))
    for plain, spec in doc.direct.items():
        if not (isinstance(spec, Mapping) and spec.get("upstream")):
            continue
        upstream = str(spec["upstream"])
        provider = str(spec.get("provider") or "unknown")
        entry = dict(spec)
        species = species_of(upstream)
        exact.setdefault(str(plain), ResolvedCandidate(upstream, provider, entry, True))
        exact.setdefault(safe_name(species), ResolvedCandidate(upstream, provider, entry, True))
        exact.setdefault(safe_name(upstream), ResolvedCandidate(upstream, provider, entry, True))
        note(species, provider, entry, True)
    preprocess = doc.vision.get("preprocess_model")
    if preprocess:
        model = str(preprocess)
        provider = str(doc.vision.get("preprocess_provider") or "unknown")
        exact.setdefault(safe_name(model), ResolvedCandidate(model, provider, {}))
        exact.setdefault(safe_name(species_of(model)), ResolvedCandidate(model, provider, {}))
        note(species_of(model), provider, {}, False)
    for species, provider, entry, direct in species_meta:
        for level in CPA_EFFORT_LEVELS:
            aliases.setdefault(safe_name(f"{species}({level})"),
                               ResolvedCandidate(f"{species}({level})", provider, entry, direct))
    out = dict(exact)
    for key, value in aliases.items():
        out.setdefault(key, value)
    return out


def build_route_table(parsed: RoutesFile, *, base_url: str | None, secret_ref_name: str | None) -> RouteTable:
    """Normalize a validated route file into a ``RouteTable``."""
    if parsed.explicit is not None:
        config = parsed.explicit
        return RouteTable(
            base_url=base_url or "", secret_ref_name=secret_ref_name,
            explicit={name: list(route.candidates) for name, route in config.routes.items()},
            route_order=list(config.routes),
        )
    doc = parsed.document
    if doc is None:
        raise ValueError("Route file has no routes.")
    members: dict[str, list[dict[str, Any]]] = {}
    raw_members: dict[str, list[dict[str, Any]]] = {}
    for route_name, entries in doc.routes.items():
        rname = str(route_name)
        raw_members[rname] = [
            dict(member) for member in entries or []
            if isinstance(member, Mapping) and member.get("upstream")
        ]
        members[rname] = [
            member for member in raw_members[rname] if member.get("provider")
        ]
    aliases = {str(alias): str(target) for alias, target in doc.aliases.items()
               if str(alias) not in members and str(target) in members}
    return RouteTable(
        base_url=base_url or "", secret_ref_name=secret_ref_name, members=members, raw_members=raw_members,
        fallbacks={str(k): [str(x) for x in (v or [])] for k, v in doc.fallbacks.items()},
        aliases=aliases,
        direct={str(k): dict(v) for k, v in doc.direct.items() if isinstance(v, Mapping) and v.get("upstream")},
        search=dict(doc.search), vision=dict(doc.vision), cache=dict(doc.cache),
        premium_routes=list(doc.premium_routes), index=_cook_index(doc), route_order=list(members),
    )


class GatewayConfigLoader:
    """Read and validate route revisions (never writing them) and publish one RouteTable per digest."""

    def __init__(
        self,
        path: Path | str,
        *,
        codec: Literal["yaml", "json"] | None = None,
        reload_policy: ReloadPolicy = "current_required",
        upstream_base_url: str | None = None,
        upstream_secret_ref_name: str | None = None,
    ) -> None:
        self._path = Path(path)
        if codec is None:
            codec = "json" if self._path.suffix.lower() == ".json" else "yaml"
        self._loader = SnapshotLoader(
            ResourceSpec(path=self._path, codec=codec, schema=RoutesFile, reload_policy=reload_policy)
        )
        self._base_url = upstream_base_url
        self._secret_ref_name = upstream_secret_ref_name
        self._lock = threading.Lock()
        self._cached: tuple[str, RouteTable] | None = None
        self._background_active = False

    @property
    def path(self) -> Path:
        """The route document path this loader reads."""
        return self._path

    def set_background_mode(self, enabled: bool) -> None:
        """When enabled, ``load()`` and ``table()`` serve the published in-memory snapshot without disk I/O."""
        with self._lock:
            self._background_active = bool(enabled)

    def refresh(self) -> ResourceRevision:
        """Reload from disk (intended for off-loop threads) and publish the latest RouteTable."""
        revision = self._loader.refresh()
        with self._lock:
            if self._cached is None or self._cached[0] != revision.digest:
                table = build_route_table(revision.value, base_url=self._base_url,
                                          secret_ref_name=self._secret_ref_name)
                self._cached = (revision.digest, table)
        return revision

    def load(self) -> ResourceRevision:
        """Return the published revision in background mode, or read and validate from disk."""
        with self._lock:
            bg = self._background_active
        if bg:
            cached = self._loader.cached()
            if cached is not None:
                return cached
        return self._loader.load()

    def table(self) -> RouteTable:
        """Return the RouteTable of the current (or last-good) revision, rebuilt only on digest change."""
        with self._lock:
            if self._background_active and self._cached is not None:
                return self._cached[1]
        revision = self.load()
        with self._lock:
            if self._cached is not None and self._cached[0] == revision.digest:
                return self._cached[1]
            table = build_route_table(revision.value, base_url=self._base_url, secret_ref_name=self._secret_ref_name)
            self._cached = (revision.digest, table)
            return table

    def get_route(self, name: str) -> RouteSpec | None:
        """Return one route's own candidates (no fallback expansion) as a RouteSpec."""
        parsed = self.load().value
        if parsed.explicit is not None:
            return parsed.explicit.routes.get(name)
        table = self.table()
        if not table.is_route(name):
            return None
        candidates = [spec for cid in table.route_candidate_ids(name)
                      if (spec := table.candidate_spec(name, cid)) is not None]
        return RouteSpec(name=name, candidates=candidates) if candidates else None

    def secret_ref_names(self) -> set[str]:
        """Every credential reference name used by the current route table."""
        table = self.table()
        names = {spec.secret_ref_name for specs in table.explicit.values() for spec in specs if spec.secret_ref_name}
        if table.secret_ref_name:
            names.add(table.secret_ref_name)
        return names
