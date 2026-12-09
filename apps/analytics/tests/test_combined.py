"""Combining several accounts: totals add up, and one account is not a combined view."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot
from apps.analytics.tests import test_views as analytics_fixtures

_account = analytics_fixtures._account
owner_client = analytics_fixtures.owner_client
workspace = analytics_fixtures.workspace

pytestmark = pytest.mark.django_db


def _account_with_id(workspace, name, platform_id):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram_login",
        account_platform_id=platform_id,
        account_name=name,
        oauth_access_token="token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _snapshots(account, metric, values):
    today = timezone.now().date()
    for offset, value in enumerate(reversed(values)):
        AccountInsightsSnapshot.objects.create(
            social_account=account,
            metric_key=metric,
            date=today - timedelta(days=offset),
            value=value,
        )


def _combined_url(workspace, accounts):
    return (
        reverse("analytics:combined", kwargs={"workspace_id": workspace.id})
        + "?"
        + "&".join(f"accounts={account.id}" for account in accounts)
    )


def test_two_accounts_are_added_together(owner_client, workspace):
    first = _account(workspace, "instagram_login", "First")
    second = _account_with_id(workspace, "Second", "instagram_login-2")
    # instagram_login reports a cumulative follower total; growth is the
    # difference across the window, so each account adds 20.
    _snapshots(first, "followers", [10, 20, 30])
    _snapshots(second, "followers", [100, 150, 200])

    response = owner_client.get(_combined_url(workspace, [first, second]))

    assert response.status_code == 200
    totals = response.context["totals"]
    assert {row["name"] for row in totals["accounts"]} == {"First", "Second"}
    assert totals["followers"]["available"] is True
    assert totals["followers"]["value"] == pytest.approx(120)  # (30-10) + (200-100)


def test_a_single_account_is_sent_to_its_own_page(owner_client, workspace):
    only = _account(workspace, "instagram_login", "Only")

    response = owner_client.get(_combined_url(workspace, [only]))

    assert response.status_code == 302
    assert response["Location"].endswith(f"/analytics/{only.id}/")


def test_an_unknown_identifier_cannot_widen_the_selection(owner_client, workspace):
    mine = _account(workspace, "instagram_login", "Mine")
    other_workspace_account = _account_with_id(workspace, "Neighbour", "instagram_login-3")
    url = reverse("analytics:combined", kwargs={"workspace_id": workspace.id})
    response = owner_client.get(url, {"accounts": [str(mine.id), "11111111-1111-1111-1111-111111111111"]})

    assert response.status_code == 302  # only one real match -> single-account redirect
    assert response["Location"].endswith(f"/analytics/{mine.id}/")
    assert other_workspace_account.id  # fixture kept for clarity
