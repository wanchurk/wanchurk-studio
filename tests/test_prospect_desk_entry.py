"""Opt-in workspace entry, not a federation of identities or sessions."""

from html.parser import HTMLParser

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db
HOST = {"HTTP_HOST": "studio.example.com", "secure": True}
TARGET = "https://desk.example.com"
LOCAL = {"HTTP_HOST": "localhost:18732", "REMOTE_ADDR": "127.0.0.1"}


class Entry(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.labels = []
        self.depth = 0
        self.current = False

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.depth += 1
        if tag == "a" and dict(attrs).get("data-workspace-section") == "prospects":
            self.current = True
            self.links.append((self.depth, dict(attrs)))

    def handle_data(self, data):
        if self.current and data.strip():
            self.labels.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "details":
            self.depth -= 1
        if tag == "a":
            self.current = False


def sidebar(response):
    assert response.status_code == 200
    text = response.content.decode().split('<aside id="workspace-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert TARGET not in text and "127.0.0.1:" not in text
    parser = Entry()
    parser.feed(text)
    return parser


def grant(om, wm):
    return f"{om.organization_id}:{wm.workspace_id}:{om.user_id}:{om.pk}:{wm.pk}:{om.org_role}:{wm.workspace_role}"


def path(w):
    return f"/workspace/{w.pk}/integrations/prospect-desk/"


@pytest.fixture
def team(org_owner, organization, client):
    workspace = Workspace.objects.create(organization=organization, name="Studio QA")
    om = OrgMembership.objects.get(organization=organization, user=org_owner)
    wm = WorkspaceMembership.objects.create(workspace=workspace, user=org_owner, workspace_role="manager")
    org_owner.last_workspace_id = workspace.id
    org_owner.save(update_fields=["last_workspace_id"])
    client.force_login(org_owner)
    return om, wm


@pytest.fixture
def ready(settings, team):
    settings.APP_URL = "https://studio.example.com"
    settings.STUDIO_PROSPECT_DESK_ENABLED = True
    settings.STUDIO_PROSPECT_DESK_ORIGIN = TARGET
    settings.STUDIO_PROSPECT_DESK_GRANTS = [grant(*team)]
    return team


@pytest.mark.parametrize(("lang", "label"), [("zh", "获客工作台"), ("en", "Prospect Desk")])
@pytest.mark.parametrize("page", ["dashboard", "inbox:feed"])
def test_site_entry(client, ready, lang, label, page):
    _, wm = ready
    client.cookies["ui_lang"] = lang
    url = reverse(page, kwargs={"workspace_id": wm.workspace_id} if page != "dashboard" else None)
    nav = sidebar(client.get(url, **HOST))
    assert nav.labels == [label], "One visible workspace feature is required"
    ((depth, link),) = nav.links
    assert depth == 0 and link["href"] == path(wm.workspace)
    assert link["aria-label"] == label and link["target"] == "_blank"
    assert {"noopener", "noreferrer"} <= set(link["rel"].split())
    result = client.get(link["href"], **HOST)
    assert result.status_code == 302 and result.url == TARGET + "/login"
    assert result["Referrer-Policy"] == "no-referrer" and "no-store" in result["Cache-Control"]


def test_off_by_default(client, team):
    _, wm = team
    assert not sidebar(client.get("/", **HOST)).links
    assert client.get(path(wm.workspace), **HOST).status_code == 404


@pytest.mark.parametrize(
    "setting",
    ["disabled", "empty", "wildcard", "different", "no_org", "archived", "deleting", "deleted", "revoked", "new_role"],
)
def test_consent_is_exact(client, ready, settings, setting):
    om, wm = ready
    desk = path(wm.workspace)
    assert client.get(desk, **HOST).status_code == 302
    if setting == "disabled":
        settings.STUDIO_PROSPECT_DESK_ENABLED = False
    elif setting == "empty":
        settings.STUDIO_PROSPECT_DESK_GRANTS = []
    elif setting == "wildcard":
        settings.STUDIO_PROSPECT_DESK_GRANTS = ["*"]
    elif setting == "different":
        settings.STUDIO_PROSPECT_DESK_GRANTS = [grant(om, wm).replace(str(om.user_id), str(om.pk))]
    elif setting == "no_org":
        om.delete()
    elif setting == "archived":
        Workspace.objects.filter(pk=wm.workspace_id).update(is_archived=True)
    elif setting == "deleting":
        Organization.objects.filter(pk=om.organization_id).update(deletion_requested_at=timezone.now())
    elif setting == "deleted":
        Organization.objects.filter(pk=om.organization_id).update(deleted_at=timezone.now())
    elif setting == "revoked":
        wm.delete()
    elif setting == "new_role":
        WorkspaceMembership.objects.filter(pk=wm.pk).update(workspace_role="viewer")
    res = client.get(desk, **HOST)
    assert res.status_code in {403, 404} and "Location" not in res
    assert 'data-workspace-section="prospects"' not in client.get("/", **HOST).content.decode()


def test_second_workspace_and_organization(client, ready):
    om, wm = ready
    other_org = Organization.objects.create(name="Other workspace owner")
    OrgMembership.objects.create(user=om.user, organization=other_org, org_role="owner")
    for org in (om.organization, other_org):
        other = Workspace.objects.create(name="Other", organization=org)
        WorkspaceMembership.objects.create(user=om.user, workspace=other, workspace_role="manager")
        assert client.get(path(other), **HOST).status_code == 404
        assert not sidebar(client.get(reverse("inbox:feed", kwargs={"workspace_id": other.pk}), **HOST)).links
        assert client.get(path(wm.workspace), **HOST).url == TARGET + "/login"
        om.user.refresh_from_db()
        assert om.user.last_workspace_id == other.pk


def test_different_user_even_if_staff(client, ready):
    om, wm = ready
    other = User.objects.create_user(
        email="other@example.com", is_staff=True, is_superuser=True, tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=other, organization=om.organization, org_role="owner")
    WorkspaceMembership.objects.create(user=other, workspace=wm.workspace, workspace_role="manager")
    client.force_login(other)
    assert client.get(path(wm.workspace), **HOST).status_code == 404
    assert not sidebar(client.get(reverse("inbox:feed", kwargs={"workspace_id": wm.workspace_id}), **HOST)).links


def test_regrant_required_after_membership_replacement(client, ready):
    om, wm = ready
    workspace = wm.workspace
    wm.delete()
    WorkspaceMembership.objects.create(user=om.user, workspace=workspace, workspace_role="manager")
    assert client.get(path(workspace), **HOST).status_code == 404


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "https://studio.example.com",
        "http://desk.example.com",
        "https://desk.example.com/",
        "https://desk.example.com/login",
        "https://u@desk.example.com",
        "https://desk.example.com?next=/",
        "https://desk.example.com#fragment",
        "https://127.0.0.1",
        "http://127.0.0.1:18729",
        "https://desk.example.com:444",
        "https://desk.example.com\\",
        "https://desk.example.com\n",
    ],
)
def test_only_fixed_independent_origin(client, settings, ready, origin):
    _, wm = ready
    settings.STUDIO_PROSPECT_DESK_ORIGIN = origin
    assert client.get(path(wm.workspace), **HOST).status_code == 404
    assert not sidebar(client.get("/", **HOST)).links


def test_no_implicit_identity_or_forwarding(client, settings, ready):
    _, wm = ready
    link = path(wm.workspace)
    assert client.post(link, **HOST).status_code == 405
    assert client.get(link + "?next=/", **HOST).status_code == 404
    assert client.get(link, HTTP_HOST="elsewhere.example.com", secure=True).status_code == 404
    assert client.get(link, HTTP_HOST="studio.example.com").status_code == 404
    settings.SESSION_COOKIE_DOMAIN = ".example.com"
    assert client.get(link, **HOST).status_code == 404
    settings.SESSION_COOKIE_DOMAIN = None
    settings.CSRF_COOKIE_DOMAIN = ".example.com"
    assert client.get(link, **HOST).status_code == 404
    client.logout()
    reply = client.get(link, **HOST)
    assert reply.status_code == 302 and reply.url.startswith("/accounts/login/?next=")


def test_two_loopback_hosts_do_not_share_cookies(client, settings, ready):
    _, wm = ready
    settings.APP_URL = "http://localhost:18732"
    settings.STUDIO_PROSPECT_DESK_ORIGIN = "http://127.0.0.1:18729"
    link = path(wm.workspace)
    assert client.get(link, **LOCAL).url == "http://127.0.0.1:18729/login"
    assert client.get(link, **LOCAL, HTTP_X_FORWARDED_HOST="localhost").status_code == 404
    assert client.get(link, HTTP_HOST="localhost:18732", REMOTE_ADDR="192.0.2.2").status_code == 404
    assert client.get(link, HTTP_HOST="127.0.0.1:18732").status_code == 404
