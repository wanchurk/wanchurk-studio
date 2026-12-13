"""Read-only technical directory and explicit first-login consent."""

import secrets

import pytest
from django.contrib import admin
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Permission
from django.db import connection
from django.http import QueryDict
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts import views
from apps.accounts.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture
def technical_admin():
    return User.objects.create_superuser(email="directory-reader@example.com", tos_accepted_at=timezone.now())


def test_technical_directory_is_a_read_only_name_and_email_listing(client, technical_admin, user):
    client.force_login(technical_admin)
    listing = client.get(reverse("admin:accounts_user_changelist"))
    assert listing.status_code == 200
    registry = admin.site.get_model_admin(User)
    request = listing.wsgi_request
    assert registry.get_model_perms(request) == {"add": False, "change": False, "delete": False, "view": True}
    assert not registry.get_actions(request)
    assert not any("password" in (route.name or "") for route in registry.get_urls())
    assert tuple(listing.context["cl"].list_display) == ("email", "name")

    detail = client.get(reverse("admin:accounts_user_change", args=[user.pk]))
    assert detail.status_code == 200
    assert user.name.encode() in detail.content and user.email.encode() in detail.content
    form = detail.context["adminform"]
    assert [field for section in form for row in section for field in row.fields] == ["email", "name"]
    assert not form.form.fields
    assert not detail.context["has_change_permission"] and not detail.context["has_delete_permission"]


def test_directory_search_only_loads_the_displayed_identity_fields(client, technical_admin, user):
    client.force_login(technical_admin)
    result = client.get(reverse("admin:accounts_user_changelist"), {"q": user.email})
    assert result.status_code == 200
    (record,) = result.context["cl"].result_list
    assert record.pk == user.pk
    stored = {field.attname for field in User._meta.concrete_fields}
    assert stored - record.get_deferred_fields() == {"id", "name", "email"}
    # The directory provides text search, not arbitrary filters on other profile columns.
    assert not admin.site.get_model_admin(User).lookup_allowed("created_at", "", result.wsgi_request)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_directory_keeps_operator_issuance_audit_separate(client, technical_admin, language):
    client.force_login(technical_admin)
    client.cookies["ui_lang"] = language
    password = secrets.token_urlsafe(24)
    created = client.post(
        reverse("member_ops:create_operator"),
        {
            "name": "Example Reader",
            "email": "audit-reader@example.com",
            "password1": password,
            "password2": password,
            "view_site_users": "on",
        },
    )
    assert created.status_code == 302 and created.url == reverse("member_ops:administrators")
    operator = User.objects.get(email="audit-reader@example.com")
    records = LogEntry.objects.filter(user=technical_admin, object_id=str(operator.pk), action_flag=ADDITION)
    record = records.get()
    assert "accounts.view_user" in record.change_message

    detail = client.get(reverse("admin:accounts_user_change", args=[operator.pk]))
    assert detail.status_code == 200
    assert operator.email.encode() in detail.content and operator.name.encode() in detail.content
    assert b'class="historylink"' not in detail.content, "The directory must not link to audit history."
    history = reverse("admin:accounts_user_history", args=[operator.pk])
    assert history.encode() not in detail.content and record.change_message.encode() not in detail.content
    with CaptureQueriesContext(connection) as queries:
        closed = client.get(history)
    assert closed.status_code == 404
    assert not any(LogEntry._meta.db_table in item["sql"] for item in queries.captured_queries)
    assert records.values_list("pk", "change_message").get() == (record.pk, record.change_message)


@pytest.mark.parametrize("active,staff,accepted", [(False, True, True), (True, False, True), (True, True, False)])
def test_directory_view_policy_requires_active_staff_and_consent(rf, technical_admin, active, staff, accepted):
    technical_admin.is_active = active
    technical_admin.is_staff = staff
    if not accepted:
        technical_admin.tos_accepted_at = None
    request = rf.get(reverse("admin:accounts_user_changelist"))
    request.user = technical_admin
    registry = admin.site.get_model_admin(User)
    assert not registry.has_view_permission(request)
    assert not registry.has_module_permission(request)


@pytest.mark.parametrize("role,can_read_members", [("member", False), ("staff", False), ("reader", True)])
def test_staff_directory_grants_apply_only_in_operations(client, role, can_read_members):
    actor = User.objects.create_user(
        email="console-role@example.com", tos_accepted_at=timezone.now(), is_staff=(role != "member")
    )
    if role == "reader":
        actor.user_permissions.add(
            Permission.objects.get_by_natural_key("view_user", "accounts", "user"),
            Permission.objects.get_by_natural_key("view_operations", "platform_ops", "operatorentitlement"),
        )
    client.force_login(actor)
    assert client.get(reverse("member_ops:users")).status_code == (200 if can_read_members else 403)
    assert client.get(reverse("member_ops:create_operator")).status_code == 403
    assert client.get(reverse("admin:index")).status_code == 403
    assert client.get(reverse("admin:accounts_user_changelist")).status_code == 403


def test_superuser_consent_precedes_technical_access(client):
    actor = User.objects.create_superuser(email="first-visit@example.com")
    client.force_login(actor)
    terms = reverse("accounts:accept_terms")
    for page in (reverse("admin:index"), reverse("admin:accounts_user_changelist")):
        response = client.get(page)
        assert response.status_code == 302 and response.url == terms
    actor.refresh_from_db()
    assert actor.tos_accepted_at is None
    assert client.get(terms).status_code == 200
    accepted = client.post(terms, {"agree": "on"})
    actor.refresh_from_db()
    assert accepted.status_code == 302 and actor.tos_accepted_at is not None
    assert client.get(reverse("admin:index")).status_code == 200
    assert client.get(reverse("admin:accounts_user_changelist")).status_code == 200


def test_anonymous_technical_bookmark_keeps_the_existing_admin_login(client):
    page = client.get(reverse("admin:index"), follow=True)
    assert page.status_code == 200 and page.wsgi_request.path == reverse("admin:login")
    assert not page.wsgi_request.user.is_authenticated


@pytest.mark.parametrize(
    "values,accepted",
    [([], False), ([""], False), (["off"], False), (["yes"], False), (["on", "on"], False), (["on"], True)],
)
def test_only_one_checked_box_is_explicit_consent(values, accepted):
    data = QueryDict(mutable=True)
    data.setlist("agree", values)
    assert views.terms_checkbox_checked(data) is accepted


def test_declining_or_ambiguous_consent_leaves_the_same_account_pending(client):
    member = User.objects.create_user(email="pending-consent@example.com")
    client.force_login(member)
    terms = reverse("accounts:accept_terms")
    for data in ({}, {"agree": "off"}, {"agree": ["off", "on"]}):
        page = client.post(terms, data)
        assert page.status_code == 200 and page.wsgi_request.path == terms
        assert b"You must agree" in page.content
        member.refresh_from_db()
        assert member.tos_accepted_at is None
        assert client.get("/").url == terms
