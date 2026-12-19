"""File-pane and recent-session parity in real Edge against isolated Workspace."""

from datetime import UTC, datetime
import json
import os
import re
import shlex
import time
from urllib.parse import parse_qs, urlsplit

from _edge_harness import expect_terminal_connected


_FILES = "#files-pane"
_LIST = f"{_FILES} [role=listbox]"
_SORT = "[data-role='files-sort']"
_SORT2 = "sort2"
_WIDTH = "ws:width:files"
_GUTTER = "#gutter-files"
_TOAST = "#ws-toast"
_TITLE = "[data-role='preview-title']"
_SOURCE = "[data-role='preview-source']"
_RELOAD = "[data-action='preview-reload']"
_ALERT = re.compile(r"\bis-alert\b")
_RED = "rgb(204, 0, 0)"  # --status-alert-bg since the 1:1 UI restore (cc08dbf).


def _path(response, path):
    return urlsplit(response.url).path == path


def _query(response, key):
    return parse_qs(urlsplit(response.url).query, keep_blank_values=True).get(key, [None])[0]


def _file(page, name):
    return page.locator(f"{_LIST} button[data-rel='{name}']")


def _action(page, name):
    return page.locator(f"[data-action='{name}']")


def _preview(page, name, text):
    from playwright.sync_api import expect

    expect(page.locator(_TITLE)).to_have_text(name)
    expect(page.locator(_SOURCE)).to_have_text(text)


def _make_file(ws, name, text, *, mtime=None):
    path = ws.docs / name
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_edge_file_sort_defaults_to_mtime_ignores_legacy_and_persists_sort2(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        now = int(time.time())
        _make_file(ws, "a-mid.txt", "largest file\n" * 5, mtime=now - 240)
        _make_file(ws, "b-old.txt", "medium", mtime=now - 360)
        _make_file(ws, "z-new.txt", "x", mtime=now - 120)
        page = ws.open_page(path=None)
        page.add_init_script("if (window === window.top) localStorage.setItem('sort', 'name');")
        listing = page.locator(f"{_LIST} .ws-file-name")
        sort = page.locator(_SORT)
        with page.expect_response(lambda res: _path(res, "/api/files")) as initial:
            page.goto(ws.url + "/", wait_until="domcontentloaded")
        assert initial.value.ok and _query(initial.value, "sort") == "mtime"
        assert sort.evaluate("el => el.tagName") == "BUTTON"
        expect(sort).to_have_attribute("data-sort", "mtime")
        expect(sort).to_have_text("时间")
        expect(listing).to_have_text(["z-new.txt", "a-mid.txt", "b-old.txt"])
        with page.expect_response(lambda res: _path(res, "/api/files") and _query(res, "sort") == "size") as changed:
            sort.click()
        assert changed.value.ok
        expect(sort).to_have_attribute("data-sort", "size")
        expect(sort).to_have_text("大小")
        expect(listing).to_have_text(["a-mid.txt", "b-old.txt", "z-new.txt"])
        assert page.evaluate("key => localStorage.getItem(key)", _SORT2) == "size"
        assert page.evaluate("localStorage.getItem('sort')") == "name"
        with page.expect_response(lambda res: _path(res, "/api/files")) as reloaded:
            page.reload(wait_until="domcontentloaded")
        assert reloaded.value.ok and _query(reloaded.value, "sort") == "size"
        expect(sort).to_have_attribute("data-sort", "size")
        expect(sort).to_have_text("大小")
        expect(listing).to_have_text(["a-mid.txt", "b-old.txt", "z-new.txt"])


def _width(page):
    return page.locator(_FILES).bounding_box()["width"]


def _drag_gutter(page, y, delta):
    gutter = page.locator(_GUTTER)
    box = gutter.bounding_box()
    x = box["x"] + box["width"] / 2
    assert page.evaluate("([x,y]) => document.elementFromPoint(x,y)?.id", [x, y]) == "gutter-files"
    before = _width(page)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + delta, y, steps=8)
    page.mouse.up()
    assert abs(_width(page) - before - delta) <= 2, (before, _width(page), delta)
    assert int(page.evaluate("key => localStorage.getItem(key)", _WIDTH)) == round(_width(page))


def _assert_header_hit_targets(page):
    from playwright.sync_api import expect

    buttons = page.locator("#files-actions button:visible, [data-action='files-refresh']:visible")
    expect(buttons).to_have_count(4)
    hits = buttons.evaluate_all("""buttons => buttons.map(button => {
        const r = button.getBoundingClientRect();
        return [button.textContent, [.5, r.width-1].every(dx =>
            button.contains(document.elementFromPoint(r.x+dx, r.y+r.height/2)))];
    })""")
    assert all(hit for _, hit in hits), hits


def test_edge_file_gutter_drags_to_bottom_persists_and_cannot_hit_on_mobile(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        for index in range(90):
            _make_file(ws, f"row-{index:02}.txt", f"row {index}\n")
        page = ws.open_page()
        gutter = page.locator(_GUTTER)
        expect(gutter).to_be_visible()
        _assert_header_hit_targets(page)
        box = gutter.bounding_box()
        _drag_gutter(page, box["y"] + box["height"] / 2, 105)
        _assert_header_hit_targets(page)
        box = gutter.bounding_box()
        listing = page.locator(_LIST)
        expect(listing.locator("li")).to_have_count(90)
        listing.hover()
        page.mouse.wheel(0, 6000)
        last = listing.locator("li").last
        page.wait_for_function("el => el.scrollTop + el.clientHeight >= el.scrollHeight - 1", arg=listing.element_handle())
        last_box = last.bounding_box()
        bottom_row_y = last_box["y"] + last_box["height"] / 2
        assert box["height"] - (bottom_row_y - box["y"]) < 65, (box, last_box)
        _drag_gutter(page, bottom_row_y, -58)
        _assert_header_hit_targets(page)
        saved = _width(page)
        page.reload(wait_until="domcontentloaded")
        expect(gutter).to_be_visible()
        expect(gutter).to_have_attribute("aria-valuemin", "140")
        assert _width(page) == saved
        assert page.evaluate("key => localStorage.getItem(key)", _WIDTH) == str(round(saved))

        # Same page and origin: changing the responsive layout must not erase desktop storage.
        for width in (820, 390):
            page.set_viewport_size({"width": width, "height": 850})
            expect(gutter).to_be_hidden()
            page.locator("#tabs [data-pane='files']").click()
            expect(page.locator(_FILES)).to_be_visible()
            assert gutter.bounding_box() is None
            assert not page.evaluate("""() => [80,400,800].some(y =>
                document.elementsFromPoint(innerWidth-3,y).some(el => el.id === 'gutter-files'))""")
            page.mouse.move(width - 3, 400)
            page.mouse.down()
            page.mouse.move(width - 103, 400, steps=6)
            page.mouse.up()
            assert page.evaluate("key => localStorage.getItem(key)", _WIDTH) == str(round(saved))
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(gutter).to_be_visible()
        assert _width(page) == saved


def _private_session_launcher(ws):
    # Keep the real action endpoints, claude-select and tmux. Replace only the leaf
    # supervisor: its argument/CWD receipt proves exactly what would have been launched.
    launcher = ws.root / "fixture-session-launcher"
    launcher.write_text("#!/bin/sh\nprintf 'cwd=%s\\n' \"$PWD\"\nprintf '%s\\n' \"$@\"\nexec /bin/sh\n", encoding="utf-8")
    launcher.chmod(0o700)
    return launcher


def _open_session_page(ws, launcher):
    from playwright.sync_api import expect

    page = ws.open_page()
    expect_terminal_connected(page)
    expect(page.locator("#winstrip [data-win-index]").first).to_be_visible(timeout=10000)
    ws.tmux("set-environment", "-g", "CLAUDE_SELECT_SUPERVISOR", shlex.quote(str(launcher)))
    # Keep a second shell window: the real launch path removes the initial menu window.
    ws.tmux("new-window", "-t", "=code:", "-n", "fixture-shell", "/bin/sh")
    return page


def _active_private_window(ws):
    return int(ws.tmux("display-message", "-p", "-t", "=code:", "#{window_index}").stdout.strip())


def _launcher_receipt(ws, page, index, project, mode, sid=None):
    expected = [f"cwd={project}", "enter", "--cwd", str(project), "--mode", mode]
    if sid:
        expected.extend(["--session-id", sid])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        output = ws.tmux("capture-pane", "-p", "-J", "-t", f"=code:{index}").stdout.splitlines()
        if all(line in output for line in expected):
            start = output.index(expected[0])
            assert output[start:start + len(expected)] == expected, output
            return
        page.wait_for_timeout(35)
    assert False, (expected, output)


def test_edge_quickcreate_folder_collision_upload_rename_and_new_session(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        page = _open_session_page(ws, _private_session_launcher(ws))
        folder = _action(page, "new-folder")
        name = page.locator("[data-role='folder-name']")
        project = ws.docs / "project"
        for status in (201, 409):
            folder.click()
            expect(name).to_be_focused()
            name.fill(project.name)
            with page.expect_response(lambda res: _path(res, "/api/folders")) as created:
                name.press("Enter")
            assert created.value.request.post_data_json == {"rel": "", "name": project.name}
            assert created.value.status == status, created.value.json()
            assert project.is_dir()
            if status == 201:
                assert created.value.json() == {"ok": True, "rel": "project"}
                expect(name).to_be_hidden()
                expect(page.locator(_TOAST)).to_have_text("已创建文件夹：project")
                expect(_file(page, "project")).to_be_visible()
            else:
                assert created.value.json()["why"] == "exists"
                expect(name).to_have_value("project")
                expect(page.locator(_TOAST)).to_have_text("未能确认创建文件夹：该目录中已有同名条目")
                name.press("Escape")
                expect(name).to_be_hidden()
        _file(page, "project").click()
        expect(page.locator(".ws-breadcrumb")).to_contain_text("project")
        for content, published in [(b"original\n", "upload.txt"), (b"collision\n", "upload (2).txt")]:
            with page.expect_file_chooser() as chooser:
                _action(page, "upload").click()
            with page.expect_response(lambda res: _path(res, "/api/upload")) as uploaded:
                chooser.value.set_files({"name": "upload.txt", "mimeType": "text/plain", "buffer": content})
            assert uploaded.value.ok and uploaded.value.json() == {
                "ok": True, "name": published, "rel": f"project/{published}",
                "bytes": len(content), "renamed": published != "upload.txt",
            }
            assert _query(uploaded.value, "path") == "project" and _query(uploaded.value, "name") == "upload.txt"
            expect(_file(page, f"project/{published}")).to_be_visible()
            expect(page.locator(_TOAST)).to_have_text("已上传 1 个文件")
            assert (project / published).read_bytes() == content
        assert (project / "upload.txt").read_bytes() == b"original\n"
        with page.expect_response(lambda res: _path(res, "/api/sessions/new")) as new:
            _action(page, "new-session").click()
        assert new.value.ok and new.value.request.post_data_json == {"rel": "project"}
        result = new.value.json()
        assert result["ok"] and result["mode"] == "started", result
        _launcher_receipt(ws, page, result["i"], project, "new")
        assert _active_private_window(ws) == result["i"]
        expect(page.locator(f"#winstrip [data-win-index='{result['i']}']")).to_have_class(re.compile(r"\bis-active\b"))
        expect(_file(page, "project/upload (2).txt")).to_be_visible()


def test_edge_livewatch_times_selection_and_scroll_survive_periodic_refresh(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        now = int(time.time())
        for i in range(85):
            _make_file(ws, f"file-{i:02}.txt", f"file {i}\n", mtime=now - 125 - i)
        page = ws.open_page()
        selected = "file-38.txt"
        file = _file(page, selected)
        stamp = file.locator("time")
        timed = now - 125 - 38
        expect(stamp).to_have_attribute("datetime", datetime.fromtimestamp(timed, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        expect(stamp).to_have_attribute("title", page.evaluate("ts => new Date(ts*1000).toLocaleString()", timed))
        expect(stamp).to_have_text("2分钟前")
        file.click()
        _preview(page, selected, "file 38")
        listing = page.locator(_LIST)
        listing.hover()
        handle = listing.element_handle()
        start = listing.evaluate("el => el.scrollTop")
        page.mouse.wheel(0, 150)
        page.wait_for_function("([el, start]) => el.scrollTop === start + 150 && el.scrollTop > 500", arg=[handle, start])
        row = listing.locator("li.sel")
        expect(row).to_have_count(1)
        expect(row.locator("button")).to_have_attribute("data-rel", selected)
        # Keep the real interval; move only the clock used for the relative label.
        before = listing.evaluate("el => el.scrollTop")
        page.evaluate("() => { const now = Date.now.bind(Date); Date.now = () => now() + 7200000; }")
        _make_file(ws, "arrived-on-disk.txt", "new file\n")
        expect(_file(page, "arrived-on-disk.txt")).to_be_attached(timeout=8500)
        expect(stamp).to_have_text("2小时前")
        expect(row).to_have_attribute("aria-selected", "true")
        expect(row.locator("button")).to_have_attribute("data-rel", selected)
        assert listing.evaluate("el => el.scrollTop") == before
        _preview(page, selected, "file 38")


def _chip(page, name, menu=False):
    root = "#pvstrip-menu" if menu else "#pvstrip"
    return page.locator(f"{root} .ws-open-row").filter(has=page.get_by_text(name, exact=True))


def _preview_probe(response, names):
    if not _path(response, "/api/preview/stat") or response.request.method != "POST":
        return False
    return {item["rel"] for item in response.request.post_data_json["items"]} == set(names)


def _check_alert(locator, active=True):
    from playwright.sync_api import expect

    if active:
        expect(locator).to_have_class(_ALERT)
        expect(locator).to_have_css("background-color", _RED)
    else:
        expect(locator).not_to_have_class(_ALERT)
        expect(locator).not_to_have_css("background-color", _RED)


def _finish_preview_probe(page, receipt):
    assert receipt.ok
    states = receipt.json()["states"]
    requested = {item["id"]: item["rel"] for item in receipt.request.post_data_json["items"]}
    assert states.keys() == requested.keys()
    assert all(state["status"] == "ok" and state["ver"] for state in states.values())
    # Let the actual response-body microtasks commit the stat baseline before editing on disk.
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    return {requested[item]: state["ver"] for item, state in states.items()}


def test_edge_livewatch_cold_three_file_red_rapid_reread_and_selective_clear(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        names = [f"draft-{i}.txt" for i in (1, 2, 3)]
        for i, name in enumerate(names, 1):
            _make_file(ws, name, f"initial draft {i}\n")
        page = ws.open_page()
        for name in reversed(names):  # The cold tab must restore draft 1, but keep 2 and 3 open.
            _file(page, name).click()
            _preview(page, name, f"initial draft {names.index(name) + 1}")
        expect(page.locator("#pvstrip .ws-open-row")).to_have_count(3)
        # Separate page and JS heap, same isolated browser identity and server-side open list.
        # Starting blank also ensures the stat receipt cannot come from the previous document.
        page.close()
        page = ws.open_page(path=None)
        cold_loads = []
        page.on("request", lambda req: cold_loads.append(_query(req, "path")) if _path(req, "/api/file") else None)
        with page.expect_response(lambda res: _preview_probe(res, names)) as seeded:
            page.goto(ws.url + "/", wait_until="domcontentloaded")
            _preview(page, names[0], "initial draft 1")
        initial_versions = _finish_preview_probe(page, seeded.value)
        assert cold_loads == [names[0]], cold_loads
        expect(page.locator("#pvstrip .ws-open-row")).to_have_count(3)
        switcher, reload = page.locator("#pvstrip-trigger"), page.locator(_RELOAD)
        expect(reload).to_have_text("↺")
        for name in names:
            _check_alert(_chip(page, name), False)
        _check_alert(switcher, False)
        _check_alert(reload, False)
        # Expire the seeded probe's 1.5 s cache before edit 1; edit 2 below is deliberately within it.
        page.wait_for_timeout(1530)
        for i, name in enumerate(names, 1):
            _make_file(ws, name, f"first on-disk edit for draft {i}\n")
        for name in names:
            _check_alert(_chip(page, name))  # The actual interval sees all three changes.
        _check_alert(switcher)
        _check_alert(reload)
        expect(page.locator(_SOURCE)).to_have_text("initial draft 1")

        # Prime the metadata cache with the first edit immediately before the reload. A fresh
        # file read must fence it, so the second edit is visible to an immediate real stat POST.
        with page.expect_response(lambda res: _preview_probe(res, names)) as primed:
            _action(page, "files-refresh").click()
        first_versions = _finish_preview_probe(page, primed.value)
        assert all(first_versions[name] != initial_versions[name] for name in names)
        start = time.monotonic()
        with page.expect_response(lambda res: _path(res, "/api/file") and _query(res, "path") == names[0]) as reopened:
            reload.click()
        assert reopened.value.ok
        _preview(page, names[0], "first on-disk edit for draft 1")
        _check_alert(reload, False)
        _check_alert(_chip(page, names[0]), False)
        for name in names[1:]:
            _check_alert(_chip(page, name))
        _make_file(ws, names[0], "second edit landed just after reloading draft 1\n")
        with page.expect_response(lambda res: _preview_probe(res, names), timeout=1400) as second_probe:
            _action(page, "files-refresh").click()
        assert time.monotonic() - start < 1.5, "second edit and probe must land inside the stat TTL"
        second_versions = _finish_preview_probe(page, second_probe.value)
        assert second_versions[names[0]] != first_versions[names[0]], "rapid stat returned the pre-edit version"
        assert all(second_versions[name] == first_versions[name] for name in names[1:])
        for name in names:
            _check_alert(_chip(page, name))
        _check_alert(reload)
        _check_alert(switcher)
        expect(page.locator(_SOURCE)).to_have_text("first on-disk edit for draft 1")

        switcher.click()
        expect(page.locator("#pvstrip-menu")).to_be_visible()
        for name in names:
            _check_alert(_chip(page, name, menu=True))
        _chip(page, names[1], menu=True).locator("[data-action='select-open-file']").click()
        _preview(page, names[1], "first on-disk edit for draft 2")
        expect(page.locator("#pvstrip-menu")).to_be_hidden()
        _check_alert(_chip(page, names[0]))
        _check_alert(_chip(page, names[1]), False)
        _check_alert(_chip(page, names[2]))
        _check_alert(switcher)
        _check_alert(reload, False)


def _stub_site(handler):
    body = b"<!doctype html><title>Isolated cross-site fixture</title>"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _transcript(ws, project, sid, title, mtime):
    # Claude's projects directory escape convention. The transcript cwd anchors disambiguation.
    folder_name = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    folder = ws.home / ".claude" / "projects" / folder_name
    folder.mkdir(parents=True)
    transcript = folder / f"{sid}.jsonl"
    records = [{"type": "user", "cwd": str(project), "sessionId": sid,
                "message": {"role": "user", "content": "A synthetic transcript"}},
               {"type": "custom-title", "customTitle": title}]
    transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    os.utime(transcript, (mtime, mtime))


def test_edge_recent_sessions_resume_switch_preserve_preview_and_reject_invalid_requests(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True, stub=_stub_site) as ws:
        launcher = _private_session_launcher(ws)
        project, older = ws.docs / "research", ws.docs / "older"
        project.mkdir()
        older.mkdir()
        _make_file(ws, "research/keep-open.txt", "preview remains open\n")
        sid = "12345678-9abc-4def-8abc-1234567890ab"
        now = int(time.time())
        _transcript(ws, project, sid, "A fixture research session", now - 130)
        _transcript(ws, older, "12345678-9abc-4def-8abc-1234567890ac", "Older fixture session", now - 640)
        page = _open_session_page(ws, launcher)
        sessions = page.locator("[data-role='sessions-list']")
        expect(sessions.locator(".ws-sessions-title")).to_have_text(["A fixture research session", "Older fixture session"])
        row = sessions.locator("[data-rel='research']")
        expect(row.locator(".ws-sessions-name")).to_have_text("research")
        expect(row.locator(".ws-sessions-time")).to_have_text("2分钟前")
        row.locator(".ws-sessions-title").click()
        file = _file(page, "research/keep-open.txt")
        file.click()
        _preview(page, "keep-open.txt", "preview remains open")
        # Cycle mtime -> size -> name via the 1-tap cycling sort button.
        sort_btn = page.locator(_SORT)
        sort_btn.click()
        sort_btn.click()
        expect(sort_btn).to_have_attribute("data-sort", "name")
        expect(file).to_be_visible()
        expect(page.locator(f"{_LIST} .sel button")).to_have_attribute("data-rel", "research/keep-open.txt")
        attach = row.locator("[data-action='session-attach']")
        endpoint = "/api/sessions/reattach"
        payload = {"rel": "research", "sid": sid}
        fixture_window = _active_private_window(ws)
        expect(attach).to_have_text("恢复")
        with page.expect_response(lambda res: _path(res, endpoint)) as resumed:
            attach.click()
        assert resumed.value.ok and resumed.value.request.post_data_json == payload
        receipt = resumed.value.json()
        assert receipt["ok"] and receipt["mode"] == "resumed", receipt
        index = receipt["i"]
        _launcher_receipt(ws, page, index, project, "resume", sid)
        expect(attach).to_have_text(f"#{index}")
        expect(page.locator(_TOAST)).to_have_text("已在终端中恢复 · research")

        ws.tmux("select-window", "-t", f"=code:{fixture_window}")
        assert _active_private_window(ws) == fixture_window != index
        with page.expect_response(lambda res: _path(res, endpoint)) as switched:
            attach.click()
        assert switched.value.ok and switched.value.request.post_data_json == payload
        assert switched.value.json() == {"ok": True, "mode": "switched", "i": index}
        assert _active_private_window(ws) == index
        expect(page.locator(_TOAST)).to_have_text(f"已切换到终端 #{index} · research")
        _preview(page, "keep-open.txt", "preview remains open")
        expect(page.locator(_SORT)).to_have_attribute("data-sort", "name")
        expect(page.locator(f"{_LIST} .sel button")).to_have_attribute("data-rel", "research/keep-open.txt")

        bad = page.evaluate("""async ([url, payload]) => {
            const response = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
            return [response.status, await response.json()];
        }""", [endpoint, {**payload, "sid": "not-a-uuid"}])
        assert bad == [400, {"ok": False, "why": "bad_params"}]
        other = ws.open_page(path=None)
        assert other.goto(f"http://localhost:{urlsplit(ws.stub_url).port}/").ok
        # Playwright's request headers omit some browser-managed Sec-* headers. Read
        # the wire value from CDP extra-info, as in the shell fetch-metadata tests.
        cdp = other.context.new_cdp_session(other)
        ids, headers = [], {}
        cdp.on("Network.requestWillBeSent", lambda event: ids.append(event["requestId"])
               if event["request"]["url"] == ws.url + endpoint else None)
        cdp.on("Network.requestWillBeSentExtraInfo", lambda event: headers.update({event["requestId"]: event["headers"]}))
        cdp.send("Network.enable")
        try:
            with other.expect_response(lambda res: _path(res, endpoint)) as denied:
                opaque = other.evaluate("""async ([url, payload]) => {
                    const response = await fetch(url, {method:'POST', mode:'no-cors', body:JSON.stringify(payload)});
                    return response.type;
                }""", [ws.url + endpoint, payload])
            assert opaque == "opaque" and denied.value.status == 403
            for _ in range(20):
                if ids and ids[0] in headers:
                    break
                other.wait_for_timeout(20)
            [request_id] = ids
            assert {key.lower(): value for key, value in headers[request_id].items()}["sec-fetch-site"] == "cross-site"
        finally:
            cdp.detach()
        assert _active_private_window(ws) == index


def test_edge_icloud_placeholder_shows_loading_and_rechecks_real_directory(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace() as ws:
        name = "dataless.txt"
        fixture = ws.docs / name
        # The server's passive probe recognizes a nonempty zero-block file as dataless.
        # Create it only in the isolated docs root; never evict or read a real iCloud file.
        fixture.touch()
        os.truncate(fixture, 128 * 1024)
        assert fixture.stat().st_size == 128 * 1024 and fixture.stat().st_blocks == 0
        page = ws.open_page(path=None)
        page.add_init_script("""(() => {
            const native = window.fetch;
            window.__directoryChecks = [];
            window.fetch = function (url, options) {
                if (new URL(url, location.href).pathname === '/api/files') {
                    window.__directoryChecks.push({cache:options?.cache ?? null, url:String(url)});
                }
                return Reflect.apply(native, this, arguments);
            };
        })();""")
        with page.expect_response(lambda res: _path(res, "/api/files")) as initial:
            page.goto(ws.url + "/", wait_until="domcontentloaded")
        assert initial.value.ok and initial.value.json()["items"][0]["cloud"] is True
        row = _file(page, name)
        icon = row.locator(".ws-file-icon")
        expect(icon).to_have_text("☁️")
        held = []

        def hold_download(route):
            assert _query(route.request, "path") == name
            held.append(route)

        # Pause the outgoing real download so Edge must visibly paint the cloud-specific
        # loading state. Simulate provider completion by filling the sparse file, then
        # release the original request unchanged to the real Workspace server.
        page.route("**/api/file?*", hold_download, times=1)
        row.click()
        status = page.locator("[data-role='preview-status']")
        expect(status).to_be_visible()
        expect(status).to_have_text("正在从 iCloud 下载…")
        expect(icon).to_have_text("☁️")
        assert page.evaluate("window.__directoryChecks.filter(call => call.cache === 'no-store')") == []
        with page.expect_request(lambda req: _path(req, "/api/files") and req.method == "GET") as recheck:
            fixture.write_text("provider completed fixture contents\n", encoding="utf-8")
            assert fixture.stat().st_blocks > 0
            assert len(held) == 1
            held[0].continue_()
        assert _query(recheck.value, "rel") == "" and _query(recheck.value, "sort") == "mtime"
        response = recheck.value.response()
        assert response and response.ok and response.json()["items"][0]["cloud"] is False
        checks = page.evaluate("window.__directoryChecks.filter(call => call.cache === 'no-store')")
        assert len(checks) == 1 and checks[0]["url"] == "/api/files?rel=&sort=mtime", checks
        _preview(page, name, "provider completed fixture contents")
        expect(icon).to_have_text("📄")
        expect(status).to_be_hidden()


def test_edge_recent_sessions_pins_open_windows_by_index_and_highlights_active(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        launcher = _private_session_launcher(ws)
        newest_closed = ws.docs / "newest_closed"
        open_low = ws.docs / "open_low"
        open_high = ws.docs / "open_high"
        for folder in (newest_closed, open_low, open_high):
            folder.mkdir()
        now = int(time.time())
        sid_closed = "12345678-9abc-4def-8abc-123456789001"
        sid_low = "12345678-9abc-4def-8abc-123456789002"
        sid_high = "12345678-9abc-4def-8abc-123456789003"
        _transcript(ws, newest_closed, sid_closed, "Closed newest session", now - 20)
        _transcript(ws, open_low, sid_low, "Older open session low", now - 3600)
        _transcript(ws, open_high, sid_high, "Older open session high", now - 1800)

        page = ws.open_page()
        expect_terminal_connected(page)
        ws.tmux("set-environment", "-g", "CLAUDE_SELECT_SUPERVISOR", shlex.quote(str(launcher)))
        sessions = page.locator("[data-role='sessions-list']")
        expect(sessions.locator(".ws-sessions-item")).to_have_count(3, timeout=10000)
        # Before opening any tmux window, order is mtime desc: newest_closed -> open_high -> open_low.
        expect(sessions.locator(".ws-sessions-item").nth(0)).to_have_attribute("data-rel", "newest_closed")

        # Open `open_low`, then `open_high` (note: killing the initial launcher frees slot #1).
        with page.expect_response(lambda res: _path(res, "/api/sessions/reattach")) as r_low:
            sessions.locator("[data-rel='open_low'] [data-action='session-attach']").click()
        low_i = r_low.value.json()["i"]
        with page.expect_response(lambda res: _path(res, "/api/sessions/reattach")) as r_high:
            sessions.locator("[data-rel='open_high'] [data-action='session-attach']").click()
        high_i = r_high.value.json()["i"]
        assert low_i != high_i
        ordered_open = sorted([(low_i, "open_low"), (high_i, "open_high")], key=lambda pair: pair[0])

        # Both open sessions are pinned ahead of `newest_closed` in fixed ascending window-index order!
        expect(sessions.locator(".ws-sessions-item").nth(0)).to_have_attribute("data-rel", ordered_open[0][1], timeout=10000)
        expect(sessions.locator(".ws-sessions-item").nth(1)).to_have_attribute("data-rel", ordered_open[1][1])
        expect(sessions.locator(".ws-sessions-item").nth(2)).to_have_attribute("data-rel", "newest_closed")
        row_low = sessions.locator("[data-rel='open_low']")
        row_high = sessions.locator("[data-rel='open_high']")
        row_closed = sessions.locator("[data-rel='newest_closed']")
        expect(row_high).to_have_class(re.compile(r"\bis-open\b"))
        expect(row_high).to_have_class(re.compile(r"\bis-active\b"))
        expect(row_low).to_have_class(re.compile(r"\bis-open\b"))
        expect(row_low).not_to_have_class(re.compile(r"\bis-active\b"))
        expect(row_closed).not_to_have_class(re.compile(r"\bis-open\b"))

        # Switching active window to `low_i` moves the active highlight to `open_low` WITHOUT reordering!
        with page.expect_response(lambda res: _path(res, "/api/sessions/reattach")) as sw:
            row_low.locator("[data-action='session-attach']").click()
        assert sw.value.json() == {"ok": True, "mode": "switched", "i": low_i}
        expect(sessions.locator(".ws-sessions-item").nth(0)).to_have_attribute("data-rel", ordered_open[0][1])
        expect(sessions.locator(".ws-sessions-item").nth(1)).to_have_attribute("data-rel", ordered_open[1][1])
        expect(row_low).to_have_class(re.compile(r"\bis-active\b"))
        expect(row_high).not_to_have_class(re.compile(r"\bis-active\b"))


def test_edge_desktop_notifications_fallback_to_live_sse_and_receive_bell(edge_workspace):
    import urllib.request
    from playwright.sync_api import expect

    with edge_workspace(enable=("notifications",)) as ws:
        page = ws.open_page(path=None)
        page.add_init_script("""(() => {
            window.__shownNotifications = [];
            function RecordedNotification(title, options = {}) {
                window.__shownNotifications.push({ title, options });
                this.title = title;
                this.options = options;
                this.close = () => {};
            }
            Object.defineProperty(RecordedNotification, 'permission', { get: () => 'granted' });
            RecordedNotification.requestPermission = async () => 'granted';
            window.Notification = RecordedNotification;
            try { delete window.PushManager; } catch { Object.defineProperty(window, 'PushManager', { value: undefined }); }
        })();""")
        page.goto(ws.url + "/", wait_until="domcontentloaded")
        expect_terminal_connected(page)
        btn = page.locator("#push-toggle")
        expect(btn).to_be_visible(timeout=10000)
        expect(btn).to_have_text("🔕")

        with page.expect_response(lambda res: _path(res, "/api/push/test") and res.request.method == "POST") as tested:
            btn.click()
        assert tested.value.ok and tested.value.json()["mode"] == "live" and tested.value.json()["ok"] is True
        expect(btn).to_have_text("🔔")
        expect(btn).to_have_attribute("data-notify-mode", "live")
        page.wait_for_function("() => window.__shownNotifications.length >= 1", timeout=5000)
        first_notice = page.evaluate("() => window.__shownNotifications[0]")
        assert first_notice["title"]

        req = urllib.request.Request(f"{ws.url}/api/push/bell?p=/work/edge-desktop&w=win-e", method="POST", data=b"")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        page.wait_for_function("() => window.__shownNotifications.length >= 2", timeout=5000)
        bell_notice = page.evaluate("() => window.__shownNotifications[1]")
        assert "edge-desktop" in bell_notice["title"] or "edge-desktop" in str(bell_notice["options"])

        btn.click()
        expect(btn).to_have_text("🔕")


def test_edge_winstrip_compact_button_appears_on_gap_and_renumbers_live_tmux(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        p1, p2, p4 = ws.docs / "proj1", ws.docs / "proj2", ws.docs / "proj4"
        for p in (p1, p2, p4):
            p.mkdir()
        page = ws.open_page()
        expect_terminal_connected(page)
        ws.tmux("set", "-g", "base-index", "1")
        ws.tmux("new-window", "-d", "-t", "=code:2", "-n", "win-two", "/bin/sh")
        ws.tmux("new-window", "-d", "-t", "=code:4", "-n", "win-four", "/bin/sh")
        ws.tmux("set-option", "-w", "-t", "=code:1", "@proj", str(p1))
        ws.tmux("set-option", "-w", "-t", "=code:2", "@proj", str(p2))
        ws.tmux("set-option", "-w", "-t", "=code:4", "@proj", str(p4))

        page.reload(wait_until="domcontentloaded")
        expect_terminal_connected(page)
        # In default 3-column desktop view, the Recent Sessions header shows the compact button cleanly.
        sessions_compact = page.locator(".ws-sessions-hd [data-action='tmux-compact']")
        expect(sessions_compact).to_be_visible(timeout=10000)

        with page.expect_response(lambda res: _path(res, "/api/tmux/compact") and res.request.method == "POST") as compacted:
            sessions_compact.click()
        assert compacted.value.ok and compacted.value.json() == {"ok": True}

        # After compaction, tmux indices are strictly sequential 1, 2, 3 and the compact button hides.
        expect(sessions_compact).to_be_hidden(timeout=10000)
        after = [line.strip() for line in ws.tmux("list-windows", "-t", "=code", "-F", "#{window_index}").stdout.splitlines() if line.strip()]
        assert after == ["1", "2", "3"]


def test_edge_tmux_watch_realtime_red_green_latency(edge_workspace):
    from playwright.sync_api import expect

    with edge_workspace(use_tmux=True) as ws:
        page = ws.open_page(path=None)
        page.add_init_script("""(() => {
            if (window === window.top) localStorage.setItem('filesoff', '1');
            window.__tmuxHttpPolls = 0;
            window.__tmuxWatchEvents = 0;
            const origFetch = window.fetch.bind(window);
            window.fetch = function (input, init) {
                const url = typeof input === 'string' ? input : (input?.url || '');
                if (new URL(url, location.href).pathname === '/api/tmux/windows') {
                    window.__tmuxHttpPolls += 1;
                }
                return origFetch(input, init);
            };
            const OrigES = window.EventSource;
            window.EventSource = class TrackedES extends OrigES {
                constructor(url, cfg) {
                    super(url, cfg);
                    if (new URL(url, location.href).pathname === '/api/tmux/watch') {
                        this.addEventListener('watch_sync', () => { window.__tmuxWatchEvents += 1; });
                        this.addEventListener('message', () => { window.__tmuxWatchEvents += 1; });
                    }
                }
            };
        })();""")
        page.goto(ws.url + "/", wait_until="domcontentloaded")
        expect_terminal_connected(page)
        ws.tmux("set", "-g", "base-index", "1")
        ws.tmux("new-window", "-d", "-t", "=code:2", "-n", "win-alpha", "/bin/sh")
        ws.tmux("new-window", "-d", "-t", "=code:3", "-n", "win-beta", "/bin/sh")
        ws.tmux("kill-window", "-t", "=code:1")
        ws.tmux("select-window", "-t", "=code:2")

        strip = page.locator("#winstrip")
        win2 = strip.locator("[data-win-index='2']")
        win3 = strip.locator("[data-win-index='3']")
        expect(win2).to_have_class(re.compile(r"\bis-active\b"), timeout=10000)
        expect(win3).to_be_visible(timeout=10000)
        page.wait_for_function("() => window.__tmuxWatchEvents >= 1", timeout=5000)

        polls_before = page.evaluate("() => window.__tmuxHttpPolls")

        # 1. Real-time green active switch via tmux wait-for [80] -> /api/tmux/watch SSE (far below 4s poll).
        t0 = time.monotonic()
        ws.tmux("select-window", "-t", "=code:3")
        expect(win3).to_have_class(re.compile(r"\bis-active\b"), timeout=2000)
        expect(win2).not_to_have_class(re.compile(r"\bis-active\b"), timeout=2000)
        switch_ms = (time.monotonic() - t0) * 1000.0
        assert switch_ms < 1000.0, f"expected real-time green switch <1000ms, got {switch_ms:.1f}ms"

        # 2. Real-time red bell highlight on background window #2 via alert-bell[80] -> SSE.
        t1 = time.monotonic()
        ws.tmux("send-keys", "-t", "=code:2", "printf '\\a'", "Enter")
        expect(win2).to_have_class(_ALERT, timeout=2000)
        bell_ms = (time.monotonic() - t1) * 1000.0
        assert bell_ms < 1000.0, f"expected real-time red bell <1000ms, got {bell_ms:.1f}ms"

        # Zero fallback HTTP /api/tmux/windows polls fired while SSE was open.
        assert page.evaluate("() => window.__tmuxHttpPolls") == polls_before
