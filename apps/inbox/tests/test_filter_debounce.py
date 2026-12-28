"""An immediate filter consumes the pending search, even if it fails before the debounce."""

from urllib.parse import urlencode, urlsplit

import pytest

from apps.inbox.tests.test_filter_overlap_desktop import query, scenario, verify_statuses


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("control", ["status", "queue"])
def test_early_filter_error_does_not_replay_search(live_server, client, inbox_account, org_owner, lang, control):
    pw = pytest.importorskip("playwright.sync_api", reason="Desktop inbox requires local Playwright and Chrome")
    expect = pw.expect
    origin = live_server.url
    assert urlsplit(origin).hostname in {"localhost", "127.0.0.1"}
    data = scenario(client, inbox_account, org_owner, origin, lang)
    base = {"account": data["accounts"], "view": ["mine"], "type": ["comment", "mention"]}
    term = "Needle & thread"
    attempt = {**base, "q": [term]}
    if control == "status":
        attempt["status"] = ["unread"]
    else:
        attempt["view"] = ["unassigned"]
    feed = data["feed"]
    requests, errors = [], []

    def guard(route):
        req = route.request
        path = urlsplit(req.url).path
        if req.method == "GET" and req.url.startswith(origin + "/"):
            if path == feed and req.headers.get("x-inbox-controls") == "true":
                requests.append(query(req.url))
                if len(requests) == 1:
                    return route.fulfill(status=503, content_type="text/plain", body="Synthetic filter unavailable")
            if path in {feed, "/i18n/jsi18n/", "/notifications/unread-count/"} or path.startswith("/static/"):
                return route.continue_()
        errors.append(req.method)
        return route.abort("blockedbyclient")

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome",
            args=[
                "--no-proxy-server",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
            ],
        )
        with browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
            context.route("**/*", guard)
            context.route_web_socket("**/*", lambda ws: ws.close())
            context.add_cookies([{"name": k, "value": v, "url": origin} for k, v in data["cookies"].items()])
            page = context.new_page()
            page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
            page.set_default_timeout(5000)
            page.goto(origin + feed + "?" + urlencode(base, doseq=True))
            master = page.locator("#inbox-select-visible")
            search = page.locator("#inbox-filter-q")
            status = page.locator("#inbox-filter-status")
            checked = page.locator("#inbox-message-list :checked")
            alert = page.get_by_role("alert").filter(has_text="Synthetic filter unavailable")
            expect(master).to_be_enabled()
            page.clock.install()
            page.clock.pause_at(page.evaluate("Date.now() / 1000 + 1"))
            # Count actual HTMX dispatches synchronously, not only network callbacks.
            page.evaluate("""() => {
                window.controlReads = 0;
                document.addEventListener('htmx:beforeRequest', e => {
                    if (e.detail.requestConfig.headers['X-Inbox-Controls']) window.controlReads++;
                });
            }""")
            search.fill(term)
            expect(master).to_be_disabled()
            assert not requests
            if control == "status":
                status.select_option("unread")
            else:
                page.locator("#inbox-tab-unassigned").press("Enter")
            expect(alert).to_be_visible()
            expect(master).to_be_enabled()
            assert requests == [attempt] and query(page.url) == base
            expect(search).to_have_value("")
            expect(status).to_have_value("")
            expect(page.locator('#inbox-tab-mine[aria-current="page"]')).to_be_visible()
            master.press("Space")
            expect(checked).to_have_count(4)
            page.clock.fast_forward(401)
            assert page.evaluate("window.controlReads") == 1
            expect(alert).to_be_visible()
            expect(checked).to_have_count(4)
            assert requests == [attempt] and query(page.url) == base

            # A new edit, even of the same text, still gets one real debounced request.
            search.fill(term)
            expect(checked).to_have_count(0)
            expect(master).to_be_disabled()
            page.clock.fast_forward(399)
            assert page.evaluate("window.controlReads") == 1
            with page.expect_response(lambda r: urlsplit(r.url).path == feed and r.status == 200):
                page.clock.fast_forward(1)
            expect(master).to_be_enabled()
            expect(alert).not_to_be_visible()
            expected = {**base, "q": [term]}
            assert query(page.url) == expected and requests == [attempt, expected]
            expect(checked).to_have_count(0)
            page.clock.fast_forward(401)
            assert page.evaluate("window.controlReads") == 2
            assert not errors
        browser.close()
    verify_statuses(data, "search")
