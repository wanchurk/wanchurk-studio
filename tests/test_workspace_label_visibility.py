"""Workspace names must remain distinguishable after normal HTML whitespace folding."""

import re
from html import unescape

import pytest
from django.urls import reverse

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def visible_links(html, target):
    endpoint = reverse("calendar:calendar", args=[target.pk])
    return [
        " ".join(unescape(re.sub("<[^>]+>", " ", body)).split())
        for attrs, body in re.findall(r"<a\b([^>]*)>(.*?)</a>", html, re.S)
        if f'href="{endpoint}"' in attrs
    ]


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("surface", ["cards", "sidebar", "choose"])
def test_equal_rendered_names_have_stable_visible_codes(user, client, lang, surface):
    first = user.workspace_memberships.get().workspace
    first.organization.name = "Settings"
    first.organization.save(update_fields=["name"])
    first.name = "Morning Crew"
    first.description = ""
    first.save(update_fields=["name", "description"])
    org = Organization.objects.create(name="Settings")
    OrgMembership.objects.create(user=user, organization=org, org_role="member")
    second = Workspace.objects.create(organization=org, name="Morning  Crew", description="")
    WorkspaceMembership.objects.create(user=user, workspace=second, workspace_role="viewer")
    user.last_workspace_id = None if surface == "choose" else first.pk
    user.save(update_fields=["last_workspace_id"])
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    url = reverse("workspaces:list" if surface == "cards" else "dashboard")
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    if surface == "choose":
        assert response.wsgi_request.workspace is None and response.wsgi_request.org is None
        html = html.split("data-home-select-workspace>", 1)[1].split("</section>", 1)[0]
    elif surface == "cards":
        html = "".join(link for link in re.findall(r"<a\b[^>]*>.*?</a>", html, re.S) if "card-hover-lift" in link)
    else:
        html = html.split('id="workspace-picker"', 1)[1].split("</div>\n                </div>", 1)[0]
    for ws in (first, second):
        labels = visible_links(html, ws)
        assert any("Morning Crew" in text and "Settings" in text and str(ws.pk)[:8] in text for text in labels), surface
    user.refresh_from_db()
    assert user.last_workspace_id == (None if surface == "choose" else first.pk)
