"""Exercise overlapping inbox GETs in Chrome; allow only the exact synthetic mark-read POST."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest


def scenario(client, account, owner, origin, lang):
    from django.urls import reverse

    from apps.analytics.signals import suppress_analytics_backfills
    from apps.inbox.tests.test_bulk_selection import incoming
    from apps.members.models import WorkspaceMembership
    from apps.social_accounts.models import SocialAccount

    WorkspaceMembership.objects.create(workspace=account.workspace, user=owner, workspace_role="owner")
    with suppress_analytics_backfills():
        other_platform, other_account = [
            SocialAccount.objects.create(workspace=account.workspace, platform=p, account_platform_id=label)
            for p, label in [("instagram", "second-platform"), ("facebook", "excluded-page")]
        ]
    ids = {}
    for label, page, state, assignee, body in (
        ("match", account, "unread", owner, "Needle & thread"),
        ("other-text", account, "unread", owner, "Different text"),
        ("already-open", account, "open", owner, "Needle & thread"),
        ("other-platform", other_platform, "unread", owner, "Needle & thread"),
        ("excluded-account", other_account, "unread", owner, "Needle & thread"),
        ("not-mine", account, "unread", None, "Needle & thread"),
        ("other-unassigned", other_platform, "unread", None, "Needle & thread"),
    ):
        row = incoming(
            page, label, sender_name=label, message_type="comment", status=state, assigned_to=assignee, body=body
        )
        ids[label] = str(row.pk)
    feed = reverse("inbox:feed", args=[account.workspace_id])
    client.force_login(owner)
    client.cookies["ui_lang"] = lang
    assert client.get(feed).status_code == 200
    return {
        "origin": origin,
        "feed": feed,
        "bulk": reverse("inbox:bulk_action", args=[account.workspace_id]),
        "accounts": [str(account.pk), str(other_platform.pk)],
        "ids": ids,
        "cookies": {key: cookie.value for key, cookie in client.cookies.items()},
        "lang": lang,
    }


def query(url):
    return parse_qs(urlsplit(url).query)


def exercise(browser, data, case, transport=None, record=lambda *args: None):
    from playwright.sync_api import expect

    origin, feed, bulk = (data[k] for k in ("origin", "feed", "bulk"))
    assert urlsplit(origin).hostname in {"127.0.0.1", "localhost"}
    base = {"account": data["accounts"], "view": ["mine"]}
    filtered = {**base, "platform": ["facebook"], "status": ["unread"]}
    allowed_ids = {data["ids"][label] for label in ("match", "other-text")}
    held, posted, blocked, errors = [], [], [], []
    allow_mark = False
    zh = data["lang"] == "zh"

    def deliver(route):
        return transport(route) if transport else route.continue_()

    def is_control(req):
        return req.method == "GET" and urlsplit(req.url).path == feed and req.headers.get("x-inbox-controls") == "true"

    def guard(route):
        req = route.request
        path = urlsplit(req.url).path
        if req.url.startswith(origin + "/"):
            if is_control(req):
                held.append(route)  # The browser emitted a real request. The test controls only delivery order.
                return
            if req.method == "GET" and (
                path in (feed, "/i18n/jsi18n/", "/notifications/unread-count/") or path.startswith("/static/")
            ):
                return deliver(route)
            if req.method == "POST" and path == bulk:
                body = parse_qs(req.post_data or "")
                if allow_mark and not posted and query(req.url) == filtered and body.get("action") == ["mark_read"]:
                    ids = body.get("message_ids", [""])[0].split(",")
                    if len(ids) == len(allowed_ids) and set(ids) == allowed_ids:
                        posted.append("mark_read")
                        return deliver(route)
        blocked.append((req.method, path))
        return route.abort("blockedbyclient")

    with browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
        context.route("**/*", guard)
        context.route_web_socket("**/*", lambda socket: socket.close())
        context.add_cookies([{"name": k, "value": v, "url": origin} for k, v in data["cookies"].items()])
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)

        def open_scope(params):
            page.goto(origin + feed + "?" + urlencode(params, doseq=True))

        open_scope(base)
        platform, status = (page.locator("#inbox-filter-" + field) for field in ("platform", "status"))
        search = page.locator("#inbox-filter-q")
        master = page.locator("#inbox-select-visible")
        mark = page.get_by_role("button", name="标记为已读" if zh else "Mark as read", exact=True)
        count = page.locator(".bulk-bar [role=status]")
        checked = page.locator("#inbox-message-list :checked")
        rows = page.locator(".inbox-row:visible .inbox-row-sender")

        def request(action):
            assert not held
            with page.expect_request(is_control):
                action()
            expect(master).to_be_disabled()
            assert len(held) == 1
            return held.pop()

        def scope(url):
            result = query(url)
            if "account" in result:
                assert result["account"] == data["accounts"]
                result["account"] = ["first", "second"]
            return result

        def displayed(params, expected_rows):
            assert query(page.url) == params
            for field, control in (("q", search), ("platform", platform), ("status", status)):
                expect(control).to_have_value(params.get(field, [""])[0])
            expect(page.locator(".inbox-tab[aria-current=page]")).to_have_id("inbox-tab-" + params["view"][0])
            assert sorted(rows.all_text_contents()) == sorted(expected_rows)
            expect(checked).to_have_count(0)
            expect(count).to_have_text("0 项已选" if zh else "0 selected")
            expect(mark).to_be_disabled()

        def settle(name, latest, params, expected_rows, older=None):
            deliver(latest)
            expect(master).to_be_enabled()
            if older:
                deliver(older)  # A late successful response must not replace the winning scope.
            record(
                name,
                {
                    "first_get": scope(older.request.url) if older else None,
                    "winning_get": scope(latest.request.url),
                    "url": scope(page.url),
                    "controls": [platform.input_value(), status.input_value(), search.input_value()],
                    "tab": page.locator(".inbox-tab[aria-current=page]").get_attribute("id"),
                    "rows": sorted(rows.all_text_contents()),
                },
            )
            assert query(latest.request.url) == params
            displayed(params, expected_rows)

        expect(page.locator("#inbox-tab-mine[aria-current=page]")).to_have_text("我的队列" if zh else "My Queue")
        expect(rows).to_have_count(4)
        if case == "filters":
            master.press("Space")
            expect(checked).to_have_count(4)
            first = request(lambda: platform.select_option("facebook"))
            assert query(first.request.url) == {**base, "platform": ["facebook"]}
            expect(checked).to_have_count(0)
            expect(mark).to_be_disabled()
            second = request(lambda: status.press("ArrowDown"))
            expect(platform).to_have_value("facebook")
            expect(status).to_have_value("unread")
            expect(rows).to_have_count(4)  # Both actions preceded replacement of the original list.
            settle("platform_then_unread", second, filtered, ["match", "other-text"], first)
            expect(status).to_be_focused()
            master.press("Space")
            expect(checked).to_have_count(2)
            allow_mark = True
            with page.expect_response(lambda response: urlsplit(response.url).path == bulk) as result:
                mark.press("Enter")
            assert result.value.status == 200
            expect(rows).to_have_count(0)
            assert posted == ["mark_read"]
            record("bulk", {"action": posted[0], "rows": ["match", "other-text"], "status": result.value.status})
        elif case == "search":
            # A single-select must not silently flatten repeated URL filters that the user hasn't edited.
            base = {**base, "type": ["comment", "mention"]}
            open_scope(base)
            page.clock.install()
            page.clock.pause_at(page.evaluate("Date.now() / 1000 + 1"))
            term = "Needle & thread"
            master.press("Space")
            search.fill(term)
            expect(master).to_be_disabled()
            assert not held  # The search debounce hasn't fired yet.
            immediate = request(lambda: status.select_option("unread"))
            shown = {**base, "q": [term], "status": ["unread"]}
            settle("search_before_debounce_then_unread", immediate, shown, ["match", "other-platform"])
            page.clock.fast_forward(400)
            assert not held  # The replaced search box must not issue a stale GET.

            # Now clear the search while the platform GET is in flight. Fail the winning request, then retry.
            master.press("Space")
            first = request(lambda: platform.select_option("facebook"))
            search.fill("")
            failed = request(lambda: page.clock.fast_forward(400))
            retry_scope = {**base, "status": ["unread"], "platform": ["facebook"]}
            assert query(failed.request.url) == retry_scope
            failed.fulfill(status=503, content_type="text/plain", body="Synthetic filter unavailable")
            expect(page.get_by_role("alert").filter(has_text="Synthetic filter unavailable")).to_be_visible()
            deliver(first)
            expect(master).to_be_enabled()
            displayed(shown, ["match", "other-platform"])
            record("503_rollback", {"attempt": scope(failed.request.url), "restored": scope(page.url), "selected": 0})
            first = request(lambda: platform.select_option("facebook"))
            search.fill("")
            retry = request(lambda: page.clock.fast_forward(400))
            settle("same_cleared_search_retry", retry, retry_scope, ["match", "other-text"], first)
            expect(search).to_be_focused()
            assert not posted
        else:
            assert case == "tabs"
            unassigned = page.locator("#inbox-tab-unassigned")
            expect(unassigned).to_have_text("未分配" if zh else "Unassigned")
            scoped_tab = {**base, "view": ["unassigned"], "platform": ["facebook"]}
            for tab_first in (True, False):
                open_scope(base)

                def tab():
                    return unassigned.press("Enter")

                def pick():
                    return platform.select_option("facebook")

                first = request(tab if tab_first else pick)
                second = request(pick if tab_first else tab)
                settle("tab_then_filter" if tab_first else "filter_then_tab", second, scoped_tab, ["not-mine"], first)
            assert not posted
        assert not held and not blocked and not errors, (blocked, errors)


def verify_statuses(data, case):
    from apps.inbox.models import InboxMessage

    by_id = {str(pk): state for pk, state in InboxMessage.objects.values_list("pk", "status")}
    assert {label: by_id[pk] for label, pk in data["ids"].items()} == {
        "match": "open" if case == "filters" else "unread",
        "other-text": "open" if case == "filters" else "unread",
        "already-open": "open",
        "other-platform": "unread",
        "excluded-account": "unread",
        "not-mine": "unread",
        "other-unassigned": "unread",
    }


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("case", ["filters", "search", "tabs"])
def test_pending_filters_compose(live_server, client, inbox_account, org_owner, lang, case):
    pw = pytest.importorskip("playwright.sync_api", reason="Desktop inbox interaction requires local Playwright/Chrome")
    data = scenario(client, inbox_account, org_owner, live_server.url, lang)
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome",
            args=[
                "--no-proxy-server",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
            ],
        )
        exercise(browser, data, case)
        browser.close()
    verify_statuses(data, case)
