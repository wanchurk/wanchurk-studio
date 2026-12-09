"""The in-app API reference renders, is reachable, and carries runnable commands.

Developers wiring this API into Bubble or an agent are often not the people
allowed to issue keys, so the page itself must not sit behind that permission.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import timezone

pytestmark = pytest.mark.django_db


@pytest.fixture
def member_client(client, django_user_model, organization):
    """A plain org member with no manage_api_keys grant."""
    from apps.members.models import OrgMembership

    # The TOS gate sits in front of every authenticated page.
    user = django_user_model.objects.create_user(
        email="docs-reader@example.com",
        password="testpass123",
        name="Docs Reader",
        tos_accepted_at=timezone.now(),
    )
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.MEMBER)
    client.force_login(user)
    return client


def test_the_page_renders_for_a_member_without_key_permissions(member_client):
    response = member_client.get(reverse("api_keys:docs"))
    assert response.status_code == 200, response.content
    body = response.content.decode()
    assert "API" in body


def test_anonymous_visitors_are_sent_to_login(client):
    response = client.get(reverse("api_keys:docs"))
    assert response.status_code == 302
    assert "/login" in response["Location"] or "/accounts/login" in response["Location"]


def test_no_template_syntax_reaches_the_page(member_client):
    """A wrapped {% trans %} literal prints its own source; see the i18n tests."""
    body = member_client.get(reverse("api_keys:docs")).content.decode()
    assert "{%" not in body
    assert "{{" not in body


def test_the_page_lists_every_endpoint_in_the_catalog(member_client):
    from apps.api.docs_catalog import GROUPS

    body = member_client.get(reverse("api_keys:docs")).content.decode()
    for group in GROUPS:
        for endpoint in group.endpoints:
            assert endpoint.path in body, endpoint.path


def test_every_group_carries_a_runnable_command(member_client):
    from apps.api.docs_catalog import GROUPS

    body = member_client.get(reverse("api_keys:docs")).content.decode()
    # Every example must start with a real command and carry the auth header or
    # a documented placeholder — a doc that says "call /posts" is not a doc.
    for group in GROUPS:
        for endpoint in group.endpoints:
            assert endpoint.example, endpoint.path
            assert endpoint.example.startswith(("curl", "claude ")), endpoint.path
    assert body.lower().count("curl") >= sum(len(g.endpoints) for g in GROUPS)


def test_the_commands_use_this_deployment_host(member_client):
    body = member_client.get(reverse("api_keys:docs")).content.decode()
    assert "http://testserver/api/v1" in body
    assert "{base}" not in body.split("<pre", 1)[-1].split("</pre>", 1)[0]


def test_the_query_parameter_and_header_forms_are_both_documented(member_client):
    body = member_client.get(reverse("api_keys:docs")).content.decode()
    assert "Authorization: Bearer $API_KEY" in body
    assert "?api_key=" in body


def test_the_mcp_curl_points_at_this_deployment(member_client):
    body = member_client.get(reverse("api_keys:docs")).content.decode()
    # The URL sits after the JSON body, so look inside the block that carries
    # the request rather than scanning the whole page.
    blocks = [block for block in body.split("<pre") if "tools/list" in block]
    assert blocks, "the MCP example is missing"
    assert any("http://testserver/api/v1/mcp" in block for block in blocks)
