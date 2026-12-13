"""Local membership/referral data is private; recording cash needs an explicit review."""

import pytest


@pytest.mark.django_db
def test_ordinary_workspace_owner_uses_front_not_operations(client, user):
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    nav = client.get("/notifications/")
    assert nav.status_code == 200
    assert 'href="/referrals/"' in nav.content.decode()
    assert "分享返利" in nav.content.decode()
    assert 'href="/operations/"' not in nav.content.decode()
    for url in ("/operations/", "/operations/receipts/import/", "/operations/referral-rate/"):
        assert client.get(url).status_code == 403
        assert client.post(url).status_code == 403


def test_review_ticket_binds_actor_and_exact_file_without_carrying_rows():
    from django.core.signing import BadSignature

    from apps.member_portal.review import issue_review, validate_review

    raw = b"private-finance-row@example.com,125.52"
    ticket = issue_review("operator-a", raw, "synthetic-subject-mapping")
    assert "example.com" not in ticket
    assert validate_review(ticket, "operator-a", raw) == "synthetic-subject-mapping"
    for actor, payload in [("operator-b", raw), ("operator-a", raw + b"!")]:
        with pytest.raises(BadSignature):
            validate_review(ticket, actor, payload)


def test_old_review_requires_a_fresh_preview(monkeypatch):
    from django.core import signing

    from apps.member_portal.review import REVIEW_SECONDS, issue_review, validate_review

    clock = signing.time.time()
    token = issue_review("same-operator", b"same-file", "same-mapping")
    monkeypatch.setattr(signing.time, "time", lambda: clock + REVIEW_SECONDS + 2)
    with pytest.raises(signing.SignatureExpired):
        validate_review(token, "same-operator", b"same-file")


@pytest.mark.django_db
def test_finance_writes_require_a_csrf_token(user):
    from django.test import Client
    from django.utils import timezone

    from apps.accounts.models import User
    from apps.member_finance.models import Receipt

    admin = User.objects.create_superuser("csrf-check@example.com", tos_accepted_at=timezone.now())
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin)
    for route in ("/operations/referral-rate/", "/operations/receipts/import/", "/operations/administrators/new/"):
        assert client.get(route).status_code == 200
        assert client.post(route, {}).status_code == 403
    assert not Receipt.objects.exists() and User.objects.filter(is_staff=True).count() == 1


@pytest.mark.django_db
def test_staff_directory_does_not_label_existing_staff_complimentary(client, user):
    from django.utils import timezone

    from apps.accounts.models import User

    supervisor = User.objects.create_superuser("directory-owner@example.com", tos_accepted_at=timezone.now())
    client.force_login(supervisor)
    page = client.get("/operations/administrators/")
    assert page.status_code == 200 and user.email not in page.content.decode()
    assert "No complimentary grant" in page.content.decode()
    assert b"/operations/administrators/new/" in page.content
    assert b'hx-history="false"' in page.content and "no-store" in page.headers["Cache-Control"]


@pytest.mark.django_db
def test_chinese_preview_error_names_row_without_importing(client, user):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.member_finance.models import Receipt
    from apps.member_finance.source import HEADER

    user.is_staff = user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    raw = (",".join(HEADER) + "\nQA-invalid," + user.email + ",renewal,5.00,XYZ,2025-01-15T10:30:00Z,\n").encode()
    page = client.post(
        "/operations/receipts/import/", {"mode": "preview", "file": SimpleUploadedFile("input.csv", raw)}
    )
    text = page.content.decode()
    assert page.status_code == 400 and "本次没有入账" in text
    assert "CSV 行号" in text and "币种仅支持 USD 和 CNY" in text
    assert not Receipt.objects.exists()


@pytest.mark.django_db
def test_operator_form_validation_is_localized_and_not_in_navigation_history(client, user):
    user.is_staff = user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    response = client.post("/operations/administrators/new/", {"email": "not-an-address"})
    assert response.status_code == 200
    text = response.content.decode()
    # Django localizes form validators independently of the site's render-time dictionary.
    assert any(message in text for message in ("请输入有效的邮箱地址。", "输入一个有效的 Email 地址。"))
    assert any(message in text for message in ("此项为必填项。", "这个字段是必填项。"))
    assert 'hx-history="false"' in text and "no-store" in response.headers["Cache-Control"]
