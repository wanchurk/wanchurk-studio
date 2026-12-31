"""An active workspace and its organization permissions must describe the same tenant."""

import pytest
from django.urls import reverse

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def twins(user, client):
    first = user.workspace_memberships.select_related("workspace__organization").get().workspace
    first.name = "Shared"
    first.save(update_fields=["name"])
    other = Organization.objects.create(name="West Coast")
    OrgMembership.objects.create(user=user, organization=other, org_role="admin")
    second = Workspace.objects.create(name=first.name, organization=other)
    WorkspaceMembership.objects.create(user=user, workspace=second, workspace_role="manager")
    primary = user.org_memberships.first().organization_id
    choices = sorted([first, second], key=lambda ws: ws.organization_id != primary)
    client.force_login(user)
    return choices


def choose(client, ws, user):
    result = client.get(reverse("calendar:calendar", args=[ws.pk]))
    assert result.status_code == 200
    user.refresh_from_db()
    assert user.last_workspace_id == ws.pk
    return result


def check_context(response, ws, user):
    req = response.wsgi_request
    assert req.workspace.pk == req.workspace_membership.workspace_id == ws.pk
    assert req.org.pk == req.org_membership.organization_id == ws.organization_id
    assert req.org_membership.pk == user.org_memberships.get(organization=ws.organization).pk
    assert req.org_membership.org_role == user.org_memberships.get(organization=ws.organization).org_role
    user.refresh_from_db()
    assert user.last_workspace_id == ws.pk


@pytest.mark.parametrize("path", ["/", "/organizations/settings/", "/organizations/api-keys/docs/"])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_global_pages_follow_workspace_across_organizations(client, user, twins, path, lang):
    client.cookies["ui_lang"] = lang
    for ws in [twins[1], twins[0], twins[1]]:
        check_context(choose(client, ws, user), ws, user)
        for _ in range(2):
            response = client.get(path)
            assert response.status_code == 200
            check_context(response, ws, user)


def test_billing_request_resolves_selected_role_before_view(client, user, twins):
    # Billing may not be installed in the public distribution. Exercise the
    # normal request middleware on the same path without contacting a merchant.
    from django.test import RequestFactory

    from apps.members.middleware import RBACMiddleware

    ws = twins[1]
    choose(client, ws, user)
    req = RequestFactory().get("/organizations/billing/")
    req.user = user
    RBACMiddleware(lambda r: r)(req)
    assert req.org_membership.organization_id == req.org.pk == req.workspace.organization_id == ws.organization_id
    assert req.org_membership.org_role == user.org_memberships.get(organization=ws.organization).org_role


def test_role_does_not_come_from_first_organization(client, user, twins):
    primary, other = twins
    choose(client, other, user)
    user.org_memberships.filter(organization=other.organization).update(org_role="member")
    assert client.get("/organizations/settings/").status_code == 403
    choose(client, primary, user)
    assert client.get("/organizations/settings/").status_code == 200


def test_missing_org_membership_never_inherits_a_different_org(client, user, twins):
    other = twins[1]
    user.org_memberships.filter(organization=other.organization).delete()
    url_response = choose(client, other, user)
    for resp in [url_response, client.get("/organizations/api-keys/docs/")]:
        assert resp.wsgi_request.org is None
        assert resp.wsgi_request.org_membership is None
    assert client.get("/organizations/settings/").status_code == 403


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_identical_names_show_organization_and_distinct_stable_labels(client, user, twins, lang):
    client.cookies["ui_lang"] = lang
    identities = []
    for ws in (twins[1], twins[0]):
        html = choose(client, ws, user).content.decode()
        panel = html.split('id="workspace-picker"', 1)[1].split("</div>\n                </div>", 1)[0]
        labels = []
        for entry in twins:
            href = reverse("calendar:calendar", args=[entry.pk])
            item = panel.split(f'href="{href}"', 1)[1].split("</a>", 1)[0]
            assert entry.organization.name in item
            assert 'translate="no"' in item
            labels.append(item.split("data-workspace-label", 1)[1].split("</span>", 1)[0])
        assert len(set(labels)) == 2
        identities.append(labels)
    assert identities[0] == identities[1]


@pytest.mark.parametrize("revocation", ["archived", "removed", "no_selection"])
def test_no_ambiguous_global_role_if_selection_is_unavailable(client, user, twins, revocation):
    selected = twins[1]
    choose(client, selected, user)
    if revocation == "archived":
        Workspace.objects.filter(pk=selected.pk).update(is_archived=True)
    elif revocation == "removed":
        user.workspace_memberships.filter(workspace=selected).delete()
    else:
        user.last_workspace_id = None
        user.save(update_fields=["last_workspace_id"])
    expected = user.last_workspace_id
    response = client.get("/organizations/api-keys/docs/")
    assert response.status_code == 200
    req = response.wsgi_request
    assert req.org is None and req.org_membership is None and req.workspace is None
    user.refresh_from_db()
    assert user.last_workspace_id == expected
    assert client.get("/organizations/settings/").status_code == 403
    check_context(choose(client, twins[0], user), twins[0], user)


def test_same_organization_and_workspace_names_still_distinct(client, user, twins):
    Organization.objects.filter(pk__in=[entry.organization_id for entry in twins]).update(name="Home")
    client.cookies["ui_lang"] = "zh"
    html = choose(client, twins[1], user).content.decode()
    panel = html.split('id="workspace-picker"', 1)[1]
    for ws in twins:
        href = reverse("calendar:calendar", args=[ws.pk])
        item = panel.split(f'href="{href}"', 1)[1].split("</a>", 1)[0]
        assert "Home" in item and str(ws.pk)[:8] in item


@pytest.mark.parametrize("missing", [False, True])
def test_settings_submission_is_bound_to_original_organization(client, user, twins, missing):
    from re import findall

    original, switched = twins
    choose(client, original, user)
    html = client.get("/organizations/settings/").content.decode()
    values = findall(r'name="organization_context" value="([^"]+)"', html)
    form = {"action": "update_name", "name": "Updated from old tab"}
    if not missing and values:
        form["organization_context"] = values[0]
    before = list(user.org_memberships.order_by("pk").values_list("organization_id", "organization__name"))
    choose(client, switched, user)
    response = client.post("/organizations/settings/", form)
    assert response.status_code == 409
    assert list(user.org_memberships.order_by("pk").values_list("organization_id", "organization__name")) == before
    # Other global forms (language, session, etc.) have their own CSRF fields.
    forms = findall(r"(?is)<form\b[^>]*>(.*?)</form>", html)
    settings_forms = [
        body
        for body in forms
        if 'name="action"' in body
        and any(
            f'value="{action}"' in body
            for action in (
                "update_name",
                "update_timezone",
                "delete_organization",
                "delete_organization_now",
                "cancel_deletion",
            )
        )
    ]
    # The global New Workspace dialog has a separate organization-bound form.
    create = html.split(f'action="{reverse("workspaces:create")}"', 1)[1].split("</form>", 1)[0]
    assert create.count(f'name="organization_context" value="{original.organization_id}"') == 1
    assert len(settings_forms) >= 2
    assert values == [str(original.organization_id)] * (len(settings_forms) + 1)
    assert all(
        body.count('name="csrfmiddlewaretoken"') == 1
        and body.count(f'name="organization_context" value="{original.organization_id}"') == 1
        for body in settings_forms
    )
    choose(client, original, user)
    form["organization_context"] = values[0]
    assert client.post("/organizations/settings/", form).status_code == 302
    assert Organization.objects.get(pk=original.organization_id).name == form["name"]
    assert Organization.objects.get(pk=switched.organization_id).name == switched.organization.name


@pytest.mark.parametrize("destination", ["workspaces:create", "members:invite", "media_library_org:shared_upload"])
@pytest.mark.parametrize("missing", [False, True])
def test_global_create_forms_do_not_follow_other_tab(client, user, twins, destination, missing):
    from unittest.mock import patch

    original, other = twins
    choose(client, original, user)
    form = {"name": "First org only", "email": "invitee@example.com"}
    if not missing:
        form["organization_context"] = str(original.organization_id)
    choose(client, other, user)
    before = set(Workspace.objects.values_list("pk", flat=True))
    with patch("apps.members.views.services.create_invitation", side_effect=ValueError("offline")) as invite:
        response = client.post(reverse(destination), form)
    assert response.status_code == 409
    invite.assert_not_called()
    assert set(Workspace.objects.values_list("pk", flat=True)) == before
    user.refresh_from_db()
    assert user.last_workspace_id == other.pk


def test_active_global_form_uses_rendered_organization(client, user, twins):
    import re

    current = twins[1]
    html = choose(client, current, user).content.decode()
    action = reverse("workspaces:create")
    text = html.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
    contexts = re.findall(r'name="organization_context" value="([^"]+)"', text)
    assert contexts == [str(current.organization_id)]
    data = {"name": "Workspace on selected organization", "organization_context": contexts[0]}
    result = client.post(action, data)
    assert result.status_code == 302
    user.refresh_from_db()
    assert Workspace.objects.get(pk=user.last_workspace_id).organization_id == current.organization_id


def test_organization_name_on_sidebar_is_literal(client, user, twins):
    ws = twins[1]
    Organization.objects.filter(pk=ws.organization_id).update(name="Settings")
    client.cookies["ui_lang"] = "zh"
    html = choose(client, ws, user).content.decode()
    assert html.count('<span translate="no">Settings</span>') >= 2


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_invite_and_shared_upload_bind_the_rendered_org(client, user, twins, lang):
    import re
    from unittest.mock import patch

    client.cookies["ui_lang"] = lang
    current = twins[0]
    choose(client, current, user)
    response = client.get(reverse("members:list"))
    assert response.status_code == 200
    action = reverse("members:invite")
    invite_form = response.content.decode().split(f'hx-post="{action}"', 1)[1].split("</form>", 1)[0]
    assert re.findall(r'name="organization_context" value="([^"]+)"', invite_form) == [str(current.organization_id)]
    with patch("apps.members.views.services.create_invitation", side_effect=ValueError("offline")) as service:
        resp = client.post(
            action, {"email": "member@example.com", "organization_context": str(current.organization_id)}
        )
        assert resp.status_code == 422 and service.call_count == 1
        assert service.call_args.kwargs["org"].pk == current.organization_id
    page = client.get(reverse("media_library_org:shared_index"))
    assert page.status_code == 200
    # Decode the actual JS string (Django escapes hyphens as Unicode escapes).
    import json

    matches = re.findall(r"formData\.append\('organization_context', '([^']+)'\)", page.content.decode())
    assert [json.loads('"' + text + '"') for text in matches] == [str(current.organization_id)]
    data = {"organization_context": str(current.organization_id)}
    assert client.post(reverse("media_library_org:shared_upload"), data).status_code == 400


def test_repeated_context_does_not_mean_consent(client, user, twins):
    original = twins[0]
    choose(client, original, user)
    data = {"name": "Denied", "organization_context": [str(original.organization_id), str(original.organization_id)]}
    for name in ("workspaces:create", "members:invite", "media_library_org:shared_upload", "organizations:settings"):
        assert client.post(reverse(name), data).status_code == 409
    assert not Workspace.objects.filter(name="Denied").exists()
