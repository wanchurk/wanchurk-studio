from datetime import timedelta
from decimal import Decimal
from html import unescape
from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance.source import HEADER
from apps.members.models import OrgMembership


@pytest.mark.django_db
def test_signup_to_net_reward_in_two_currencies(client, user):
    """A real signup, two operators' screens and an actual CSV; no checkout or fixtures for attribution."""
    from apps.member_finance.models import Receipt
    from apps.referrals.models import Referral, ReferralCode

    user_client = client
    user_client.force_login(user)
    home = user_client.get("/referrals/")
    assert home.status_code == 200
    code = ReferralCode.objects.get(user=user)
    newcomer = Client(REMOTE_ADDR="192.0.2.84")
    assert newcomer.get(f"/r/{code.code}/").status_code == 302
    member_address = "referred-new@example.com"
    register = newcomer.post("/accounts/signup/", {"email": member_address, "password1": uuid4().hex})
    assert register.status_code == 302
    member = User.objects.get(email=member_address)
    credit = Referral.objects.get(referrer=user, member=member)
    assert not member.is_staff and not member.is_superuser
    assert not OrgMembership.objects.filter(user=member, organization__memberships__user=user).exists()
    staff = User.objects.create_superuser("operator-integration@example.com", tos_accepted_at=timezone.now())
    desk = Client()
    desk.force_login(staff)
    starting = desk.get("/operations/")
    assert starting.context["people"].paginator.count == 1 and not starting.context["totals"]
    since = (timezone.now() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
    assert desk.post("/operations/referral-rate/", {"percent": "12.50", "effective_at": since}).status_code == 302
    instant = (credit.created_at + timedelta(microseconds=1)).isoformat()
    later = (credit.created_at + timedelta(microseconds=2)).isoformat()
    assert timezone.now() > credit.created_at + timedelta(microseconds=2)
    # Renewals strictly follow first payments; refunds reference the exact source ID.
    lines = [
        ",".join(HEADER),
        f"source-first,{member_address},first_payment,80.00,USD,{instant},",
        f"source-renewal,{member_address},renewal,27.00,CNY,{later},",
        f"source-refund,{member_address},refund,20.00,USD,{later},source-first",
    ]
    blob = ("\n".join(lines) + "\n").encode()

    def upload():
        return SimpleUploadedFile("verified.csv", blob, content_type="text/csv")

    url = "/operations/receipts/import/"
    preview = desk.post(url, {"mode": "preview", "file": upload()})
    assert preview.status_code == 200 and not Receipt.objects.exists()
    confirm = desk.post(
        url, {"mode": "confirm", "file": upload(), "ticket": preview.context["ticket"], "verified": "on"}
    )
    assert confirm.status_code == 302 and Receipt.objects.count() == 3
    scoped = desk.get(f"/operations/promoters/{user.pk}/")
    assert scoped.status_code == 200 and scoped.context["people"].paginator.count == 1
    by_unit = {row["currency"]: row for row in scoped.context["totals"]}
    assert (by_unit["USD"]["received"], by_unit["USD"]["refunded"], by_unit["USD"]["commission"]) == (
        Decimal("80"),
        Decimal("20"),
        Decimal("7.50"),
    )
    assert by_unit["CNY"]["received"] == Decimal("27") and by_unit["CNY"]["commission"] == 0
    public = user_client.get(f"/referrals/?member={member.pk}")
    assert public.status_code == 200 and b"7.50" in public.content and member_address.encode() not in public.content
    own = newcomer.get(f"/referrals/?referrer={user.pk}")
    assert own.status_code == 200 and b"7.50" not in own.content
    denied = newcomer.get(f"/operations/promoters/{user.pk}/")
    assert denied.status_code == 403


@pytest.mark.django_db
def test_finance_permission_is_rechecked_at_commit(client, user):
    from apps.member_finance.models import Receipt

    user.is_staff = True
    user.save(update_fields=["is_staff"])
    grants = Permission.objects.filter(
        content_type__app_label="platform_ops", codename__in=["view_operations", "import_verified_receipts"]
    )
    user.user_permissions.add(*grants)
    client.force_login(user)
    customer = User.objects.create_user("cash-only@example.com")
    body = (",".join(HEADER) + f"\nbound-1,{customer.email},renewal,1.20,CNY,{timezone.now().isoformat()},\n").encode()
    url = "/operations/receipts/import/"

    def upload():
        return SimpleUploadedFile("batch.csv", body)

    preview = client.post(url, {"mode": "preview", "file": upload()})
    assert preview.status_code == 200, preview.context.get("error")
    assert not Receipt.objects.exists()
    user.user_permissions.remove(grants.get(codename="import_verified_receipts"))
    response = client.post(
        url, {"mode": "confirm", "file": upload(), "ticket": preview.context["ticket"], "verified": "on"}
    )
    assert response.status_code == 403 and not Receipt.objects.exists()


@pytest.mark.django_db
def test_signed_review_cannot_book_to_replacement_account(client):
    from apps.member_finance.models import Receipt

    staff = User.objects.create_superuser("cash-review@example.com", tos_accepted_at=timezone.now())
    old = User.objects.create_user("member-identity@example.com")
    body = (",".join(HEADER) + f"\nid-bound,{old.email},renewal,9.99,USD,{timezone.now().isoformat()},\n").encode()

    def upload():
        return SimpleUploadedFile("statement.csv", body)

    client.force_login(staff)
    url = "/operations/receipts/import/"
    preview = client.post(url, {"mode": "preview", "file": upload()})
    assert preview.status_code == 200
    old.delete()
    User.objects.create_user("member-identity@example.com")
    result = client.post(
        url, {"mode": "confirm", "file": upload(), "verified": "on", "ticket": preview.context["ticket"]}
    )
    assert result.status_code == 400 and not Receipt.objects.exists()
    fresh = client.post(url, {"mode": "preview", "file": upload()})
    assert fresh.status_code == 400 and fresh.context.get("ticket") is None
    assert fresh.context["error_tx"] == "id-bound" and not Receipt.objects.exists()
    assert "payment predates this account's registration" in unescape(fresh.content.decode())


@pytest.mark.django_db
def test_unposted_old_renewal_is_rejected_before_first_review_and_new_member_still_earns(client, user):
    from apps.member_finance.models import Receipt
    from apps.member_finance.services import finance_summary
    from apps.referrals.models import Referral, ReferralCode

    email = "reused-member@example.com"
    old_paid_at = timezone.now() - timedelta(days=2)
    old = User.objects.create_user(email)
    User.objects.filter(pk=old.pk).update(created_at=old_paid_at - timedelta(days=1))
    old_id = old.pk
    old.delete()  # Historical payment has not been previewed or posted at this point.

    desk_user = User.objects.create_superuser("reviewer-reuse@example.com", tos_accepted_at=timezone.now())
    client.force_login(desk_user)
    when = (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    assert client.post("/operations/referral-rate/", {"percent": "10", "effective_at": when}).status_code == 302
    client.cookies["ui_lang"] = "zh"
    sharer = Client()
    sharer.force_login(user)
    assert sharer.get("/referrals/").status_code == 200
    newcomer = Client(REMOTE_ADDR="192.0.2.84")
    assert newcomer.get(f"/r/{ReferralCode.objects.get(user=user).code}/").status_code == 302
    assert newcomer.post("/accounts/signup/", {"email": email, "password1": uuid4().hex}).status_code == 302
    member = User.objects.get(email=email)
    assert member.pk != old_id and member.created_at > old_paid_at
    attribution = Referral.objects.get(member=member, referrer=user)
    actual = (attribution.created_at + timedelta(microseconds=1)).isoformat()
    url = "/operations/receipts/import/"

    def post_file(rows, mode="preview", ticket=None):
        payload = (",".join(HEADER) + "\n" + "\n".join(rows) + "\n").encode()
        fields = {"mode": mode, "file": SimpleUploadedFile("receipts.csv", payload)}
        if ticket:
            fields.update(ticket=ticket, verified="on")
        return client.post(url, fields)

    mixed = [
        f"other-valid,{user.email},renewal,1.00,CNY,{actual},",
        f"late-old-renewal,{email},renewal,50.00,USD,{old_paid_at.isoformat()},",
    ]
    for _ in range(2):
        response = post_file(mixed)
        assert response.status_code == 400, "A new preview must not relabel an old receipt as belonging to the new UUID"
        assert response.context.get("ticket") is None and response.context["error_row"] == "3"
        assert response.context["error_tx"] == "late-old-renewal"
        assert "交易时间早于当前账号的注册时间" in response.content.decode()
    assert not Receipt.objects.exists()
    first = [f"new-genuine-first,{email},first_payment,20.00,USD,{actual},"]
    green = post_file(first)
    assert green.status_code == 200 and not Receipt.objects.exists()
    assert post_file(first, "confirm", green.context["ticket"]).status_code == 302
    booked = Receipt.objects.get()
    assert booked.member_subject_id == member.pk and booked.referrer_subject_id == user.pk
    summary = finance_summary(referrer=user)
    assert [(r["currency"], r["first_payments"], r["commission"]) for r in summary] == [("USD", 1, Decimal("2.00"))]
    assert b"2.00" in sharer.get("/referrals/").content
