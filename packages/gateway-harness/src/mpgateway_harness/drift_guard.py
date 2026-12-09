"""Update-robust contract verification & fail-closed halt-and-notify circuit breaker.

Distinguishes three drift severities across upstream Claude Code / harness updates:
- ``OK``: All declared contracts, critical prompt slots, and runtime parsers match.
- ``AUTO_MITIGATED``: Harmless additive drift (e.g. a new *optional* property added
  to a mapped tool schema, or description wording changes). Logged/reported once
  per fingerprint; translation continues smoothly.
- ``BREAKING_HALT``: Unmitigable contract breakage that would silently corrupt tool
  calls or drop safety/identity invariants:
    1. A mapped native tool removed or changed the type of a core property our
       codec reads/writes;
    2. A mapped native tool added a NEW ``required`` property that our reverse
       codec does NOT synthesize;
    3. A ``critical`` PromptSlot failed to match on a full coding system prompt;
    4. Runtime output parsing (e.g. Claude Code ``Read`` line format) mutated into
       an unrecognized format during a continuation step.

On ``BREAKING_HALT``, DriftGuard latches the circuit breaker (fail-closed),
triggers a deduplicated ``notify`` callback with actionable diagnostics, and
causes ``HarnessTranslator.prepare_request()`` to return ``action="halt"`` until
explicitly reset after updating the adapter.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import logging
from threading import Lock
import time
from typing import Any, Callable, Literal

_LOGGER = logging.getLogger(__name__)

DriftSeverity = Literal["OK", "AUTO_MITIGATED", "BREAKING_HALT"]


@dataclass(frozen=True)
class ToolContract:
    """Minimum invariant contract a native Claude Code tool must satisfy for safe translation."""

    native_name: str
    # Properties our reverse codec guarantees it can produce (any NEW required key outside
    # this set means an upstream update broke our reverse translation -> BREAKING_HALT!).
    producible_properties: frozenset[str]
    # Core properties that MUST exist with compatible JSON Schema types.
    core_property_types: dict[str, tuple[str, ...]]
    # Subset of core_property_types that are optional on standard Claude Code calls;
    # their omission by a minimal/SDK caller degrades only that schema fingerprint
    # rather than latching a global circuit-breaker halt.
    optional_core_properties: frozenset[str] = frozenset()
    allow_new_optional_properties: bool = True


@dataclass(frozen=True)
class DriftFinding:
    code: str
    severity: DriftSeverity
    subject: str
    detail: str
    mitigation: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "subject": self.subject,
            "detail": self.detail,
            "mitigation": self.mitigation,
        }


@dataclass(frozen=True)
class HaltNotice:
    """Actionable notification payload emitted when an unmitigable update breaks a contract."""

    fingerprint: str
    summary: str
    findings: tuple[DriftFinding, ...]
    at_epoch_s: float = field(default_factory=time.time)

    def format_text(self) -> str:
        lines = [f"[HarnessTranslator HALT] {self.summary} (fp={self.fingerprint})"]
        for f in self.findings:
            lines.append(f"  - [{f.severity}] {f.subject} ({f.code}): {f.detail}")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "summary": self.summary,
            "at_epoch_s": self.at_epoch_s,
            "findings": [f.as_dict() for f in self.findings],
        }


@dataclass(frozen=True)
class DriftVerdict:
    severity: DriftSeverity
    findings: tuple[DriftFinding, ...] = ()
    halt_notice: HaltNotice | None = None
    scoped: bool = False


def default_claude_tool_contracts() -> dict[str, ToolContract]:
    """Core invariant contracts for standard Claude Code tools."""
    return {
        "Read": ToolContract(
            native_name="Read",
            producible_properties=frozenset({"file_path", "offset", "limit", "pages"}),
            core_property_types={
                "file_path": ("string",),
                "offset": ("integer", "number"),
                "limit": ("integer", "number"),
            },
            optional_core_properties=frozenset({"offset", "limit"}),
        ),
        "Edit": ToolContract(
            native_name="Edit",
            producible_properties=frozenset({"file_path", "old_string", "new_string", "replace_all"}),
            core_property_types={
                "file_path": ("string",),
                "old_string": ("string",),
                "new_string": ("string",),
                "replace_all": ("boolean",),
            },
            optional_core_properties=frozenset({"replace_all"}),
        ),
        "Write": ToolContract(
            native_name="Write",
            producible_properties=frozenset({"file_path", "content"}),
            core_property_types={
                "file_path": ("string",),
                "content": ("string",),
            },
        ),
        "Grep": ToolContract(
            native_name="Grep",
            producible_properties=frozenset({"pattern", "path", "glob", "output_mode", "-i"}),
            core_property_types={
                "pattern": ("string",),
                "path": ("string",),
            },
            optional_core_properties=frozenset({"path"}),
        ),
        "Glob": ToolContract(
            native_name="Glob",
            producible_properties=frozenset({"pattern", "path"}),
            core_property_types={
                "pattern": ("string",),
                "path": ("string",),
            },
            optional_core_properties=frozenset({"path"}),
        ),
        "Bash": ToolContract(
            native_name="Bash",
            producible_properties=frozenset({"command", "description", "timeout"}),
            core_property_types={
                "command": ("string",),
            },
        ),
        "AskUserQuestion": ToolContract(
            native_name="AskUserQuestion",
            producible_properties=frozenset({"questions"}),
            core_property_types={
                "questions": ("array",),
            },
        ),
        "TodoWrite": ToolContract(
            native_name="TodoWrite",
            producible_properties=frozenset({"todos"}),
            core_property_types={
                "todos": ("array",),
            },
        ),
    }


def _schema_type_matches(prop_schema: Any, allowed_types: tuple[str, ...]) -> bool:
    if not isinstance(prop_schema, dict):
        return False
    declared = prop_schema.get("type")
    if isinstance(declared, str):
        return declared in allowed_types
    if isinstance(declared, list):
        return any(t in allowed_types for t in declared if isinstance(t, str))
    # Support anyOf/oneOf unions (e.g. [{"type": "string"}, {"type": "null"}])
    for union_key in ("anyOf", "oneOf"):
        branches = prop_schema.get(union_key)
        if isinstance(branches, list):
            if any(_schema_type_matches(b, allowed_types) for b in branches):
                return True
    return False


def _fingerprint_findings(findings: list[DriftFinding]) -> str:
    canonical = json.dumps(
        [(f.code, f.severity, f.subject, f.detail) for f in findings],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _schema_fingerprint(
    native_tools: list[dict[str, Any]] | None,
    mapped_native_names: set[str],
) -> str:
    if not isinstance(native_tools, list) or not mapped_native_names:
        return ""
    entries: list[tuple[str, Any]] = []
    for tool in native_tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if isinstance(name, str) and name in mapped_native_names:
            entries.append((name, tool.get("input_schema")))
    if not entries:
        return ""
    entries.sort(key=lambda item: item[0])
    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


_MIN_CANONICAL_TOOLS_FOR_GLOBAL_HALT = 4
_MAX_SCOPED_HALTS = 128


class DriftGuard:
    """Thread-safe contract verifier, auto-mitigation tracker, and halt-notify circuit breaker."""

    def __init__(
        self,
        *,
        contracts: dict[str, ToolContract] | None = None,
        critical_prompt_slots: frozenset[str] = frozenset({"identity_opener"}),
        notify: Callable[[HaltNotice], None] | None = None,
        on_scoped_halt: Callable[[HaltNotice], None] | None = None,
        on_auto_mitigated: Callable[[DriftFinding], None] | None = None,
        halt_on_breaking: bool = True,
    ) -> None:
        self._lock = Lock()
        self._contracts = dict(default_claude_tool_contracts() if contracts is None else contracts)
        self._critical_slots = frozenset(critical_prompt_slots)
        self._notify = notify
        self._on_scoped_halt = on_scoped_halt
        self._on_auto_mitigated = on_auto_mitigated
        self._halt_on_breaking = halt_on_breaking

        self._halted_notice: HaltNotice | None = None
        self._scoped_halts: OrderedDict[str, HaltNotice] = OrderedDict()
        self._notified_fingerprints: set[str] = set()
        self._scoped_notified_fingerprints: set[str] = set()
        self._mitigated_fingerprints: set[str] = set()
        self._auto_mitigations: list[DriftFinding] = []

    @property
    def is_halted(self) -> bool:
        with self._lock:
            return self._halted_notice is not None

    @property
    def halt_notice(self) -> HaltNotice | None:
        with self._lock:
            return self._halted_notice

    def reset_halt(self) -> None:
        """Explicit operator reset after updating adapter rules for a breaking upstream release."""
        with self._lock:
            self._halted_notice = None
            self._scoped_halts.clear()

    def inspect_health(self) -> dict[str, Any]:
        """Read-only diagnostic snapshot suitable for the gateway /__routes harness view."""
        with self._lock:
            return {
                "status": "HALTED" if self._halted_notice is not None else "OK",
                "halt": self._halted_notice.as_dict() if self._halted_notice else None,
                "scoped_halts": [n.as_dict() for n in list(self._scoped_halts.values())[-16:]],
                "auto_mitigations": [f.as_dict() for f in self._auto_mitigations[-32:]],
            }

    def trip_runtime_halt(self, code: str, subject: str, detail: str) -> HaltNotice:
        """Trip halt+notify on an unmitigable runtime format drift (e.g. Read output format changed)."""
        finding = DriftFinding(code=code, severity="BREAKING_HALT", subject=subject, detail=detail)
        return self._latch_halt([finding], f"Runtime contract drift in {subject}: {code}")

    def _latch_halt(self, breaking: list[DriftFinding], summary: str) -> HaltNotice:
        fp = _fingerprint_findings(breaking)
        notice = HaltNotice(fingerprint=fp, summary=summary, findings=tuple(breaking))
        should_notify = False
        with self._lock:
            if self._halt_on_breaking:
                self._halted_notice = notice
            if fp not in self._notified_fingerprints:
                self._notified_fingerprints.add(fp)
                should_notify = True
        if should_notify and self._notify is not None:
            try:
                self._notify(notice)
            except Exception as exc:  # noqa: BLE001 - notification failure must never mask the halt verdict
                _LOGGER.warning("DriftGuard halt notification failed: %s", type(exc).__name__)
        return notice

    def _record_scoped_halt(
        self,
        schema_fp: str,
        breaking: list[DriftFinding],
        summary: str,
    ) -> HaltNotice:
        """Degrade ONLY the incompatible caller schema fingerprint without latching global HALT."""
        fp = _fingerprint_findings(breaking)
        notice = HaltNotice(fingerprint=fp, summary=summary, findings=tuple(breaking))
        should_notify = False
        with self._lock:
            if schema_fp:
                self._scoped_halts[schema_fp] = notice
                self._scoped_halts.move_to_end(schema_fp)
                while len(self._scoped_halts) > _MAX_SCOPED_HALTS:
                    self._scoped_halts.popitem(last=False)
            if fp not in self._scoped_notified_fingerprints:
                self._scoped_notified_fingerprints.add(fp)
                should_notify = True
        if should_notify and self._on_scoped_halt is not None:
            try:
                self._on_scoped_halt(notice)
            except Exception as exc:  # noqa: BLE001 - notification failure must never mask the verdict
                _LOGGER.warning("DriftGuard scoped-halt notification failed: %s", type(exc).__name__)
        return notice

    def verify_request(
        self,
        *,
        native_tools: list[dict[str, Any]] | None,
        mapped_native_names: set[str],
        system_present: bool,
        matched_prompt_slots: set[str],
        is_coding_session: bool,
    ) -> DriftVerdict:
        """Validate incoming native tool schemas and critical prompt slots against contracts."""
        with self._lock:
            if self._halted_notice is not None:
                return DriftVerdict(
                    severity="BREAKING_HALT",
                    findings=self._halted_notice.findings,
                    halt_notice=self._halted_notice,
                    scoped=False,
                )

        findings: list[DriftFinding] = []
        prompt_breaking: list[DriftFinding] = []
        hard_schema_breaking: list[DriftFinding] = []
        scoped_schema_breaking: list[DriftFinding] = []
        mitigated: list[DriftFinding] = []

        # 1. Verify critical prompt slots on full coding sessions (skip tiny auxiliary requests).
        if is_coding_session and system_present and self._critical_slots:
            missing_slots = sorted(self._critical_slots - matched_prompt_slots)
            if missing_slots:
                f = DriftFinding(
                    code="critical_prompt_slot_missed",
                    severity="BREAKING_HALT",
                    subject="prompt:system",
                    detail=(
                        f"Critical prompt slot(s) {missing_slots} did not match on a full coding session; "
                        "upstream system prompt wording may have changed beyond anchor tolerance."
                    ),
                )
                findings.append(f)
                prompt_breaking.append(f)

        # Fast path: previously observed incompatible caller schema fingerprint (scoped only).
        schema_fp = _schema_fingerprint(native_tools, mapped_native_names)
        if not prompt_breaking and schema_fp:
            with self._lock:
                cached_scoped = self._scoped_halts.get(schema_fp)
                if cached_scoped is not None:
                    self._scoped_halts.move_to_end(schema_fp)
                    return DriftVerdict(
                        severity="BREAKING_HALT",
                        findings=cached_scoped.findings,
                        halt_notice=cached_scoped,
                        scoped=True,
                    )

        # 2. Verify every mapped tool's incoming input_schema against its ToolContract.
        if isinstance(native_tools, list):
            for tool in native_tools:
                if not isinstance(tool, dict):
                    continue
                name = tool.get("name")
                if not isinstance(name, str) or name not in mapped_native_names:
                    continue
                contract = self._contracts.get(name)
                if contract is None:
                    continue
                schema = tool.get("input_schema")
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    f = DriftFinding(
                        code="schema_not_object",
                        severity="BREAKING_HALT",
                        subject=f"tool:{name}",
                        detail=f"Expected object input_schema, got {type(schema).__name__} / type={schema.get('type') if isinstance(schema, dict) else None}",
                    )
                    findings.append(f)
                    hard_schema_breaking.append(f)
                    continue

                props = schema.get("properties")
                if not isinstance(props, dict):
                    f = DriftFinding(
                        code="missing_properties",
                        severity="BREAKING_HALT",
                        subject=f"tool:{name}",
                        detail="input_schema has no properties dict.",
                    )
                    findings.append(f)
                    hard_schema_breaking.append(f)
                    continue

                # Core required/typed properties must still exist with compatible JSON types.
                for prop_name, allowed_types in contract.core_property_types.items():
                    if prop_name not in props:
                        f = DriftFinding(
                            code="core_property_removed",
                            severity="BREAKING_HALT",
                            subject=f"tool:{name}.{prop_name}",
                            detail=f"Core property '{prop_name}' was removed from native {name} schema.",
                        )
                        findings.append(f)
                        if prop_name in contract.optional_core_properties:
                            scoped_schema_breaking.append(f)
                        else:
                            hard_schema_breaking.append(f)
                    elif not _schema_type_matches(props[prop_name], allowed_types):
                        f = DriftFinding(
                            code="core_property_type_changed",
                            severity="BREAKING_HALT",
                            subject=f"tool:{name}.{prop_name}",
                            detail=(
                                f"Core property '{prop_name}' changed type to "
                                f"{props[prop_name].get('type')!r}; expected one of {allowed_types}."
                            ),
                        )
                        findings.append(f)
                        hard_schema_breaking.append(f)

                # Any NEW required parameter outside producible_properties cannot be synthesized!
                req = schema.get("required")
                if isinstance(req, list):
                    unknown_req = sorted(
                        k for k in req if isinstance(k, str) and k not in contract.producible_properties
                    )
                    if unknown_req:
                        f = DriftFinding(
                            code="new_required_property",
                            severity="BREAKING_HALT",
                            subject=f"tool:{name}",
                            detail=(
                                f"Native {name} added new required parameter(s) {unknown_req} "
                                "that the reverse codec cannot synthesize."
                            ),
                        )
                        findings.append(f)
                        hard_schema_breaking.append(f)

                # New OPTIONAL properties are auto-mitigated (tolerated & logged once).
                unknown_opt = sorted(
                    k for k in props
                    if k not in contract.producible_properties
                    and (not isinstance(req, list) or k not in req)
                )
                if unknown_opt:
                    if contract.allow_new_optional_properties:
                        f = DriftFinding(
                            code="new_optional_properties",
                            severity="AUTO_MITIGATED",
                            subject=f"tool:{name}",
                            detail=f"Native {name} added optional parameter(s) {unknown_opt}.",
                            mitigation="Ignored safely during translation; core contract intact.",
                        )
                        findings.append(f)
                        mitigated.append(f)
                    else:
                        f = DriftFinding(
                            code="disallowed_new_property",
                            severity="BREAKING_HALT",
                            subject=f"tool:{name}",
                            detail=f"Native {name} added unexpected parameter(s) {unknown_opt}.",
                        )
                        findings.append(f)
                        hard_schema_breaking.append(f)

        # Record auto-mitigated findings (deduplicated).
        for mf in mitigated:
            fp = _fingerprint_findings([mf])
            fire = False
            with self._lock:
                if fp not in self._mitigated_fingerprints:
                    self._mitigated_fingerprints.add(fp)
                    self._auto_mitigations.append(mf)
                    fire = True
            if fire and self._on_auto_mitigated is not None:
                try:
                    self._on_auto_mitigated(mf)
                except Exception as exc:  # noqa: BLE001 - notification failure must never mask the verdict
                    _LOGGER.warning("DriftGuard auto-mitigation notification failed: %s", type(exc).__name__)

        breaking = [*prompt_breaking, *hard_schema_breaking, *scoped_schema_breaking]
        if breaking:
            subjects = ", ".join(sorted({b.subject for b in breaking}))
            has_canonical_toolset = len(mapped_native_names) >= _MIN_CANONICAL_TOOLS_FOR_GLOBAL_HALT
            is_canonical_claude_code = (
                "identity_opener" in matched_prompt_slots and has_canonical_toolset
            )
            should_latch_global = (bool(prompt_breaking) and has_canonical_toolset) or (
                bool(hard_schema_breaking) and is_canonical_claude_code
            )
            if should_latch_global:
                notice = self._latch_halt(
                    breaking, f"Unmitigable upstream contract drift detected in {subjects}"
                )
                return DriftVerdict(
                    severity="BREAKING_HALT",
                    findings=tuple(findings),
                    halt_notice=notice,
                    scoped=False,
                )
            has_schema_breaking = bool(hard_schema_breaking or scoped_schema_breaking)
            summary = (
                f"Caller-scoped incompatible tool schema in {subjects}"
                if has_schema_breaking
                else f"Caller-scoped non-canonical prompt in {subjects}"
            )
            notice = self._record_scoped_halt(
                schema_fp if has_schema_breaking else "",
                breaking,
                summary,
            )
            return DriftVerdict(
                severity="BREAKING_HALT",
                findings=tuple(findings),
                halt_notice=notice,
                scoped=True,
            )

        if mitigated:
            return DriftVerdict(severity="AUTO_MITIGATED", findings=tuple(findings))

        return DriftVerdict(severity="OK")
