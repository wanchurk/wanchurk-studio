"""Retired connection types must not be reactivated by saved configuration."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.credentials.forms import PlatformCredentialAdminForm
from apps.credentials.models import PlatformCredential, resolve_platform_credentials
from apps.onboarding.models import ConnectionLink
from apps.social_accounts.models import AnalyticsPlatformConfig, PlatformVisibility, SocialAccount
from apps.social_accounts.views import _get_configured_platforms
from providers import PROVIDER_REGISTRY, get_provider

pytestmark = pytest.mark.django_db
REMOVED = ("linkedin_personal", "linkedin_company")


@pytest.fixture
def studio(client, settings):
    user = User.objects.create_user(email="owner@example.com", name="Pat", tos_accepted_at=timezone.now())
    ws = user.workspace_memberships.get().workspace
    client.force_login(user)
    link = ConnectionLink.objects.create(workspace=ws, created_by=user, expires_at=timezone.now() + timedelta(days=1))
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        k: {"client_id": "placeholder", "client_secret": "placeholder"} for k in (*REMOVED, "youtube")
    }
    for slug in REMOVED:
        row = PlatformCredential.objects.create(organization=ws.organization, platform=slug)
        PlatformCredential.objects.filter(pk=row.pk).update(is_configured=True)
        PlatformVisibility.objects.update_or_create(platform=slug, defaults={"is_visible": True})
    return ws, link


@pytest.mark.parametrize("slug", REMOVED)
def test_retired_provider_unregistered(slug):
    assert slug not in PROVIDER_REGISTRY
    with pytest.raises(ValueError, match="No provider registered"):
        get_provider(slug, {})
    assert "instagram" in PROVIDER_REGISTRY and "youtube" in PROVIDER_REGISTRY


@pytest.mark.parametrize("slug", REMOVED)
def test_no_configuration_fallback(studio, slug):
    ws, _ = studio
    assert slug not in _get_configured_platforms(ws.organization_id)
    assert slug not in dict(PlatformVisibility.visible_choices())
    assert slug not in AnalyticsPlatformConfig.enabled_platforms()
    assert slug not in dict(PlatformCredentialAdminForm().fields["platform"].choices)
    assert not resolve_platform_credentials(slug, ws.organization_id)
    assert "youtube" in _get_configured_platforms(ws.organization_id)
    assert PlatformCredential.objects.filter(platform=slug, organization=ws.organization).exists()


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("screen", ["workspace", "invite", "accounts"])
def test_connection_choices_exclude_retired(studio, client, lang, screen):
    ws, link = studio
    client.cookies["ui_lang"] = lang
    url = {
        "workspace": reverse("social_accounts:connect", args=[ws.pk]),
        "invite": reverse("onboarding:connection_page", args=[link.token]),
        "accounts": reverse("social_accounts:list", args=[ws.pk]),
    }[screen]
    response = client.get(url)
    assert response.status_code == 200
    choices = dict(response.context["platform_choices"])
    assert "youtube" in choices and not (choices.keys() & set(REMOVED))
    assert b"linkedin" not in response.content.lower()


@pytest.mark.parametrize("slug", REMOVED)
@pytest.mark.parametrize("surface", ["workspace", "invite", "callback", "public_callback", "reconnect", "picker"])
def test_old_links_stop_before_oauth(studio, client, slug, surface, monkeypatch):
    ws, link = studio

    def unexpected(*args, **kwargs):
        pytest.fail("retired channel reached provider construction")

    for module in ("apps.social_accounts.views", "apps.onboarding.views"):
        monkeypatch.setattr(module + "._get_provider_for_platform", unexpected)
    account = SocialAccount.objects.create(
        workspace=ws, platform=slug, account_platform_id="retained", account_name="Historic", connection_status="error"
    )
    start = SocialAccount.objects.values().get(pk=account.pk)
    if surface in ("workspace", "invite"):
        url = (
            reverse("social_accounts:connect", args=[ws.pk])
            if surface == "workspace"
            else reverse("onboarding:connection_oauth_start", args=[link.token])
        )
        response = client.post(url, {"platform": slug})
    elif surface == "picker":
        session = client.session
        session["oauth_page_select"] = {"workspace_id": str(ws.pk), "platform": slug, "pages": []}
        session.save()
        response = client.get(reverse("social_accounts:select_account"))
    elif surface == "reconnect":
        response = client.post(reverse("social_accounts:reconnect", args=[ws.pk, account.pk]))
    else:
        name = "social_accounts" if surface == "callback" else "onboarding"
        response = client.get(reverse(name + ":oauth_callback", args=[slug]))
    assert response.status_code == 404
    assert SocialAccount.objects.values().get(pk=account.pk) == start
    assert not link.usages.exists()


def _historical_account(ws, slug):
    from apps.social_accounts.error_messages import RECONNECT_MESSAGE

    return SocialAccount.objects.create(
        workspace=ws,
        platform=slug,
        account_platform_id=f"native-{slug}",
        account_name=f"Archive {slug}",
        connection_status="error",
        last_error=RECONNECT_MESSAGE,
        oauth_access_token="synthetic-access",
        oauth_refresh_token="synthetic-refresh",
    )


@pytest.mark.parametrize("slug", (*REMOVED, "youtube"))
def test_admin_edit_preserves_platform_and_grant(studio, slug, rf):
    from django.contrib import admin

    ws, _ = studio
    item = _historical_account(ws, slug)
    request = rf.get("/admin/")
    request.user = User.objects.create_superuser(email="staff@example.com", name="QA")
    model_admin = admin.site._registry[SocialAccount]
    available = dict(model_admin.get_form(request).base_fields["platform"].choices)
    assert "facebook" in available and not available.keys() & set(REMOVED)
    edit = model_admin.get_form(request, item, change=True)
    assert "platform" in model_admin.get_readonly_fields(request, item)
    assert "platform" not in edit.base_fields
    assert (
        not {"oauth_access_token", "oauth_refresh_token", "oauth_facebook_user_access_token"} & edit.base_fields.keys()
    )
    # Submit the edit using the bound form's initial values, just as the admin renders them.
    from django.forms import MultiWidget

    data = {}
    for field in edit(instance=item):
        widget = field.field.widget
        value = field.value()
        if isinstance(widget, MultiWidget):
            for index, (child, part) in enumerate(zip(widget.widgets, widget.decompress(value), strict=True)):
                data[f"{field.name}_{index}"] = child.format_value(part) or ""
        elif value is not None:
            data[field.name] = value
    data["account_name"] = "Renamed archive"
    form = edit(data=data, instance=item)
    assert form.is_valid(), form.errors.as_data()
    model_admin.save_model(request, form.save(commit=False), form, True)
    item.refresh_from_db()
    assert (item.account_name, item.platform, item.account_platform_id) == ("Renamed archive", slug, f"native-{slug}")
    assert (item.oauth_access_token, item.oauth_refresh_token) == ("synthetic-access", "synthetic-refresh")


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("screen", ["accounts", "expired", "sidebar"])
def test_history_retains_names_but_not_unusable_actions(studio, client, lang, screen):
    ws, _ = studio
    client.cookies["ui_lang"] = lang
    archived = [_historical_account(ws, slug) for slug in REMOVED]
    active = _historical_account(ws, "facebook")
    path = reverse("social_accounts:list", args=[ws.pk])
    if screen == "sidebar":
        path = reverse("calendar:calendar", args=[ws.pk])
    response = client.get(path, {"health": "expired"} if screen == "expired" else {})
    assert response.status_code == 200
    body = response.content.decode()
    if screen != "sidebar":
        body = body.split("<main", 1)[1].split("</main>", 1)[0]
    assert reverse("social_accounts:reconnect", args=[ws.pk, active.pk]) in body
    for item in archived:
        assert item.account_name in body
        assert reverse("social_accounts:detail", args=[ws.pk, item.pk]) in body
        assert reverse("social_accounts:reconnect", args=[ws.pk, item.pk]) not in body
        if screen == "accounts":
            section = body.split(f'id="account-{item.pk}"', 1)[1].split('id="account-', 1)[0]
            assert "Please reconnect" not in section
            assert ("已停止接入" if lang == "zh" else "Integration retired") in section


@pytest.mark.parametrize("slug", REMOVED)
def test_stale_webhook_warning_cannot_offer_reconnect(studio, client, slug):
    ws, _ = studio
    item = _historical_account(ws, slug)
    SocialAccount.objects.filter(pk=item.pk).update(
        connection_status="connected", webhooks_active=False, webhook_needs_reconnect=True, last_error=""
    )
    response = client.get(reverse("social_accounts:list", args=[ws.pk]))
    assert response.status_code == 200 and item.account_name in response.content.decode()
    assert reverse("social_accounts:reconnect", args=[ws.pk, item.pk]) not in response.content.decode()
    assert "data-slot-loader>" not in response.content.decode()


@pytest.mark.parametrize("slug", REMOVED)
def test_retired_retry_is_inert(studio, client, slug, monkeypatch):
    ws, _ = studio
    item = _historical_account(ws, slug)
    SocialAccount.objects.filter(pk=item.pk).update(connection_status="connected", webhook_retry_count=3)
    original = SocialAccount.objects.values().get(pk=item.pk)

    def unexpected(*args, **kwargs):
        pytest.fail("retired connection tried to resubscribe")

    monkeypatch.setattr("apps.social_accounts.views.subscribe_account_webhooks", unexpected)
    response = client.post(reverse("social_accounts:retry_webhooks", args=[ws.pk, item.pk]))
    assert response.status_code == 404
    assert SocialAccount.objects.values().get(pk=item.pk) == original
