"""API keys are issued as ``sk_live_…`` and can also arrive as ``?api_key=``.

Two request-driven consumers shaped this: Bubble's API Connector, which builds
requests from a URL, and the keys minted before the prefix rename, which must
keep working. The header stays the documented path; the query parameter is a
fallback that still passes the HTTPS guard.
"""

from __future__ import annotations

import pytest
from django.test import Client
from django.utils import timezone

from apps.api_keys import services
from apps.members.models import PERMISSION_KEYS

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(db):
    from apps.accounts.models import User

    return User.objects.create_user(
        email="key-forms@example.com",
        password="testpass123",
        name="Key Forms",
        tos_accepted_at=timezone.now(),
    )


@pytest.fixture
def organization(db):
    from apps.organizations.models import Organization

    return Organization.objects.create(name="Key Forms Org")


@pytest.fixture
def workspace(db, organization, user):
    from apps.members.models import OrgMembership, WorkspaceMembership
    from apps.workspaces.models import Workspace

    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.OWNER)
    ws = Workspace.objects.create(name="Key Forms WS", organization=organization)
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
    return ws


@pytest.fixture
def social_account(db, workspace):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="li-key-forms",
        account_name="Key Forms Page",
        connection_status="connected",
    )


@pytest.fixture
def issued_key(workspace, social_account, user):
    return services.issue_api_key(
        workspace=workspace,
        social_accounts=[social_account],
        issued_by=user,
        name="forms",
        permissions=list(PERMISSION_KEYS),
    )


class _SecureClient(Client):
    """Forces ``secure=True`` so the production HTTPS guard is satisfied."""

    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


def test_new_keys_are_issued_with_the_sk_live_prefix(issued_key):
    assert issued_key.plaintext_token.startswith("sk_live_")


def test_the_verifier_rejects_non_sk_live_prefixes(issued_key):
    """Only active ``sk_live_`` API keys are accepted; other prefixes return 401."""
    random_part, lookup = issued_key.plaintext_token.split("_", 2)[2].rsplit("_", 1)
    legacy = f"legacy_key_{random_part}_{lookup}"

    assert services.parse_token(legacy) is None

    response = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {legacy}").get("/api/v1/me/")
    assert response.status_code == 401, response.content

    valid_response = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued_key.plaintext_token}").get("/api/v1/me/")
    assert valid_response.status_code == 200, valid_response.content


def test_a_key_in_the_query_parameter_authenticates(issued_key):
    response = _SecureClient().get(f"/api/v1/me/?api_key={issued_key.plaintext_token}")
    assert response.status_code == 200, response.content


def test_the_query_parameter_is_still_refused_over_plain_http(issued_key):
    """Bubble may not set a header, but nothing gets a clear-text exception."""
    response = Client().get(f"/api/v1/me/?api_key={issued_key.plaintext_token}")
    assert response.status_code == 401


def test_a_wrong_key_in_the_query_parameter_is_refused(issued_key):
    response = _SecureClient().get("/api/v1/me/?api_key=sk_live_nope_00000000")
    assert response.status_code == 401


def test_the_header_wins_when_both_are_present(issued_key):
    client = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {issued_key.plaintext_token}")
    response = client.get("/api/v1/me/?api_key=sk_live_nope_00000000")
    assert response.status_code == 200, response.content


@pytest.mark.parametrize(
    "token,expected",
    [
        ("sk_live_abc_def", True),
        ("legacy_key_abc_def", False),
        ("bkb_abc", False),
        ("", False),
        (None, False),
    ],
)
def test_is_api_key_token_recognises_only_sk_live_prefix(token, expected):
    assert services.is_api_key_token(token) is expected
