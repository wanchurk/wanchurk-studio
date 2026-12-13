from datetime import UTC, datetime

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.accounts.models import User

HEADERS = b"transaction_id,member_email,kind,amount,currency,paid_at,original_transaction_id\n"


@pytest.fixture
def operator(db):
    return User.objects.create_superuser("ledger-operator@example.com", tos_accepted_at=timezone.now())


def upload(payload):
    return SimpleUploadedFile("verified.csv", payload, content_type="text/csv")


@pytest.mark.django_db
def test_review_then_confirm_and_retry_real_browser_endpoints(client, operator, user):
    from apps.member_finance.models import Receipt

    client.force_login(operator)
    csv = HEADERS + f"web-id-33,{user.email},first_payment,17.39,USD,{timezone.now().isoformat()},\n".encode()
    url = "/operations/receipts/import/"
    page = client.post(url, {"mode": "preview", "file": upload(csv)})
    assert page.status_code == 200 and page.context["review"].created == 1
    assert not Receipt.objects.exists()
    ticket = page.context["ticket"]
    changed = client.post(url, {"mode": "confirm", "file": upload(csv + b"\n"), "ticket": ticket, "verified": "on"})
    assert changed.status_code == 400 and not Receipt.objects.exists()
    for signed, verified in [("", "on"), (ticket, "")]:
        bad = client.post(url, {"mode": "confirm", "file": upload(csv), "ticket": signed, "verified": verified})
        assert bad.status_code == 400 and not Receipt.objects.exists()
    for _ in range(2):
        accepted = client.post(url, {"mode": "confirm", "file": upload(csv), "ticket": ticket, "verified": "on"})
        assert accepted.status_code == 302 and accepted.url == "/operations/"
        assert Receipt.objects.filter(transaction_id="web-id-33").count() == 1
    root = client.get("/operations/")
    assert root.status_code == 200 and "web-id-33" in root.content.decode() and "17.39" in root.content.decode()
    assert "no-store" in root.headers["Cache-Control"]
    client.cookies["ui_lang"] = "zh"
    translated = client.get("/operations/").content.decode()
    assert '<th scope="col">币种</th>' in translated
    assert '<th scope="col">首付人数</th>' in translated and '<th scope="col">续费笔数</th>' in translated


def test_file_preview_totals_separate_currency_and_kind():
    from apps.member_portal.review import file_totals

    raw = (
        HEADERS
        + b"a,a@example.com,first_payment,4.09,CNY,2020-01-01T00:00:00Z,\nb,a@example.com,renewal,8.20,USD,2021-01-01T00:00:00Z,\nc,a@example.com,refund,1.23,CNY,2021-01-01T00:00:00Z,a\n"
    )
    rows = file_totals(raw)
    assert [(r["currency"], str(r["first_payment"]), str(r["renewal"]), str(r["refund"])) for r in rows] == [
        ("CNY", "4.09", "0", "1.23"),
        ("USD", "0", "8.20", "0"),
    ]


@pytest.mark.django_db
def test_rate_is_explicit_and_zero_differs_from_unset(client, operator):
    from apps.member_finance.models import ReferralRate

    client.force_login(operator)
    url = "/operations/referral-rate/"
    assert client.get(url).status_code == 200 and not ReferralRate.objects.exists()
    when = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M")
    invalid = client.post(url, {"percent": "110", "effective_at": when})
    assert invalid.status_code == 400 and not ReferralRate.objects.exists()
    assert client.post(url, {"percent": "0", "effective_at": when}).status_code == 302
    assert ReferralRate.objects.get().percent == 0


@pytest.mark.django_db
def test_view_only_operator_cannot_import_or_read_upload_surface(client, user):
    from django.contrib.auth.models import Permission

    user.is_staff = True
    user.save(update_fields=["is_staff"])
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="platform_ops", codename="view_operations")
    )
    client.force_login(user)
    assert client.get("/operations/").status_code == 200
    for url in (
        "/operations/receipts/import/",
        "/operations/receipts/template.csv",
        "/operations/referral-rate/",
        "/operations/administrators/new/",
    ):
        assert client.get(url).status_code == 403
        assert client.post(url).status_code == 403
