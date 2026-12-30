"""The memory page in a real browser: finding, editing, ending and bringing back what Claude remembers."""
from __future__ import annotations

import os
from pathlib import Path

from mpclaude.memory_store import MACHINE_FILE, Anchors, MemoryStore, Source
from test_edge_control_panel_code import _open_panel, _tab

SKILL = """---
name: small-tables
description: Use when summarizing a small table of measurements. Checks the file first, then reports with units.
scopes: [task_kind:figure]
---
# Small tables
1. Look at the header and count the rows.
2. Ask which average is meant before computing one.
"""


def _seed(state: Path, cloud: Path) -> None:
    """Made-up memory of three projects."""
    (cloud / "skills" / "small-tables" / "references").mkdir(parents=True)
    (cloud / "skills" / "small-tables" / "SKILL.md").write_text(SKILL)
    (cloud / "skills" / "small-tables" / "references" / "units.md").write_text("Units go into the table head.\n")
    garden, tides, radio = (Anchors("study-mac", Path(f"/work/{name}")) for name in ("garden-notes", "tide-report", "radio-kit"))
    with MemoryStore(state, create=True) as store:
        (state / MACHINE_FILE).write_text("study-mac\n")
        store.set_meta(folder=str(cloud))
        for place in (garden, tides, radio):
            store.read_start(place, place.project.name)

        def save(at, title, summary, requires, actor="agent", quote="", **more):
            return store.save(at, title=title, summary=summary, requires=requires, source=Source(actor, "s", quote), **more)["id"]

        save(garden, "回答里不用感叹号", "回答用户时不用感叹号，用句号。", ["user:owner"], quote="我不喜欢回答里用感叹号，以后都别用。", pinned=True)
        save(garden, "表格数字右对齐", "列表格时数字右对齐，单位写在表头里。", ["user:owner"], "review")
        save(garden, "并行任务最多 8 个核", "在这台电脑上跑并行任务，最多用 8 个核。", ["machine:current"], quote="这台电脑跑并行任务最多用 8 个核。")
        plot = save(tides, "图不加标题", "图里不写标题。", ["task_kind:figure"])
        store.save(tides, title="图不加标题", summary="图里不写标题；图例放在绘图区外面的右侧；几条线用不同线型，黑白打印也分得清。", requires=["task_kind:figure"], entry=plot,
                   body="标题会和图注重复。", source=Source("review", "s", "我的图一律不要标题"))
        save(tides, "发布分支是 stable", "这个仓库发布时用 stable 分支，不用 main。", ["project:current"], kind="fact")
        letters = save(radio, "写信先说事", "写邮件第一句就说事，不寒暄。", ["task_kind:email"], aliases={"task_kind:email": ["邮件", "写信"]})
        store.add_exception(radio, letters, "audience:grandparents")
        save(radio, "给爷爷奶奶的说明用大字", "说明书用大字，一步一张图。", ["audience:grandparents", "project:current"], aliases={"audience:grandparents": ["爷爷奶奶"]})


def _shot(page, name: str) -> None:
    if os.environ.get("MP_EDGE_SHOTS"):
        target = Path(os.environ["MP_EDGE_SHOTS"]) / f"memory-{name}.png"
        page.screenshot(path=str(target))


def test_memory_can_be_found_changed_and_brought_back(edge_workspace, monkeypatch, tmp_path):
    from playwright.sync_api import expect

    ws = edge_workspace(enable=("control-panel",))
    state, cloud = tmp_path / "memory-state", tmp_path / "memory-cloud"
    _seed(state, cloud)
    start = ws._start_workspace

    def with_memory():
        ws._env["MPCLAUDE_MEMORY_STATE_DIR"] = str(state)
        start()

    monkeypatch.setattr(ws, "_start_workspace", with_memory)
    with ws:
        page = ws.open_page()
        _open_panel(page)
        _tab(page, "memory").click()
        pane = page.locator(".cp-memory")
        rows = pane.locator(".ment")
        expect(rows).to_have_count(7, timeout=10_000)
        _shot(page, "list")

        # Search and the scope menu narrow the list; the draft of the search box keeps its focus.
        search = pane.get_by_role("searchbox", name="搜索标题和内容")
        search.fill("8 个核")
        expect(rows).to_have_count(1)
        expect(search).to_be_focused()
        search.fill("图注重复 我的图一律不要标题")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("图不加标题")
        search.fill("")
        pane.get_by_role("combobox", name="适用范围").select_option(label="画图")
        expect(rows).to_have_count(1)
        row = rows.first
        row.get_by_role("button", name="详情").click()
        expect(row.locator(".mdetail")).to_contain_text("我的图一律不要标题")
        expect(row.locator(".mpast")).to_contain_text("图里不写标题。")
        _shot(page, "detail")

        row.get_by_role("button", name="编辑").click()
        form = pane.locator(".mform")
        form.get_by_label("内容").fill("图里不写标题，图例放右边。")
        _shot(page, "edit")
        # Somebody else changes the entry meanwhile: the draft stays and the present text is shown.
        with MemoryStore(state) as store:
            entry = store.explore(Anchors("study-mac", Path("/work/tide-report")), "图例")["results"][0]["id"]
            store.save(None, title="图不加标题", summary="另一处刚改的内容。", requires=["task_kind:figure"], entry=entry)
        form.get_by_role("button", name="保存").click()
        ws.allow_http("POST", "/api/memory/save", 409)
        expect(form.locator(".cbad")).to_contain_text("另一处刚改的内容。")
        expect(form.get_by_label("内容")).to_have_value("图里不写标题，图例放右边。")
        form.get_by_role("button", name="保存").click()
        expect(form).to_have_count(0)
        expect(rows.first.locator(".mtext").first).to_have_text("图里不写标题，图例放右边。")

        rows.first.get_by_role("button", name="停用", exact=True).click()
        expect(pane.locator(".svc-ask")).to_contain_text("可随时恢复")
        pane.locator(".svc-ask").get_by_role("button", name="确定").click()
        expect(rows).to_have_count(0)

        pane.get_by_role("button", name="已停用 1").click()
        expect(rows.first).to_contain_text("图不加标题")
        rows.first.get_by_role("button", name="详情").click()
        expect(rows.first.locator(".mdetail")).to_be_visible()
        _shot(page, "desktop-retired")
        rows.first.get_by_role("button", name="恢复").click()
        expect(rows).to_have_count(0)
        pane.get_by_role("button", name="使用中 7").click()
        expect(rows.first).to_contain_text("图不加标题")
        pane.get_by_role("combobox", name="适用范围").select_option("")
        expect(rows).to_have_count(7)

        pane.get_by_role("button", name="改动", exact=True).click()
        expect(rows.first).to_contain_text("你 恢复「图不加标题」")
        _shot(page, "changes")
        rows.first.get_by_role("button", name="撤回").click()
        pane.get_by_role("button", name="条目 6").click()
        pane.get_by_role("button", name="已停用 1").click()
        purge = rows.first.get_by_role("button", name="永久删除")
        purge.click()
        expect(pane.locator(".svc-ask")).to_contain_text("历史记录，无法撤回")
        _shot(page, "desktop-purge-confirm")
        pane.locator(".svc-ask").get_by_role("button", name="取消").click()
        expect(rows).to_have_count(1)
        purge.click()
        pane.locator(".svc-ask").get_by_role("button", name="确定").click()
        expect(rows).to_have_count(0)
        with MemoryStore(state) as store:
            assert not store.db.read(lambda c: c.execute("SELECT 1 FROM history WHERE target = ?", (entry,)).fetchone())
        pane.get_by_role("button", name="使用中 6").click()

        pane.get_by_role("button", name="+ 新建").click()
        form = pane.locator(".mform")
        form.get_by_label("标题").fill("周报")
        form.get_by_label("内容").fill("sk" + "-abcdefghijklmnopqrstuv")
        ws.allow_http("POST", "/api/memory/save", 400)
        form.get_by_role("button", name="保存").click()
        expect(form.locator(".cbad")).to_contain_text("密钥或密码")
        form.get_by_label("内容").fill("周报分三段：做了什么，卡在哪，下周做什么。")
        form.locator(".mscopes").first.get_by_role("combobox").select_option(label="新的工作类型…")
        form.get_by_placeholder("名称").fill("周报")
        form.get_by_placeholder("名称").press("Enter")
        form.locator(".mchip", has_text="所有项目").get_by_role("button").click()
        form.get_by_role("button", name="保存").click()
        expect(pane.locator(".svc-rt", has_text="工作类型 周报")).to_contain_text("周报分三段")

        pane.get_by_role("button", name="技能 1").click()
        pane.get_by_role("button", name="编辑").click()
        text = pane.locator(".mcode")
        expect(text).to_have_value(SKILL)
        _shot(page, "skill")
        pane.locator(".mform").get_by_role("combobox").select_option("references/units.md")
        expect(text).to_have_value("Units go into the table head.\n")
        text.fill("Units go into the head, in brackets.\n")
        pane.locator(".mform").get_by_role("button", name="保存").click()
        expect(pane.locator(".mform")).to_have_count(0)
        assert (cloud / "skills" / "small-tables" / "references" / "units.md").read_text() == "Units go into the head, in brackets.\n"

        _shot(page, "desktop-skill-actions")
        pane.get_by_role("button", name="停用", exact=True).click()
        expect(pane.locator(".svc-ask")).to_contain_text("small-tables")
        pane.locator(".svc-ask").get_by_role("button", name="确定").click()
        pane.get_by_role("button", name="已停用 1").click()
        pane.get_by_role("button", name="恢复").click()
        pane.get_by_role("button", name="使用中 1").click()
        expect(pane.get_by_role("button", name="编辑")).to_be_visible()
        pane.get_by_role("button", name="删除", exact=True).click()
        expect(pane.locator(".svc-ask")).to_contain_text("small-tables")
        pane.locator(".svc-ask").get_by_role("button", name="确定").click()
        expect(pane.get_by_text("还没有技能。", exact=False)).to_be_visible()
        assert not (cloud / "skills" / "small-tables").exists()

        phone = ws.open_mobile_page((390, 844))
        _open_panel(phone) if not phone.locator(".cp-overlay").is_visible() else None
        _tab(phone, "memory").click()
        expect(phone.locator(".cp-memory .ment")).to_have_count(7, timeout=10_000)
        _assert_touch_targets(phone)
        _shot(phone, "phone")
        phone_row = phone.locator(".cp-memory .ment").first
        phone_row.get_by_role("button", name="删除", exact=True).click()
        expect(phone.locator(".cp-memory .svc-ask")).to_be_visible()
        phone.locator(".cp-memory .svc-ask").scroll_into_view_if_needed()
        _assert_touch_targets(phone)
        _shot(phone, "phone-purge-confirm")
        phone.locator(".cp-memory .svc-ask").get_by_role("button", name="取消").click()
        phone_row.get_by_role("button", name="编辑").click()
        expect(phone.locator(".cp-memory .mform")).to_be_visible()
        _assert_touch_targets(phone)
        _shot(phone, "phone-edit")
        (state / "health.json").write_text('{"copy_failures":0,"copy_blocked":true}')
        phone.locator(".cp-memory").get_by_role("button", name="刷新").click()
        expect(phone.locator(".mconflict")).to_be_visible()
        _assert_touch_targets(phone)


def _assert_touch_targets(page) -> None:
    assert page.locator("html").evaluate("node => node.classList.contains('ws-touch-ui')")
    assert page.locator(".cp-memory").evaluate("node => node.scrollWidth <= node.clientWidth")
    small = page.locator(".cp-memory :is(button, select, input):visible").evaluate_all("""nodes => nodes.flatMap(node => {
      const { width, height } = node.getBoundingClientRect();
      return width < 44 || height < 44 ? [{ title: node.textContent, width, height }] : [];
    })""")
    assert small == []
