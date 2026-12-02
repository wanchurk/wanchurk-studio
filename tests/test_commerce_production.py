"""Exercise the URL configuration chosen at production startup behind HTTPS."""

from runpy import run_module

import pytest
from django.urls import reverse

from apps.commerce.models import SupportConversation
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace


@pytest.fixture
def production_web(client, monkeypatch, settings):
    def configure(flag):
        if flag is None:
            monkeypatch.delenv("COMMERCE_INBOX_ENABLED", raising=False)
        else:
            monkeypatch.setenv("COMMERCE_INBOX_ENABLED", flag)
        production = run_module("config.settings.production")
        settings.ROOT_URLCONF = production["ROOT_URLCONF"]
        settings.SECURE_SSL_REDIRECT = production["SECURE_SSL_REDIRECT"]
        settings.SECURE_PROXY_SSL_HEADER = production["SECURE_PROXY_SSL_HEADER"]
        client.defaults.update(HTTP_HOST="studio.example.com", HTTP_X_FORWARDED_PROTO="https")
        return client

    return configure


@pytest.fixture
def member_workspace(client, organization, org_owner):
    workspace = Workspace.objects.create(name="Shop operations", organization=organization)
    WorkspaceMembership.objects.create(workspace=workspace, user=org_owner, workspace_role="manager")
    client.force_login(org_owner)
    return workspace


@pytest.mark.django_db
@pytest.mark.parametrize(("language", "label"), [("zh", "电商消息"), ("en", "Commerce Messages")])
def test_enabled_member_can_open_commerce_from_social_inbox(production_web, member_workspace, language, label):
    client = production_web("true")
    client.cookies["ui_lang"] = language
    social = reverse("inbox:feed", kwargs={"workspace_id": member_workspace.pk})
    shop = f"/workspace/{member_workspace.pk}/commerce/inbox/"
    page = client.get(social)
    assert page.status_code == 200
    assert f'href="{shop}" data-workspace-section="commerce"' in page.content.decode()
    inbox = client.get(shop)
    assert inbox.status_code == 200
    assert f'<h1 id="commerce-title">{label}</h1>' in inbox.content.decode()
    assert client.get("/commerce/").url == shop


@pytest.mark.django_db
@pytest.mark.parametrize("flag", [None, "false"])
def test_disabled_inbox_hides_routes_without_erasing_saved_conversations(production_web, member_workspace, flag):
    record = SupportConversation.objects.create(
        workspace=member_workspace, platform="other", shop_name="Test shop", subject="Question", body="Original"
    )
    client = production_web(flag)
    root = f"/workspace/{member_workspace.pk}/commerce/inbox/"
    detail = f"{root}{record.pk}/"
    social = client.get(reverse("inbox:feed", kwargs={"workspace_id": member_workspace.pk}))
    assert social.status_code == 200 and 'data-workspace-section="commerce"' not in social.content.decode()
    for url in ("/commerce/", root, f"{root}new/", detail):
        assert client.get(url).status_code == 404
    assert client.post(f"{detail}update/", {"status": "resolved", "revision": record.revision}).status_code == 404
    record.refresh_from_db()
    assert (record.body, record.status, record.revision) == ("Original", "open", 1)
    assert production_web("true").get(detail).status_code == 200


@pytest.mark.django_db
def test_enabled_inbox_does_not_grant_workspace_access(production_web, member_workspace, organization, org_owner):
    client = production_web("true")
    other = Workspace.objects.create(organization=organization, name="Another shop")
    assert client.get(f"/workspace/{other.pk}/commerce/inbox/").status_code == 403
    WorkspaceMembership.objects.filter(workspace=member_workspace, user=org_owner).update(workspace_role="viewer")
    calendar = client.get(reverse("calendar:calendar", kwargs={"workspace_id": member_workspace.pk}))
    assert calendar.status_code == 200 and 'data-workspace-section="commerce"' not in calendar.content.decode()
    root = f"/workspace/{member_workspace.pk}/commerce/inbox/"
    assert client.get(root).status_code == 403
    assert client.get("/commerce/").status_code == 403
    client.logout()
    assert client.get(root).url == f"/accounts/login/?next={root}"
