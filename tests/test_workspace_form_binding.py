"""An old form cannot silently adopt the one remaining organization."""

from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def switched(client, user):
    source = user.workspace_memberships.get().workspace
    target = Organization.objects.create(name="Surviving org")
    OrgMembership.objects.create(user=user, organization=target, org_role="admin")
    next_ws = Workspace.objects.create(name="Current", organization=target)
    WorkspaceMembership.objects.create(user=user, workspace=next_ws, workspace_role="manager")
    client.force_login(user)
    assert client.get(reverse("calendar:calendar", args=[source.pk])).status_code == 200
    assert client.get(reverse("organizations:settings")).status_code == 200
    assert client.get(reverse("members:list")).status_code == 200
    assert client.get(reverse("calendar:calendar", args=[next_ws.pk])).status_code == 200
    user.workspace_memberships.filter(workspace=source).delete()
    user.org_memberships.filter(organization=source.organization).delete()
    assert user.org_memberships.get().organization_id == target.pk
    return source.organization, target


@pytest.mark.parametrize("form", ["organizations:settings", "members:invite"])
@pytest.mark.parametrize("context", ["missing", "old", "duplicate", "empty"])
def test_prior_organization_form_is_not_accepted_after_membership_changes(client, switched, form, context):
    earlier, current = switched
    data = (
        {"action": "update_name", "name": "Edited name"}
        if form == "organizations:settings"
        else {"email": "test-member@example.com"}
    )
    if context != "missing":
        data["organization_context"] = {"old": str(earlier.pk), "duplicate": [str(current.pk)] * 2, "empty": ""}[
            context
        ]
    before = list(Organization.objects.order_by("pk").values_list("pk", "name"))
    with patch("apps.members.views.services.create_invitation", side_effect=ValueError("Offline")) as invite:
        result = client.post(reverse(form), data)
        assert result.status_code == 409
        invite.assert_not_called()
    assert list(Organization.objects.order_by("pk").values_list("pk", "name")) == before


def test_fresh_remaining_organization_form_keeps_its_admin_rights(client, switched):
    earlier, current = switched
    uri = reverse("organizations:settings")
    res = client.get(uri)
    assert f'name="organization_context" value="{current.pk}"' in res.content.decode()
    response = client.post(
        uri, {"organization_context": str(current.pk), "name": "Updated survivor", "action": "update_name"}
    )
    assert response.status_code == 302
    assert Organization.objects.get(pk=current.pk).name == "Updated survivor"
    assert Organization.objects.get(pk=earlier.pk).name == earlier.name
    with patch("apps.members.views.services.create_invitation", side_effect=ValueError("Offline")) as invite:
        response = client.post(
            reverse("members:invite"), {"email": "new-member@example.com", "organization_context": str(current.pk)}
        )
        assert response.status_code == 422 and invite.call_count == 1 and invite.call_args.kwargs["org"] == current
