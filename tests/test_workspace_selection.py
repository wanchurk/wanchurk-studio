"""Global pages follow the user's last navigation, not background traffic."""

import pytest
from django.urls import reverse

from apps.composer.models import Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def teams(client, user):
    first = user.workspace_memberships.get().workspace
    other = Organization.objects.create(name="Second organization")
    OrgMembership.objects.create(user=user, organization=other, org_role="admin")
    second = Workspace.objects.create(name=first.name, organization=other)
    WorkspaceMembership.objects.create(user=user, workspace=second, workspace_role="manager")
    client.force_login(user)
    return first, second


def visit(client, user, ws):
    response = client.get(
        reverse("calendar:calendar", args=[ws.pk]), HTTP_SEC_FETCH_MODE="navigate", HTTP_SEC_FETCH_DEST="document"
    )
    assert response.status_code == 200 and response.wsgi_request.workspace.pk == ws.pk
    user.refresh_from_db()
    assert user.last_workspace_id == ws.pk


@pytest.mark.parametrize("change", [False, True])
def test_editor_timer_saves_only_its_own_draft_without_changing_selection(client, user, teams, change):
    previous, current = teams
    draft = Post.objects.create(workspace=previous, author=user, caption="Same")
    assert client.get(reverse("composer:compose_edit", args=[previous.pk, draft.pk])).status_code == 200
    visit(client, user, current)
    text = "Edited" if change else draft.caption
    answer = client.post(
        reverse("composer:autosave_edit", args=[previous.pk, draft.pk]), {"caption": text}, HTTP_HX_REQUEST="true"
    )
    assert answer.status_code == 200 and answer.wsgi_request.workspace.pk == previous.pk
    draft.refresh_from_db()
    assert draft.workspace_id == previous.pk and draft.caption == text and not draft.platform_posts.exists()
    user.refresh_from_db()
    assert user.last_workspace_id == current.pk
    assert client.get("/").wsgi_request.org.pk == current.organization_id


@pytest.mark.parametrize(
    "headers",
    [
        {"HTTP_HX_REQUEST": "true"},
        {"HTTP_SEC_FETCH_DEST": "empty", "HTTP_SEC_FETCH_MODE": "cors"},
        {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"},
        {"HTTP_SEC_PURPOSE": "prefetch"},
        {"HTTP_SEC_FETCH_DEST": "iframe"},
    ],
)
def test_background_reads_are_not_workspace_navigations(client, user, teams, headers):
    previous, current = teams
    visit(client, user, current)
    answer = client.get(reverse("calendar:calendar", args=[previous.pk]), **headers)
    assert answer.status_code == 200 and answer.wsgi_request.workspace.pk == previous.pk
    user.refresh_from_db()
    assert user.last_workspace_id == current.pk
    visit(client, user, previous)


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_profile_role_and_org_follow_current_membership(client, user, teams, lang):
    client.cookies["ui_lang"] = lang
    initial = user.org_memberships.first().organization_id
    ws = next(w for w in teams if w.organization_id != initial)
    visit(client, user, ws)
    res = client.get(reverse("accounts:settings"))
    assert res.status_code == 200
    assert (
        res.context["org_membership"]
        == res.wsgi_request.org_membership
        == user.org_memberships.get(organization=ws.organization)
    )
    assert res.context["org_membership"].organization_id == ws.organization_id


@pytest.mark.parametrize("mode", ["archived", "removed", "unselected", "no_org_role"])
def test_home_and_profile_do_not_guess_an_unavailable_organization(client, user, teams, mode):
    current = teams[1]
    visit(client, user, current)
    if mode == "archived":
        Workspace.objects.filter(pk=current.pk).update(is_archived=True)
    elif mode == "removed":
        user.workspace_memberships.filter(workspace=current).delete()
    elif mode == "unselected":
        user.last_workspace_id = None
        user.save(update_fields=["last_workspace_id"])
    else:
        user.org_memberships.filter(organization=current.organization).delete()
    remembered = user.last_workspace_id
    for url in ["/", reverse("accounts:settings"), reverse("api_keys:docs")]:
        answer = client.get(url)
        assert answer.status_code == 200
        req = answer.wsgi_request
        assert req.org is None and req.org_membership is None
        if mode != "no_org_role":
            assert req.workspace is None and req.workspace_membership is None
        if url == reverse("accounts:settings"):
            assert answer.context["org_membership"] is None
    assert client.get(reverse("organizations:settings")).status_code == 403
    user.refresh_from_db()
    assert user.last_workspace_id == remembered
    visit(client, user, teams[0])


def test_single_organization_fallback_is_consistent_and_does_not_write_preference(client, user):
    old = user.workspace_memberships.get().workspace
    Workspace.objects.filter(pk=old.pk).update(is_archived=True)
    new = Workspace.objects.create(name="Current team", organization=old.organization)
    WorkspaceMembership.objects.create(user=user, workspace=new, workspace_role="viewer")
    client.force_login(user)
    for url in ["/", reverse("accounts:settings"), reverse("api_keys:docs"), reverse("organizations:settings")]:
        res = client.get(url)
        assert res.status_code == 200
        assert res.wsgi_request.workspace == new and res.wsgi_request.org == new.organization
    user.refresh_from_db()
    assert user.last_workspace_id == old.pk


@pytest.mark.parametrize("locale", ["zh", "en"])
def test_lost_selection_offers_existing_teams_instead_of_suggesting_signup(client, user, teams, locale):
    client.cookies["ui_lang"] = locale
    user.last_workspace_id = None
    user.save(update_fields=["last_workspace_id"])
    res = client.get("/")
    assert res.status_code == 200 and res.wsgi_request.workspace is None
    html = res.content.decode()
    assert "data-home-select-workspace" in html
    for ws in teams:
        assert reverse("calendar:calendar", args=[ws.pk]) in html
    assert 'id="home-workspace-name"' not in html
    visit(client, user, teams[1])
    assert b"data-home-select-workspace" not in client.get("/").content


def test_personal_settings_org_label_is_not_a_translation_key(client, user, teams):
    ws = next(w for w in teams if w.organization_id == user.org_memberships.first().organization_id)
    Organization.objects.filter(pk=ws.organization_id).update(name="Settings")
    client.cookies["ui_lang"] = "zh"
    visit(client, user, ws)
    page = client.get(reverse("accounts:settings"))
    assert '<span translate="no">Settings</span>' in page.content.decode().split("<!-- Role section -->")[-1]


def test_ambiguous_sidebar_does_not_borrow_first_team_identity(client, user, teams):
    Workspace.objects.filter(pk__in=[ws.pk for ws in teams]).update(name="Misleading team")
    user.last_workspace_id = None
    user.save(update_fields=["last_workspace_id"])
    res = client.get(reverse("api_keys:docs"))
    html = res.content.decode()
    control = html.split('aria-controls="workspace-picker"', 1)[1].split("</button>", 1)[0]
    assert "Misleading team" not in control
    assert "Misleading team" in html.split('id="workspace-picker"', 1)[1]


def test_unavailable_workspace_page_does_not_become_current(client, user, teams):
    prior, current = teams
    visit(client, user, current)
    from uuid import uuid4

    refused = client.get(
        reverse("composer:compose_edit", args=[prior.pk, uuid4()]),
        HTTP_SEC_FETCH_DEST="document",
        HTTP_SEC_FETCH_MODE="navigate",
    )
    assert refused.status_code == 404
    user.refresh_from_db()
    assert user.last_workspace_id == current.pk
