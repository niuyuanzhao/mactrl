"""Real Edge E2E verification for the hybrid Compute pane and shared single-instance ComputeBundle."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from _edge_harness import expect_terminal_connected
from test_edge_explainer_voice import _open_explainer


def _compute_tab(pane):
    return pane.locator('[data-action="explainer-tab-compute"]')


def test_edge_compute_pane_desktop_mobile_and_shared_http_mcp(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(enable=("compute", "explainer")) as ws:
        # 1. Desktop E2E: live inspect -> refute -> 1-click domain repair -> send to explainer -> matrix -> library.
        page = ws.open_page(path=None)
        page.goto(ws.url)
        expect_terminal_connected(page)
        pane = _open_explainer(page)

        expect(pane.locator('[data-action="explainer-tab-chat"]')).to_be_visible()
        expect(_compute_tab(pane)).to_be_visible()
        expect(pane.locator('[data-action="explainer-tab-kb"]')).to_be_visible()

        _compute_tab(pane).click()
        cp = pane.locator('[data-role="compute-pane"]')
        expect(cp).to_be_visible()
        expect(cp.locator(".cp-status")).to_contain_text("SymPy", timeout=10_000)

        # Live debounced inspect of branch-cut sensitive claim.
        draft = cp.locator('[data-role="compute-quick-draft"]')
        draft.fill("sqrt(x**2) = x")
        expect(cp.locator('[data-role="compute-audit"]')).to_contain_text("branch_cut_assumption", timeout=10_000)
        expect(cp.locator('[data-role="compute-audit-preview"] .katex')).to_be_visible(timeout=10_000)
        expect(cp.locator('[data-role="compute-assumption"][data-symbol="x"]')).to_be_visible()

        # Verify -> refuted with concrete counterexample and 1-click fix button.
        cp.locator('[data-action="compute-verify"]').click()
        out = cp.locator('[data-role="compute-quick-output"]')
        expect(out.locator('[data-role="compute-verdict"]')).to_contain_text("已反驳", timeout=15_000)
        expect(out.locator('[data-role="compute-counterexample"]')).to_be_visible()
        fix_btn = out.locator('[data-action="compute-fix-assumption"]').first
        expect(fix_btn).to_be_visible()

        # 1-click positive assumption repair -> flips to agreed.
        fix_btn.click()
        expect(out.locator('[data-role="compute-verdict"]')).to_contain_text("多引擎一致", timeout=15_000)
        receipt_btn = out.locator('[data-action="compute-copy-receipt"]')
        expect(receipt_btn).to_be_visible()
        receipt_text = receipt_btn.inner_text()
        assert "rcpt_" in receipt_text, receipt_text

        # Send to explainer chat -> switches back to chat tab and populates draft without auto-submitting.
        cp.locator('[data-action="compute-send-explain"]').click()
        explain_draft = pane.locator('[data-role="explainer-draft"]')
        expect(explain_draft).to_be_visible()
        draft_val = explain_draft.input_value()
        assert "sqrt(x**2)" in draft_val and "rcpt_" in draft_val, draft_val

        # Switch back to compute -> Matrix submode (real SymPy + SciPy on singular matrix).
        _compute_tab(pane).click()
        cp.locator('[data-action="compute-mode-matrix"]').click()
        cp.locator('[data-action="compute-matrix-preset"]').nth(1).click()
        cp.locator('[data-action="compute-matrix-run"]').click()
        mat_out = cp.locator('[data-role="compute-matrix-output"]')
        expect(mat_out.locator('[data-role="compute-verdict"]')).to_contain_text("多引擎一致", timeout=15_000)
        expect(mat_out).to_contain_text("伪逆")

        # Library submode: register a verified GoSFAP artifact from UI and call it.
        cp.locator('[data-action="compute-mode-library"]').click()
        reg_fold = cp.locator('[data-role="compute-registration"]')
        reg_fold.locator("summary").click()
        cp.locator('[data-role="compute-register-artifact-id"]').fill("edge-square-sum")
        cp.locator('[data-role="compute-register-title"]').fill("Edge Sum of Squares")
        cp.locator('[data-role="compute-register-category"]').fill("combinatorics")
        cp.locator('[data-role="compute-register-math-spec"]').fill(r"\sum_{k=1}^n k^2")
        cp.locator('[data-role="compute-register-code"]').fill("def run(n):\n    return int(n) * (int(n) + 1) * (2 * int(n) + 1) // 6\n")
        cp.locator('[data-role="compute-register-cases"]').fill(json.dumps([{"inputs": {"n": 3}, "expected": 14}]))
        cp.locator('[data-action="compute-library-register"]').click()
        expect(cp.locator('[data-role="compute-register-output"]')).to_contain_text("制品已注册", timeout=15_000)
        expect(cp.locator('[data-role="compute-register-output"]')).to_contain_text("1/1 cases passed", timeout=15_000)

        card = cp.locator('[data-role="compute-artifact"][data-artifact-id="edge-square-sum"]')
        expect(card).to_be_visible(timeout=10_000)
        card.locator('[data-role="compute-artifact-inputs"]').fill('{"n": 5}')
        card.locator('[data-action="compute-library-call"]').click()
        expect(card.locator('[data-role="compute-artifact-output"]')).to_contain_text("55", timeout=15_000)

        # 2. Same single-instance workspace serves /mcp/compute over Streamable HTTP and sees the UI-registered artifact!
        mcp_url = f"{ws.url.rstrip('/')}/mcp/compute"

        async def probe_mcp() -> None:
            async with streamable_http_client(mcp_url) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert len(tools.tools) == 12
                    called = await session.call_tool("library_call", {"artifact_id": "edge-square-sum", "inputs": {"n": 4}})
                    assert called.is_error is False
                    payload = called.structured_content
                    assert payload["ok"] is True and payload["normalized"] == "30", payload

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: asyncio.run(probe_mcp())).result(timeout=30)

        # 3. Mobile 390x844 layout check: zero horizontal overflow and narrow header controls stay tidy.
        mobile = ws.open_mobile_page(viewport=(390, 844), has_touch=True, path=None)
        mobile.goto(ws.url)
        expect_terminal_connected(mobile)
        mobile_pane = _open_explainer(mobile)
        _compute_tab(mobile_pane).click()
        mobile_cp = mobile_pane.locator('[data-role="compute-pane"]')
        expect(mobile_cp).to_be_visible()
        expect(mobile_cp.locator(".cp-status")).to_contain_text("SymPy", timeout=10_000)
        overflow = mobile.evaluate("""() => {
            const root = document.querySelector('[data-role="compute-pane"]');
            return {
                docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                paneOverflow: root ? root.scrollWidth - root.clientWidth : -1,
            };
        }""")
        assert overflow["docOverflow"] <= 1, overflow
        assert overflow["paneOverflow"] <= 1, overflow
