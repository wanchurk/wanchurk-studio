"""Exercise the production RBAC, billing boundary, client and database. Only HTTP is intercepted."""

import httpx
import pytest
from background_task.models import Task
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import Idea
from apps.intelligence.models import IntelligenceSubscription, IntelligenceUsageEvent, StudioCheckoutAttempt
from apps.members.models import OrgMembership, WorkspaceMembership
from tests.test_member_operators import NEW_OPERATOR, operator_data

pytestmark = pytest.mark.urls("tests.test_member_operators_urls")
SITE_MARKER = "fixture-site-not-a-credential"
TENANT_MARKER = "fixture-tenant-not-a-credential"


@pytest.fixture
def operator(client, db):
    issuer = User.objects.create_superuser(email="issuer@example.com", tos_accepted_at=timezone.now())
    client.force_login(issuer)
    data = operator_data()
    assert client.post(NEW_OPERATOR, data).status_code == 302
    client.logout()
    assert client.login(email="operator@example.com", password=data["password1"])
    assert client.get("/").url == reverse("accounts:accept_terms")
    assert client.post(reverse("accounts:accept_terms"), {"agree": "on"}).url == "/"
    return User.objects.get(email="operator@example.com")


@pytest.fixture
def upstream(settings, monkeypatch):
    settings.INTELLIGENCE_ENABLED = True
    settings.INTELLIGENCE_PUBLIC_URL = "https://intelligence.example.com/v1"
    settings.INTELLIGENCE_INTERNAL_URL = "https://intelligence.example.com/internal/v1"
    settings.INTELLIGENCE_OPERATOR_API_KEY = SITE_MARKER
    calls, responses = [], {}

    def intercept(_client, request, **kwargs):
        calls.append(request)
        key = (request.method, request.url.path)
        assert key in responses, f"Unexpected outbound HTTP: {key}"
        if isinstance(responses[key], httpx.TransportError):
            raise responses[key]
        status, data = responses[key]
        return httpx.Response(status, json=data, request=request)

    monkeypatch.setattr(httpx.Client, "send", intercept)
    return calls, responses


def test_new_operator_runs_real_tool_without_a_tenant_subscription(client, operator, upstream):
    calls, responses = upstream
    org = operator.org_memberships.get().organization
    url = reverse("intelligence:list-niches", args=[org.pk])
    responses[("GET", "/v1/research/niches")] = (
        200,
        {"niches": [{"slug": "fixture-catalog", "name": "Upstream-only result", "gap_count": 4}]},
    )
    result = client.post(url, HTTP_HX_REQUEST="true")
    assert result.status_code == 200
    assert b"Upstream-only result" in result.content
    assert len(calls) == 1 and calls[0].headers["Authorization"] == f"Bearer {SITE_MARKER}"
    event = IntelligenceUsageEvent.objects.get(user=operator, organization=org)
    assert event.status_code == 200 and event.credits_charged == 0
    assert not IntelligenceSubscription.objects.exists() and not StudioCheckoutAttempt.objects.exists()


def test_sponsored_playground_does_not_display_paid_preview_or_fetch_remote_state(client, operator, upstream):
    org = operator.org_memberships.get().organization
    calls, _ = upstream
    before = Task.objects.count()
    response = client.get(reverse("intelligence:playground", args=[org.pk]))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Site-sponsored access" in html
    assert reverse("intelligence:list-niches", args=[org.pk]) in html
    assert 'class="intel-submit" disabled' not in html and "Example output" not in html
    assert reverse("intelligence:subscribe", args=[org.pk]) not in html and "1 credit" not in html
    assert SITE_MARKER not in html and not calls and Task.objects.count() == before
    assert 'for="cg-niche"' in html and "load the niche catalog right now" not in html


def test_operator_never_borrows_an_active_tenants_key_or_billing(client, operator, user, settings, upstream):
    calls, responses = upstream
    tenant = user.org_memberships.get().organization
    sub = IntelligenceSubscription.objects.create(
        organization=tenant, status="active", plan_slug="tenant-plan", intelligence_api_key=TENANT_MARKER
    )
    playground = reverse("intelligence:playground", args=[tenant.pk])
    tool = reverse("intelligence:list-niches", args=[tenant.pk])
    checkout = reverse("intelligence:checkout", args=[tenant.pk])
    assert client.get(playground).status_code == 403
    assert client.post(tool, HTTP_HX_REQUEST="true").status_code == 403
    assert client.post(checkout, {"plan": "tenant-plan"}).status_code == 403
    OrgMembership.objects.create(user=operator, organization=tenant, org_role="member")
    assert client.post(checkout, {"plan": "tenant-plan"}).status_code == 403  # No billing role.
    settings.INTELLIGENCE_OPERATOR_API_KEY = ""
    unavailable = client.get(playground)
    assert unavailable.status_code == 503 and b"Site-sponsored Intelligence is unavailable." in unavailable.content
    assert reverse("intelligence:subscribe", args=[tenant.pk]).encode() not in unavailable.content
    unavailable = client.post(tool, HTTP_HX_REQUEST="true")
    assert unavailable.status_code == 503 and b"Site-sponsored Intelligence is unavailable." in unavailable.content
    assert not calls and not IntelligenceUsageEvent.objects.exists()
    settings.INTELLIGENCE_OPERATOR_API_KEY = SITE_MARKER
    assert client.get(playground).status_code == 200 and not calls
    responses[("GET", "/v1/research/niches")] = (200, {"niches": []})
    assert client.post(tool).status_code == 200
    assert [req.headers["Authorization"] for req in calls] == [f"Bearer {SITE_MARKER}"]
    assert IntelligenceUsageEvent.objects.get(organization=tenant, user=operator).credits_charged == 0
    sub.refresh_from_db()
    assert sub.intelligence_api_key == TENANT_MARKER and sub.status == "active"
    # The regular tenant user still takes the existing, separately billed path.
    client.force_login(user)
    assert client.post(tool).status_code == 200
    assert calls[-1].headers["Authorization"] == f"Bearer {TENANT_MARKER}"
    assert IntelligenceUsageEvent.objects.get(organization=tenant, user=user).credits_charged == 1


@pytest.mark.parametrize("code", [401, 402, 403])
def test_rejected_or_exhausted_sponsored_key_does_not_ask_to_pay(client, operator, upstream, code):
    calls, responses = upstream
    org = operator.org_memberships.get().organization
    responses[("GET", "/v1/research/niches")] = (code, {"message": "Purchase more credits"})
    response = client.post(reverse("intelligence:list-niches", args=[org.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 503 and b"Site-sponsored Intelligence is unavailable." in response.content
    assert b"Purchase more credits" not in response.content and b"/portal/" not in response.content
    assert len(calls) == 1 and not StudioCheckoutAttempt.objects.exists()
    event = IntelligenceUsageEvent.objects.get(organization=org, user=operator)
    assert event.status_code == code and event.credits_charged == 0


@pytest.mark.parametrize(
    "endpoint,method",
    [
        ("subscribe", "get"),
        ("checkout", "post"),
        ("discard-checkout", "post"),
        ("recover", "post"),
        ("portal", "post"),
        ("billing-settings", "get"),
        ("update-billing-contact", "post"),
    ],
)
def test_direct_billing_urls_do_not_enter_or_mutate_checkout(client, operator, upstream, endpoint, method):
    org = operator.org_memberships.get().organization
    before = Task.objects.count()
    response = getattr(client, method)(
        reverse(f"intelligence:{endpoint}", args=[org.pk]), {"plan": "trial", "billing_email": "ignored@example.com"}
    )
    assert response.status_code == 302 and response.url == reverse("intelligence:playground", args=[org.pk])
    org.refresh_from_db()
    assert org.billing_email == "" and not upstream[0]
    assert not StudioCheckoutAttempt.objects.exists() and not IntelligenceSubscription.objects.exists()
    assert Task.objects.count() == before


def test_sponsored_operator_cannot_activate_someone_elses_checkout_or_poll_billing(client, operator, user, upstream):
    org = operator.org_memberships.get().organization
    attempt = StudioCheckoutAttempt.objects.create(
        organization=org, user=user, status="open", plan_slug="tenant-plan", stripe_session_id="fixture-session"
    )
    response = client.get(reverse("intelligence_global:activate"), {"session_id": attempt.stripe_session_id})
    assert response.status_code == 403
    for name in ("finalizing", "finalizing-status"):
        assert client.get(reverse(f"intelligence_global:{name}")).status_code == 403
    assert client.get(reverse("intelligence:status", args=[org.pk])).status_code == 204
    attempt.refresh_from_db()
    assert attempt.status == "open" and not IntelligenceSubscription.objects.exists() and not upstream[0]


def test_sponsorship_does_not_follow_workspace_membership_or_survive_demoted_staff(client, operator, user, upstream):
    org = operator.org_memberships.get().organization
    ws = operator.workspace_memberships.get().workspace
    OrgMembership.objects.create(user=user, organization=org, org_role="member")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="manager")
    tool = reverse("intelligence:list-niches", args=[org.pk])
    client.force_login(user)
    assert client.post(tool, HTTP_HX_REQUEST="true").status_code == 402
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    assert client.post(tool, HTTP_HX_REQUEST="true").status_code == 402
    operator.is_staff = False
    operator.save(update_fields=["is_staff"])
    client.force_login(operator)
    assert client.post(tool, HTTP_HX_REQUEST="true").status_code == 402
    assert not upstream[0] and not IntelligenceUsageEvent.objects.exists()


def test_disabled_integration_does_not_block_local_ai_studio_or_override_workspace_rbac(
    client, operator, user, upstream
):
    org = operator.org_memberships.get().organization
    tenant_workspace = user.workspace_memberships.get().workspace
    with override_settings(ROOT_URLCONF="config.urls", INTELLIGENCE_ENABLED=False):
        assert client.get(f"/orgs/{org.pk}/intelligence/").status_code == 404
        for kind in ("image", "video"):
            local = reverse(f"studio:{kind}", args=[operator.last_workspace_id])
            response = client.post(
                local, {"title": f"Local {kind}", "aspect_ratio": "9:16", "direction": "Offline brief"}
            )
            assert response.status_code == 302 and response.url == local
            assert Idea.objects.filter(
                workspace_id=operator.last_workspace_id, title=f"Local {kind}", author=operator
            ).exists()
        elsewhere = reverse("studio:image", args=[tenant_workspace.pk])
        assert (
            client.post(elsewhere, {"title": "Denied", "aspect_ratio": "9:16", "direction": "No access"}).status_code
            == 403
        )
        WorkspaceMembership.objects.create(user=operator, workspace=tenant_workspace, workspace_role="viewer")
        assert (
            client.post(elsewhere, {"title": "Denied", "aspect_ratio": "9:16", "direction": "Read only"}).status_code
            == 403
        )
    assert not Idea.objects.filter(workspace=tenant_workspace).exists()
    assert (
        not IntelligenceSubscription.objects.exists() and not StudioCheckoutAttempt.objects.exists() and not upstream[0]
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"raw": "invalid tool response"},
        {"detail": "upstream error"},
        {"niches": "not a catalog"},
        {"niches": ["not a catalog entry"]},
    ],
)
def test_malformed_success_is_not_displayed_or_audited_as_an_actual_result(client, operator, upstream, payload):
    org = operator.org_memberships.get().organization
    calls, responses = upstream
    responses[("GET", "/v1/research/niches")] = (200, payload)
    response = client.post(reverse("intelligence:list-niches", args=[org.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 502 and b"No niches available" not in response.content
    assert len(calls) == 1 and not IntelligenceUsageEvent.objects.filter(status_code=200).exists()


@pytest.mark.parametrize(
    ("endpoint", "form", "method", "path", "payload"),
    [
        (
            "score-packaging",
            {"title": "Synthetic title"},
            "POST",
            "/v1/score/packaging",
            {"percentile": 72, "niche_label": "Tool sentinel"},
        ),
        (
            "score-video-hook",
            {"youtube_url": "https://example.com/watch?v=fixture"},
            "POST",
            "/v1/score/video-hook",
            {"overall_score": 42, "transcript": "Tool sentinel"},
        ),
        (
            "benchmark-channel",
            {"url": "https://example.com/channel/fixture"},
            "POST",
            "/v1/benchmark/channel",
            {"channel": {"title": "Tool sentinel"}},
        ),
        (
            "benchmark-video",
            {"url": "https://example.com/watch?v=fixture"},
            "POST",
            "/v1/benchmark/video",
            {"video": {"title": "Tool sentinel"}},
        ),
        (
            "research-content-gaps",
            {"niche": "fixture"},
            "GET",
            "/v1/research/content-gaps",
            {"niche": {"name": "Tool sentinel"}, "gaps": []},
        ),
    ],
)
def test_other_hosted_tools_use_the_same_sponsorship_boundary(
    client, operator, upstream, endpoint, form, method, path, payload
):
    calls, responses = upstream
    org = operator.org_memberships.get().organization
    responses[(method, path)] = (200, payload)
    response = client.post(reverse(f"intelligence:{endpoint}", args=[org.pk]), form, HTTP_HX_REQUEST="true")
    assert response.status_code == 200 and b"Tool sentinel" in response.content
    assert len(calls) == 1 and calls[0].headers["Authorization"] == f"Bearer {SITE_MARKER}"
    event = IntelligenceUsageEvent.objects.get(user=operator, organization=org)
    assert (event.endpoint, event.credits_charged, event.status_code) == (path, 0, 200)
    assert not IntelligenceSubscription.objects.exists() and not StudioCheckoutAttempt.objects.exists()


def test_sponsored_transport_outage_is_unavailable_not_payment_or_success(client, operator, upstream):
    org = operator.org_memberships.get().organization
    calls, responses = upstream
    responses[("GET", "/v1/research/niches")] = httpx.ConnectError("offline-test")
    response = client.post(reverse("intelligence:list-niches", args=[org.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 503 and b"Service unavailable" in response.content
    assert len(calls) == 1 and b"subscribe" not in response.content.lower()
    event = IntelligenceUsageEvent.objects.get(organization=org, user=operator)
    assert (event.status_code, event.credits_charged) == (503, 0)


def test_sponsor_server_details_do_not_leak_from_provider_errors(client, operator, upstream):
    org = operator.org_memberships.get().organization
    calls, responses = upstream
    responses[("GET", "/v1/research/niches")] = (
        400,
        {"code": "provider-only", "message": f"Sensitive account information: {SITE_MARKER}"},
    )
    response = client.post(reverse("intelligence:list-niches", args=[org.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 400
    assert SITE_MARKER.encode() not in response.content and b"provider-only" not in response.content
    assert len(calls) == 1 and not IntelligenceUsageEvent.objects.filter(status_code=200).exists()


def test_non_object_error_from_host_does_not_reveal_or_bill_the_sponsor(client, operator, upstream):
    org = operator.org_memberships.get().organization
    calls, responses = upstream
    responses[("GET", "/v1/research/niches")] = (401, ["unrecognized upstream error", SITE_MARKER])
    response = client.post(reverse("intelligence:list-niches", args=[org.pk]), HTTP_HX_REQUEST="true")
    assert response.status_code == 503 and b"Site-sponsored Intelligence is unavailable." in response.content
    assert SITE_MARKER.encode() not in response.content and len(calls) == 1
    event = IntelligenceUsageEvent.objects.get(organization=org, user=operator)
    assert (event.status_code, event.credits_charged) == (401, 0)
