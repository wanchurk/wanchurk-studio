import secrets

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.intelligence.models import IntelligenceSubscription, StudioCheckoutAttempt
from apps.member_finance.models import Receipt
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.platform_ops.access import allowed, can_create_operator, has_complimentary_access
from apps.platform_ops.models import OperatorEntitlement
from apps.workspaces.models import Workspace

NEW_OPERATOR = "/operations/administrators/new/"


@pytest.fixture
def super_admin(db):
    return User.objects.create_superuser(email="creator@example.com", tos_accepted_at=timezone.now())


def test_superuser_can_open_administrator_creation(client, super_admin):
    client.force_login(super_admin)
    response = client.get(NEW_OPERATOR)
    assert response.status_code == 200
    assert 'name="password1"' in response.content.decode()
    assert 'name="password2"' in response.content.decode()


def operator_data(**overrides):
    password = secrets.token_urlsafe(24)
    return {
        "name": "Test Operator",
        "email": "Operator@Example.COM",
        "password1": password,
        "password2": password,
        **overrides,
    }


def test_creation_is_a_new_scoped_staff_account_not_an_organization_subscription(
    client, super_admin, caplog, mailoutbox
):
    client.force_login(super_admin)
    data = operator_data(
        is_staff="false",
        is_superuser="on",
        groups="1",
        user_permissions="1",
        workspace_id=super_admin.last_workspace_id,
    )
    response = client.post(NEW_OPERATOR, data)
    assert response.status_code == 302
    assert response.url == reverse("member_ops:administrators")
    created = User.objects.get(email="operator@example.com")
    assert created.name == data["name"]
    assert created.is_staff and created.is_active and not created.is_superuser
    assert created.check_password(data["password1"]) and created.password != data["password1"]
    assert created.tos_accepted_at is None  # The creator cannot accept terms on their behalf.
    assert set(created.get_all_permissions()) == {"platform_ops.view_operations"}
    assert not created.groups.exists()
    primary = EmailAddress.objects.get(user=created)
    assert primary.primary and not primary.verified and primary.email == created.email
    assert created.operator_entitlement.created_by == super_admin
    log = LogEntry.objects.get(user=super_admin, object_id=str(created.pk), action_flag=ADDITION)
    assert "view_operations" in log.change_message
    org = OrgMembership.objects.get(user=created).organization
    membership = WorkspaceMembership.objects.get(user=created)
    assert membership.workspace.organization == org and membership.workspace_role == "owner"
    assert created.last_workspace_id == membership.workspace_id != super_admin.last_workspace_id
    assert list(org.memberships.values_list("user_id", flat=True)) == [created.pk]
    assert not IntelligenceSubscription.objects.exists() and not StudioCheckoutAttempt.objects.exists()
    assert not Receipt.objects.exists() and not mailoutbox
    assert data["password1"] not in log.change_message + log.object_repr + response.url + caplog.text
    listing = client.get(response.url)
    assert listing.status_code == 200 and created.email.encode() in listing.content
    assert data["password1"].encode() not in listing.content


def permission(code):
    return Permission.objects.get_by_natural_key(code, "platform_ops", "operatorentitlement")


@pytest.mark.parametrize(
    "optional",
    [
        (),
        ("import_verified_receipts",),
        ("manage_referral_rate",),
        ("import_verified_receipts", "manage_referral_rate"),
    ],
)
def test_optional_finance_grants_do_not_include_django_admin_or_creation(client, super_admin, optional):
    client.force_login(super_admin)
    response = client.post(NEW_OPERATOR, operator_data(**dict.fromkeys(optional, "on")))
    assert response.status_code == 302
    operator = User.objects.get(email="operator@example.com")
    assert set(operator.user_permissions.values_list("codename", flat=True)) == {"view_operations", *optional}
    assert allowed(operator, "view_operations") and has_complimentary_access(operator)
    for code in ("import_verified_receipts", "manage_referral_rate"):
        assert allowed(operator, f"platform_ops.{code}") == (code in optional)
    assert not can_create_operator(operator)
    operator.tos_accepted_at = timezone.now()
    operator.save(update_fields=["tos_accepted_at"])
    client.force_login(operator)
    assert client.get(reverse("member_ops:dashboard")).status_code == 200
    assert client.get(NEW_OPERATOR).status_code == 403
    assert client.post(NEW_OPERATOR, operator_data(email="next@example.com")).status_code == 403
    assert not User.objects.filter(email="next@example.com").exists()


def test_platform_permissions_are_not_tenant_roles_or_automatic_staff_entitlements(client, user, super_admin):
    assert user.org_memberships.get().org_role == "owner" and user.workspace_memberships.get().workspace_role == "owner"
    for code in ("view_operations", "import_verified_receipts", "manage_referral_rate"):
        assert allowed(super_admin, code)
        assert not allowed(user, code) and not allowed(AnonymousUser(), code)
    assert not allowed(super_admin, "auth.change_user") and not has_complimentary_access(super_admin)
    client.force_login(user)
    assert client.post(NEW_OPERATOR, operator_data()).status_code == 403
    assert client.get(reverse("member_ops:dashboard")).status_code == 403
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    assert not allowed(user, "view_operations") and not has_complimentary_access(user)
    assert client.get(reverse("member_ops:dashboard")).status_code == 403
    user.user_permissions.add(permission("view_operations"), permission("manage_referral_rate"))
    user = User.objects.get(pk=user.pk)
    assert allowed(user, "platform_ops.view_operations") and allowed(user, "manage_referral_rate")
    assert not allowed(user, "import_verified_receipts") and not has_complimentary_access(user)
    assert client.get(NEW_OPERATOR).status_code == 403
    assert client.get(reverse("member_ops:dashboard")).status_code == 200
    user.is_staff = False
    assert not allowed(user, "view_operations")
    super_admin.is_active = False
    assert not can_create_operator(super_admin) and not allowed(super_admin, "view_operations")


@pytest.mark.parametrize("collision", ["user", "pending_alias", "verified_alias"])
def test_duplicate_identity_is_never_elevated(client, user, super_admin, collision):
    if collision == "user":
        user.email = "Existing@Example.COM"
        user.save(update_fields=["email"])
    else:
        EmailAddress.objects.create(user=user, email="Existing@Example.COM", verified=collision == "verified_alias")
    old_password = user.password
    before = (
        User.objects.count(),
        Workspace.objects.count(),
        Organization.objects.count(),
        EmailAddress.objects.count(),
    )
    client.force_login(super_admin)
    data = operator_data(email="existing@example.com", import_verified_receipts="on")
    response = client.post(NEW_OPERATOR, data)
    assert response.status_code == 200 and "email" in response.context["form"].errors
    assert data["password1"].encode() not in response.content
    user.refresh_from_db()
    assert not user.is_staff and not user.is_superuser and user.password == old_password
    assert not OperatorEntitlement.objects.exists() and not LogEntry.objects.exists()
    assert before == (
        User.objects.count(),
        Workspace.objects.count(),
        Organization.objects.count(),
        EmailAddress.objects.count(),
    )


@pytest.mark.parametrize("bad", ["mismatch", "short", "no_name", "invalid_email"])
def test_invalid_credentials_do_not_create_or_echo_password(client, super_admin, bad):
    client.force_login(super_admin)
    data = operator_data()
    if bad == "mismatch":
        data["password2"] = secrets.token_urlsafe(16)
    elif bad == "short":
        data["password1"] = data["password2"] = "Z9!x"
    elif bad == "no_name":
        data["name"] = "   "
    else:
        data["email"] = "not-an-address"
    response = client.post(NEW_OPERATOR, data)
    assert response.status_code == 200 and response.context["form"].errors
    assert all(data[p].encode() not in response.content for p in ("password1", "password2"))
    assert not User.objects.exclude(pk=super_admin.pk).exists() and not OperatorEntitlement.objects.exists()


def test_admin_prevents_stock_user_add_but_keeps_maintenance(client, super_admin):
    client.force_login(super_admin)
    add = reverse("admin:accounts_user_add")
    listing = client.get(reverse("admin:accounts_user_changelist"))
    assert listing.status_code == 200 and f'href="{add}"' not in listing.content.decode()
    assert client.get(reverse("admin:accounts_user_change", args=[super_admin.pk])).status_code == 200
    assert client.get(add).status_code == 403
    assert client.post(add, operator_data()).status_code == 403
    assert not User.objects.exclude(pk=super_admin.pk).exists()


def test_revoking_a_platform_grant_or_staff_flag_is_effective_even_on_a_reused_user(user, super_admin):
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    grant = permission("manage_referral_rate")
    user.user_permissions.add(grant)
    OperatorEntitlement.objects.create(user=user, created_by=super_admin)
    assert user.has_perm("platform_ops.manage_referral_rate")  # Django warms its instance cache.
    assert allowed(user, "manage_referral_rate") and has_complimentary_access(user)
    user.user_permissions.remove(grant)
    assert not allowed(user, "manage_referral_rate")
    user.user_permissions.add(grant)
    User.objects.filter(pk=user.pk).update(is_staff=False)
    assert not allowed(user, "manage_referral_rate") and not has_complimentary_access(user)


def test_issuance_rolls_back_private_workspace_account_and_sponsorship_if_a_grant_fails(client, super_admin):
    client.force_login(super_admin)
    permission("manage_referral_rate").delete()  # Simulate an incomplete auth migration, not a mocked save.
    before = (
        User.objects.count(),
        Workspace.objects.count(),
        Organization.objects.count(),
        EmailAddress.objects.count(),
    )
    with pytest.raises(Permission.DoesNotExist):
        client.post(NEW_OPERATOR, operator_data(manage_referral_rate="on"))
    assert before == (
        User.objects.count(),
        Workspace.objects.count(),
        Organization.objects.count(),
        EmailAddress.objects.count(),
    )
    assert not OperatorEntitlement.objects.exists() and not LogEntry.objects.exists()


def test_create_requires_session_csrf_and_safe_http_method(client, super_admin):
    from django.test import Client

    assert client.get(NEW_OPERATOR).status_code == 302
    secure = Client(enforce_csrf_checks=True)
    secure.force_login(super_admin)
    assert secure.post(NEW_OPERATOR, operator_data()).status_code == 403
    assert secure.get(NEW_OPERATOR).status_code == 200
    assert secure.delete(NEW_OPERATOR, HTTP_X_CSRFTOKEN=secure.cookies["csrftoken"].value).status_code == 405
    assert not OperatorEntitlement.objects.exists()


def test_explicit_group_grant_only_applies_to_active_staff(user):
    finance = Group.objects.create(name="Finance")
    user.groups.add(finance)
    finance.permissions.add(permission("import_verified_receipts"))
    assert not allowed(user, "import_verified_receipts")
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    assert allowed(user, "import_verified_receipts")
    assert not allowed(user, "manage_referral_rate") and not has_complimentary_access(user)
    finance.permissions.clear()
    assert not allowed(user, "import_verified_receipts")


def test_inactive_creator_cannot_create_an_account(client, super_admin):
    client.force_login(super_admin)
    User.objects.filter(pk=super_admin.pk).update(is_active=False)
    response = client.post(NEW_OPERATOR, operator_data())
    assert response.status_code in (302, 403)
    assert not User.objects.exclude(pk=super_admin.pk).exists()
    assert not OperatorEntitlement.objects.exists()


class UnavailableTestValidator:
    """An actual pluggable validator failing unexpectedly, as a deployment validator can."""

    def validate(self, password, user=None):
        raise RuntimeError("Validator is unavailable")

    def get_help_text(self):
        return "Validation test"


def test_unexpected_validation_failure_does_not_put_plaintext_in_django_report(client, settings, super_admin):
    from django.views.debug import ExceptionReporter

    settings.DEBUG = False
    settings.AUTH_PASSWORD_VALIDATORS = [{"NAME": "tests.test_member_operators.UnavailableTestValidator"}]
    client.raise_request_exception = False
    client.force_login(super_admin)
    data = operator_data()
    response = client.post(NEW_OPERATOR, data)
    assert response.status_code == 500 and response.exc_info
    report = ExceptionReporter(response.wsgi_request, *response.exc_info).get_traceback_html()
    assert data["password1"] not in report
    assert not OperatorEntitlement.objects.exists()


def test_operator_form_in_chinese_renders_localized_actions_without_changing_form_names(client, super_admin):
    client.force_login(super_admin)
    client.cookies["ui_lang"] = "zh"
    response = client.get(NEW_OPERATOR)
    html = response.content.decode()
    assert response.status_code == 200 and "开通管理员账号" in html and "确认新密码" in html and "财务权限" in html
    assert "Optional finance permissions" not in html and 'name="manage_referral_rate"' in html
