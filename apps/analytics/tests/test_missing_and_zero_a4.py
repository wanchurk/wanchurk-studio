"""Regression suite for A4 analytics missing/zero/prior-zero/follower/title fixes."""

from __future__ import annotations

import html as html_lib
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.models import AccountInsightsSnapshot
from apps.analytics.tiktok_access import record_token_scopes
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.social_accounts.profile import TIKTOK_TOTALS_SOURCE
from apps.workspaces.models import Workspace
from providers.types import OAuthTokens

FIXED_NOW = datetime(2024, 3, 10, 12, 0, tzinfo=UTC)
FIXED_TODAY = date(2024, 3, 10)

DELTA_RE = re.compile(r'<span\s+class="a-delta\s+([^"]+)"[^>]*title="([^"]*)"[^>]*>([^<]*)</span>')
CANVAS_SERIES_RE = re.compile(r'id="analytics-area-chart"[^>]*data-series="([^"]*)"', re.S)
HERO_VAL_RE = re.compile(r'font-size:\s*2\.25rem;[^"]*">([^<]+)</span>')
STAT_VAL_RE = re.compile(r'<span style="font-size:\s*1\.6rem;[^"]*">([^<]+)</span>')
COMBINED_VAL_RE = re.compile(r'<div style="font-size:\s*1\.6rem;[^"]*">\s*([^<\s][^<]*?)\s*</div>')
HEADER_FOLLOWERS_RE = re.compile(r'(?:Followers|粉丝(?:数)?)</div>\s*<div class="a-mono"[^>]*>([^<]+)</div>')


@pytest.fixture
def pinned_clock(monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: FIXED_NOW)
    monkeypatch.setattr(timezone, "localdate", lambda value=None, timezone=None: FIXED_TODAY)


@pytest.fixture
def ws_owner(db, settings):
    settings.TIKTOK_ACCOUNT_STATS_ENABLED = True
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "test", "client_secret": "test", "account_stats_enabled": True}
    }
    org = Organization.objects.create(name="A4 Analytics Org")
    user = User.objects.create_user(
        email="a4-owner@example.com",
        password=None,
        name="A4 Owner",
        tos_accepted_at=FIXED_NOW,
    )
    OrgMembership.objects.create(user=user, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    ws = Workspace.objects.create(organization=org, name="A4 Analytics WS")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
    return ws, user


def _make_account(
    ws: Workspace, platform: str, slug: str, *, follower_count: int = 0, token: str = "tok"
) -> SocialAccount:
    return SocialAccount.objects.create(
        workspace=ws,
        platform=platform,
        account_platform_id=slug,
        account_name=slug,
        oauth_access_token=token,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        follower_count=follower_count,
    )


def _seed_snap(acc: SocialAccount, key: str, d_str: str, val, **extra):
    row = AccountInsightsSnapshot.objects.create(
        social_account=acc,
        metric_key=key,
        date=date.fromisoformat(d_str),
        value=str(Decimal(str(val))),
        **extra,
    )
    AccountInsightsSnapshot.objects.filter(pk=row.pk).update(captured_at=FIXED_NOW)
    return row


def _set_locale(client, locale: str) -> None:
    client.cookies["ui_lang"] = "zh" if locale == "zh-hans" else "en"
    client.cookies["django_language"] = locale


@pytest.mark.django_db
@pytest.mark.parametrize("platform,metric_key", [("tiktok", "views"), ("pinterest", "impressions")])
@pytest.mark.parametrize("locale", ["en", "zh-hans"])
@pytest.mark.parametrize(
    "scenario,prev_rows,cur_rows,exp_series,exp_display,exp_chip",
    [
        (
            "explicit_zero",
            {"2024-02-27": 8},
            {"2024-03-05": 5, "2024-03-06": 0, "2024-03-07": 11},
            [None, 5.0, 0.0, 11.0, None, None, None],
            "16",
            "+100.0%",
        ),
        (
            "prior_zero",
            {"2024-02-27": 0},
            {"2024-03-05": 5, "2024-03-06": 3, "2024-03-07": 11},
            [None, 5.0, 3.0, 11.0, None, None, None],
            "19",
            None,
        ),
        (
            "equal_19",
            {"2024-02-27": 19},
            {"2024-03-05": 5, "2024-03-06": 3, "2024-03-07": 11},
            [None, 5.0, 3.0, 11.0, None, None, None],
            "19",
            "0%",
        ),
        (
            "one_gap",
            {"2024-02-27": 8},
            {"2024-03-05": 5, "2024-03-07": 11},
            [None, 5.0, None, 11.0, None, None, None],
            "16",
            "+100.0%",
        ),
        (
            "no_previous",
            {},
            {"2024-03-05": 5, "2024-03-06": 3, "2024-03-07": 11},
            [None, 5.0, 3.0, 11.0, None, None, None],
            "19",
            None,
        ),
        (
            "unknown",
            {},
            {},
            [None, None, None, None, None, None, None],
            "—",
            None,
        ),
        (
            "observed_zero",
            {},
            {"2024-03-05": 0},
            [None, 0.0, None, None, None, None, None],
            "0",
            None,
        ),
    ],
)
def test_zeroctrl_and_chartdraw_scenarios_en_and_zh(
    client,
    pinned_clock,
    ws_owner,
    platform,
    metric_key,
    locale,
    scenario,
    prev_rows,
    cur_rows,
    exp_series,
    exp_display,
    exp_chip,
):
    ws, user = ws_owner
    client.force_login(user)
    _set_locale(client, locale)
    acc = _make_account(ws, platform, f"{platform}-{scenario}-{locale}")
    for d_str, v in {**prev_rows, **cur_rows}.items():
        _seed_snap(acc, metric_key, d_str, v)
    if scenario == "unknown":
        post = Post.objects.create(workspace=ws, title="Published unmeasured")
        PlatformPost.objects.create(
            post=post,
            social_account=acc,
            status=PlatformPost.Status.PUBLISHED,
            published_at=FIXED_NOW,
        )

    resp = client.get(reverse("analytics:account", args=[ws.id, acc.id]), {"range": "7"})
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")

    m_ser = CANVAS_SERIES_RE.search(body)
    assert m_ser is not None
    assert json.loads(html_lib.unescape(m_ser.group(1))) == exp_series
    assert HERO_VAL_RE.search(body).group(1).strip() == exp_display

    stat_vals = [v.strip() for v in STAT_VAL_RE.findall(body)]
    assert stat_vals[0] == exp_display
    assert all(v == "—" for v in stat_vals[1:])

    chips = [
        {"cls": c.strip(), "title": html_lib.unescape(t), "text": tx.strip()} for c, t, tx in DELTA_RE.findall(body)
    ]
    if exp_chip is None:
        assert chips == []
    else:
        assert [c["text"] for c in chips] == [exp_chip, exp_chip]
        for ch in chips:
            if locale == "en":
                assert ch["title"] == "Change vs. the previous 7 days, calculated by wanchurk-studio"
            else:
                assert ch["title"] == "与前 7 天相比的变化，由 wanchurk-studio 计算"


@pytest.mark.django_db
@pytest.mark.parametrize("locale", ["en", "zh-hans"])
def test_combined_mixed_distinguishes_observed_zero_from_unobserved(client, pinned_clock, ws_owner, locale):
    ws, user = ws_owner
    client.force_login(user)
    _set_locale(client, locale)
    acc_zero = _make_account(ws, "tiktok", f"tt-zero-{locale}")
    _seed_snap(acc_zero, "views", "2024-03-05", 0)
    acc_unk = _make_account(ws, "pinterest", f"pin-unk-{locale}")

    resp = client.get(
        reverse("analytics:combined", args=[ws.id]),
        {"range": "7", "accounts": [str(acc_zero.id), str(acc_unk.id)]},
    )
    assert resp.status_code == 200
    cards = {c["metric"]: c for c in resp.context["totals"]["cards"]}
    assert cards["views"]["available"] is True
    assert cards["views"]["value"] == 0.0
    assert cards["impressions"]["available"] is False

    comb_vals = [v.strip() for v in COMBINED_VAL_RE.findall(resp.content.decode("utf-8"))]
    assert comb_vals.count("0") == 1
    assert "—" in comb_vals


@pytest.mark.django_db
def test_follower_count_parity_between_account_detail_and_analytics_header(client, pinned_clock, ws_owner):
    ws, user = ws_owner
    client.force_login(user)

    tt_62 = _make_account(ws, "tiktok", "tt-62", follower_count=0, token="tok-tt-62")
    record_token_scopes(
        "test", OAuthTokens(access_token="tok-tt-62", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    _seed_snap(tt_62, "followers", "2024-03-10", 62, raw=dict(TIKTOK_TOTALS_SOURCE), errors={})

    tt_0 = _make_account(ws, "tiktok", "tt-0", follower_count=0, token="tok-tt-0")
    record_token_scopes(
        "test", OAuthTokens(access_token="tok-tt-0", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    _seed_snap(tt_0, "followers", "2024-03-10", 0, raw=dict(TIKTOK_TOTALS_SOURCE), errors={})

    tt_uncol = _make_account(ws, "tiktok", "tt-uncol", follower_count=0, token="tok-tt-uncol")
    record_token_scopes(
        "test", OAuthTokens(access_token="tok-tt-uncol", expires_in=3600, scope="user.info.stats"), enabled=True
    )

    pin_62 = _make_account(ws, "pinterest", "pin-62", follower_count=62)
    pin_uncol = _make_account(ws, "pinterest", "pin-uncol", follower_count=0)

    for acc in (tt_62, tt_0, tt_uncol, pin_62, pin_uncol):
        p = Post.objects.create(workspace=ws, title="Post")
        PlatformPost.objects.create(
            post=p, social_account=acc, status=PlatformPost.Status.PUBLISHED, published_at=FIXED_NOW
        )

    cases = [
        (tt_62, "62", "62"),
        (tt_0, "0", "0"),
        (tt_uncol, "Not available", "—"),
        (pin_62, "62", "62"),
        (pin_uncol, "Not available", "—"),
    ]
    for acc, exp_detail, exp_header in cases:
        r_det = client.get(reverse("social_accounts:detail", args=[ws.id, acc.id]))
        r_an = client.get(reverse("analytics:account", args=[ws.id, acc.id]), {"range": "7"})
        assert r_det.status_code == 200 and r_an.status_code == 200
        blk = r_det.content.decode("utf-8").split('data-profile-metric="followers"', 1)[1].split("</div>", 1)[0]
        det_val = re.search(r'<dd[^>]*class="[^"]*mt-1[^"]*"[^>]*>(.*?)</dd>', blk, re.S).group(1).strip()
        hdr_val = HEADER_FOLLOWERS_RE.search(r_an.content.decode("utf-8")).group(1).strip()
        assert det_val == exp_detail
        assert hdr_val == exp_header


@pytest.mark.django_db
@pytest.mark.parametrize("brand_name", ["Beacon Labs", "Social Accounts Pro"])
def test_delta_chip_title_localization_and_whitelabel_brand_override(
    client, pinned_clock, ws_owner, settings, brand_name
):
    settings.BRAND_NAME = brand_name
    ws, user = ws_owner
    client.force_login(user)
    acc = _make_account(ws, "tiktok", f"tt-wl-{brand_name}")
    _seed_snap(acc, "views", "2024-01-25", 10)
    _seed_snap(acc, "views", "2024-03-05", 20)

    _set_locale(client, "en")
    r_en = client.get(reverse("analytics:account", args=[ws.id, acc.id]), {"range": "30"})
    en_titles = [html_lib.unescape(t) for _, t, _ in DELTA_RE.findall(r_en.content.decode("utf-8"))]
    assert en_titles == [f"Change vs. the previous 30 days, calculated by {brand_name}"] * 2

    _set_locale(client, "zh-hans")
    r_zh = client.get(reverse("analytics:account", args=[ws.id, acc.id]), {"range": "30"})
    zh_titles = [html_lib.unescape(t) for _, t, _ in DELTA_RE.findall(r_zh.content.decode("utf-8"))]
    assert zh_titles == [f"与前 30 天相比的变化，由 {brand_name} 计算"] * 2
