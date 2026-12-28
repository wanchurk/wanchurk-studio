"""Real desktop interaction on pytest-django's isolated live server; only local mark-read POSTs are allowed."""

from contextlib import contextmanager
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4


def scenario(client, account, owner, origin, monkeypatch):
    from django.urls import reverse

    from apps.inbox.tests.test_bulk_selection import incoming
    from apps.members.models import WorkspaceMembership
    from apps.social_accounts.models import SocialAccount

    monkeypatch.setattr("apps.inbox.views.MESSAGES_PER_PAGE", 3)
    WorkspaceMembership.objects.create(workspace=account.workspace, user=owner, workspace_role="owner")
    client.force_login(owner)
    first = incoming(account, "customer-a", sender_name="Customer A")
    other = incoming(
        account, "customer-b", sender_name="Customer B", received_at=first.received_at - timedelta(minutes=1)
    )
    archived = incoming(account, "customer-a", message_type="comment", status="archived")
    hidden_account = SocialAccount.objects.create(
        workspace=account.workspace, platform="facebook", account_platform_id="second"
    )
    hidden = incoming(hidden_account, "customer-a")
    feed = reverse("inbox:feed", args=[account.workspace_id])
    assert client.get(feed).status_code == 200  # Create a CSRF cookie as well as the synthetic user's session.
    data = {
        "origin": origin,
        "feed": feed,
        "bulk": reverse("inbox:bulk_action", args=[account.workspace_id]),
        "query": f"?account={account.pk}",
        "cookies": {k: c.value for k, c in client.cookies.items()},
        "a": str(first.pk),
        "b": str(other.pk),
        "c": str(archived.pk),
        "hidden": str(hidden.pk),
        "new": str(uuid4()),
        "replacement": str(uuid4()),
    }

    def append():
        incoming(
            account,
            "customer-a",
            id=data["new"],
            sender_name="Customer A",
            received_at=first.received_at + timedelta(minutes=1),
        )
        incoming(
            account,
            "replacement",
            id=data["replacement"],
            status="open",
            received_at=first.received_at + timedelta(minutes=2),
        )

    return data, append


def mouse_click(page, control):
    # Playwright's locator.click waits for disabled controls to become enabled. A desktop user can click now.
    rect = control.bounding_box()
    assert rect is not None
    page.mouse.click(rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2)


@contextmanager
def intercepted_marks(page, data):
    pattern = data["origin"] + data["bulk"] + "**"
    posted = []

    def stub_mark(route):
        body = parse_qs(route.request.post_data or "")
        assert route.request.method == "POST" and body["action"] == ["mark_read"]
        posted.append((urlsplit(route.request.url).query, body["message_ids"]))
        route.fulfill(status=204)  # Even on RED, an out-of-scope action never reaches the server.

    page.route(pattern, stub_mark)
    try:
        yield posted
    finally:
        page.unroute(pattern, stub_mark)


def exercise_filter_change(page, data, errors, posted):
    from playwright.sync_api import expect

    initial = page.url
    bar = page.locator(".bulk-bar")
    master = bar.get_by_role("checkbox")
    count = bar.get_by_role("status")
    mark = bar.get_by_role("button", name="Mark as read")
    a, b, archived = (page.locator(f"#select-{data[key]}") for key in ("a", "b", "c"))
    feed_pattern = data["origin"] + data["feed"] + "?**"
    held = []

    def hold_filter(route):
        if route.request.method == "GET" and route.request.headers.get("x-inbox-controls") == "true":
            held.append(route)
        else:
            route.fallback()

    def take_filter(name, value):
        expect(b).to_be_visible()  # Old rows still on screen, not a completed/empty swap.
        assert len(held) == 1 and parse_qs(urlsplit(held[0].request.url).query)[name] == [value]
        return held.pop()

    def try_old_rows():
        mouse_click(page, b)
        mouse_click(page, mark)
        return (
            count.inner_text(),
            master.is_disabled(),
            page.locator("#inbox-message-list :checked").count(),
            bar.locator("button:enabled").count(),
        )

    locked = ("0 selected", True, 0, 0)
    page.route(feed_pattern, hold_filter)
    a.press("Space")
    expect(count).to_have_text("1 selected")
    with page.expect_request(lambda r: r.headers.get("x-inbox-controls") == "true"):
        page.locator("#inbox-filter-status").select_option("archived")
    request = take_filter("status", "archived")
    pending = try_old_rows()
    request.fallback()
    expect(a).to_have_count(0)
    assert not posted, posted
    assert pending == locked
    expect(archived).not_to_be_checked()
    expect(master).to_be_enabled()
    expect(count).to_have_text("0 selected")

    # Freeze the actual 400 ms debounce, rather than assuming the test can click fast enough.
    page.clock.install()
    page.goto(initial)
    a.press("Space")
    expect(count).to_have_text("1 selected")
    page.clock.pause_at(page.evaluate("Date.now() / 1000 + 1"))
    search = page.locator("#inbox-filter-q")
    search.fill("Customer")
    typing = try_old_rows()
    assert not held
    with page.expect_request(lambda r: r.headers.get("x-inbox-controls") == "true"):
        page.clock.fast_forward(400)
    superseded = take_filter("q", "Customer")
    pending = try_old_rows()
    previous_errors = len(errors)
    search.fill("Customer B")  # Cancels the first XHR before the next debounce fires.
    superseded.fulfill(status=204)  # A late response must not unlock the old rows.
    retyping = try_old_rows()
    assert not held
    with page.expect_request(lambda r: r.headers.get("x-inbox-controls") == "true"):
        page.clock.fast_forward(400)
    page.clock.resume()
    aborted = errors[previous_errors:]
    assert set(aborted) <= {"htmx:afterRequest", "htmx:sendAbort"}, aborted
    del errors[previous_errors:]
    take_filter("q", "Customer B").fulfill(status=503, content_type="text/plain", body="Synthetic filter unavailable")
    expect(page.get_by_role("alert").filter(has_text="Synthetic filter unavailable")).to_be_visible()
    expected_503 = (
        "Failed to load resource: the server responded with a status of 503",
        "Response Status Error Code 503 from " + data["feed"],
    )
    assert all(msg.startswith(expected_503) for msg in errors[previous_errors:]), errors[previous_errors:]
    del errors[previous_errors:]
    expect(search).to_have_value("")  # The shown controls, old rows and actionable scope agree again.
    expect(master).to_be_enabled()
    expect(a).not_to_be_checked()
    a.press("Space")
    expect(count).to_have_text("1 selected")
    with page.expect_request(lambda r: r.headers.get("x-inbox-controls") == "true"):
        search.fill("Customer B")  # Retrying the identical search must work, even when pasted at once.
    take_filter("q", "Customer B").fallback()
    expect(a).to_have_count(0)
    assert not posted, posted
    assert typing == pending == retyping == locked
    expect(b).not_to_be_checked()
    expect(master).to_be_enabled()
    page.unroute(feed_pattern, hold_filter)
    page.goto(initial)


def exercise_ineligible_rows(page, data, posted):
    from playwright.sync_api import expect

    bar = page.locator(".bulk-bar")
    master, count = bar.get_by_role("checkbox"), bar.get_by_role("status")
    mark, clear = (bar.get_by_role("button", name=name) for name in ("Mark as read", "Clear selection"))
    row = page.locator(f"#msg-{data['b']}")
    b = row.get_by_role("checkbox", include_hidden=True)
    expected = []
    for target, attr, value in (
        (row, "aria-hidden", "true"),
        (row, "aria-disabled", "true"),
        (row, "hidden", ""),
        (row, "inert", ""),
        (row, "style", "display: none"),
        (row, "style", "visibility: hidden"),
        (row, "style", "opacity: 0"),
        (b, "disabled", ""),
    ):
        master.press("Space")
        expect(count).to_have_text("3 selected")
        target.evaluate("(el, [attr, value]) => el.setAttribute(attr, value)", [attr, value])
        before_action = (count.inner_text(), b.is_checked())
        with page.expect_response(lambda r: urlsplit(r.url).path == data["bulk"]):
            mark.press("Enter")
        expected.append((data["query"][1:], [data["a"]]))
        assert posted == expected, (attr, value, posted)
        assert before_action == ("2 selected", False), (attr, value, before_action)
        expect(count).to_have_text("0 selected")
        master.press("Space")
        expect(count).to_have_text("2 selected")
        expect(b).not_to_be_checked()
        clear.press("Enter")
        target.evaluate("(el, attr) => el.removeAttribute(attr)", attr)
        expect(b).not_to_be_checked()
        expect(count).to_have_text("0 selected")


def exercise(browser, data, append_inbound, transport=None):
    from playwright.sync_api import expect

    origin, feed, bulk = (data[k] for k in ("origin", "feed", "bulk"))
    assert urlsplit(origin).hostname in {"127.0.0.1", "localhost"}
    gets = {feed, *(feed + data[k] + "/" for k in ("a", "b", "new")), "/i18n/jsi18n/", "/notifications/unread-count/"}
    blocked, errors, posted = [], [], []

    def guard(route):
        req = route.request
        path = urlsplit(req.url).path
        allowed = req.method == "GET" and (path in gets or path.startswith("/static/"))
        if req.method == "POST" and path == bulk:
            body = parse_qs(req.post_data or "")
            allowed = body.get("action") == ["mark_read"] and body.get("message_ids") == [data["new"]]
            posted.append((urlsplit(req.url).query, body.get("message_ids")))
        if not req.url.startswith(origin + "/") or not allowed:
            blocked.append((req.method, path))
            return route.abort("blockedbyclient")
        return transport(route) if transport else route.continue_()

    with browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
        context.route("**/*", guard)
        context.route_web_socket("**/*", lambda socket: socket.close())
        context.add_cookies([{"name": k, "value": v, "url": origin} for k, v in data["cookies"].items()])
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type in ("error", "warning") else None)
        page.goto(origin + feed + data["query"])
        with intercepted_marks(page, data) as attempts:
            exercise_filter_change(page, data, errors, attempts)
            exercise_ineligible_rows(page, data, attempts)
        bar = page.locator(".bulk-bar")
        master = bar.get_by_role("checkbox", name="Select all visible")
        count = bar.get_by_role("status")
        clear = bar.get_by_role("button", name="Clear selection")
        mark = bar.get_by_role("button", name="Mark as read")

        def row(key):
            return page.locator(f"#select-{data[key]}")

        def open_panel(key, *, click_row=False):
            # The preview is clickable without trapping the independently focusable checkbox.
            with page.expect_response(lambda r: urlsplit(r.url).path == feed and r.request.resource_type == "xhr"):
                item = page.locator(f"#msg-{data[key]}")
                if click_row:
                    item.click()
                else:
                    item.locator("a.inbox-row-sender").press("Enter")
            expect(page.locator(f'[data-panel-message="{data[key]}"]')).to_be_visible()

        expect(master).to_be_enabled()
        expect(mark).to_be_disabled()
        expect(clear).to_be_disabled()
        row("a").press("Space")
        expect(count).to_have_text("1 selected")
        assert master.evaluate("el => el.indeterminate")
        master.press("Space")
        expect(count).to_have_text("3 selected")
        expect(master).to_be_checked()
        clear.press("Enter")
        expect(count).to_have_text("0 selected")
        expect(master).not_to_be_checked()

        open_panel("a")
        page.locator('textarea[x-model="draft.replyText"]').fill("Unsaved reply A")
        page.get_by_role("button", name="Internal Note", exact=True).click()
        page.locator('textarea[x-model="draft.noteText"]').fill("Private note A")
        open_panel("b", click_row=True)
        expect(page.locator('textarea[x-model="draft.replyText"]')).to_have_value("")
        expect(page.locator('textarea[x-model="draft.noteText"]')).to_have_value("")

        row("a").press("Space")
        row("b").press("Space")
        expect(count).to_have_text("2 selected")
        append_inbound()
        page.evaluate("htmx.trigger('#inbox-message-list', 'refresh-inbox-rows')")
        expect(row("new")).to_be_checked()
        expect(row("b")).to_have_count(0)  # Fell off this page on a same-filter refresh.
        expect(row("replacement")).not_to_be_checked()
        expect(count).to_have_text("1 selected")
        row("new").press("Space")
        expect(count).to_have_text("0 selected")
        expect(mark).to_be_disabled()
        row("c").check()
        expect(mark).to_be_disabled()
        master.press("Space")
        with page.expect_response(lambda r: urlsplit(r.url).path == bulk) as result:
            mark.press("Enter")
        assert result.value.status == 200
        assert posted == [(data["query"][1:], [data["new"]])]
        expect(count).to_have_text("0 selected")
        open_panel("new")
        expect(page.locator('textarea[x-model="draft.noteText"]')).to_be_visible()
        expect(page.locator('textarea[x-model="draft.noteText"]')).to_have_value("Private note A")
        page.get_by_role("button", name="Reply", exact=True).click()
        expect(page.locator('textarea[x-model="draft.replyText"]')).to_have_value("Unsaved reply A")

        master.check()
        page.locator("#inbox-filter-status").select_option("archived")
        expect(row("new")).to_have_count(0)
        expect(row("c")).not_to_be_checked()  # Even an overlapping row starts unchecked in a new filter.
        expect(count).to_have_text("0 selected")
        page.locator("#inbox-filter-q").fill("no-synthetic-match")
        expect(page.locator("#inbox-message-list input[data-conversation-key]")).to_have_count(0)
        expect(master).to_be_disabled()
        expect(clear).to_be_disabled()
        expect(mark).to_be_disabled()
    assert not blocked and not errors, (blocked, errors)


def verify_statuses(data):
    from apps.inbox.models import InboxMessage

    assert dict(InboxMessage.objects.values_list("pk", "status")) == {
        UUID(data[k]): status
        for k, status in (
            ("a", "open"),
            ("b", "open"),
            ("new", "open"),
            ("c", "archived"),
            ("hidden", "unread"),
            ("replacement", "open"),
        )
    }


def check_unset_language(browser, data, chinese):
    """No preference is a separate case from a user who explicitly chose English."""
    from playwright.sync_api import expect

    origin = data["origin"]
    assert urlsplit(origin).hostname in {"127.0.0.1", "localhost"}
    assert "ui_lang" not in data["cookies"]
    with browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
        blocked = []

        def guard(route):
            req = route.request
            path = urlsplit(req.url).path
            allowed = path in {data["feed"], "/i18n/jsi18n/", "/notifications/unread-count/"} or path.startswith(
                "/static/"
            )
            if req.method == "GET" and req.url.startswith(origin + "/") and allowed:
                return route.continue_()
            blocked.append(req.method)
            return route.abort("blockedbyclient")

        context.route("**/*", guard)
        context.route_web_socket("**/*", lambda socket: socket.close())
        context.add_cookies([{"name": k, "value": v, "url": origin} for k, v in data["cookies"].items()])
        page = context.new_page()
        page.on("pageerror", lambda err: blocked.append("JS error"))
        page.set_default_timeout(5000)
        page.goto(origin + data["feed"] + data["query"])
        page.locator(f"#select-{data['a']}").press("Space")
        bar = page.locator(".bulk-bar")
        expect(bar.get_by_role("status")).to_have_text("1 项已选" if chinese else "1 selected")
        button = bar.get_by_role("button", name="清除选择" if chinese else "Clear selection", exact=True)
        expect(button).to_be_enabled()
        button.press("Enter")
        expect(bar.get_by_role("status")).to_have_text("0 项已选" if chinese else "0 selected")
        assert not blocked


def test_bulk_controls_keyboard_scope_and_unsaved_input(live_server, client, inbox_account, org_owner, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import pytest
    from django.conf import settings
    from django.db import connections

    pw = pytest.importorskip("playwright.sync_api", reason="Desktop inbox interaction requires local Playwright/Chrome")
    data, append = scenario(client, inbox_account, org_owner, live_server.url, monkeypatch)

    def insert_inbound():
        # Playwright drives an event loop here. Insert the two fixture rows
        # on an isolated Django connection and finish before the list refresh.
        try:
            append()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome",
            args=[
                "--no-proxy-server",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
            ],
        )
        check_unset_language(browser, data, settings.UI_LANGUAGE.lower().startswith("zh"))
        # This keyboard flow asserts English copy. Use the normal per-visitor
        # preference, not a global language override or the browser locale.
        data["cookies"]["ui_lang"] = "en"
        exercise(browser, data, lambda: writer.submit(insert_inbound).result(timeout=10))
        browser.close()
    verify_statuses(data)
