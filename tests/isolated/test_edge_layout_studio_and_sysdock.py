"""Real Edge E2E tests for Layout Studio drag/preview/YAML persistence and Independent Shell docking."""

from __future__ import annotations

import yaml


def test_edge_layout_studio_drag_preview_revert_save_and_ssr_reload(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        ws.write_document("notes.md", "# Demo\n\nParagraph for layout persistence check.\n")
        page = ws.open_page((1440, 900))
        expect(page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)

        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        # Default geometry: files (left) < terminal (middle) < preview (right), files-left-of-term active.
        init_geo = page.evaluate("""() => ({
            filesX: document.getElementById('files-pane').getBoundingClientRect().left,
            termX: document.getElementById('terminal-pane').getBoundingClientRect().left,
            previewX: document.getElementById('preview-pane').getBoundingClientRect().left,
            filesLeftOfTerm: document.body.classList.contains('files-left-of-term'),
            crumbPos: getComputedStyle(document.getElementById('crumbs')).position,
        })""")
        assert init_geo["filesX"] < init_geo["termX"] < init_geo["previewX"], init_geo
        assert init_geo["filesLeftOfTerm"] is True, init_geo
        assert init_geo["crumbPos"] == "fixed", init_geo

        # Mark preview iframe DOM identity to prove CSS Grid reorder never reloads or recreates it.
        page.evaluate("() => { document.getElementById('preview-frame').__layoutToken = 'alive-1'; }")

        # Open Layout Studio -> live workspace stays completely untouched while editing draft.
        page.locator("#layout-studio-btn").click()
        studio = page.locator("#layout-studio")
        expect(studio).to_be_visible(timeout=5000)

        # The studio has no canned layouts any more.
        expect(studio.locator(".ls-presets")).to_have_count(0)
        # Move preview left twice: files | preview | term | explain (files adjacent to preview!).
        move_preview_left = studio.locator(".ls-stage[data-group='main'] [data-pane='preview'] [data-move='-1']")
        move_preview_left.click()
        move_preview_left.click()
        # Swap bilingual side-by-side order to translation-first and popout order to preview-first.
        studio.locator("[data-swap='both']").click()
        studio.locator("[data-swap='pop']").click()
        # Verify live DOM order has NOT changed yet (isolated editing!).
        during_edit = page.evaluate("""() => ({
            filesX: document.getElementById('files-pane').getBoundingClientRect().left,
            termX: document.getElementById('terminal-pane').getBoundingClientRect().left,
            previewX: document.getElementById('preview-pane').getBoundingClientRect().left,
        })""")
        assert during_edit["filesX"] < during_edit["termX"] < during_edit["previewX"], during_edit

        # Stage 2: click "试看效果" -> modal hides, preview bar shows, live workspace remaps atomically.
        studio.locator("[data-action='preview']").click()
        expect(studio).to_be_hidden()
        preview_bar = page.locator("#layout-preview-bar")
        expect(preview_bar).to_be_visible(timeout=5000)

        preview_geo = page.evaluate("""() => {
            const layoutBtn = document.getElementById('layout-studio-btn').getBoundingClientRect();
            const refitBtn = document.getElementById('term-refit').getBoundingClientRect();
            const mathBtn = document.getElementById('term-math').getBoundingClientRect();
            const pvRoot = document.querySelector('.ws-preview-view');
            const pvBody = document.getElementById('pvbody');
            const orig = pvBody?.querySelector('.ws-preview-original');
            const tpHost = document.getElementById('tp-host');
            const split = document.getElementById('tpsplit');
            // Temporarily toggle is-both to verify real computed PDF side-by-side flex geometry.
            const prevBoth = pvRoot.classList.contains('is-both');
            const prevTpHidden = tpHost.hidden;
            const prevSplitHidden = split.hidden;
            pvRoot.classList.add('is-both');
            tpHost.hidden = false;
            split.hidden = false;
            const bothTpLeft = tpHost.getBoundingClientRect().left;
            const bothOrigLeft = orig.getBoundingClientRect().left;
            const bothFlexDir = getComputedStyle(pvBody).flexDirection;
            pvRoot.classList.toggle('is-both', prevBoth);
            tpHost.hidden = prevTpHidden;
            split.hidden = prevSplitHidden;
            return {
                filesX: document.getElementById('files-pane').getBoundingClientRect().left,
                previewX: document.getElementById('preview-pane').getBoundingClientRect().left,
                termX: document.getElementById('terminal-pane').getBoundingClientRect().left,
                filesLeftOfTerm: document.body.classList.contains('files-left-of-term'),
                crumbPos: getComputedStyle(document.getElementById('crumbs')).position,
                bothOrder: pvBody?.getAttribute('data-both-order'),
                bothFlexDir,
                bothTpLeftOfOrig: bothTpLeft < bothOrigLeft,
                layoutBeforeRefit: layoutBtn.right <= refitBtn.left + 1 && refitBtn.right <= mathBtn.left + 1,
                frameToken: document.getElementById('preview-frame')?.__layoutToken,
            };
        }""")
        assert preview_geo["filesX"] < preview_geo["previewX"] < preview_geo["termX"], preview_geo
        assert preview_geo["filesLeftOfTerm"] is False, preview_geo
        assert preview_geo["crumbPos"] == "static", preview_geo
        assert preview_geo["bothOrder"] == "translation-first", preview_geo
        assert preview_geo["bothFlexDir"] == "row-reverse" and preview_geo["bothTpLeftOfOrig"] is True, preview_geo
        assert preview_geo["layoutBeforeRefit"] is True, preview_geo
        assert preview_geo["frameToken"] == "alive-1", preview_geo

        # Verify dynamic splitter direction: #gutter-preview sits right of #preview-pane now -> dragging right widens preview!
        pv_before = page.locator("#preview-pane").bounding_box()["width"]
        gbox = page.locator("#gutter-preview").bounding_box()
        gx, gy = gbox["x"] + gbox["width"] / 2, gbox["y"] + gbox["height"] / 2
        page.mouse.move(gx, gy)
        page.mouse.down()
        page.mouse.move(gx + 40, gy, steps=4)
        page.mouse.up()
        pv_after = page.locator("#preview-pane").bounding_box()["width"]
        assert pv_after - pv_before >= 30, (pv_before, pv_after)

        # Revert -> atomically restores original default order!
        preview_bar.locator("[data-action='revert']").click()
        expect(preview_bar).to_be_hidden()
        reverted_geo = page.evaluate("""() => ({
            filesX: document.getElementById('files-pane').getBoundingClientRect().left,
            termX: document.getElementById('terminal-pane').getBoundingClientRect().left,
            previewX: document.getElementById('preview-pane').getBoundingClientRect().left,
            filesLeftOfTerm: document.body.classList.contains('files-left-of-term'),
        })""")
        assert reverted_geo["filesX"] < reverted_geo["termX"] < reverted_geo["previewX"], reverted_geo
        assert reverted_geo["filesLeftOfTerm"] is True, reverted_geo

        # Reopen Studio, move preview next to files + both swap + default dock left, and SAVE to workspace-ui.yaml!
        page.locator("#layout-studio-btn").click()
        expect(studio).to_be_visible(timeout=5000)
        move_preview_left.click()
        move_preview_left.click()
        studio.locator("[data-swap='both']").click()
        expect(studio.locator("[data-sys-side]")).to_have_count(0)
        studio.locator("[data-sys-default-dock='left']").click()
        studio.locator("[data-action='save']").click()
        expect(studio).to_be_hidden(timeout=5000)

        prefs_path = ws.root / "state" / "workspace-ui.yaml"
        assert prefs_path.is_file(), list((ws.root / "state").iterdir())
        saved_yaml = yaml.safe_load(prefs_path.read_text(encoding="utf-8"))
        assert saved_yaml["layout"]["main_order"] == ["files", "preview", "term", "explain"]
        assert saved_yaml["layout"]["both_order"] == ["translation", "original"]
        assert saved_yaml["layout"]["sys_shell_dock"] == "left"
        assert "sys_shell_side" not in saved_yaml["layout"]

        # Full page reload boots directly into saved SSR layout (zero FOUC / persistent across reloads)!
        page.reload()
        expect(page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)
        reloaded_geo = page.evaluate("""() => ({
            filesX: document.getElementById('files-pane').getBoundingClientRect().left,
            previewX: document.getElementById('preview-pane').getBoundingClientRect().left,
            termX: document.getElementById('terminal-pane').getBoundingClientRect().left,
            bothOrder: document.getElementById('pvbody')?.getAttribute('data-both-order'),
            ssrOrder: window.__CAPABILITIES__?.ui_prefs?.layout?.main_order,
        })""")
        assert reloaded_geo["filesX"] < reloaded_geo["previewX"] < reloaded_geo["termX"], reloaded_geo
        assert reloaded_geo["bothOrder"] == "translation-first", reloaded_geo
        assert reloaded_geo["ssrOrder"] == ["files", "preview", "term", "explain"], reloaded_geo
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


def test_edge_independent_shell_one_click_dock_bottom_right_left_and_config(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        page = ws.open_page((1440, 900))
        expect(page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)

        # Open Independent Shell -> defaults to bottom split.
        page.locator("#sys-shell-toggle").click()
        drawer = page.locator("#sys-shell-drawer")
        expect(drawer).to_be_visible(timeout=10000)

        def boxes():
            return page.evaluate("""() => {
                const m = document.getElementById('terminal-main-viewport').getBoundingClientRect();
                const s = document.getElementById('sys-shell-drawer').getBoundingClientRect();
                const g = document.getElementById('systermgrip');
                return {
                    mLeft: m.left, mTop: m.top, mW: m.width, mH: m.height,
                    sLeft: s.left, sTop: s.top, sW: s.width, sH: s.height,
                    orient: g.getAttribute('aria-orientation'),
                    cursor: getComputedStyle(g).cursor,
                };
            }""")

        b_bottom = boxes()
        assert b_bottom["sTop"] > b_bottom["mTop"] + 50, b_bottom
        assert abs(b_bottom["sLeft"] - b_bottom["mLeft"]) <= 2, b_bottom
        assert b_bottom["orient"] == "horizontal" and b_bottom["cursor"] == "row-resize", b_bottom

        # Clicking the already-active bottom button keeps it at the bottom; each side has its own button.
        page.locator("#systermdock-group [data-sys-dock='bottom']").click()
        b_still = boxes()
        assert b_still["sTop"] > b_still["mTop"] + 50, b_still
        assert abs(b_still["sLeft"] - b_still["mLeft"]) <= 2, b_still

        page.locator("#systermdock-group [data-sys-dock='right']").click()
        b_right = boxes()
        assert b_right["sLeft"] > b_right["mLeft"] + 50, b_right
        assert abs(b_right["sTop"] - b_right["mTop"]) <= 2, b_right
        assert b_right["orient"] == "vertical" and b_right["cursor"] == "col-resize", b_right

        # Drag vertical #systermgrip left -> widens right-docked Independent Shell!
        gbox = page.locator("#systermgrip").bounding_box()
        gx, gy = gbox["x"] + gbox["width"] / 2, gbox["y"] + gbox["height"] / 2
        page.mouse.move(gx, gy)
        page.mouse.down()
        page.mouse.move(gx - 50, gy, steps=4)
        page.mouse.up()
        b_right_wide = boxes()
        assert b_right_wide["sW"] - b_right["sW"] >= 35, (b_right, b_right_wide)

        # One-click throw to LEFT!
        page.locator("#systermdock-group [data-sys-dock='left']").click()
        b_left = boxes()
        assert b_left["sLeft"] + 50 < b_left["mLeft"], b_left
        assert abs(b_left["sTop"] - b_left["mTop"]) <= 2, b_left
        assert b_left["orient"] == "vertical" and b_left["cursor"] == "col-resize", b_left

        # One-click return to BOTTOM!
        page.locator("#systermdock-group [data-sys-dock='bottom']").click()
        b_back = boxes()
        assert b_back["sTop"] > b_back["mTop"] + 50, b_back
        assert abs(b_back["sLeft"] - b_back["mLeft"]) <= 2, b_back

        # One-click throw to RIGHT, then click pure-icon #systermdock-pin right in .ws-sys-bar to save as default!
        page.locator("#systermdock-group [data-sys-dock='right']").click()
        pin = page.locator("#systermdock-pin")
        expect(pin).to_have_attribute("aria-pressed", "false")
        pin.click()
        expect(pin).to_have_attribute("aria-pressed", "true", timeout=5000)

        page.reload()
        expect(page.locator("#terminal-main-viewport .xterm")).to_be_visible(timeout=10000)
        page.locator("#sys-shell-toggle").click()
        expect(page.locator("#sys-shell-drawer")).to_be_visible(timeout=10000)
        b_reloaded = boxes()
        assert b_reloaded["sLeft"] > b_reloaded["mLeft"] + 50, b_reloaded
        assert abs(b_reloaded["sTop"] - b_reloaded["mTop"]) <= 2, b_reloaded
        expect(page.locator("#systermdock-pin")).to_have_attribute("aria-pressed", "true")
