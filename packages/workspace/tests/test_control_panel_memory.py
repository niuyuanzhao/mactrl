"""The memory page's routes: what is passed on, and how refusals read."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from mpworkspace.control_panel.memory import CHANGES, MemoryPanel


class Refused(ValueError):
    def __init__(self, code, **fields):
        super().__init__("for the model")
        self.code, self.fields = code, fields


def run(call, operation="save", payload=None):
    panel = MemoryPanel(None, call=call)
    return asyncio.run(panel.change(operation)(payload or {}))


def raising(error):
    def call(operation, _given):
        if operation == "overview":
            return {"ready": True, "fresh": True}
        raise error
    return call


def test_without_the_claude_integration_the_page_is_empty():
    for entrypoint in (None, "no_such_package.module:call", "mpworkspace.control_panel.memory:missing"):
        reply = asyncio.run(MemoryPanel(entrypoint).overview())
        assert (reply.status, reply.body) == (200, {"ready": False})


def test_operations_reach_the_store_with_what_was_sent():
    seen = []
    panel = MemoryPanel(None, call=lambda *given: seen.append(given) or {"ready": True})
    asyncio.run(panel.item({"id": ["mem:1"], "file": ["a"]}))
    assert {"restore", "purge"} <= set(CHANGES)
    for name in CHANGES:
        assert asyncio.run(panel.change(name)({"x": 1})).status == 200
    assert seen == [("item", {"id": "mem:1", "file": "a"}), *((name, {"x": 1}) for name in CHANGES)]
    assert asyncio.run(panel.item({})).status == 400


@pytest.mark.parametrize("error, status, words", [
    (Refused("private", kind="a credential"), 400, "密钥或密码"), (Refused("private", kind="a student record"), 400, "学生信息"),
    (Refused("private", kind="financial data"), 400, "银行"), (Refused("private", kind="health information"), 400, "健康"),
    (Refused("too_long", field="summary", size=700, limit=600), 400, "700"), (Refused("bad_scope", scope="x"), 400, "x"),
    (Refused("skill_exists", name="plots"), 400, "plots"), (ValueError("plain"), 400, "plain"),
    (OSError("disk"), 503, "disk"), (sqlite3.OperationalError("locked"), 503, "locked"), (RuntimeError("copy"), 503, "copy")])
def test_refusals_are_told_in_the_pages_language(error, status, words):
    reply = run(raising(error))
    assert reply.status == status and words in reply.body["detail"] and "for the model" not in reply.body["detail"]


def test_every_code_of_the_store_has_a_text():
    import re
    from pathlib import Path

    import mpclaude

    source = "".join(path.read_text() for path in Path(mpclaude.__file__).parent.glob("memory_*.py"))
    codes = set(re.findall(r'(?:MemoryRefused\(|super\(\).__init__\()"(\w+)"', source))
    assert {"private", "changed", "undo_none", "skill_format"} <= codes
    fields = {"field": "f", "size": 1, "limit": 1, "scope": "s", "name": "n", "file": "f", "kind": "a credential"}
    for code in codes - {"changed"}:
        assert "for the model" not in run(raising(Refused(code, **fields))).body["detail"], code


def test_an_outdated_edit_answers_with_the_present_state():
    reply = run(raising(Refused("changed")))
    assert reply.status == 409 and reply.body["state"] == {"ready": True, "fresh": True}


@pytest.mark.parametrize("operation", ["restore", "purge", "undo"])
def test_a_stale_manual_action_answers_with_current_state(operation):
    reply = run(raising(Refused("changed")), operation)
    assert reply.status == 409 and reply.body["state"]["fresh"]


def test_restore_conflict_names_the_existing_skill():
    reply = run(raising(Refused("skill_restore_conflict", name="plots")), "restore")
    assert reply.status == 409 and "已" in reply.body["detail"] and "plots" in reply.body["detail"]
