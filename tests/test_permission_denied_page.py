"""Regression tests for bilingual and white-labeled 403 Permission Denied rendering."""

from __future__ import annotations

import re
from html import escape, unescape

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.views.defaults import permission_denied

from apps.accounts.models import User
from apps.analytics.signals import suppress_analytics_backfills
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

RESTRICTED_WORKSPACE_ROUTES = (
    "social_accounts:list",
    "social_accounts:connect",
    "social_accounts:connect_bluesky",
    "social_accounts:connect_mastodon",
    "social_accounts:connect_devto",
    "social_accounts:connect_whatsapp",
)


@pytest.fixture
def workspace_actors():
    now = timezone.now()
    owner = User.objects.create_user(email="owner403@example.invalid", name="Owner", tos_accepted_at=now)
    viewer = User.objects.create_user(email="viewer403@example.invalid", name="Viewer", tos_accepted_at=now)
    manager = User.objects.create_user(email="manager403@example.invalid", name="Manager", tos_accepted_at=now)
    for user in (viewer, manager):
        personal_orgs = list(OrgMembership.objects.filter(user=user).values_list("organization_id", flat=True))
        if personal_orgs:
            Organization.objects.filter(pk__in=personal_orgs).delete()

    org = Organization.objects.create(name="OrgSensitive403", default_timezone="UTC")
    ws = Workspace.objects.create(organization=org, name="WsSensitive403", approval_workflow_mode="none")
    OrgMembership.objects.create(user=owner, organization=org, org_role="owner")
    WorkspaceMembership.objects.create(user=owner, workspace=ws, workspace_role="owner")
    OrgMembership.objects.create(user=viewer, organization=org, org_role="member")
    WorkspaceMembership.objects.create(user=viewer, workspace=ws, workspace_role="viewer")
    viewer.last_workspace_id = ws.id
    viewer.save(update_fields=["last_workspace_id"])

    OrgMembership.objects.create(user=manager, organization=org, org_role="member")
    WorkspaceMembership.objects.create(user=manager, workspace=ws, workspace_role="manager")
    manager.last_workspace_id = ws.id
    manager.save(update_fields=["last_workspace_id"])

    with suppress_analytics_backfills():
        account = SocialAccount.objects.create(
            workspace=ws,
            platform="facebook",
            account_name="Sample Page",
            account_handle="sample_page",
            account_platform_id="sample-fb-403",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
    return ws, viewer, manager, account


@pytest.mark.parametrize("route_name", RESTRICTED_WORKSPACE_ROUTES)
@pytest.mark.parametrize("lang", ["en", "zh"])
def test_restricted_member_403_renders_bilingual_page(workspace_actors, settings, route_name, lang):
    settings.DEBUG = False
    ws, viewer, _, _ = workspace_actors
    client = Client()
    client.force_login(viewer)
    client.cookies["ui_lang"] = lang

    response = client.get(reverse(route_name, args=[ws.pk]), secure=True, follow=False)
    html = response.content.decode("utf-8")

    assert response.status_code == 403
    assert "403.html" in [t.name for t in response.templates]
    assert "<form" not in html.lower()
    assert "<input" not in html.lower()
    assert "{{" not in html and "{%" not in html
    assert "OrgSensitive403" not in html and "WsSensitive403" not in html
    assert 'href="/"' in html

    if lang == "zh":
        assert 'lang="zh-Hans"' in html
        assert "无权访问此页面" in html
        assert "返回首页" in html
        assert "403 Forbidden" not in html
    else:
        assert 'lang="en"' in html
        assert "Access Denied" in html
        assert not CJK_RE.search(html)


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_restricted_member_reconnect_direct_get_403_localized(workspace_actors, settings, lang):
    settings.DEBUG = False
    ws, viewer, _, account = workspace_actors
    client = Client()
    client.force_login(viewer)
    client.cookies["ui_lang"] = lang

    response = client.get(reverse("social_accounts:reconnect", args=[ws.pk, account.pk]), secure=True, follow=False)
    html = response.content.decode("utf-8")

    assert response.status_code == 403
    assert "403.html" in [t.name for t in response.templates]
    assert "<form" not in html.lower()
    if lang == "zh":
        assert "无权访问此页面" in html
        assert "403 Forbidden" not in html
    else:
        assert "Access Denied" in html
        assert not CJK_RE.search(html)


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_403_page_honors_whitelabel_brand_in_both_languages(workspace_actors, settings, lang):
    settings.DEBUG = False
    settings.BRAND_NAME = "Acme Portal"
    ws, viewer, _, _ = workspace_actors
    client = Client()
    client.force_login(viewer)
    client.cookies["ui_lang"] = lang

    response = client.get(reverse("social_accounts:list", args=[ws.pk]), secure=True, follow=False)
    html = response.content.decode("utf-8")

    assert response.status_code == 403
    assert "Acme Portal" in html
    assert settings.SHIPPED_BRAND_NAME not in html
    if lang == "zh":
        assert "无权访问此页面" in html
        assert "403 Forbidden" not in html
    else:
        assert "Access Denied" in html


@pytest.mark.parametrize(("lang", "label"), [("zh", "403 无权访问"), ("en", "403 Access Denied")])
@pytest.mark.parametrize("brand", ["Social Accounts Pro", "R&D <Social Accounts> &amp; Co."])
def test_403_document_title_preserves_the_configured_brand(workspace_actors, settings, lang, label, brand):
    settings.DEBUG = False
    settings.BRAND_NAME = brand
    ws, viewer, _, _ = workspace_actors
    client = Client()
    client.force_login(viewer)
    client.cookies["ui_lang"] = lang

    response = client.get(reverse("social_accounts:list", args=[ws.pk]), secure=True, follow=False)
    assert response.status_code == 403 and "403.html" in [t.name for t in response.templates]
    html = response.content.decode(response.charset)
    assert f'translate="no">{escape(brand)}</span>' in html
    # A title is text, not nested markup. Decode character references exactly once, as a browser does.
    titles = re.findall(r"<title>([^<]*)</title>", html)
    assert [unescape(text) for text in titles] == [f"{label} · {brand}"]


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_403_page_does_not_leak_exception_message_or_path(workspace_actors, settings, lang):
    settings.DEBUG = False
    _, viewer, _, _ = workspace_actors
    rf = RequestFactory()
    request = rf.get("/internal/secret-path-403/")
    request.user = viewer
    request.COOKIES["ui_lang"] = lang

    response = permission_denied(request, exception=PermissionDenied("SECRET_REASON_SHOULD_NOT_APPEAR"))
    html = response.content.decode("utf-8")

    assert response.status_code == 403
    assert "SECRET_REASON_SHOULD_NOT_APPEAR" not in html
    assert "secret-path-403" not in html


def test_manager_access_and_reconnect_method_guard_unchanged(workspace_actors, settings):
    settings.DEBUG = False
    ws, _, manager, account = workspace_actors
    client = Client()
    client.force_login(manager)
    client.cookies["ui_lang"] = "zh"

    for route_name in RESTRICTED_WORKSPACE_ROUTES:
        response = client.get(reverse(route_name, args=[ws.pk]), secure=True, follow=False)
        assert response.status_code == 200, route_name

    reconnect_response = client.get(
        reverse("social_accounts:reconnect", args=[ws.pk, account.pk]),
        secure=True,
        follow=False,
    )
    assert reconnect_response.status_code == 405
