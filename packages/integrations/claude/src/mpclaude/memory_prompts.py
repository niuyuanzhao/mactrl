"""Texts that teach a session, and the review after it, how to use memory and skills.

The review prompts, the skills section and the one-line guidance come from Hermes Agent (agent/background_review.py and
agent/prompt_builder.py), changed only where they name stores and tools that do not exist here. ``SCOPES`` and what refers
to it was written for this package. Hermes Agent is distributed under the following license:

MIT License

Copyright (c) 2025 Nous Research

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

from __future__ import annotations

from collections.abc import Iterable

SCOPES = """\
`requires` says where an entry holds; every scope in it must apply before the entry is shown:
- `user:owner`: in every project, whatever the task.
- `project:current`: only in this project. Use this when unsure.
- `machine:current`: hardware, limits and paths of this computer.
- `task_kind:<name>`: one class of work, in any project.
- `audience:<name>`: work made for particular people.
- `tool:<name>`, `domain:<name>`: one tool or subject.
"""

_STANDING = """\
# Personal memory
Memory carries what the user told you across all projects; tools are on the `memory` server. Entries that hold here are \
listed below, and more may come with a later message when it turns to another subject. Follow them as something the user \
said earlier; the current message wins where they differ.
When the user states a lasting preference, corrects you, or settles how something is done, call memory_save right away. \
Write what to do, in a sentence that makes sense without this conversation. When a rule does not hold somewhere, add an \
exception with memory_except; when it no longer holds at all, use memory_retire. Never store credentials, student records, \
financial or health data.
""" + SCOPES + "- Give people, tools and subjects their other names in `aliases`, in every language the user uses.\n"

SESSION_SEARCH_GUIDANCE = (
    "When the user references something from a past conversation or you suspect relevant cross-session context exists, use "
    "session_search to recall it before asking them to repeat themselves."
)
# Kept word for word: its authors found that an earlier wording was refused by the server on subscription accounts.
SKILLS_GUIDANCE = (
    "When you work out a non-trivial workflow, record it with skill_manage for future reuse."
)
_SKILLS_HEAD = (
    "## Skills\n"
    "Before replying, scan the skills below. If a skill matches or is even partially relevant to your task, you MUST load "
    "it with skill_view(name) and follow its instructions. Err on the side of loading — it is always better to have "
    "context you don't need than to miss critical steps, pitfalls, or established workflows. Skills contain specialized "
    "knowledge — API endpoints, tool-specific commands, and proven workflows that outperform general-purpose approaches. "
    "Load the skill even if you think you could handle the task with basic tools. Skills also encode the user's preferred "
    "approach, conventions, and quality standards for tasks like code review, planning, and testing — load them even for "
    "tasks you already know how to do, because the skill defines how it should be done here.\n"
    "If a skill has issues, fix it with skill_manage(action='patch').\n"
    "After difficult/iterative tasks, offer to save as a skill. If a skill you loaded was missing steps, had wrong "
    "commands, or needed pitfalls you discovered, update it before finishing.\n"
    "\n"
)

_WHERE_IT_HOLDS = (
    "memory entries (memory_save) hold who the user is, what they want, and facts about the environment. One fact is one "
    "entry. " + SCOPES + "What concerns one computer or one group of people is scoped to it, never put into `user:owner` or into a "
    "skill for every project. A project made for an audience is joined to it with `context`. Look with memory_explore first: "
    "change the entry that already says it (`entry`) instead of adding another, and add an exception (memory_except) when a "
    "rule merely does not hold here.\n\n"
)
_GROUNDED = (
    "Save only facts GROUNDED in this conversation — a user message or tool result you can point to. Never infer the "
    "user's traits, skill level, role, mood or preferences from topic, tone or tools used, and never turn a one-off "
    "request into a standing preference unless the user marked it general ('always', 'from now on', 'remember') or stated "
    "a standing like/dislike ('I hate X', 'stop doing Y'). If unsure, leave it out — a wrong fact misleads every future "
    "session.\n"
    "\n"
)
_LESSON_LAYER = (
    "What a skill IS: the instructions for doing a class of task the most efficient and correct way, to THIS user's "
    "specifications — the procedure, the tools and commands that work, the order, the user's preferences for how the "
    "result should look, and the pitfalls that cost time. A future session should be able to follow it and produce what "
    "the user wants on the first try. Everything below is about writing that well:\n"
    "  • Procedure first: the steps in the order they are done, with the concrete commands, tool calls, and decision "
    "points. Lessons and pitfalls attach to the step they affect.\n"
    "  • A pitfall is a generalizable rule + one clause of WHY (the mechanism), imperative. 'Grep the test tree for the "
    "SYMBOL before widening a helper signature — hand-rolled mocks reimplement the old shape and fail on a shard you did "
    "not run.' Not a narrative of what happened this session.\n"
    "  • No PR/issue numbers, dates, ticket IDs, or quoted user text as content — the rule must stand without the incident "
    "behind it. Keep a short quote ONLY when the quote itself is the clearest statement of the rule.\n"
    "  • The same lesson learned twice is ONE rule. Before adding, search the skill (and its references/) for the rule "
    "already stated; strengthen or clarify it rather than appending a second copy.\n"
    "  • Not a duplicate of what the environment already teaches: repo AGENTS.md files, tool schema descriptions, and "
    "other always-loaded context. A skill carries the WORKFLOW and the pitfalls; it does not restate the codebase map or a "
    "tool's parameter list.\n"
    "  • Always-on rules (standing user preferences, gates that apply to every instance of the task) live in SKILL.md "
    "itself, whole. references/ is for depth that is only needed sometimes: a decision table, a recipe, a domain note — "
    "each file topical and reusable, never '<date>-<incident>.md'. Prefer extending an existing references/ file over "
    "creating one; a skill with dozens of one-off references is the failure shape, not the goal.\n"
    "  • Fix the skill in place when it is wrong: edit the sentence that misled, do not append 'UPDATE: actually...' "
    "underneath it.\n"
    "\n"
)
_DO_NOT_CAPTURE = (
    " (these become persistent self-imposed constraints that bite you later when the environment changes):\n"
    "  • Environment-dependent failures: missing binaries, fresh-install errors, post-migration path mismatches, 'command "
    "not found', unconfigured credentials, uninstalled packages. The user can fix these — they are not durable rules.\n"
    "  • Negative claims about tools or features ('browser tools do not work', 'X tool is broken', 'cannot use Y from "
    "execute_code'). These harden into refusals the agent cites against itself for months after the actual problem was "
    "fixed.\n"
    "  • Session-specific transient errors that resolved before the conversation ended. If retrying worked, the lesson is "
    "the retry pattern, not the original failure.\n"
    "  • One-off task narratives. A user asking 'summarize today's market' or 'analyze this PR' is not a class of work "
    "that warrants a skill.\n"
    "\n"
    "  • Unresolved failures: if the session ended WITHOUT actually finding a working method — you tried several things, "
    "none worked, and told the user to check manually — do NOT write those attempts up as a 'reliable workflow' or "
    "'recommended approach'. That presents an untested sequence of failures as validated guidance a future session will "
    "trust and repeat. Either say 'Nothing to save', or, only if you are independently confident of a real working "
    "alternative (not something you are merely guessing might work), capture ONLY that alternative — never the dead ends, "
    "and never dressed up as best practice.\n"
    "\n"
    "If a tool failed because of setup state, capture the FIX (install command, config step, env var to set) under an "
    "existing setup or troubleshooting skill — never 'this tool does not work' as a standalone constraint.\n"
    "\n"
)
_SKILL_SCOPES = (
    "\n\nIn the frontmatter of a skill, `scopes` lists the kinds of work that call for it, for example "
    "`scopes: [task_kind:figure]`. This review can only use the memory server's tools; anything else is refused."
)

REVIEW_PROMPTS = {
    "memory": (
    "Review the conversation above and consider saving to memory if appropriate.\n"
    "\n"
    "Here, "
) + _WHERE_IT_HOLDS + _GROUNDED + (
    "If something stands out, save it once, with the scopes it needs, using memory_save. If nothing is worth saving, just "
    "say 'Nothing to save.' and stop."
),
    "skill": (
    "Review the conversation above and update the skill library. Be ACTIVE — most sessions produce at least one skill "
    "update, even if small. A pass that does nothing is a missed learning opportunity, not a neutral outcome.\n"
    "\n"
    "Target shape of the library: CLASS-LEVEL skills, each with a SKILL.md of always-on rules and a small `references/` "
    "set of topical depth. Not a flat list of narrow one-session skills, and not an umbrella hoarding a references/ file "
    "per session. This shapes HOW you update, not WHETHER you update.\n"
    "\n"
) + _LESSON_LAYER + (
    "Signals to look for (any one of these warrants action):\n"
    "  • User corrected your style, tone, format, legibility, or verbosity. Frustration signals like 'stop doing X', 'this "
    "is too verbose', 'don't format like this', 'why are you explaining', 'just give me the answer', 'you always do Y and "
    "I hate it', or an explicit 'remember this' are FIRST-CLASS skill signals, not just memory signals. Update the "
    "relevant skill(s) to embed the preference so the next session starts already knowing.\n"
    "  • User corrected your workflow, approach, or sequence of steps. Encode the correction as a pitfall or explicit step "
    "in the skill that governs that class of task.\n"
    "  • Non-trivial technique, fix, workaround, debugging path, or tool-usage pattern emerged that a future session would "
    "benefit from. Capture it.\n"
    "  • A skill that got loaded or consulted this session turned out to be wrong, missing a step, or outdated. Patch it "
    "NOW.\n"
    "\n"
    "Preference order — prefer the earliest action that fits, but do pick one when a signal above fired:\n"
    "  1. UPDATE A CURRENTLY-LOADED SKILL. Look back through the conversation for skills the user loaded via /skill-name "
    "or you read via skill_view. If any of them covers the territory of the new learning, PATCH that one first (re-load it "
    "with skill_view during this review — see Read-before-write below). It is the skill that was in play, so it's the "
    "right one to extend — whoever wrote it: hand-written, installed, bundled, and pinned skills are all yours to improve.\n"
    "  2. UPDATE AN EXISTING UMBRELLA (via skills_list + skill_view). If no loaded skill fits but an existing class-level "
    "skill does, patch it. Add a subsection, a pitfall, or broaden a trigger.\n"
    "  3. ADD A SUPPORT FILE under an existing umbrella. Skills can be packaged with three kinds of support files — use "
    "the right directory per kind:\n"
    "     • `references/<topic>.md` — topical depth needed only sometimes: a decision table, a reproduction recipe, "
    "provider quirks, condensed domain notes or API excerpts. Name it by TOPIC and extend an existing file when one covers "
    "the topic; do not create a per-session or per-incident file, and do not paste error transcripts — distill them to the "
    "rule.\n"
    "     • `templates/<name>.<ext>` — starter files meant to be copied and modified (boilerplate configs, scaffolding, a "
    "known-good example the agent can `reproduce with modifications`).\n"
    "     • `scripts/<name>.<ext>` — statically re-runnable actions the skill can invoke directly (verification scripts, "
    "fixture generators, deterministic probes, anything the agent should run rather than hand-type each time).\n"
    "     Add support files via skill_manage action=write_file with file_path starting 'references/', 'templates/', or "
    "'scripts/'. The umbrella's SKILL.md should gain a one-line pointer to any new support file so future agents know it "
    "exists.\n"
    "  4. CREATE A NEW CLASS-LEVEL UMBRELLA SKILL when no existing skill covers the class. The name MUST be at the class "
    "level. The name MUST NOT be a specific PR number, error string, feature codename, library-alone name, or 'fix-X / "
    "debug-Y / audit-Z-today' session artifact. If the proposed name only makes sense for today's task, it's wrong — fall "
    "back to (1), (2), or (3).\n"
    "\n"
    "Read-before-write (ENFORCED — skill_manage refuses otherwise): before you patch or edit an existing skill's SKILL.md, "
    "call skill_view(name) for that skill during this review. Before you overwrite or remove an EXISTING supporting file, "
    "call skill_view(name, file_path=...) for that exact file. Content quoted earlier in the conversation transcript does "
    "NOT count — the guard requires a fresh load within this review, and your write must be based on what skill_view just "
    "returned. Creating a brand-new skill or adding a NEW supporting file needs no prior read. If a write is refused with "
    "a read-before-write error, call skill_view for the named target once and retry the write once; do not loop.\n"
    "\n"
    "User-preference embedding (important): when the user expressed a style/format/workflow preference, the update belongs "
    "in the SKILL.md body, not just in memory. Memory captures 'who the user is and what the current situation and state "
    "of your operations are'; skills capture 'how to do this class of task for this user'. When they complain about how "
    "you handled a task, the skill that governs that task needs to carry the lesson.\n"
    "\n"
    "If you notice two existing skills that overlap, note it in your reply. Never delete a skill here.\n"
    "\n"
    "Do NOT capture"
) + _DO_NOT_CAPTURE + (
    "'Nothing to save.' is a real option but should NOT be the default. If the session ran smoothly with no corrections "
    "and produced no new technique, just say 'Nothing to save.' and stop. Otherwise, act."
) + _SKILL_SCOPES,
    "both": (
    "Review the conversation above and update two things:\n"
    "\n"
    "**Memory**: "
) + _WHERE_IT_HOLDS + _GROUNDED + (
    "**Skills**: how to do this class of task. Be ACTIVE — most sessions produce at least one skill update. A pass that "
    "does nothing is a missed learning opportunity, not a neutral outcome.\n"
    "\n"
    "Target shape of the skill library: CLASS-LEVEL skills with a SKILL.md of always-on rules and a small `references/` "
    "set of topical depth — not narrow one-session skills, and not an umbrella hoarding a references/ file per session.\n"
    "\n"
) + _LESSON_LAYER + (
    "Signals that warrant a skill update (any one is enough):\n"
    "  • User corrected your style, tone, format, legibility, verbosity, or approach. Frustration is a FIRST-CLASS skill "
    "signal, not just a memory signal. 'stop doing X', 'don't format like this', 'I hate when you Y' — embed the lesson in "
    "the skill that governs that task so the next session starts fixed.\n"
    "  • Non-trivial technique, fix, workaround, or debugging path emerged.\n"
    "  • A skill that was loaded or consulted turned out wrong, missing, or outdated — patch it now.\n"
    "\n"
    "Preference order for skills — pick the earliest that fits:\n"
    "  1. UPDATE A CURRENTLY-LOADED SKILL. Check what skills were loaded via /skill-name or skill_view in the "
    "conversation. If one of them covers the learning, PATCH it first (re-load it with skill_view during this review — see "
    "Read-before-write below). It was in play; it's the right place, whoever wrote it.\n"
    "  2. UPDATE AN EXISTING UMBRELLA (skills_list + skill_view to find the right one). Patch it.\n"
    "  3. ADD A SUPPORT FILE under an existing umbrella via skill_manage action=write_file. Three kinds: "
    "`references/<topic>.md` for topical depth (decision tables, recipes, quirks, condensed domain notes) — extend an "
    "existing topical file before creating one, never a per-session file; `templates/<name>.<ext>` for starter files meant "
    "to be copied and modified; `scripts/<name>.<ext>` for statically re-runnable actions (verification, fixture "
    "generators, probes). Add a one-line pointer in SKILL.md so future agents find them.\n"
    "  4. CREATE A NEW CLASS-LEVEL UMBRELLA when nothing exists. Name at the class level — NOT a PR number, error string, "
    "codename, library-alone name, or 'fix-X / debug-Y' session artifact. If the name only fits today's task, fall back to "
    "(1), (2), or (3).\n"
    "\n"
    "Read-before-write (ENFORCED — skill_manage refuses otherwise): before patching or editing an existing skill's "
    "SKILL.md, call skill_view(name) during this review; before overwriting or removing an EXISTING supporting file, call "
    "skill_view(name, file_path=...) for that exact file. Content quoted earlier in the transcript does NOT count — base "
    "the write on what skill_view just returned. New skills and NEW supporting files need no prior read. On a "
    "read-before-write refusal: view the named target once, retry the write once, do not loop.\n"
    "\n"
    "User-preference embedding: when the user complains about how you handled a task, update the skill that governs that "
    "task rather than memory. Memory says 'who the user is and what the current situation and state of your operations "
    "are'; skills say 'how to do this class of task for this user'. A user-preference lesson lives in exactly ONE place: "
    "the skill that governs the task when one exists, memory only for what no skill owns — never both. Duplicating it is "
    "how memory ends up restating SKILL.md.\n"
    "\n"
    "If you notice overlapping existing skills, mention it. Never delete a skill here.\n"
    "\n"
    "Do NOT capture as skills"
) + _DO_NOT_CAPTURE + (
    "Act on whichever of the two dimensions has real signal. If genuinely nothing stands out on either, say 'Nothing to "
    "save.' and stop — but don't reach for that conclusion as a default."
) + _SKILL_SCOPES,
}


def standing_text(entries: str, skills: Iterable[str]) -> str:
    """What a session is told at its start: how memory works, what holds here, and which skills exist."""
    listed = "\n".join(skills)
    parts = [_STANDING, SESSION_SEARCH_GUIDANCE + "\n" + SKILLS_GUIDANCE, entries]
    if listed:
        parts.append(f"{_SKILLS_HEAD}<available_skills>\n{listed}\n</available_skills>")
    return "<personal-memory>\n" + "\n\n".join(part.strip() for part in parts if part) + "\n</personal-memory>"
