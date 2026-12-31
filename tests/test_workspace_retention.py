"""Settlement is scoped to the organization, not the owner's whole identity."""

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def extra_team(person, role):
    other = Organization.objects.create(name="Surviving team")
    member = OrgMembership.objects.create(organization=other, user=person, org_role=role)
    ws = Workspace.objects.create(organization=other, name="Editorial")
    wm = WorkspaceMembership.objects.create(
        user=person, workspace=ws, workspace_role="owner" if role == "owner" else "viewer"
    )
    return member, wm


def remove_current(client, user, org):
    client.force_login(user)
    page = client.get(reverse("organizations:settings"))
    assert page.status_code == 200 and page.wsgi_request.org == org
    return client.post(
        reverse("organizations:settings"), {"action": "delete_organization_now", "organization_context": str(org.pk)}
    )


@pytest.mark.parametrize("role", ["owner", "member"])
def test_immediate_delete_leaves_other_team_and_login_intact(client, user, role):
    original = user.org_memberships.get().organization
    mid = original.pk
    org, wm = extra_team(user, role)
    uid = user.pk
    response = remove_current(client, user, original)
    assert not Organization.objects.filter(pk=mid).exists()
    assert User.objects.filter(pk=uid).exists(), "remaining team lost its member account"
    user.refresh_from_db()
    assert user.last_workspace_id is None
    assert list(user.org_memberships.values_list("pk", "org_role")) == [(org.pk, role)]
    assert set(user.workspace_memberships.values_list("pk", flat=True)) == {wm.pk}
    assert response.status_code == 302 and response.url == reverse("dashboard")
    home = client.get(response.url)
    assert home.status_code == 200 and home.wsgi_request.user.pk == uid
    assert home.wsgi_request.org.pk == org.organization_id and home.wsgi_request.workspace.pk == wm.workspace_id


def test_delete_keeps_an_existing_selection_outside_deleted_organization(user):
    target = user.org_memberships.get().organization
    target_id = target.pk
    _, wm = extra_team(user, "owner")
    user.last_workspace_id = wm.workspace_id
    user.save(update_fields=["last_workspace_id"])
    target.hard_delete(requesting_user=user)
    assert not Organization.objects.filter(pk=target_id).exists()
    assert User.objects.filter(pk=user.pk, last_workspace_id=wm.workspace_id).exists()
    assert WorkspaceMembership.objects.filter(user=user, pk=wm.pk).exists()


def test_delete_preserves_org_only_membership(user):
    target = user.org_memberships.get().organization
    other = Organization.objects.create(name="No workspace yet")
    OrgMembership.objects.create(organization=other, user=user, org_role="member")
    target.hard_delete(requesting_user=user)
    assert User.objects.filter(pk=user.pk).exists()
    assert list(user.org_memberships.values_list("organization_id", flat=True)) == [other.pk]
    assert not user.workspace_memberships.exists()


def test_immediate_last_org_preserves_existing_signup_contract(client, user):
    org = user.org_memberships.get().organization
    uid = user.pk
    response = remove_current(client, user, org)
    assert response.status_code == 302 and response.url == reverse("account_signup")
    assert not User.objects.filter(pk=uid).exists()


def test_grace_period_settlement_never_removes_accounts(user):
    org = user.org_memberships.get().organization
    uid = user.pk
    org.hard_delete()
    fresh = User.objects.get(pk=uid)
    assert fresh.workspace_memberships.get().workspace_id == fresh.last_workspace_id
    assert fresh.org_memberships.count() == 1


def test_settlement_of_other_members_preserves_their_teams(user):
    org = user.org_memberships.get().organization
    other = User.objects.create_user(email="colleague@example.invalid", tos_accepted_at=timezone.now())
    before = other.org_memberships.get().pk
    selected = other.last_workspace_id
    OrgMembership.objects.create(organization=org, user=other, org_role="member")
    org.hard_delete(requesting_user=user)
    other.refresh_from_db()
    assert other.org_memberships.get().pk == before
    assert other.last_workspace_id == selected


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_account_consequence_is_explained_before_confirmation(client, user, lang):
    own = user.org_memberships.get().organization
    own.deletion_scheduled_for = timezone.now() + timezone.timedelta(days=2)
    own.deletion_requested_at = timezone.now()
    own.save(update_fields=["deletion_requested_at", "deletion_scheduled_for"])
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    html = client.get(reverse("organizations:settings")).content.decode()
    assert "delete_organization_now" in html
    assert ("最后一个组织" if lang == "zh" else "your last organization") in html
    assert ("其他组织" if lang == "zh" else "other organizations") in html


def test_two_remaining_teams_require_explicit_selection_after_delete(client, user):
    original = user.org_memberships.get().organization
    _, first = extra_team(user, "owner")
    _, second = extra_team(user, "member")
    response = remove_current(client, user, original)
    assert response.status_code == 302 and response.url == reverse("dashboard")
    home = client.get(response.url)
    assert home.status_code == 200 and home.wsgi_request.org is None and home.wsgi_request.workspace is None
    assert {ws.pk for ws in home.context["sidebar_workspaces"]} == {first.workspace_id, second.workspace_id}
    assert User.objects.get(pk=user.pk).last_workspace_id is None


def test_non_owner_settings_have_no_immediate_delete_control(client, user):
    person = user.org_memberships.get()
    person.organization.deletion_requested_at = timezone.now()
    person.organization.deletion_scheduled_for = timezone.now() + timezone.timedelta(days=2)
    person.organization.save(update_fields=["deletion_requested_at", "deletion_scheduled_for"])
    person.org_role = "admin"
    person.save(update_fields=["org_role"])
    client.force_login(user)
    page = client.get(reverse("organizations:settings"))
    assert page.status_code == 200 and not page.context["is_owner"]
    assert b"delete_organization_now" not in page.content


def test_settlement_failure_rolls_back_cascade_and_selection(user, monkeypatch):
    target = user.org_memberships.get().organization
    pk = target.pk
    selected = user.last_workspace_id

    def broken(_user):
        raise RuntimeError("fixture settlement error")

    monkeypatch.setattr("apps.accounts.signals.provision_organization_and_workspace", broken)
    with pytest.raises(RuntimeError, match="fixture settlement error"):
        target.hard_delete()
    user.refresh_from_db()
    assert Organization.objects.filter(pk=pk).exists()
    assert user.last_workspace_id == selected
    assert user.org_memberships.get().organization_id == pk
    assert user.workspace_memberships.get().workspace_id == selected
