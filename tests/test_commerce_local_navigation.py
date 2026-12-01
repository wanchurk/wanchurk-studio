"""An explicitly opted-in local desktop has a one-click buyer inbox."""

from html.parser import HTMLParser

import pytest
from django.urls import reverse

from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace


class ShopLink(HTMLParser):
    def __init__(self, href):
        super().__init__()
        self.href = href
        self.depth = 0
        self.link = None
        self.labels = []
        self.top_level = False

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.depth += 1
        if tag == "a" and dict(attrs).get("href") == self.href:
            self.link = dict(attrs)
            self.top_level = self.depth == 0

    def handle_endtag(self, tag):
        if tag == "details":
            self.depth -= 1
        elif tag == "a" and self.link is not None:
            self.link = None

    def handle_data(self, data):
        if self.link is not None and data.strip():
            self.labels.append(data.strip())


LOCAL_ROUTER = "config.local_commerce.local_commerce_routes"


@pytest.fixture
def local_preview(settings):
    settings.MIDDLEWARE = [LOCAL_ROUTER, *settings.MIDDLEWARE]


@pytest.mark.django_db
@pytest.mark.parametrize(("lang", "label"), [("zh", "电商消息"), ("en", "Commerce Messages")])
def test_local_user_can_open_commerce_directly_from_social_inbox(
    client, local_preview, org_owner, organization, lang, label
):
    workspace = Workspace.objects.create(organization=organization, name="Local shop preview")
    WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="manager")
    client.force_login(org_owner)
    client.cookies["ui_lang"] = lang
    social = reverse("inbox:feed", kwargs={"workspace_id": workspace.pk})
    shop = f"/workspace/{workspace.pk}/commerce/inbox/"
    social_response = client.get(social, HTTP_HOST="localhost:8000")
    assert social_response.status_code == 200
    sidebar = social_response.content.decode().split('<aside id="workspace-sidebar"', 1)[1].split("</aside>", 1)[0]
    link = ShopLink(shop)
    link.feed(sidebar)
    assert link.top_level and link.labels == [label], "Expected a visible top-level commerce link, not a submenu"
    inbox = client.get(shop, HTTP_HOST="localhost:8000")
    assert inbox.status_code == 200
    assert f'<h1 id="commerce-title">{label}</h1>' in inbox.content.decode()


@pytest.mark.django_db
def test_local_shortcut_uses_the_current_workspace(client, local_preview, org_owner, organization):
    a = Workspace.objects.create(organization=organization, name="First shop")
    b = Workspace.objects.create(organization=organization, name="Current shop")
    for workspace in (a, b):
        WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="manager")
    org_owner.last_workspace_id = b.pk
    org_owner.save(update_fields=["last_workspace_id"])
    client.force_login(org_owner)
    response = client.get("/commerce/", HTTP_HOST="localhost:8000")
    assert response.status_code == 302
    assert response.url == f"/workspace/{b.pk}/commerce/inbox/"
    assert client.get(response.url, HTTP_HOST="localhost:8000").status_code == 200


@pytest.mark.django_db
def test_local_shortcut_without_a_previous_workspace_returns_to_dashboard(client, local_preview, org_owner):
    # Account creation normally selects its initial workspace.
    org_owner.last_workspace_id = None
    org_owner.save(update_fields=["last_workspace_id"])
    client.force_login(org_owner)
    response = client.get("/commerce/", HTTP_HOST="localhost:8000")
    assert response.status_code == 302 and response.url == reverse("dashboard")


@pytest.mark.django_db
def test_local_shortcut_requires_inbox_permission(client, local_preview, org_owner, organization):
    workspace = Workspace.objects.create(organization=organization, name="View only")
    WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="viewer")
    org_owner.last_workspace_id = workspace.pk
    org_owner.save(update_fields=["last_workspace_id"])
    client.force_login(org_owner)
    assert client.get("/commerce/", HTTP_HOST="localhost:8000").status_code == 403


@pytest.mark.django_db
def test_only_direct_local_requests_see_the_preview(client, local_preview, org_owner, organization):
    workspace = Workspace.objects.create(organization=organization, name="Local only")
    WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="manager")
    client.force_login(org_owner)
    social = reverse("inbox:feed", kwargs={"workspace_id": workspace.pk})
    shop = f"/workspace/{workspace.pk}/commerce/inbox/"
    for headers in ({"HTTP_HOST": "testserver"}, {"HTTP_HOST": "localhost:8000", "HTTP_X_FORWARDED_PROTO": "https"}):
        assert client.get(shop, **headers).status_code == 404
        assert client.get("/commerce/", **headers).status_code == 404
        page = client.get(social, **headers)
        assert page.status_code == 200 and shop not in page.content.decode()


def test_default_router_does_not_publish_local_bookmark(client):
    assert client.get("/commerce/", HTTP_HOST="localhost:8000").status_code == 404


def test_anonymous_preview_bookmark_uses_normal_login(client, local_preview):
    response = client.get("/commerce/", HTTP_HOST="localhost:8000")
    assert response.status_code == 302 and response.url == "/accounts/login/?next=/commerce/"
