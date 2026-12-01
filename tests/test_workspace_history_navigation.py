"""History entries must restore working documents, not serialized Alpine instances.

The browser regression uses pytest-django's isolated live_server, Playwright and
local Chrome. It needs the built workspace stylesheet, just like the application.
"""

import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit


class _HtmxConfig(HTMLParser):
    def __init__(self):
        super().__init__()
        self.configs = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("name") == "htmx-config":
            content = attrs.get("content")
            assert content, "The HTMX config meta needs JSON content"
            self.configs.append(json.loads(content))


def _pages(user):
    from django.urls import reverse

    user.refresh_from_db()
    ws = {"workspace_id": user.last_workspace_id}
    return {
        "calendar": reverse("calendar:calendar", kwargs=ws),
        "inbox": reverse("inbox:feed", kwargs=ws),
        "notifications": reverse("notifications:list"),
    }


def test_authenticated_shell_history_policy(client, user):
    from django.urls import reverse

    # Anonymous pages share base.html but don't have the live workspace shell.
    login = client.get(reverse("account_login"))
    assert login.status_code == 200
    public = _HtmxConfig()
    public.feed(login.content.decode().partition("</head>")[0])
    assert all("historyCacheSize" not in config and "refreshOnHistoryMiss" not in config for config in public.configs)

    client.force_login(user)
    filters = {
        "calendar": {"mode": "list", "tab": "queue"},
        "inbox": {"view": "mine"},
        "notifications": {"read_status": "unread"},
    }
    for kind, path in _pages(user).items():
        # These are bookmarkable pages; ordinary HX filter GETs intentionally aren't.
        response = client.get(path, filters[kind])
        assert response.status_code == 200
        meta = _HtmxConfig()
        meta.feed(response.content.decode().partition("</head>")[0])
        assert len(meta.configs) == 1, path
        config = meta.configs[0]
        assert config["historyCacheSize"] == 0 and config["refreshOnHistoryMiss"] is True
        assert config.get("historyEnabled", True) is True  # The filter URL must still be pushed.
        params = dict(filters[kind], _switch_mode="1") if kind == "calendar" else filters[kind]
        fragment = client.get(path, params, HTTP_HX_REQUEST="true")
        assert fragment.status_code == 200 and b"<main" not in fragment.content


def _round_trip(page, kind, url):
    from playwright.sync_api import expect

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type in ("error", "warning") else None)
    start = url + "?mode=calendar&view=month" if kind == "calendar" else url
    page.goto(start)
    page.wait_for_function(
        "window.htmx && window.Alpine && !document.querySelector('#workspace-sidebar').classList.contains('sidebar-initial')"
    )
    main = page.locator("main")
    active = re.compile(r"\bactive\b")
    if kind == "calendar":
        control = main.locator('button.view-btn[hx-get*="mode=list"]')
        original = main.locator('#calendar-content[data-view="month"]')
        filtered = main.locator("#publish-body #tab-content")
        query = {"mode": ["list"], "tab": ["queue"]}
    elif kind == "inbox":
        control = main.locator('a.inbox-tab[href*="view=mine"]')
        original = main.locator("a.inbox-tab").first
        filtered = main.locator("#inbox-message-list")
        query = {"view": ["mine"]}
    else:
        control = main.locator("#filter-read-status")
        original = filtered = main.locator("#notification-history-list")
        query = {"read_status": ["unread"]}

    expect(original).to_be_visible()
    initial_text = original.inner_text() if kind == "notifications" else ""
    document_start = page.evaluate("performance.timeOrigin")
    with page.expect_response(lambda r: r.request.resource_type == "xhr" and r.url.partition("?")[0] == url) as get:
        if kind == "notifications":
            control.select_option("unread")
        else:
            control.click()
    assert get.value.request.method == "GET" and get.value.status == 200
    page.wait_for_url(lambda value: parse_qs(urlsplit(value).query) == query)
    filtered_url = page.url
    assert filtered_url.partition("?")[0] == url
    assert page.evaluate("performance.timeOrigin") == document_start  # Ordinary filter still swaps in place.
    expect(filtered).to_be_visible()
    if kind == "notifications":
        # The list, not just the native select, must really change.
        expect(filtered).not_to_have_text(initial_text, use_inner_text=True)
    filtered_text = filtered.inner_text() if kind == "notifications" else ""

    page.evaluate("history.back()")
    expect(page).to_have_url(start)
    expect(original).to_be_visible()
    if kind == "notifications":
        expect(control).to_have_value("")
        expect(original).to_have_text(initial_text, use_inner_text=True)
    elif kind == "inbox":
        expect(original).to_have_class(active)
    else:
        expect(main.locator('button.view-btn[hx-get*="mode=calendar"]')).to_have_class(active)

    # The sidebar must actually handle input after Back, not just exist in the DOM.
    sidebar = page.locator("#workspace-sidebar")
    menu = sidebar.locator('[x-show="wsOpen"]')
    switcher = sidebar.locator(".sidebar-ws-btn")
    expect(menu).to_be_hidden()
    switcher.click()
    expect(menu).to_be_visible()
    switcher.click()
    expect(menu).to_be_hidden()

    page.evaluate("history.forward()")
    expect(page).to_have_url(filtered_url)
    expect(filtered).to_be_visible()
    if kind == "notifications":
        expect(control).to_have_value("unread")
        expect(filtered).to_have_text(filtered_text, use_inner_text=True)
    else:
        expect(control).to_have_class(active)
    assert not errors, (kind, errors)


def test_workspace_filters_survive_browser_history(live_server, client, user, settings):
    import pytest

    pw = pytest.importorskip("playwright.sync_api", reason="Real-browser history regression requires Playwright")
    pages = _pages(user)
    client.force_login(user)
    origin = live_server.url
    assert urlsplit(origin).hostname in {"localhost", "127.0.0.1"}
    allowed_paths = {*pages.values(), "/i18n/jsi18n/", "/notifications/unread-count/"}
    denied = []

    def guard(route):
        req = route.request
        path = urlsplit(req.url).path
        if (
            req.method in {"GET", "HEAD"}
            and req.url.startswith(origin + "/")
            and (path in allowed_paths or path.startswith("/static/"))
        ):
            route.continue_()
        else:
            denied.append((req.method, path))
            route.abort("blockedbyclient")

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome",
            args=[
                "--no-proxy-server",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
            ],
        )
        for kind, path in pages.items():
            with browser.new_context(service_workers="block", accept_downloads=False) as context:
                context.route("**/*", guard)
                context.route_web_socket("**/*", lambda socket: socket.close())
                name = settings.SESSION_COOKIE_NAME
                context.add_cookies([{"name": name, "value": client.cookies[name].value, "url": origin}])
                _round_trip(context.new_page(), kind, origin + path)
        browser.close()
    assert not denied
