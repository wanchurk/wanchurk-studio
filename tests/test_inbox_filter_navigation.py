"""The Social Inbox's URL, selected link and visible rows describe the same queue."""

import json
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.signals import suppress_analytics_backfills
from apps.inbox.models import InboxMessage
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

NAV_HEADERS = {"HX-Request": "true", "HX-Target": "inbox-message-list", "X-Inbox-Controls": "true"}


class FeedMarkup(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.tabs = {}
        self.filters = {}
        self.control_attributes = {}
        self.control_headers = {}
        self.rows = set()
        self.oob = set()
        self.full_page = False
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        a = {key: value or "" for key, value in attrs}
        classes = a.get("class", "").split()
        if tag == "body":
            self.full_page = True
        if a.get("id") in ("inbox-view-tabs", "inbox-filters"):
            self.control_headers[a["id"]] = {
                "HX-Request": "true",
                "HX-Target": a["hx-target"].removeprefix("#"),
                **json.loads(a["hx-headers"]),
            }
        if tag == "a" and "inbox-tab" in classes:
            queue = parse_qs(urlsplit(a["href"]).query).get("view", ["all"])[0]
            assert queue not in self.tabs
            self.tabs[queue] = a
        if tag in ("input", "select") and a.get("id", "").startswith("inbox-filter-"):
            self.filters[a["name"]] = a["hx-get"]
            self.control_attributes[a["name"]] = a
        if "inbox-row" in classes:
            self.rows.add(a["id"])
        if "hx-swap-oob" in a:
            self.oob.add(a["id"])

    def assert_queue(self, queue):
        assert set(self.tabs) == {"all", "mine", "unassigned"}
        assert [k for k, a in self.tabs.items() if "active" in a["class"].split()] == [queue]
        assert [k for k, a in self.tabs.items() if a.get("aria-current") == "page"] == [queue]


@pytest.fixture
def inbox(client, organization, org_owner):
    ws = Workspace.objects.create(organization=organization, name="Inbox navigation")
    other = Workspace.objects.create(organization=organization, name="Other workspace")
    membership = WorkspaceMembership.objects.create(
        workspace=ws, user=org_owner, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    teammate = User.objects.create_user(email="inbox-teammate@example.com")
    rows = {}
    for space in (ws, other):
        WorkspaceMembership.objects.create(
            workspace=space, user=teammate, workspace_role=WorkspaceMembership.WorkspaceRole.EDITOR
        )
        with suppress_analytics_backfills():
            account = SocialAccount.objects.create(
                workspace=space, platform="facebook", account_platform_id=str(space.pk), account_name=space.name
            )
        for label, assignee, body in (
            ("mine", org_owner, "search & match"),
            ("teammate", teammate, "search & match"),
            ("unassigned", None, "search & match"),
            ("unmatched", org_owner, "unrelated"),
        ):
            msg = InboxMessage.objects.create(
                workspace=space,
                social_account=account,
                platform_message_id=label,
                assigned_to=assignee,
                received_at=timezone.now(),
                sender_name=label,
                body=body,
            )
            if space == ws:
                rows[label] = f"msg-{msg.pk}"
    client.force_login(org_owner)
    return reverse("inbox:feed", kwargs={"workspace_id": ws.pk}), rows, membership


@pytest.mark.parametrize("queue", ["all", "mine", "unassigned"])
def test_selected_link_and_workspace_rows_match_on_page_and_htmx_swap(client, inbox, queue):
    url, rows, _ = inbox
    # Repeated filters, escaped search text and a page parameter survive queue links.
    filters = {"q": "search & match", "status": ["unread", "open"], "page": "1"}
    query = filters if queue == "all" else {**filters, "view": queue}
    page = FeedMarkup(client.get(url, query))
    headers = page.control_headers["inbox-view-tabs"]
    assert headers == page.control_headers["inbox-filters"] == NAV_HEADERS
    swap = FeedMarkup(client.get(url, query, headers=headers))
    expected = {rows["mine"], rows["teammate"], rows["unassigned"]} if queue == "all" else {rows[queue]}
    assert page.full_page and not swap.full_page
    assert "inbox-view-tabs" not in page.oob and "inbox-view-tabs" in swap.oob
    filter_query = {"q": ["search & match"], "status": ["unread", "open"], "page": ["1"]}
    for result in (page, swap):
        result.assert_queue(queue)
        assert result.rows == expected  # No other workspace, assignment or nonmatching search result.
        for target, tab in result.tabs.items():
            href = urlsplit(tab["href"])
            assert not href.netloc and href.path == url
            assert parse_qs(href.query) == {**filter_query, "view": [target]}
        # Editing one field must retain the selected queue and every other value.
        # A control may not bake the other filters into its own URL: that snapshot is
        # what dropped the first filter when a second one changed inside its request
        # window. Each control carries the queue in its URL and reads the live values
        # of the whole bar at request time instead.
        assert set(result.filters) == {"q", "platform", "type", "status", "sentiment"}
        for field, action in result.filters.items():
            parts = urlsplit(action)
            assert parts.path == url
            baked = parse_qs(parts.query)
            assert set(baked) <= {"view"}, (field, baked)
            if queue != "all":
                assert baked["view"] == [queue]
            assert result.control_attributes[field]["hx-include"] == "#inbox-filters"


def test_history_miss_restores_full_feed_but_existing_htmx_callers_get_only_rows(client, inbox):
    url, rows, _ = inbox
    query = {"view": "unassigned", "platform": "", "type": "", "status": "", "sentiment": ""}
    partial = FeedMarkup(client.get(url, query, headers={"HX-Request": "true", "HX-Target": "inbox-message-list"}))
    assert not partial.full_page and not partial.tabs and not partial.oob
    restored = FeedMarkup(client.get(url, query, headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}))
    assert restored.full_page and not restored.oob
    restored.assert_queue("unassigned")
    assert partial.rows == restored.rows == {rows["unassigned"]}


def test_targeted_swap_still_requires_inbox_permission(client, inbox):
    url, _, membership = inbox
    membership.workspace_role = WorkspaceMembership.WorkspaceRole.VIEWER
    membership.save(update_fields=["workspace_role"])
    response = client.get(url, {"view": "mine"}, headers=NAV_HEADERS)
    assert response.status_code == 403
