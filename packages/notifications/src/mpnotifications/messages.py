"""Localized notification copy: English defaults plus packaged locale catalogs."""

from __future__ import annotations

from importlib import resources
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

LOCALES = ("en", "zh-Hans")


class NotificationMessages(BaseModel):
    """Every user-visible push string and the summary prompt; one field per message key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_title: str = "Workspace"
    test_body: str = "This is a test notification."
    fallback_body: str = "A task needs your attention."
    default_name: str = "Claude"
    state_waiting_approval: str = "Waiting for approval"
    state_waiting_answer: str = "Waiting for answer"
    state_done: str = "Done"
    state_waiting_reply: str = "Waiting for reply"
    state_compacted: str = "Compaction finished"
    role_user: str = "You"
    role_assistant: str = "Assistant"
    tool_call: str = "[called {name} {arg}]"
    summary_row_prefix: str = r"^(?:line\s*)?[12]\s*[.:)]\s*"
    stuck_block: str = "\n[It is stopped at this step waiting for you]\nTool: {tool}\nArguments: {arg}\n"
    summary_prompt: str = (
        "You are writing the body of a phone notification. I am away from the computer and cannot see the "
        "terminal; I only see the two lines you write.\n\n"
        "[Recent conversation] (`[called X]` means a tool was executed)\n"
        "--------\n{context}\n--------\n{stuck}"
        "\nWrite two lines and nothing else:\n"
        "Line 1: a status word, one of: {states}\n"
        "Line 2: one sentence of 8-20 words saying what this step is trying to achieve right now\n\n"
        "Hard requirements for line 2:\n"
        "- Mention concrete nouns from the context: file names, directories, host names, package names, numbers\n"
        "- No filler such as: run a script / do some processing / related configuration / further changes\n"
        "- Do not repeat the tool name or the raw command; the notification shows it on its own line\n"
        "- No trailing period and no quotes\n"
        "- Never write that no action is needed: the notification exists because it needs me\n\n"
        "Example:\nWaiting for approval\nStart train.py training in the background on gpu-box\n"
    )
    dismissive_phrases: tuple[str, ...] = Field(
        default=("no action needed", "no action required", "nothing to do", "no need to respond"),
    )


def load_notification_messages(locale: str, overrides: Mapping[str, Any] | None = None) -> NotificationMessages:
    """Return the packaged catalog for ``locale`` with optional per-key overrides applied."""
    if locale not in LOCALES:
        raise ValueError(f"Unsupported notification locale {locale!r}; expected one of {', '.join(LOCALES)}.")
    data: dict[str, Any] = {}
    if locale != "en":
        catalog = resources.files("mpnotifications").joinpath("locales", f"{locale}.json")
        data = NotificationMessages.model_validate_json(catalog.read_bytes()).model_dump(exclude_unset=True)
    return NotificationMessages.model_validate({**data, **dict(overrides or {})})
