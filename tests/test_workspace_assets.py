"""A slow third-party host must not block a workspace page's first paint or controls."""

from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.contrib.staticfiles import finders
from django.urls import reverse


class _PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.urls.append(attrs["src"])
        elif tag == "link" and "stylesheet" in (attrs.get("rel") or "").split():
            self.urls.append(attrs["href"])


def test_workspace_loads_styles_and_controls_without_a_public_cdn(client, user, settings):
    user.refresh_from_db()
    client.force_login(user)
    response = client.get(reverse("inbox:feed", kwargs={"workspace_id": user.last_workspace_id}))
    assert response.status_code == 200
    assets = _PageAssets()
    assets.feed(response.content.decode())
    assert not [url for url in assets.urls if urlsplit(url).netloc]

    # A local URL alone cannot load a widget if its distribution file is missing.
    libraries = {"flatpickr.min.css", "flatpickr.min.js", "zh.js", "chart.umd.js", "Sortable.min.js"}
    matches = {url.rsplit("/", 1)[-1]: url for url in assets.urls if url.rsplit("/", 1)[-1] in libraries}
    assert set(matches) == libraries
    for url in matches.values():
        assert url.startswith(settings.STATIC_URL)
        assert finders.find(url.removeprefix(settings.STATIC_URL)), url
