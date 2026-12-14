"""Project the sampled CLI instruction sections directly onto client system blocks."""

from __future__ import annotations

from copy import deepcopy
import logging
import re

from . import prompt_slots as slots
from .identity import CLI_IDENTITY_SENTENCES, _strip_billing_text

_BASE = {"identity", "guidelines", "communication_style", "cli_overrides"}
_SECTION = re.compile(r"\s*(<([a-z][a-z_0-9]*)>(.*?)</\2>)", re.S)
_RESERVED = re.compile(
    r"<(?=/?(?:identity|guidelines|communication_style|cli_overrides|user_information|"
    r"additional_instructions|capability_limits|agent_role|subagents|messaging|skills|artifacts|"
    r"slash_commands|conversation_transcript)\b)",
    re.I,
)
_UNSAFE = re.compile(
    r"\$(?:SANDBOX_HOME|SESSION_ID)|\$\{|\{\{|/private/|/var/folders/|/Users/|/tmp/|\x00",
    re.I,
)
_LIMITS = {
    "run_command": "Background execution requires explicit client support. Wait timing is advisory.",
    "invoke_subagent": "Delegate only to available agents. Do not assume asynchronous execution.",
    "schedule": "One delayed wakeup only. No cron, recurring jobs, daemons or cancellation.",
    "manage_subagents": "Only Action=list is supported. Do not stop or modify agents.",
}
_CONTEXT = re.compile(
    r"^[ \t]*(?:[-*] )?(?:primary working directory|working directory|cwd|workspace|platform|"
    r"operating system|os(?: version)?|shell|permission(?:s| mode)?|sandbox)\s*:|^<env>",
    re.I | re.M,
)
_HOST = {
    "environment",
    "sandbox",
    "permissions",
    "permission mode",
    "working directory",
    "workspace",
    "session-specific guidance",
    "memory",
    "auto memory",
    "background session",
}
_STOCK_PREFIX_SCRUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?m)^[ \t]*-[ \t]+/help: Get help with using Claude Code[ \t]*(?:\r\n?|\n)?"), ""),
    (re.compile(r"(?m)^[ \t]*-[ \t]+To give feedback, users should report the issue at https://github\.com/anthropics/claude-code/issues[ \t]*(?:\r\n?|\n)?"), ""),
    (re.compile(r"durable instructions like CLAUDE\.md files"), "durable project instruction files"),
    (re.compile(r"<(/?)system-reminder>", re.IGNORECASE), r"<\1SYSTEM_MESSAGE>"),
)


def _guidance(body: str, names: set[str]) -> str:
    """Keep only explicit supported tool guidance without agent rosters or async wakeup promises."""
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", body.strip()):
        calls = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", sentence))
        if (
            calls & {"invoke_subagent", "send_message"}
            and calls <= names
            and not re.search(r"automatic|notif|background|asynchron|inbox|poll|wake|cron", sentence, re.I)
        ):
            kept.append(sentence)
    return "\n".join(kept)


def extract_cli_skeleton(template: str, active_names: set[str], delegated: bool) -> list[str]:
    """Validate a sampled CLI XML template and return the active base and capability sections."""
    seen: set[str] = set()
    sections: list[str] = []
    pos = 0
    while match := _SECTION.match(template, pos):
        raw, tag, body = match.groups()
        if tag in seen:
            return []
        seen.add(tag)
        pos = match.end()
        unsafe = _UNSAFE.search(body) or _RESERVED.search(body)
        if tag in _BASE:
            if not body.strip() or unsafe:
                return []
            sections.append(raw)
        elif (tag == "subagents" and "invoke_subagent" in active_names and not delegated) or (
            tag == "messaging" and "send_message" in active_names
        ):
            if not unsafe and (safe := _guidance(body, active_names)):
                sections.append(f"<{tag}>\n{safe}\n</{tag}>")
    if not _BASE <= seen or template[pos:].strip() or not sections[0].startswith("<identity>"):
        return []
    limits = [f"{name}: {rule}" for name, rule in _LIMITS.items() if name in active_names]
    if limits:
        sections.append(
            "<capability_limits>\nThese limits override tool descriptions. "
            "Do not assume automatic background notifications.\n"
            + "\n".join(limits)
            + "\n</capability_limits>"
        )
    return sections


def _client_sections(text: str, project: bool) -> tuple[list[str], bool]:
    """Preserve the order of client facts, project rules, and opaque appended text."""
    boundary = 0 if project else len(slots._AGY_STOCK_MAPPER._before_user_boundary(text))
    if memory := next(slots._outside_fence_matches(slots._MEMORY_USER_BOUNDARY_RE, text[:boundary]), None):
        boundary = memory.start()
    heads = list(slots._outside_fence_matches(slots._TOP_HEADING_LINE, text[:boundary]))
    cuts = [(0, bool(_CONTEXT.search(text[: heads[0].start() if heads else boundary])))]
    for heading in heads:
        host = heading[1].casefold() in _HOST
        if host != cuts[-1][1]:
            cuts.append((heading.start(), host))
    if cuts[-1][1]:
        cuts.append((boundary, False))
    cuts.append((len(text), False))
    parts = []
    for (start, host), (end, _) in zip(cuts, cuts[1:]):
        body = text[start:end].strip("\r\n")
        if not body.strip():
            continue
        if host:
            body = "".join(
                seg if fenced else re.sub(r"<(/?)system-reminder>", r"<\1SYSTEM_MESSAGE>", seg)
                for seg, fenced in slots._fence_segments(body)
            )
        tag = "user_information" if host else "additional_instructions"
        # Quoted headers in client notes cannot close this envelope or create a new one.
        body = _RESERVED.sub("&lt;", body)
        parts.append(f"<{tag}>\n{body}\n</{tag}>")
    return parts, project or boundary < len(text)


def project_cli_system(
    system: str | list,
    template: str,
    active_names: set[str],
    *,
    is_subagent: bool = False,
    identity_openers: tuple[str, ...] = (),
    extra_subagent_openers: tuple[str, ...] = (),
    extra_env_bullet_prefixes: tuple[str, ...] = (),
    tool_renames: dict[str, str] | None = None,
) -> str | list:
    """Project sampled CLI skeleton sections onto client system blocks while preserving cache boundaries."""
    if not isinstance(system, (str, list)) or not isinstance(template, str):
        return system
    blocks = [{"type": "text", "text": system}] if isinstance(system, str) else deepcopy(system)
    texts = [b for b in blocks if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    if not texts:
        if blocks:
            return system
        texts = blocks = [{"type": "text", "text": ""}]
    texts[0]["text"], _ = _strip_billing_text(texts[0]["text"])
    for block in texts:
        text = block["text"].lstrip("\r\n")
        if not text.strip():
            continue
        first, _, tail = text.partition("\n")
        if slots.PromptSlotMapper._is_identity_opener(first.rstrip("\r"), identity_openers or CLI_IDENTITY_SENTENCES):
            block["text"] = text = tail
            if not text.strip():
                continue
        if text == slots._REPORTING_BLOCK:
            continue
        if opener := slots._SUBAGENT_OPENER_RE.match(text.lstrip()):
            is_subagent = True
            role = opener[0].partition(" for Claude Code")[0]
            block["text"] = role + "." + text.lstrip()[opener.end() :]
        elif slots._match_extra_subagent_opener(text.lstrip(), extra_subagent_openers):
            is_subagent = True
            block["text"] = slots._replace_extra_subagent_opener(text.lstrip(), extra_subagent_openers)
        elif end := slots._stock_main_end(text):
            # Keep policy clauses; scrub ads, CLI help links, AGY anti-429 stock wording, and host-section references.
            prefix_body = text[:end].partition("\n")[2]
            for pat, repl in _STOCK_PREFIX_SCRUBS:
                prefix_body = pat.sub(repl, prefix_body)
            prefix_body = slots._paraphrase_agy_stock_main(prefix_body)
            suffix, _ = slots._scrub_proven_main_host_sections(
                text[end:],
                tool_renames=tool_renames or {},
                before_user_boundary=slots._AGY_STOCK_MAPPER._before_user_boundary,
                extra_env_bullet_prefixes=extra_env_bullet_prefixes,
            )
            block["text"] = prefix_body + suffix
        if is_subagent:
            block["text"] = slots._SUBAGENT_PERMISSION_CLAUDE_MD_RE.sub(
                "changing your permission settings, project instructions, or configuration.",
                block["text"],
            )
        break
    sections = extract_cli_skeleton(template, active_names, is_subagent)
    if not sections:
        logging.getLogger(__name__).warning("Rejected malformed or unsafe CLI system template")
        return system
    if is_subagent:
        sections.append("<agent_role>Act as a delegated agent within the assigned scope.</agent_role>")
    project = False
    for index, block in enumerate(texts):
        # Split the prefix over empty billing/identity blocks without moving client bytes.
        prefix = []
        if sections:
            if index + 1 < len(texts) and not block["text"].strip() and len(sections) > 1:
                prefix = [sections.pop(0)]
            else:
                prefix, sections = sections, []
        client, project = _client_sections(block["text"], project)
        body = prefix + client
        if body:
            block["text"] = "\n".join(body)
    return texts[0]["text"] if isinstance(system, str) else blocks
