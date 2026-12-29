"""Real Edge E2E verification for the redesigned Compute notebook, MathLive, 2D grapher, and shared /mcp/compute."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from _edge_harness import expect_terminal_connected
from test_edge_explainer_voice import _open_explainer


def _compute_tab(pane):
    return pane.locator('[data-action="explainer-tab-compute"]')


def _set_math_input(page, tex: str) -> None:
    page.evaluate(
        """(val) => {
            const el = document.querySelector('[data-role="compute-math-field"], [data-role="compute-math-fallback"]');
            if (!el) throw new Error('missing math input');
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
        }""",
        tex,
    )


def _post_json(url: str, payload: dict) -> dict:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_edge_compute_pane_desktop_mobile_and_shared_http_mcp(edge_workspace):
    from playwright.sync_api import expect

    shots_dir = Path(os.environ["COMPUTE_SHOTS_DIR"]) if os.environ.get("COMPUTE_SHOTS_DIR") else None
    if shots_dir is not None:
        shots_dir.mkdir(parents=True, exist_ok=True)

    with edge_workspace(enable=("compute", "explainer")) as ws:
        # 1. Desktop E2E: MathLive upgrade -> live inspect -> refuted graph + 1-click repair -> send to Explain ->
        #    matrix KaTeX KPI -> integral -> keypad -> GoSFAP slide-over drawer + receipts.
        page = ws.open_page(path=None)
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(ws.url)
        expect_terminal_connected(page)
        pane = _open_explainer(page)

        expect(pane.locator('[data-action="explainer-tab-chat"]')).to_be_visible()
        expect(_compute_tab(pane)).to_be_visible()
        expect(pane.locator('[data-action="explainer-tab-kb"]')).to_be_visible()

        _compute_tab(pane).click()
        cp = pane.locator('[data-role="compute-pane"]')
        expect(cp).to_be_visible()
        lib_toggle = pane.locator('[data-action="compute-library-toggle"]')
        expect(lib_toggle).to_be_visible()

        # Conversation-first default: math dock & keypad stay collapsed until requested.
        expect(cp.locator('[data-role="compute-math-dock"]')).to_be_hidden()
        expect(cp.locator('[data-role="compute-keypad"]')).to_be_hidden()
        nl = cp.locator('[data-role="compute-nl-input"]')
        expect(nl).to_be_visible()

        # Mixed prose + inline formula + display matrix renders live inside the composer box and is click-to-edit.
        nl.fill(r"帮我看看 $\sqrt{x^{2}} = x$ 和矩阵 $$\begin{bmatrix} 2 & 1 \\ 1 & 2 \end{bmatrix}$$ 的关系")
        mixed = cp.locator('[data-role="compute-mixed-preview"]')
        expect(mixed).to_be_visible()
        expect(mixed.locator('[data-action="compute-edit-math-span"]')).to_have_count(2)
        mixed.locator('[data-action="compute-edit-math-span"]').first.click()
        expect(cp.locator('[data-role="compute-math-dock"]')).to_be_visible()

        # Verify native MathLive <math-field> lazy-loads with manual virtual keyboard policy.
        mf = cp.locator('[data-role="compute-math-field"]')
        expect(mf).to_be_visible(timeout=15_000)
        mf_policy = page.evaluate("""() => {
            const el = document.querySelector('[data-role="compute-math-field"]');
            return el ? { tag: el.tagName.toLowerCase(), policy: el.mathVirtualKeyboardPolicy } : null;
        }""")
        assert mf_policy == {"tag": "math-field", "policy": "manual"}, mf_policy
        cp.locator('[data-action="compute-math-close"]').click()
        expect(cp.locator('[data-role="compute-math-dock"]')).to_be_hidden()
        nl.fill("")

        # Open MathLive dock -> live debounced inspect of branch-cut sensitive LaTeX claim.
        cp.locator('[data-action="compute-math-toggle"]').click()
        expect(cp.locator('[data-role="compute-math-dock"]')).to_be_visible()
        _set_math_input(page, r"\sqrt{x^{2}} = x")
        strip = cp.locator('[data-role="compute-instant-strip"]')
        expect(strip).to_be_visible()
        expect(strip).to_contain_text("sign", timeout=10_000)

        # Quick verify -> refuted with witness, interactive 2D graph canvas, and 1-click domain repair.
        cp.locator('[data-action="compute-fast-eval"]').click()
        cell1 = cp.locator('[data-compute-cell="local:1"]')
        expect(cell1.locator('[data-role="compute-verdict"]')).to_contain_text("已反驳", timeout=15_000)
        expect(cell1.locator('[data-role="compute-counterexample"]')).to_be_visible()
        expect(cell1.locator('[data-role="compute-graph"] .cp-graph-plot > svg')).to_be_visible()
        graph_box = cell1.locator('[data-role="compute-graph"] .cp-graph-plot > svg').bounding_box()
        assert graph_box is not None and graph_box["width"] > 120 and graph_box["height"] > 80, graph_box

        # 1-click positive assumption repair -> Out[2] flips to multi-engine agreed + receipt_id.
        fix_btn = cell1.locator('[data-action="compute-fix-assumption"]').first
        expect(fix_btn).to_be_visible()
        fix_btn.click()
        cell2 = cp.locator('[data-compute-cell="local:2"]')
        expect(cell2.locator('[data-role="compute-verdict"]')).to_contain_text("多引擎一致", timeout=15_000)
        receipt_btn = cell2.locator('[data-action="compute-copy-receipt"]')
        expect(receipt_btn).to_be_visible()
        assert "rcpt_" in receipt_btn.inner_text()

        # Send to Explainer chat -> switches to chat tab and prefills draft without auto-submitting.
        cell2.locator('[data-action="compute-send-explain"]').click()
        explain_draft = pane.locator('[data-role="explainer-draft"]')
        expect(explain_draft).to_be_visible()
        draft_val = explain_draft.input_value()
        assert "sqrt" in draft_val and "rcpt_" in draft_val, draft_val

        # Switch back to Compute -> Matrix KaTeX KPI + Definite Integral + Tactile Keypad.
        _compute_tab(pane).click()
        _set_math_input(page, r"\begin{bmatrix} 2 & 1 \\ 1 & 2 \end{bmatrix}")
        cp.locator('[data-action="compute-fast-eval"]').click()
        cell3 = cp.locator('[data-compute-cell="local:3"]')
        expect(cell3.locator('[data-role="compute-verdict"]')).to_contain_text("多引擎一致", timeout=15_000)
        expect(cell3.locator('[data-role="compute-matrix-summary"]')).to_be_visible()
        expect(cell3.locator('[data-role="compute-matrix-summary"]')).to_contain_text("3")

        _set_math_input(page, r"\int_{0}^{\pi} x^{2}\sin(x)\,dx")
        cp.locator('[data-action="compute-fast-eval"]').click()
        cell4 = cp.locator('[data-compute-cell="local:4"]')
        expect(cell4).to_contain_text("5.8696", timeout=15_000)
        expect(cell4.locator('[data-role="compute-graph"] .cp-graph-plot > svg')).to_be_visible()

        # Open tactile keypad and verify tab switching + key insertion.
        if cp.locator('[data-role="compute-math-dock"]').is_hidden():
            cp.locator('[data-action="compute-math-toggle"]').click()
        expect(cp.locator('[data-role="compute-keypad"]')).to_be_visible()
        cp.locator('[data-action="compute-keypad-tab"][data-kp="matrix"]').click()
        if shots_dir is not None:
            page.screenshot(path=str(shots_dir / "01-desktop-compute-notebook.png"))

        # Register a verified GoSFAP artifact via HTTP API, then run it from the slide-over drawer.
        reg = _post_json(
            f"{ws.url.rstrip('/')}/api/compute/library/register",
            {
                "id": "edge-square-sum",
                "title": "Edge Sum of Squares",
                "category": "combinatorics",
                "math_spec": r"\sum_{k=1}^{n} k^{2}",
                "engine": "python",
                "code": "def run(n):\n    return int(n) * (int(n) + 1) * (2 * int(n) + 1) // 6\n",
                "cases": [{"inputs": {"n": 3}, "expected": 14}],
            },
        )
        assert reg["registered"] and reg["verification"]["passed"], reg

        lib_toggle.click()
        drawer = cp.locator('[data-role="compute-library-drawer"]')
        expect(drawer).to_be_visible()
        card = drawer.locator('[data-role="compute-artifact"][data-artifact-id="edge-square-sum"]')
        expect(card).to_be_visible(timeout=10_000)
        if shots_dir is not None:
            page.screenshot(path=str(shots_dir / "02-desktop-library-drawer.png"))
        card.locator('[data-action="compute-library-call"]').click()
        card.locator('[data-role="compute-artifact-inputs"]').fill('{"n": 5}')
        card.locator('[data-action="compute-library-run"]').click()
        expect(drawer).to_be_hidden()
        cell5 = cp.locator('[data-compute-cell="local:5"]')
        expect(cell5).to_contain_text("55", timeout=15_000)

        # Open drawer -> Receipts tab shows persisted receipts.
        lib_toggle.click()
        expect(drawer).to_be_visible()
        drawer.locator('[data-action="compute-library-receipts"]').click()
        expect(drawer.locator('[data-role="compute-library-list"]')).to_contain_text("rcpt_", timeout=10_000)
        drawer.locator('[data-action="compute-library-close"]').click()
        expect(drawer).to_be_hidden()

        # 2. Same single-instance workspace serves /mcp/compute over Streamable HTTP and sees the artifact + matrix_summary.
        mcp_url = f"{ws.url.rstrip('/')}/mcp/compute"

        async def probe_mcp() -> None:
            async with streamable_http_client(mcp_url) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert len(tools.tools) == 14
                    called = await session.call_tool("library_call", {"artifact_id": "edge-square-sum", "inputs": {"n": 4}})
                    assert called.is_error is False
                    payload = called.structured_content
                    assert payload["ok"] is True and payload["normalized"] == "30", payload
                    mat = await session.call_tool("compute_matrix", {"matrix": [[2, 1], [1, 2]]})
                    assert mat.is_error is False and mat.structured_content["matrix_summary"]["det_latex"] == "3"

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: asyncio.run(probe_mcp())).result(timeout=30)

        # 3. Mobile 390x844 layout check: conversation-first default (keypad hidden), mixed inline math preview,
        #    on-demand MathLive+keypad dock, and zero horizontal overflow.
        mobile = ws.open_mobile_page(viewport=(390, 844), has_touch=True, path=None)
        mobile_errors: list[str] = []
        mobile.on("pageerror", lambda err: mobile_errors.append(str(err)))
        mobile.goto(ws.url)
        expect_terminal_connected(mobile)
        mobile_pane = _open_explainer(mobile)
        if shots_dir is not None:
            mobile.screenshot(path=str(shots_dir / "03a-mobile-390-explain-baseline.png"))
        _compute_tab(mobile_pane).click()
        mobile_cp = mobile_pane.locator('[data-role="compute-pane"]')
        expect(mobile_cp).to_be_visible()
        # Narrow mobile shares the top-header route pill on Compute, hiding the duplicate in bottom bar.
        expect(mobile_pane.locator('.ex-bar > [data-action="route-menu"]')).to_be_visible()
        expect(mobile_cp.locator('[data-role="compute-math-dock"]')).to_be_hidden()
        expect(mobile_cp.locator('[data-role="compute-keypad"]')).to_be_hidden()
        if shots_dir is not None:
            mobile.screenshot(path=str(shots_dir / "03b-mobile-390-compute-default.png"))

        # Mixed Chinese prose + inline formula + matrix live preview right inside the composer box.
        m_nl = mobile_cp.locator('[data-role="compute-nl-input"]')
        m_nl.fill(r"我觉得 $\sqrt{x^{2}} = x$ 在负数不对，顺便看下这个矩阵 $$\begin{bmatrix} 2 & 1 \\ 1 & 2 \end{bmatrix}$$ 的特征值")
        expect(mobile_cp.locator('[data-role="compute-mixed-preview"] .katex').first).to_be_visible()
        if shots_dir is not None:
            mobile.screenshot(path=str(shots_dir / "04-mobile-390-mixed-math.png"))

        # Clicking a rendered formula chip opens the MathLive + keypad dock to edit in place.
        mobile_cp.locator('[data-action="compute-edit-math-span"]').first.click()
        expect(mobile_cp.locator('[data-role="compute-math-dock"]')).to_be_visible()
        expect(mobile_cp.locator('[data-role="compute-math-field"]')).to_be_visible(timeout=15_000)
        expect(mobile_cp.locator('[data-role="compute-keypad"]')).to_be_visible()
        mobile_cp.locator('[data-action="compute-fast-eval"]').click()
        expect(mobile_cp.locator('[data-role="compute-graph"] .cp-graph-plot > svg')).to_be_visible(timeout=15_000)
        if shots_dir is not None:
            mobile.screenshot(path=str(shots_dir / "05-mobile-390-math-dock.png"))
        overflow = mobile.evaluate("""() => {
            const pick = (sel) => {
                const el = document.querySelector(sel);
                return el ? el.scrollWidth - el.clientWidth : -1;
            };
            return {
                doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                pane: pick('[data-role="compute-pane"]'),
                tape: pick('[data-role="compute-tape"]'),
                keypad: pick('[data-role="compute-keypad"]'),
                bar: pick('[data-role="compute-pane"] .ex-comp-bar'),
            };
        }""")
        assert overflow["doc"] <= 1, overflow
        assert overflow["pane"] <= 1, overflow
        assert overflow["tape"] <= 1, overflow
        assert overflow["keypad"] <= 1, overflow
        assert overflow["bar"] <= 1, overflow
        assert not page_errors, page_errors
        assert not mobile_errors, mobile_errors
