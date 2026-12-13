"""A public signup and a privileged issuance race for the same canonical email in PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import LogEntry
from django.db import connection, connections, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.intelligence.models import IntelligenceSubscription, StudioCheckoutAttempt
from apps.member_finance.models import Receipt
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.platform_ops.access import allowed, has_complimentary_access
from apps.platform_ops.models import OperatorEntitlement
from apps.workspaces.models import Workspace
from tests.test_member_operators import NEW_OPERATOR, operator_data


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("winner", "verification"),
    [
        pytest.param("signup", "none", id="signup"),
        pytest.param("operator", "none", id="operator"),
        pytest.param("operator", "mandatory", id="operator-private-verification"),
    ],
)
def test_public_and_operator_requests_cannot_share_or_upgrade_an_identity(settings, winner, verification):
    if connection.vendor != "postgresql":
        pytest.skip("Requires independent PostgreSQL transactions")
    settings.SIGNUP_MODE = "open"
    settings.ACCOUNT_EMAIL_VERIFICATION = verification
    creator = User.objects.create_superuser(email="race-creator@example.com", tos_accepted_at=timezone.now())
    email = "racing-member@example.com"
    creator_org = creator.org_memberships.get().organization_id
    before = {model: set(model.objects.values_list("pk", flat=True)) for model in (User, Organization, Workspace)}
    # Neither endpoint takes an existing user ID, org membership, or platform flags from the browser.
    forged = {
        "id": str(creator.pk),
        "user_id": str(creator.pk),
        "is_staff": "on",
        "is_superuser": "on",
        "organization_id": str(creator_org),
        "workspace_id": str(creator.last_workspace_id),
        "import_verified_receipts": "on",
    }
    data = {
        "signup": operator_data(email=email.upper(), **forged),
        "operator": operator_data(email=email.title(), **forged),
    }
    winner_written, loser_inserting = Event(), Event()

    def request(role):
        # Each thread gets its own session + DB connection; the loser has passed form checks
        # when it attempts its INSERT while the winning request is still uncommitted.
        client = Client(raise_request_exception=False, REMOTE_ADDR="192.0.2.79")
        try:
            if role == "operator":
                client.force_login(User.objects.get(pk=creator.pk))
            url = NEW_OPERATOR if role == "operator" else "/accounts/signup/"
            if role == winner:
                with transaction.atomic():
                    result = client.post(url, data[role])
                    assert result.status_code == 302
                    winner_written.set()
                    assert loser_inserting.wait(10), "Other request never reached the contested insert"
            else:
                assert winner_written.wait(10), "Winning request did not create the synthetic account"

                def before_insert(execute, sql, params, many, context):
                    if sql.startswith('INSERT INTO "accounts_user" '):
                        loser_inserting.set()
                    return execute(sql, params, many, context)

                with connection.execute_wrapper(before_insert):
                    result = client.post(url, data[role])
            return result.status_code, client.session.get("_auth_user_id"), result.headers.get("Location")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        signup, operator = pool.map(request, ("signup", "operator"))
    account = User.objects.get(email__iexact=email)
    assert account.email == email and account.check_password(data[winner]["password1"])
    assert account.pk != creator.pk and not account.check_password(
        data["operator" if winner == "signup" else "signup"]["password1"]
    )
    sponsored = winner == "operator"
    assert account.is_staff == sponsored and not account.is_superuser
    assert set(account.get_all_permissions()) == (
        {"platform_ops.view_operations", "platform_ops.import_verified_receipts"} if sponsored else set()
    )
    assert has_complimentary_access(account) == sponsored
    assert (
        allowed(account, "view_operations") == sponsored and allowed(account, "import_verified_receipts") == sponsored
    )
    assert not allowed(account, "manage_referral_rate") and not account.groups.exists()
    membership = OrgMembership.objects.get(user=account)
    workspace = WorkspaceMembership.objects.get(user=account).workspace
    assert workspace.pk == account.last_workspace_id != creator.last_workspace_id
    assert workspace.organization_id == membership.organization_id != creator_org
    assert list(membership.organization.memberships.values_list("user_id", flat=True)) == [account.pk]
    assert list(workspace.memberships.values_list("user_id", flat=True)) == [account.pk]
    # Exactly the winner's account, org and workspace were created; no unattached leftovers.
    for model, obj in ((User, account), (Organization, membership.organization), (Workspace, workspace)):
        assert set(model.objects.values_list("pk", flat=True)) == before[model] | {obj.pk}
    assert OperatorEntitlement.objects.filter(user=account).exists() == (winner == "operator")
    assert LogEntry.objects.filter(object_id=str(account.pk)).exists() == (winner == "operator")
    assert EmailAddress.objects.get(email__iexact=email).user_id == account.pk
    assert (
        not Receipt.objects.exists()
        and not StudioCheckoutAttempt.objects.exists()
        and not IntelligenceSubscription.objects.exists()
    )
    if winner == "signup":
        assert signup[:2] == (302, str(account.pk)) and operator == (200, str(creator.pk), None)
    else:
        assert operator == (302, str(creator.pk), reverse("member_ops:administrators"))
        destination = "account_email_verification_sent" if verification == "mandatory" else "account_signup"
        assert signup == (302, None, reverse(destination))


@pytest.mark.django_db(transaction=True)
def test_unrelated_provisioning_constraint_is_raised_and_the_public_signup_fully_rolls_back(settings, client):
    from django.db import IntegrityError
    from django.db.models.signals import post_save

    settings.SIGNUP_MODE = "open"
    data = operator_data(email="failed-provisioning@example.com")
    before = {
        model: model.objects.count()
        for model in (User, Organization, Workspace, OrgMembership, WorkspaceMembership, EmailAddress)
    }

    def violate_membership_constraint(sender, instance, created, **kwargs):
        if created and instance.email == data["email"]:
            # A real unique constraint after the standard post_save has already created this workspace.
            WorkspaceMembership.objects.create(user=instance, workspace_id=instance.last_workspace_id)

    post_save.connect(violate_membership_constraint, sender=User)
    try:
        with pytest.raises(IntegrityError):
            client.post(reverse("account_signup"), data, REMOTE_ADDR="192.0.2.78")
    finally:
        post_save.disconnect(violate_membership_constraint, sender=User)
    assert before == {model: model.objects.count() for model in before}
    assert "_auth_user_id" not in client.session and not OperatorEntitlement.objects.exists()
