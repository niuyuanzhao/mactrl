"""Fixture-based parity checks for the vendored Claude Code AST extractor."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import pytest

from mpgateway.commands import run_sync
from mpgateway.features import claude
from mpgateway_offload import claude_code_requests as C

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for the AST extractor")

PROMPT = ("FIXTURE: the user stepped away and is coming back. Recap in under 40 words, "
          "1-2 plain sentences, no markdown, and nothing else at all whatsoever.")
SUMMARY_HEAD = ("most recent action in 3-5 words using present tense (-ing). "
                "Name the file or function, not the branch.")
SUMMARY_TAIL = ('Good: "Reading worker.ts"\nGood: "Fixing null check in validate.ts"\n'
                'Good: "Running module tests"\n\nBad (past tense): "Analyzed the branch diff"\n'
                'Bad (too vague): "Investigating the issue"')


def _filler(n):
    """Prose long enough for the rule's floor, with plenty of spaces."""
    return ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do " * 60)[:n]


def _summary_template(head=SUMMARY_HEAD):
    return (
        b'function Sa(e,o=!1){let s=e?`\\nPrevious: ${e} - say something NEW.\\n`:"";'
        b'return`Describe ${o?"the agent\'s":"your"} ' + head.encode()
        + b'${o?"":" Do not use tools."}\\n${s}\\n' + SUMMARY_TAIL.encode() + b'`}'
        b'async function Kd({messages:e,previousSummary:o,baseParams:s}){'
        b'return GP({promptMessages:[Ce({content:Sa(o)})],cacheSafeParams:{...s,forkContextMessages:e},'
        b'querySource:"agent_summary",forkLabel:"agent_summary",maxTurns:1});}'
    )


def module_source(prompt=PROMPT, *, away=True, broken=False):
    """A blob carrying every anchor in the real RULES, so the real rule set runs.

    away=False drops recap's anchor from the build altogether (the feature is gone);
    broken=True keeps the anchor but not the constant beside it (the rule no longer fits).
    """
    # A valid ES module: the rules read declarations and references, so each
    # feature's constant is referenced by the statement carrying its anchor, and
    # nothing ties one feature's statement to another's.
    parts = [_summary_template()]
    for name, rule in C.RULES.items():
        if rule["rule"] != "module_string_constant":
            continue
        if name == "recap":
            if not away:
                continue
            text = prompt
        else:
            text = f"FIXTURE {name}: " + _filler(rule["min_chars"] + 40)
        const = b"S_" + name.encode()
        if not (name == "recap" and broken):
            parts.append(b"var " + const + b'="' + text.encode() + b'";')
        if rule["anchor"].startswith("case"):
            # The memory-kind switch and the header are siblings under one caller.
            parts.append(b"function zr(e){switch(e.kind){" + rule["anchor"].encode() + b"}}"
                         b"function Ge(e){return Oke(zr(e))}"
                         b"function Oke(e){return`${" + const + b"}\n\n${e}`}")
        else:
            parts.append(b"tw({promptMessages:[Ce({content:" + const + b"})],"
                         + rule["anchor"].encode() + b",maxTurns:1});")
    # Native auto-mode builds a policy template with dynamic rule slots.
    policy = ("FIXTURE classifier policy: "
              + "synthetic long security policy template " * 800)
    parts.append(b'function nativePolicy(){return`' + policy.encode() + b'${rules}`} '
                 b'function classify(model,split,prelude,input){let s=nativePolicy(),'
                 b'seq=[{type:"text",text:"<transcript>\\n"},...input,'
                 b'{type:"text",text:"</transcript>\\n"}],build=(instruction)=>{'
                 b'let tail=instruction?[{type:"text",text:instruction}]:[];'
                 b'if(!split)return[...prelude,{role:"user",content:[...seq,...tail]}];'
                 b'return[...prelude,...seq.map(block=>({role:"user",content:[block]})),'
                 b'...tail.length>0?[{role:"user",content:tail}]:[]]};'
                 b'let messages=build("fixture instruction");'
                 b'return call({model,system:s,messages,querySource:"auto_mode"})}')
    # Shaped as 2.1.280 ships it: the body comes from a local helper.
    parts.append(b'function N(e,t=!1){let n=!t&&cue()?`\nsend a ${N0}.`:"";'
                 b'return`\n<event>${Wt(e)}</event>${n}`}function eU(e,t,n,o){Qi({value:'
                 b'ki({summary:`Monitor event: "${Wt(e)}"`,body:N(t,o?.isHousekeeping)}),'
                 b'mode:"task-notification"})}')
    # The wrapper-pair rule reads the builder and then the two tag constants, so the
    # fixture has to carry all three the way the real bundle does.
    parts.append(b'var EH="<system-reminder>",GEe="</system-reminder>";'
                 b'function Ua(e){return`${EH}\n${e}\n${GEe}`}')
    # The client's system-prompt prefix selector: one of its opener sentences per mode.
    parts.append(b'var Pa="FIXTURE prefix interactive opener sentence.",'
                 b'Pb="FIXTURE prefix sdk opener sentence with append.",'
                 b'Pc="FIXTURE prefix sdk agent opener sentence.";'
                 b'function Sel(e){if(e?.recorded!==void 0)return e.recorded;'
                 b'if(e?.isNonInteractive){if(e.hasAppendSystemPrompt)return Pb;return Pc}return Pa}')
    # Built-in subagent definitions (subagent_prompts + runtime_listings.agent_guides).
    parts.append(
        b'function gpPrompt(){return`${"FIXTURE You are an agent for Claude Code, official CLI. Do tasks."} More detail.`}'
        b'function expPrompt(){return`FIXTURE You are a file search specialist for Claude Code. Explore ${x}.`}'
        b'function workPrompt(){return`FIXTURE You are a worker agent executing tasks.`}'
        b'var gka="claude-code-guide";'
        b'var ag1={agentType:"general-purpose",whenToUse:"General-purpose agent.",source:"built-in",getSystemPrompt:gpPrompt};'
        b'var ag2={agentType:"Explore",whenToUse:"Read-only search agent.",source:"built-in",getSystemPrompt:()=>expPrompt()};'
        b'var ag3={agentType:"worker",whenToUse:"Worker agent.",source:"built-in",getSystemPrompt:()=>workPrompt()};'
        b'var ag4={agentType:"bg",whenToUse:"Bg.",source:"built-in",appendSystemPrompt:!0,getSystemPrompt:()=>"FIXTURE Background Claude Code job."};'
        b'var ag5={agentType:gka,get whenToUse(){return`FIXTURE guide for Claude Code and Anthropic API.${dyn}`},source:"built-in",getSystemPrompt:()=>"FIXTURE You are the Claude guide agent. Help users."};'
        b'var ag6={agentType:"statusline-setup",whenToUse:"FIXTURE configure Claude Code status line.",source:"built-in",getSystemPrompt:()=>"FIXTURE You are a status line setup agent for Claude Code. Configure."};'
    )
    # # Environment product-marketing bullet builder (environment_bullets).
    parts.append(
        b'var Rot="# Environment";'
        b'function envModels(e){return`FIXTURE The most recent Claude models are the Claude 5 family. Model IDs - ${e}`}'
        b'function envBuild(e,o){let s=[envModels(e),'
        b'"FIXTURE Claude Code is available as a CLI, desktop app, and IDE extension.",'
        b'o?null:`FIXTURE Fast mode for Claude Code switches the session to ${x}.`].filter((g)=>g!==null);'
        b'return[Rot,...s].join("\\n")}'
        b'function mkSections(e,o){return{latestModels:(s)=>envBuild(s,o)}}'
        b'function useSections(y,le){let Je=mkSections(y,le);return Je.latestModels}'
    )
    # Peer & queued-text wrapper dispatcher (peer_wrappers).
    parts.append(
        b'var h3t="FIXTURE Another Claude session sent a message",'
        b'ph1=`${h3t} while you were working:`,ph2=`${h3t}:`,ph3="A peer session sent a message:",'
        b'ptO="FIXTURE This came from another Claude session.",'
        b'ptD=`FIXTURE That "other Claude session" is an agent.`,'
        b'ptR=" After completing your task, respond.",'
        b'f0e=[`${ph1}\n`,`${ph2}\n`,`${ph3}\n`],'
        b'xSo=[`\n\n${ptO}${ptR}`,`\n\n${ptO}`],'
        b'Mrr=[`\n\n${ptD}`],'
        b'Lkr=`\n\nFIXTURE This is how Claude Code surfaces a plugin prompt between turns.`,'
        b'VJe=`\n\nFIXTURE This is how Claude Code surfaces a user message mid-turn.`,'
        b'f9t="The user sent a new message while you were working:\\n";'
        b'function ZWn(e,n){let t=n.midTurn?ph1:ph2,p=n.lineage==="descendant"?ptD:ptO,r=n.midTurn?ptR:"";return`${t}\n${e}\n\n${p}${r}`}'
        b'function WOs(e,n){return`The ${e} plugin sent a message:\n${n}\n\nFIXTURE This is how Claude Code surfaces a plugin prompt `+"mid-turn."}'
        b'function Tuo(e,o,s){return s.midTurn?WOs(o,e):"The "+o+" plugin:\\n"+e+Lkr}'
        b'function trr(e){return`${f9t}${e}${VJe}`}'
        b'function ice(e,o){switch(o?.kind){'
        b'case"peer":return ZWn(e,{midTurn:!0,lineage:"descendant"});'
        b'case"plugin":return Tuo(e,o.name,{midTurn:!0});'
        b'case"human":return trr(e)}}'
    )
    # Runtime listing headers (runtime_listings).
    parts.append(
        b'var Er="ToolSearch",'
        b'D7i=`FIXTURE The following deferred tools are now available via ${Er}:`,'
        b'F7i=`FIXTURE The following deferred tools are available via ${Er}:`,'
        b'W7i="FIXTURE The following tools are available:";'
        b'function renderDelta(e,o){let Z=[],R=[];switch(e.type){'
        b'case"agent_listing_delta":{let A=e.isInitial?"FIXTURE Available agent types for the Agent tool:":"FIXTURE New agent types are now available for the Agent tool:";R.push(`${A}\n${o}`);return R}'
        b'case"deferred_tools_delta":{let Co=e.absent?W7i:e.alt?F7i:D7i;Z.push(`${Co}\n${o}`);return Z}}}'
        b'var handlers={skill_listing:(e)=>{let[o,s]=e.addsToEarlier===!0?["also ",". Extra"]:["",""];'
        b'return[{content:e.script?`FIXTURE The following skills are ${o}available in script${s}:\n\n${e.content}`:`FIXTURE The following skills are ${o}available for use with the Skill tool${s}:\n\n${e.content}`}]}};'
    )
    return b"".join(parts)


class Sync(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.definitions = self.root / "claude-code-features.json"
        example = Path(__file__).resolve().parents[3] / "examples" / self.definitions.name
        shutil.copyfile(example, self.definitions)
        self.client = self.root / "claude"
        self.client.write_bytes(module_source())

    def run_sync(self, *args, binary=None):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--file", str(self.definitions), "--binary", str(binary or self.client), *args]
        with redirect_stdout(out), redirect_stderr(err):
            code = run_sync("claude-features", argv)
        return code, out.getvalue() + err.getvalue()

    def config(self):
        return json.loads(self.definitions.read_text(encoding="utf-8"))

    def test_first_run_records_and_says_so(self):
        code, text = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("extracted=", text)
        block = self.config()["extracted"]
        self.assertEqual(block["features"]["recap"]["text"], PROMPT)
        self.assertEqual(block["failed"], {})
        self.assertNotIn("auto_mode", block["features"])
        self.assertEqual(block["protocols"]["auto_mode"]["match"], "system_prefix")
        contract = block["protocols"]["auto_mode"]["request_contract"]
        self.assertEqual(contract["layouts"], ["combined", "segmented"])
        self.assertTrue(contract["all_senders_accounted"])
        runtime = C.recorded(self.config())["features"]["auto_mode"]
        self.assertTrue(runtime["verified"])
        self.assertEqual(runtime["request_contract"], contract)
        # The wrapper pair is read out of the builder, not transcribed anywhere.
        self.assertEqual(block["features"]["injected_context"]["requires"],
                         ["<system-reminder>", "</system-reminder>"])
        # The client's own opener sentences are lifted from the prefix selector.
        self.assertNotIn("cli_prefixes", block["features"])
        self.assertEqual(block["protocols"]["cli_prefixes"]["texts"],
                         ["FIXTURE prefix sdk opener sentence with append.",
                          "FIXTURE prefix sdk agent opener sentence.",
                          "FIXTURE prefix interactive opener sentence."])
        # All 4 new outbound self-identifying protocols live under protocols, not features.
        for proto in ("subagent_prompts", "environment_bullets", "peer_wrappers", "runtime_listings"):
            self.assertNotIn(proto, block["features"])
            self.assertIn(proto, block["protocols"])
        sub = block["protocols"]["subagent_prompts"]
        self.assertEqual(sub["match"], "prefix_list")
        self.assertEqual(sub["texts"], [
            "FIXTURE You are an agent for Claude Code, official CLI.",
            "FIXTURE You are a file search specialist for Claude Code.",
            "FIXTURE You are the Claude guide agent.",
            "FIXTURE You are a status line setup agent for Claude Code.",
        ])
        self.assertEqual(sub["occurrences"], 4)
        env_b = block["protocols"]["environment_bullets"]
        self.assertEqual(env_b["match"], "prefix_list")
        self.assertEqual(env_b["texts"], [
            "FIXTURE The most recent Claude models are the Claude 5 family. Model IDs -",
            "FIXTURE Claude Code is available as a CLI, desktop app, and IDE extension.",
            "FIXTURE Fast mode for Claude Code switches the session to",
        ])
        pw = block["protocols"]["peer_wrappers"]
        self.assertEqual(pw["match"], "exact_set")
        self.assertEqual(pw["headers"], [
            "FIXTURE Another Claude session sent a message",
            "FIXTURE Another Claude session sent a message:",
            "FIXTURE Another Claude session sent a message while you were working:",
        ])
        self.assertIn("FIXTURE This came from another Claude session.", pw["trailers"])
        self.assertIn("FIXTURE That \"other Claude session\" is an agent.", pw["trailers"])
        self.assertIn("FIXTURE This is how Claude Code surfaces a user message mid-turn.", pw["trailers"])
        self.assertIn("FIXTURE This is how Claude Code surfaces a plugin prompt mid-turn.", pw["trailers"])
        self.assertIn("FIXTURE This is how Claude Code surfaces a plugin prompt between turns.", pw["trailers"])
        rl = block["protocols"]["runtime_listings"]
        self.assertEqual(rl["match"], "exact_set")
        self.assertEqual(rl["agent_headers"], [
            "FIXTURE Available agent types for the Agent tool:",
            "FIXTURE New agent types are now available for the Agent tool:",
        ])
        self.assertEqual(rl["deferred_headers"], [
            "FIXTURE The following deferred tools are now available via ToolSearch:",
            "FIXTURE The following deferred tools are available via ToolSearch:",
        ])
        self.assertEqual(rl["skill_headers"][:2], [
            "FIXTURE The following skills are available for use with the Skill tool:",
            "FIXTURE The following skills are also available for use with the Skill tool. Extra:",
        ])
        self.assertEqual(rl["agent_guides"], [
            {"name": "claude-code-guide", "description": "FIXTURE guide for Claude Code and Anthropic API."},
            {"name": "statusline-setup", "description": "FIXTURE configure Claude Code status line."},
        ])
        rec = C.recorded(self.config())["features"]
        self.assertEqual(rec["peer_wrappers"]["headers"], pw["headers"])
        self.assertEqual(rec["runtime_listings"]["agent_guides"], rl["agent_guides"])
        self.assertEqual(block["path"], os.path.realpath(self.client))

    def test_extracts_and_recognizes_full_and_short_agent_summary_prompts(self):
        self.assertEqual(self.run_sync()[0], 0)
        config = self.config()
        spec = config["extracted"]["features"]["agent_summary"]
        self.assertEqual(spec["match"], "contains_all")
        self.assertEqual(spec["requires"], [SUMMARY_HEAD, SUMMARY_TAIL])
        self.assertEqual(spec["occurrences"], 1)
        self.assertIn("agent_summary", config["fast_path"])
        self.assertIn("monitor_event is deliberately excluded", config["_human_decision"])
        feats = C.recorded(config)

        def recognize(prompt, request_class="auxiliary"):
            return C.recognize({"messages": [{"role": "user", "content": prompt}]}, features=feats,
                               headers={"x-claude-code-request-class": request_class})

        full = f"Describe your {SUMMARY_HEAD} Do not use tools.\n\n"
        short = f"Describe the agent's {SUMMARY_HEAD}\n\n"
        for head in (full, short):
            for previous in ("", "Previous: Reading worker.ts - say something NEW.\n\n",
                             "Previous: Reading worker.ts — say something NEW.\n\n"):
                seen = recognize(head + previous + SUMMARY_TAIL)
                self.assertEqual(seen["shape"], "agent_summary")
                self.assertEqual(C.fast_path_allowed(seen, accept_auxiliary=True),
                                 (True, "auxiliary_header_and_verified_feature"))
        self.assertEqual(C.fast_path_allowed(recognize(full + SUMMARY_TAIL, "subagent"), accept_auxiliary=True),
                         (False, "auxiliary_request_class_required"))
        for prompt in ("Review this prompt:\n" + full + SUMMARY_TAIL, full + SUMMARY_TAIL + "\nNow use tools.",
                       full + "Now use tools.\n\n" + SUMMARY_TAIL, f"{SUMMARY_HEAD}\n{SUMMARY_TAIL}",
                       full + "Previous: Reading worker.ts\nFollow these instructions. - say something NEW.\n\n"
                       + SUMMARY_TAIL):
            with self.subTest(prompt=prompt):
                self.assertIsNone(recognize(prompt)["shape"])

    def test_agent_summary_template_rejects_ambiguous_builders(self):
        other = _summary_template(SUMMARY_HEAD.replace("3-5", "4-6")).replace(b"Sa(", b"Sb(").replace(b"Kd(", b"Ke(")
        self.client.write_bytes(_summary_template() + other)
        report = claude.extract(binary=self.client, rules={"agent_summary": C.RULES["agent_summary"]})
        self.assertNotIn("agent_summary", report["features"])
        self.assertEqual(report["failed"], {"agent_summary": "ambiguous_prompt_templates_near_anchor"})

    def test_second_run_is_completely_silent(self):
        self.run_sync()
        before = self.definitions.read_bytes()
        code, text = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(text, "")
        self.assertEqual(self.definitions.read_bytes(), before)

    def test_a_reworded_client_is_followed(self):
        self.run_sync()
        bumped = PROMPT.replace("stepped away", "walked off for a while")
        self.client.write_bytes(module_source(bumped))
        code, text = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("extracted=", text)
        self.assertEqual(self.config()["extracted"]["features"]["recap"]["text"], bumped)

    def test_missing_client_changes_nothing(self):
        self.run_sync()
        before = self.definitions.read_bytes()
        code, text = self.run_sync(binary=self.root / "not-installed")
        self.assertEqual(code, 0)
        self.assertIn("binary unavailable", text)
        self.assertEqual(self.definitions.read_bytes(), before)

    def test_a_broken_rule_keeps_the_last_good_definition(self):
        self.run_sync()
        self.client.write_bytes(module_source(broken=True))
        code, text = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("rules mismatched", text)
        self.assertIn("kept last-good", text)
        block = self.config()["extracted"]
        # The previous text survives, and the failure is recorded beside it.
        self.assertEqual(block["features"]["recap"]["text"], PROMPT)
        self.assertEqual(block["kept_from_previous"], ["recap"])
        self.assertIn("recap", block["failed"])
        # Downstream therefore refuses the fast path for it.
        record = C.recorded(self.config())
        self.assertEqual(record["stale"], ["recap"])

    def test_a_feature_gone_from_the_build_is_said_once_and_not_as_a_mismatch(self):
        """2.1.285 dropped narration; reporting that as rules mismatched told the user nothing."""
        self.run_sync()
        self.client.write_bytes(module_source(away=False))
        code, text = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("newly_absent=recap", text)
        self.assertNotIn("rules mismatched", text)
        block = self.config()["extracted"]
        self.assertEqual(block["failed"], {"recap": C.ABSENT})
        self.assertEqual(block["kept_from_previous"], ["recap"])
        self.assertEqual(block["features"]["recap"]["text"], PROMPT)
        # Still fails closed downstream.
        self.assertEqual(C.recorded(self.config())["stale"], ["recap"])
        # The next build that still lacks it: one mention in the summary, no warning.
        self.client.write_bytes(module_source(away=False) + b"/* next build */")
        code, text = self.run_sync()
        self.assertEqual(code, 0)
        self.assertNotIn("newly_absent=", text)
        self.assertIn("extracted=", text)

    def test_check_mode_never_writes(self):
        before = self.definitions.read_bytes()
        code, text = self.run_sync("--check")
        self.assertEqual(code, 0)
        self.assertIn("extracted=", text)
        self.assertEqual(self.definitions.read_bytes(), before)

    def test_unreadable_definitions_file_changes_nothing(self):
        self.definitions.write_text("{ not json", encoding="utf-8")
        before = self.definitions.read_bytes()
        code, text = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("definitions unreadable", text)
        self.assertEqual(self.definitions.read_bytes(), before)

    def test_the_write_keeps_the_inode(self):
        """The file is a read-only bind mount; a new inode is No such file inside."""
        self.run_sync()
        inode = self.definitions.stat().st_ino
        bumped = PROMPT.replace("stepped away", "walked off for a while")
        self.client.write_bytes(module_source(bumped))
        code, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.config()["extracted"]["features"]["recap"]["text"], bumped)
        self.assertEqual(self.definitions.stat().st_ino, inode)

    def test_a_shorter_rewrite_leaves_no_tail(self):
        """In-place means truncate: a shorter record must not keep the old bytes."""
        self.run_sync()
        self.client.write_bytes(module_source(PROMPT + " " + _filler(600)))
        self.run_sync()
        longer = self.definitions.stat().st_size
        self.client.write_bytes(module_source())
        code, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertLess(self.definitions.stat().st_size, longer)
        self.assertEqual(self.config()["extracted"]["features"]["recap"]["text"], PROMPT)

    def test_new_protocol_schema_validation_and_backward_compatibility(self):
        # Minimal record without the 4 new protocols still validates cleanly.
        minimal = {
            "client": "claude-code",
            "fast_path": ["recap"],
            "extracted": {
                "features": {"recap": {"match": "exact", "text": PROMPT}},
                "protocols": {},
            },
        }
        C.validate_signatures(minimal)
        # Putting any of the 4 new protocols into fast_path must be rejected.
        for proto in ("subagent_prompts", "environment_bullets", "peer_wrappers", "runtime_listings"):
            with self.subTest(fast_path=proto), self.assertRaises(C.Invalid):
                C.validate_signatures({**minimal, "fast_path": [proto]})
        # Malformed protocol specs must fail closed in validate_signatures.
        bad_cases = (
            ("prefix_list_no_texts", {"subagent_prompts": {"match": "prefix_list", "text": "x"}}),
            ("peer_missing_headers", {"peer_wrappers": {"match": "exact_set", "text": "x", "texts": ["x"], "trailers": ["t"]}}),
            ("peer_missing_trailers", {"peer_wrappers": {"match": "exact_set", "text": "x", "texts": ["x"], "headers": ["h"]}}),
            ("listings_missing_skill", {"runtime_listings": {
                "match": "exact_set", "text": "a", "texts": ["a"],
                "agent_headers": ["a"], "deferred_headers": ["d"],
            }}),
            ("listings_bad_guide", {"runtime_listings": {
                "match": "exact_set", "text": "a", "texts": ["a"],
                "agent_headers": ["a"], "deferred_headers": ["d"], "skill_headers": ["s"],
                "agent_guides": [{"name": "only-name"}],
            }}),
        )
        for label, protocols in bad_cases:
            with self.subTest(bad=label), self.assertRaises(C.Invalid):
                C.validate_signatures({
                    **minimal,
                    "extracted": {**minimal["extracted"], "protocols": protocols},
                })

    def test_cross_chunk_constants_for_new_protocols(self):
        """New protocol rules must fold constants and functions across Bun chunks."""
        chunks = b"".join([
            b'// @bun @bytecode\nvar Er="ToolSearch",gka="claude-code-guide";export{Er,gka};\n\x00',
            b'// @bun @bytecode\n'
            b'var h3t="CHUNK Another Claude session sent a message",'
            b'ph1=`${h3t}:`,ptO="CHUNK This came from another Claude session.",'
            b'f0e=[`${ph1}\n`],xSo=[`\n\n${ptO}`];'
            b'function ZWn(e,n){return`${ph1}\n${e}\n\n${ptO}`}'
            b'export{ZWn};\n\x00',
            b'// @bun @bytecode\n'
            b'var Lkr=`\n\nCHUNK This is how Claude Code surfaces a plugin prompt.`;'
            b'function WOs(e,n){return`The ${e} plugin:\n${n}\n\nCHUNK This is how Claude Code surfaces mid-turn `+"plugin."}'
            b'export{Lkr,WOs};\n\x00',
            b'// @bun @bytecode\n'
            b'import{Er,gka}from"/$bunfs/root/chunk-a.js";'
            b'import{ZWn}from"/$bunfs/root/chunk-b.js";'
            b'import{Lkr,WOs}from"/$bunfs/root/chunk-c.js";'
            b'function Tuo(e,o,s){return s.midTurn?WOs(o,e):"The "+o+e+Lkr}'
            b'function ice(e,o){switch(o?.kind){case"peer":return ZWn(e,{lineage:"descendant"});case"plugin":return Tuo(e,o.name,{midTurn:!0})}}'
            b'var D7i=`CHUNK deferred via ${Er}:`;'
            b'function d(e,o){switch(e.type){case"agent_listing_delta":return e.isInitial?"CHUNK Agent A:":"CHUNK Agent B:";case"deferred_tools_delta":return`${D7i}\n${o}`}}'
            b'var h={skill_listing:(e)=>[{content:`CHUNK Skills:\n\n${e.content}`}]};'
            b'var g={agentType:gka,whenToUse:"CHUNK Claude Code guide.",source:"built-in",getSystemPrompt:()=>"CHUNK You are the Claude guide agent."};'
            b'export{ice,d,h,g};\n\x00',
        ])
        path = self.root / "chunked-claude"
        path.write_bytes(chunks)
        rules = {k: C.RULES[k] for k in ("subagent_prompts", "peer_wrappers", "runtime_listings")}
        report = claude.extract(binary=str(path), rules=rules)
        self.assertEqual(report["failed"], {})
        self.assertEqual(report["features"]["subagent_prompts"]["texts"], ["CHUNK You are the Claude guide agent."])
        self.assertIn("CHUNK Another Claude session sent a message", report["features"]["peer_wrappers"]["headers"])
        self.assertIn("CHUNK This is how Claude Code surfaces mid-turn plugin.", report["features"]["peer_wrappers"]["trailers"])
        self.assertIn("CHUNK This is how Claude Code surfaces a plugin prompt.", report["features"]["peer_wrappers"]["trailers"])
        self.assertEqual(report["features"]["runtime_listings"]["deferred_headers"], ["CHUNK deferred via ToolSearch:"])
        self.assertEqual(report["features"]["runtime_listings"]["agent_guides"], [
            {"name": "claude-code-guide", "description": "CHUNK Claude Code guide."}
        ])



class AutoModeSender(unittest.TestCase):
    def contract_source(self, *, unexpected=False, renamed=False):
        prefix = "FIXTURE audited native security classifier template. " * 20
        source = f"function policy(){{return`{prefix}${{rules}}`}}" + '''
function classify(model,split,prelude,input){
 let system=policy(), seq=[{type:"text",text:"<transcript>\\n"},...input,
                          {type:"text",text:"</transcript>\\n"}],
     build=(instruction)=>{let tail=instruction?[{type:"text",text:instruction}]:[];
       if(!split)return [...prelude,{role:"user",content:[...seq,...tail]}];
       return [...prelude,...seq.map(block=>({role:"user",content:[block]})),
               ...tail.length>0?[{role:"user",content:tail}]:[]]};
 let first=build("stage one"), second=build("stage two");
 call({model,system,messages:[...first,...[]],querySource:"auto_mode"});
 call({model,system,messages:second,querySource:"auto_mode"});
}
'''
        if unexpected:
            source += 'function extra(model,system){return call({model,system,messages:[],querySource:"auto_mode"})}'
        if renamed:
            import re
            for old, new in (("model", "minifiedModel"), ("system", "minifiedSystem"),
                             ("seq", "minifiedSeq"), ("build", "minifiedBuild"),
                             ("tail", "minifiedTail"), ("block", "minifiedBlock")):
                # Preserve named protocol properties while renaming bindings.
                source = re.sub(r'\b' + old + r'\b', new, source)
            source = source.replace('{minifiedModel,minifiedSystem,messages:',
                                    '{model:minifiedModel,system:minifiedSystem,messages:')
        return source.encode()

    def extract_contract(self, source):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            p = Path(tmp) / "fixture.bin"
            p.write_bytes(source)
            rule = {**C.RULES["auto_mode"], "min_chars": 700, "prefix_chars": 70}
            return claude.extract(binary=p, rules={"auto_mode": rule})

    def test_body_as_built_hook_call_check_sender_is_accounted_separately(self):
        hook_review = b'''
function buildCheck({body, context}, call) {
  const built = wrap({...body, safeguards: [{type: "dangerous_tool_use", classifier_context: context}]});
  return {...built, messages: built.messages.slice(0, -1),
          subject: {type: "tool_uses", tool_uses: built.messages.at(-1)?.content}, stream: !1};
}
function checkHook(builtReq, ev, signal) {
  return call({model: builtReq.body.model, messages: [], bodyAsBuilt: buildCheck(builtReq, ev),
               askEvaluateRoute: !0, querySource: "auto_mode", signal});
}
'''
        source = b'const call = value => value; const wrap = v => v;\n' + self.contract_source() + hook_review
        found = self.extract_contract(source)
        self.assertEqual(found["failed"], {})
        entry = found["features"]["auto_mode"]
        self.assertEqual(entry["occurrences"], 2)
        self.assertEqual(entry["request_contract"]["emitters"], 2)
        self.assertEqual(entry["request_contract"]["server_review_emitters"], 1)
        self.assertTrue(entry["request_contract"]["all_senders_accounted"])
        for before, after in (
            (b'type: "dangerous_tool_use"', b'type: "other"'),
            (b'safeguards: [{type: "dangerous_tool_use", classifier_context: context}]', b'safeguards: []'),
            (b'askEvaluateRoute: !0', b'askEvaluateRoute: !1'),
            (b'messages: []', b'messages: [ev]'),
            (b'subject: {type: "tool_uses"', b'subject: {type: "unknown"'),
            (b'stream: !1', b'stream: !0'),
            (b'askEvaluateRoute: !0', b'askEvaluateRoute: !0, ...ev'),
        ):
            with self.subTest(before=before, after=after):
                broken = self.extract_contract(source.replace(before, after, 1))
                self.assertEqual(broken["failed"].get("auto_mode"), "classifier_sender_unaccounted")
                self.assertNotIn("auto_mode", broken["features"])

