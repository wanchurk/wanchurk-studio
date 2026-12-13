"""Normal statement workflows for clerks with separate reconciliation and directory duties."""

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.member_finance.models import Receipt
from apps.referrals.models import Referral
from tests.test_member_finance import event, historical_user, payload

pytestmark = pytest.mark.django_db
URL = "/operations/receipts/import/"


def grant(user, code, app):
    user.user_permissions.add(Permission.objects.get(codename=code, content_type__app_label=app))


@pytest.fixture
def clerk(client):
    staff = historical_user("reconciliation-clerk@example.com", is_staff=True, tos_accepted_at=timezone.now())
    for code in ("view_operations", "import_verified_receipts"):
        grant(staff, code, "platform_ops")
    client.force_login(staff)
    return staff


def submit(client, raw, mode, **extra):
    return client.post(URL, {"file": SimpleUploadedFile("verified.csv", raw), "mode": mode, **extra})


def test_finance_only_handles_known_business_members_without_directory(client, clerk):
    payer = historical_user("referred-payer@example.com")
    Referral.objects.create(member=payer, referrer=clerk)
    pending = payload(event("known-payer", email=payer.email))
    preview = submit(client, pending, "preview")
    assert preview.status_code == 200 and preview.context.get("file_review") is True
    assert preview.context.get("review") is None and preview.context["file_totals"][0]["currency"] == "USD"
    assert not Receipt.objects.exists()
    assert submit(client, pending, "confirm", ticket=preview.context["ticket"], verified="on").status_code == 302
    assert Receipt.objects.get().member_subject_id == payer.pk


def test_directory_revocation_requires_review_before_a_new_direct_payment(client, clerk):
    directory = Permission.objects.get_by_natural_key("view_user", "accounts", "user")
    clerk.user_permissions.add(directory)
    payer = historical_user("awaiting-statement@example.com")
    raw = payload(event("awaiting-first", email=payer.email, kind="first_payment"))
    confirmed = submit(client, raw, "preview")
    assert confirmed.status_code == 200 and confirmed.context["review"].created == 1
    clerk.user_permissions.remove(directory)
    refused = submit(client, raw, "confirm", ticket=confirmed.context["ticket"], verified="on")
    assert refused.status_code == 400 and "directory" in refused.context["error"].lower()
    assert not Receipt.objects.exists()
    assert client.get("/operations/users/").status_code == 403


def test_new_direct_payer_requires_a_directory_authorized_reconciler(client, clerk):
    payer = historical_user("direct-statement-payer@example.com")
    raw = payload(event("direct-first", email=payer.email, kind="first_payment"))
    # A legitimate receipt can be checked for file totals without querying the whole user directory.
    preview = submit(client, raw, "preview")
    assert preview.status_code == 200 and preview.context.get("file_review") is True
    assert preview.context.get("review") is None
    assert preview.context["needs_directory"] and not preview.context.get("ticket")
    assert b'name="mode" value="confirm"' not in preview.content
    assert b"both receipt import and directory access" in preview.content
    assert not Receipt.objects.exists()
    grant(clerk, "view_user", "accounts")
    # Only a fresh identity-bound review may be submitted for this payment.
    reviewed = submit(client, raw, "preview")
    assert reviewed.status_code == 200 and reviewed.context["review"].created == 1
    assert submit(client, raw, "confirm", ticket=reviewed.context["ticket"], verified="on").status_code == 302
    assert Receipt.objects.get().member_subject_id == payer.pk
