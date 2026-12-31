"""The actual workspace cards, not only the sidebar, must identify their targets."""

import re
import uuid
from html import unescape

import pytest
from django.urls import reverse

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def card_text(html, ws):
    link = reverse("calendar:calendar", args=[ws.pk])
    anchors = re.findall(r"<a\b([^>]*)>(.*?)</a>", html, re.S)
    (card,) = [v for tag, v in anchors if f'href="{link}"' in tag and "card-hover-lift" in tag]
    return " ".join(unescape(re.sub("<[^>]+>", " ", card)).split())


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("same_prefix", [False, True])
def test_cards_distinguish_same_named_orgs_without_a_description(client, user, lang, same_prefix):
    ws = user.workspace_memberships.get().workspace
    ws.organization.name = "Settings"
    ws.organization.save(update_fields=["name"])
    ws.name = "Home"
    ws.description = ""
    ws.save(update_fields=["name", "description"])
    org = Organization.objects.create(name=ws.organization.name)
    OrgMembership.objects.create(organization=org, user=user, org_role="member")
    other_id = uuid.UUID(int=ws.pk.int ^ 1) if same_prefix else uuid.uuid4()
    other = Workspace.objects.create(id=other_id, organization=org, name=ws.name, description="")
    WorkspaceMembership.objects.create(user=user, workspace=other, workspace_role="viewer")
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    page = client.get(reverse("workspaces:list"))
    assert page.status_code == 200
    html = page.content.decode()
    texts = [card_text(html, item) for item in [ws, other]]
    assert len(set(texts)) == 2, "same-name cards look identical"
    for target, text in zip([ws, other], texts, strict=True):
        assert "Home" in text and "Settings" in text and str(target.pk)[:8] in text
        picker = next(x for x in page.context["sidebar_workspaces"] if x.pk == target.pk)
        assert picker.picker_hint in text
        response = client.get(reverse("calendar:calendar", args=[target.pk]))
        assert response.status_code == 200 and response.wsgi_request.org.pk == target.organization_id
        user.refresh_from_db()
        assert user.last_workspace_id == target.pk


def test_cards_exclude_archived_and_unrelated_workspaces(client, user):
    first = user.workspace_memberships.get().workspace
    first.description = ""
    first.save(update_fields=["description"])
    old = Workspace.objects.create(organization=first.organization, name=first.name, is_archived=True)
    WorkspaceMembership.objects.create(user=user, workspace=old, workspace_role="editor")
    hidden = Workspace.objects.create(organization=first.organization, name=first.name)
    client.force_login(user)
    html = client.get(reverse("workspaces:list")).content.decode()
    assert card_text(html, first) == first.name
    for ws in (old, hidden):
        assert reverse("calendar:calendar", args=[ws.pk]) not in html
