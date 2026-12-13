"""The staff surface is a separate document, not a filtered workspace sidebar."""

from html.parser import HTMLParser

import pytest


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []
        self.console = False
        self.nav = False
        self.in_nav = False
        self.nav_links = []

    def handle_starttag(self, tag, attrs):
        node = dict(attrs)
        if tag == "body" and "data-operations-console" in node:
            self.console = True
        if tag == "nav" and node.get("id") == "operations-navigation":
            self.nav = self.in_nav = True
        if tag in {"a", "form", "script", "link"}:
            target = node.get("href") or node.get("action") or node.get("src")
            if target:
                self.urls.append(target)
                if self.in_nav and tag == "a":
                    self.nav_links.append(target)

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path",
    [
        "/operations/",
        "/operations/finance/",
        "/operations/referrals/",
        "/operations/users/",
        "/operations/receipts/import/",
        "/operations/referral-rate/",
        "/operations/administrators/",
        "/operations/administrators/new/",
    ],
)
def test_operational_pages_are_standalone_documents(client, user, path):
    user.is_superuser = user.is_staff = True
    user.save(update_fields=["is_superuser", "is_staff"])
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    response = client.get(path)
    assert response.status_code == 200
    links = PageLinks()
    links.feed(response.content.decode())
    assert links.console and links.nav, "this document still uses the member workspace shell"
    assert links.nav_links == [
        "/operations/",
        "/operations/finance/",
        "/operations/referrals/",
        "/operations/users/",
        "/operations/administrators/",
    ]
    assert not any(
        p.startswith(
            (
                "/workspace/",
                "/workspaces/",
                "/organizations/",
                "/referrals/",
                "/social-accounts/",
                "/onboarding/",
                "/admin/",
            )
        )
        for p in links.urls
    )
    assert "no-store" in response.headers["Cache-Control"]


@pytest.mark.django_db
def test_console_does_not_fetch_workspace_social_or_setup_data(client, user):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.composer.models import IdeaGroup, PlatformPost
    from apps.inbox.models import InboxMessage
    from apps.members.models import OrgMembership, WorkspaceMembership
    from apps.notifications.models import Notification
    from apps.onboarding.models import OnboardingChecklist
    from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount

    user.is_staff = user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    client.force_login(user)
    models = (
        IdeaGroup,
        PlatformPost,
        InboxMessage,
        OrgMembership,
        WorkspaceMembership,
        Notification,
        OnboardingChecklist,
        AnalyticsPlatformConfig,
        SocialAccount,
    )
    with CaptureQueriesContext(connection) as captured:
        result = client.get("/operations/receipts/import/")
    assert result.status_code == 200
    queried = {
        m._meta.db_table for m in models if any(f'"{m._meta.db_table}"' in q["sql"] for q in captured.captured_queries)
    }
    assert not queried, f"workspace-only tables read by pure admin view: {sorted(queried)}"
    public = client.get("/referrals/")
    assert public.status_code == 200 and b'data-member-nav="referrals"' in public.content
