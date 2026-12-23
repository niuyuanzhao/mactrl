"""Project sampled Antigravity CLI XML sections with strict allowlist extraction of client facts."""

from __future__ import annotations

from copy import deepcopy
import logging
import re

from . import prompt_slots as slots
from .agy_compiler import scrub_stock_aux_system_text
from .identity import CLI_IDENTITY_SENTENCES, _strip_billing_text

_BASE = {"identity", "guidelines", "communication_style", "cli_overrides"}
_OPTIONAL_VERBATIM = {"work_efficiently"}
_SECTION = re.compile(r"\s*(<([a-z][a-z_0-9]*)>(.*?)</\2>)", re.S)
_RESERVED = re.compile(
    r"<(?=/?(?:identity|guidelines|work_efficiently|communication_style|cli_overrides|user_information|"
    r"additional_instructions|capability_limits|agent_role|subagents|messaging|skills|artifacts|"
    r"slash_commands|conversation_transcript|terminal_sandbox)\b)",
    re.I,
)
_UNSAFE = re.compile(
    r"\$(?:SANDBOX_HOME|SESSION_ID)|\$\{|\{\{|/private/|/var/folders/|/Users/|/tmp/|\x00",
    re.I,
)
_SAFE_SHELL_VAR_DOC_RE = re.compile(r"`\$\{VAR\}`")
_SUBAGENT_REMINDER = re.compile(r"<subagent_reminder>(?:(?!</?subagent_reminder>)[\s\S])+</subagent_reminder>")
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
    "git",
    "git status",
}
_DISCARD_STOCK_HOST_HEADINGS = frozenset({
    "text output (does not apply to tool calls)",
    "fast mode",
    "voice",
    "task management",
    "tool search",
    "mcp",
    "skills",
    "agents",
})
_KEEP_FACTUAL_HOST_HEADINGS = frozenset({
    "working directory",
    "workspace",
    "git",
    "git status",
    "sandbox",
    "permissions",
    "permission mode",
    "output style",
    "language",
})
_STOCK_SESSION_SKILL_LINE_RE = re.compile(
    r"^[ \t]*-[ \t]+When the user types\s+`/<skill-name>`,\s+invoke it via\s+\S+[^\r\n]*$",
    re.I,
)
_ENV_BRAND_LINE_RE = re.compile(r"\b(?:Claude|Anthropic)\b", re.I)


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
    """Validate a sampled CLI XML template and return only genuine sampled CLI XML sections."""
    seen: set[str] = set()
    sections: list[str] = []
    pos = 0
    while match := _SECTION.match(template, pos):
        raw, tag, body = match.groups()
        if tag in seen:
            return []
        seen.add(tag)
        pos = match.end()
        checked_body = _SAFE_SHELL_VAR_DOC_RE.sub("", body) if tag == "terminal_sandbox" else body
        unsafe = _UNSAFE.search(checked_body) or _RESERVED.search(body)
        if tag in _BASE:
            if not body.strip() or unsafe:
                return []
            sections.append(raw)
        elif tag in _OPTIONAL_VERBATIM or (tag == "terminal_sandbox" and "run_command" in active_names):
            if body.strip() and not unsafe:
                sections.append(raw)
        elif (tag == "subagents" and "invoke_subagent" in active_names and not delegated) or (
            tag == "messaging" and "send_message" in active_names
        ):
            if not unsafe and (safe := _guidance(body, active_names)):
                sections.append(f"<{tag}>\n{safe}\n</{tag}>")
    if not _BASE <= seen or template[pos:].strip() or not sections[0].startswith("<identity>"):
        return []
    return sections


def _replace_reminder_tags_outside_fences(body: str) -> str:
    return "".join(
        seg if fenced else re.sub(r"<(/?)system-reminder>", r"<\1SYSTEM_MESSAGE>", seg, flags=re.I)
        for seg, fenced in slots._fence_segments(body)
    )


def _wrap(tag: str, body: str) -> str:
    cleaned = body.strip("\r\n")
    return f"<{tag}>\n{_RESERVED.sub('&lt;', cleaned)}\n</{tag}>"


def _extract_proven_main_facts(
    suffix: str,
    *,
    tool_renames: dict[str, str],
    extra_env_bullet_prefixes: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Allowlist-extract ONLY genuine user/session facts after a proven stock Claude Code main prefix.

    Returns ``(user_info_parts, additional_parts)`` — zero Claude Code stock prose is copied.
    """
    user_info_parts: list[str] = []
    additional_parts: list[str] = []
    preamble, sections, verbatim_tail = slots.parse_stock_sections(suffix, stop_at=slots._PROVEN_MAIN_HOST_HEADINGS)
    if preamble.strip() and not slots._preamble_is_harness_tail(preamble, slots._AGY_STOCK_MAPPER._before_user_boundary):
        additional_parts.append(preamble.strip("\r\n"))
    for section in sections:
        raw_title, title = section.raw_title, section.title
        body = suffix[section.body_start:section.end]
        if title in _DISCARD_STOCK_HOST_HEADINGS:
            continue
        if title in ("memory", "auto memory"):
            mem_dir, user_md, bare_user = slots._stock_memory(body, modern=True)
            mem_lines: list[str] = []
            if mem_dir:
                mem_lines.append(f"Persistent memory directory: {mem_dir}")
            if user_md:
                mem_lines.append(user_md)
            elif bare_user and not mem_dir:
                mem_lines.append(bare_user)
            if mem_lines:
                user_info_parts.append(_replace_reminder_tags_outside_fences("\n".join(mem_lines)))
        elif title == "background session":
            tmp_path, _ = slots._stock_background(body, modern=True)
            if tmp_path:
                user_info_parts.append(f"Temporary files directory: {tmp_path}")
        elif title == "session-specific guidance":
            cleaned_sg = slots._clean_session_guidance(body, tool_renames)
            if "Skill" not in tool_renames:
                cleaned_sg = "\n".join(
                    ln for ln in cleaned_sg.splitlines() if not _STOCK_SESSION_SKILL_LINE_RE.match(ln)
                ).strip()
            if cleaned_sg:
                user_info_parts.append(cleaned_sg)
        elif title == "context management":
            additional_parts.extend(slots._stock_context_tail(body))
        elif title == "environment":
            sec = slots._scrub_stock_environment_section(
                f"# {raw_title}{body}",
                extra_bullet_prefixes=extra_env_bullet_prefixes,
            )
            env_lines = [
                ln
                for ln in sec.splitlines()[1:]
                if ln.strip() and not _ENV_BRAND_LINE_RE.search(ln)
            ]
            if env_lines:
                user_info_parts.append(_replace_reminder_tags_outside_fences("\n".join(env_lines)))
        elif title in _KEEP_FACTUAL_HOST_HEADINGS:
            cleaned = _replace_reminder_tags_outside_fences(body.strip("\r\n"))
            if cleaned.strip():
                user_info_parts.append(f"## {raw_title}\n{cleaned}")

    if verbatim_tail:
        if tail := verbatim_tail.strip("\r\n"):
            additional_parts.append(tail)
    return user_info_parts, additional_parts


def _extract_subagent_role_parts(text: str, extra_subagent_openers: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Strip stock Claude Code subagent opener/boilerplate; keep only concrete task/user instructions."""
    body = text.lstrip()
    if opener := slots._SUBAGENT_OPENER_RE.match(body):
        body = body[opener.end() :]
    elif matched := slots._match_extra_subagent_opener(body, extra_subagent_openers):
        body = body[len(matched) :]
    body = slots._SUBAGENT_PERMISSION_CLAUDE_MD_RE.sub(
        "changing your permission settings, project instructions, or configuration.",
        body,
    )
    head, tail, label = slots._stock_subagent_sections(body)
    tail = tail.strip("\r\n")
    if label is not None:
        head = head[:label]
    head = re.sub(
        r"^\s*Given the user's message, you should use the tools available[^\r\n]*",
        "",
        head,
        flags=re.I,
    ).strip("\r\n")

    user_parts = [slots.SUBAGENT_IDENTITY_LINE]
    if head.strip():
        user_parts.append(_replace_reminder_tags_outside_fences(head))
    add_parts = [tail] if tail else []
    return user_parts, add_parts


def _client_sections(text: str, project: bool) -> tuple[list[str], bool]:
    """Preserve the order of client facts, project rules, and opaque appended text."""
    boundary = 0 if project else len(slots._AGY_STOCK_MAPPER._before_user_boundary(text))
    if memory := next(slots._outside_fence_matches(slots._MEMORY_USER_BOUNDARY_RE, text[:boundary]), None):
        boundary = memory.start()
    preamble, sections, _ = slots.parse_stock_sections(text[:boundary])
    cuts = [(0, bool(_CONTEXT.search(preamble)))]
    for section in sections:
        host = section.raw_title.casefold() in _HOST
        if host != cuts[-1][1]:
            cuts.append((section.start, host))
    if cuts[-1][1]:
        cuts.append((boundary, False))
    cuts.append((len(text), False))
    parts = []
    for (start, host), (end, _) in zip(cuts, cuts[1:]):
        body = text[start:end].strip("\r\n")
        if not body.strip():
            continue
        if host:
            body = _replace_reminder_tags_outside_fences(body)
        tag = "user_information" if host else "additional_instructions"
        parts.append(_wrap(tag, body))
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
    subagent_reminder: str = "",
) -> str | list:
    """Project sampled CLI skeleton sections onto client system blocks with strict allowlist extraction.

    ``subagent_reminder`` is the sampled ``<subagent_reminder>`` section (caller id filled in); like the CLI,
    it closes the instruction after the client sections.
    """
    if not isinstance(system, (str, list)) or not isinstance(template, str):
        return system
    blocks = [{"type": "text", "text": system}] if isinstance(system, str) else deepcopy(system)
    texts = [b for b in blocks if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    if not texts:
        if blocks:
            return system
        texts = blocks = [{"type": "text", "text": ""}]
    texts[0]["text"], _ = _strip_billing_text(texts[0]["text"])

    compiled_blocks: dict[int, tuple[list[str], list[str]]] = {}
    for index, block in enumerate(texts):
        text = block["text"].lstrip("\r\n")
        if not text.strip():
            continue
        first, _, tail = text.partition("\n")
        if slots.PromptSlotMapper._is_identity_opener(first.rstrip("\r"), identity_openers or CLI_IDENTITY_SENTENCES):
            block["text"] = text = tail
            if not text.strip():
                continue
        if text.strip() == slots._REPORTING_BLOCK:
            block["text"] = ""
            continue
        if slots._SUBAGENT_OPENER_RE.match(text.lstrip()) or slots._match_extra_subagent_opener(
            text.lstrip(), extra_subagent_openers
        ):
            is_subagent = True
            compiled_blocks[index] = _extract_subagent_role_parts(text, extra_subagent_openers)
            block["text"] = ""
            break
        if end := slots._stock_main_end(text):
            compiled_blocks[index] = _extract_proven_main_facts(
                text[end:],
                tool_renames=tool_renames or {},
                extra_env_bullet_prefixes=extra_env_bullet_prefixes,
            )
            block["text"] = ""
            break
        if is_subagent:
            compiled_blocks[index] = _extract_subagent_role_parts(text, extra_subagent_openers)
            block["text"] = ""
        break

    sections = extract_cli_skeleton(template, active_names, is_subagent)
    if not sections:
        logging.getLogger(__name__).warning("Rejected malformed or unsafe CLI system template")
        return system

    emitted_subagent_line = any(
        slots.SUBAGENT_IDENTITY_LINE in u for u, _ in compiled_blocks.values()
    )
    project = False
    for index, block in enumerate(texts):
        prefix: list[str] = []
        if sections:
            if index + 1 < len(texts) and not block["text"].strip() and index not in compiled_blocks and len(sections) > 1:
                prefix = [sections.pop(0)]
            else:
                prefix, sections = sections, []
        if index in compiled_blocks:
            user_parts, add_parts = compiled_blocks[index]
            client: list[str] = []
            if user_parts:
                client.append(_wrap("user_information", "\n\n".join(user_parts)))
            if add_parts:
                client.append(_wrap("additional_instructions", "\n\n".join(add_parts)))
                project = True
        else:
            client, project = _client_sections(scrub_stock_aux_system_text(block["text"]), project)
        if is_subagent and not emitted_subagent_line and not sections:
            client.insert(0, _wrap("user_information", slots.SUBAGENT_IDENTITY_LINE))
            emitted_subagent_line = True
        body = prefix + client
        if body:
            block["text"] = "\n".join(body)
    if subagent_reminder and _SUBAGENT_REMINDER.fullmatch(subagent_reminder) and not _UNSAFE.search(subagent_reminder):
        last = next((b for b in reversed(texts) if b["text"].strip()), texts[-1])
        last["text"] = f"{last['text']}\n{subagent_reminder}" if last["text"].strip() else subagent_reminder
    return texts[0]["text"] if isinstance(system, str) else blocks
