import json
from datetime import timedelta
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import ComposerAccountGroup, PlatformPost, Post
from apps.member_finance.models import ReferralRate
from apps.publisher.models import PublishLog
from apps.social_accounts.error_messages import RECONNECT_MESSAGE
from apps.social_accounts.models import SocialAccount

pytestmark = pytest.mark.django_db


@pytest.fixture
def team(client):
    user = User.objects.create_user(email="test-workflow@example.com", name="June", tos_accepted_at=timezone.now())
    ws = user.workspace_memberships.get().workspace
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    return user, ws


def channel(ws, key="a", status="connected"):
    return SocialAccount.objects.create(
        workspace=ws,
        platform="facebook",
        account_name="Harbor",
        account_handle="@harbor",
        account_platform_id=key,
        connection_status=status,
        last_error=RECONNECT_MESSAGE if status == "error" else "",
    )


def test_email_status_links_to_management(client, team):
    u, _ = team
    page = client.get("/")
    assert b"data-verify-email" in page.content
    assert reverse("account_email") in page.content.decode()
    EmailAddress.objects.update_or_create(user=u, email=u.email, defaults={"verified": True})
    assert b"data-verify-email" not in client.get("/").content


@pytest.mark.parametrize("rate,mode", [(None, "pending"), ("0", "zero"), ("12.5", "active")])
def test_referral_terms(client, team, rate, mode):
    if rate is not None:
        ReferralRate.objects.create(
            percent=rate, effective_at=timezone.now() - timedelta(days=1), actor=team[0], actor_subject_id=team[0].pk
        )
    for lang in ["en", "zh"]:
        client.cookies["ui_lang"] = lang
        res = client.get(reverse("referrals:home"))
        assert res.status_code == 200
        body = res.content.decode()
        assert f'data-offer="{mode}"' in body
        if mode == "active":
            assert ("退款" if lang == "zh" else "refund") in body and "12.5%" in body
        assert "data-referral-terms" in body


def test_analytics_refine_picker(client, team):
    user, ws = team
    first, second, third = [channel(ws, str(i)) for i in range(3)]
    group = ComposerAccountGroup.objects.create(membership=user.workspace_memberships.get(), name="My pages")
    group.accounts.add(first, third)
    url = reverse("analytics:combined", args=[ws.pk])
    ids = [str(a.pk) for a in [first, third]]
    for lang in ["zh", "en"]:
        client.cookies["ui_lang"] = lang
        r = client.get(url, {"range": 90, "accounts": ids})
        assert r.status_code == 200
        body = r.content.decode()
        assert "data-account-picker" in body
        if lang == "zh":
            assert ">Reach<" not in body and ">Views<" not in body and "触达人数" in body
            assert " of 4 complete" not in body
        else:
            assert ">Reach<" in body and ">Views<" in body
        form = body.split("data-account-picker", 1)[1].split("</form>")[0]
        assert "data-search-accounts" in form and "My pages" in form and 'name="range" value="90"' in form
        assert all(str(a.pk)[:8] in form for a in [first, second, third])
        assert all(f'value="{v}" checked' in form for v in ids)
        assert f'value="{second.pk}" checked' not in form and "background: #fff" not in form
        assert ("项已选" if lang == "zh" else "selected") in form
        single = client.get(url, {"range": 90, "accounts": [ids[0]]})
        assert single.status_code == 302 and "range=90" in single.url


def test_account_filters_and_lazy_grid(client, team):
    user, ws = team
    a = channel(ws, "normal")
    bad = channel(ws, "error", "error")
    channel(ws, "outside")
    g = ComposerAccountGroup.objects.create(membership=user.workspace_memberships.get(), name="Amber")
    g.accounts.add(a)
    url = reverse("social_accounts:list", args=[ws.pk])
    r = client.get(url)
    html = r.content.decode()
    assert "data-slot-loader" in html and 'name="q"' in html and "posting-slots/save/" not in html
    assert [i.pk for i in client.get(url, {"health": "error"}).context["accounts"]] == [bad.pk]
    assert [i.pk for i in client.get(url, {"q": "harbor", "group": g.pk}).context["accounts"]] == [a.pk]
    assert not client.get(url, {"q": "missing"}).context["accounts"]
    assert client.get(url, {"group": str(uuid4())}).status_code == 404
    assert (
        client.get(
            reverse("calendar:account_slots_partial", args=[ws.pk]), {"social_account_id": a.pk}, HTTP_HX_REQUEST="true"
        ).status_code
        == 200
    )


def test_history_rollup_and_latest_failure(client, team):
    user, ws = team
    post = Post.objects.create(workspace=ws, author=user, title="Morning release")
    old = Post.objects.create(workspace=ws, author=user, title="Archive test")
    p = []
    for i, code in enumerate([190, 368, 0]):
        delivery = PlatformPost.objects.create(
            post=post, social_account=channel(ws, str(i)), status="failed", publish_error="sensitive-body-never-render"
        )
        PublishLog.objects.create(platform_post=delivery, error_message="timeout", attempt_number=1)
        PublishLog.objects.create(
            platform_post=delivery,
            error_message="timeout" if not code else "Rejected",
            response_body=json.dumps({"error": {"code": code, "detail": "sensitive-body-never-render"}}),
            attempt_number=2,
        )
        p.append(delivery)
    PlatformPost.objects.create(
        post=post, social_account=channel(ws, "success"), status="published", published_at=timezone.now()
    )
    stale = PlatformPost.objects.create(post=old, social_account=p[0].social_account, status="failed")
    PlatformPost.objects.filter(pk=stale.pk).update(updated_at=timezone.now() - timedelta(days=10))
    for period, total in [("today", 3), ("week", 3), ("all", 4)]:
        home = client.get("/", {"period": period})
        assert home.context["counts"]["failed"] == total
        res = client.get(
            reverse("calendar:calendar", args=[ws.pk]),
            {"mode": "list", "tab": "sent", "outcome": "failed", "period": period},
        )
        assert res.context["sent_count"] == len(res.context["platform_posts"]) == total
        body = res.content.decode()
        assert "sensitive-body-never-render" not in body
        assert body.count("data-failure-post=") == (1 if total == 3 else 2)
        for code in ["authorization", "rejected", "uncertain"]:
            assert f'data-reason="{code}"' in body
        assert "data-partial-success" in body and "data-history-period" in body
    assert not PlatformPost.objects.exclude(status__in=["failed", "published"]).exists()


def test_auth_locale_and_login_redirect(client):
    for lang in ["en", "zh"]:
        client.cookies["ui_lang"] = lang
        r = client.get(reverse("account_reset_password"))
        assert r.status_code == 200
        assert ("重置密码" if lang == "zh" else "Reset Password") in r.content.decode().split("<title>")[1].split(
            "</title>"
        )[0]
        u = client.get(reverse("account_signup")).content.decode()
        assert ("条款和隐私政策为英文版" if lang == "zh" else "Privacy Policy") in u
    assert "next=" in client.get("/").url


def test_private_reset_delivery(client, team):
    u, _ = team
    client.logout()
    url = reverse("account_reset_password")
    mail.outbox.clear()
    known = client.post(url, {"email": u.email})
    assert len(mail.outbox) == 1
    unknown = client.post(url, {"email": "not-in-directory@example.com"})
    assert known.status_code == unknown.status_code == 302 and known.url == unknown.url


@pytest.mark.parametrize("operation", ["reset", "confirm"])
def test_mail_roundtrip(client, team, operation, settings):
    import re
    import secrets
    from urllib.parse import urlsplit

    from django.test import Client

    settings.EMAIL_BACKEND = "apps.common.mail.BudgetedEmailBackend"
    settings.EMAIL_INNER_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.EMAIL_SENDING_ENABLED = True
    user, _ = team
    row, _ = EmailAddress.objects.update_or_create(
        user=user, email=user.email, defaults={"verified": False, "primary": True}
    )
    mail.outbox.clear()
    if operation == "reset":
        client.logout()
        res = client.post(reverse("account_reset_password"), {"email": user.email})
    else:
        res = client.post(reverse("account_email"), {"email": user.email, "action_send": "1"})
    assert res.status_code in (200, 302) and len(mail.outbox) == 1
    url = urlsplit(
        next(
            x
            for x in re.findall(r"https?://[^\s<>]+", mail.outbox[0].body)
            if "password/reset/key/" in x or "confirm-email/" in x
        )
    )
    assert url.hostname == "testserver"
    path = url.path
    landing = client.get(path, follow=True)
    assert landing.status_code == 200
    if operation == "reset":
        new = secrets.token_urlsafe(32)
        result = client.post(landing.request["PATH_INFO"], {"password1": new, "password2": new})
        user.refresh_from_db()
        assert result.status_code == 302 and user.check_password(new)
        replay = Client().get(path, follow=True)
        assert b'name="password1"' not in replay.content
    else:
        result = client.post(path, {})
        row.refresh_from_db()
        assert result.status_code in (200, 302) and row.verified
        second = Client().get(path, follow=True)
        assert second.status_code in (200, 404, 410) and b'name="action_send"' not in second.content


def test_reset_smtp_outage_is_private(client, team, caplog):
    from smtplib import SMTPException
    from unittest.mock import patch

    user, _ = team
    client.logout()
    url = reverse("account_reset_password")
    with patch(
        "django.core.mail.message.EmailMultiAlternatives.send", side_effect=SMTPException("private upstream detail")
    ):
        response = client.post(url, {"email": user.email})
        missing = client.post(url, {"email": "not-in-directory@example.com"})
    assert response.status_code == missing.status_code == 302 and response.url == missing.url
    assert "Account email delivery failed" in caplog.text and "private upstream detail" not in caplog.text


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_period_boundary_and_legacy_filter(client, team, lang):
    from datetime import UTC, datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    user, ws = team
    ws.timezone = "America/Los_Angeles"
    ws.save(update_fields=["timezone"])
    client.cookies["ui_lang"] = lang
    now = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    a = channel(ws)
    for _i, stamp in enumerate(
        [
            datetime(2026, 3, 8, 7, 59, tzinfo=UTC),
            datetime(2026, 3, 8, 8, tzinfo=UTC),
            datetime(2026, 3, 9, 6, tzinfo=UTC),
        ]
    ):
        post = Post.objects.create(workspace=ws, author=user)
        PlatformPost.objects.create(post=post, social_account=a, status="published", published_at=stamp)
    with patch(
        "apps.calendar.delivery_history.timezone.localdate", return_value=now.astimezone(ZoneInfo(ws.timezone)).date()
    ) as get_day:
        home = client.get("/?period=today")
        assert home.context["counts"]["published"] == 2
        assert get_day.call_args.kwargs["timezone"].key == ws.timezone
        expected = {"period": "today", "tab": "sent", "mode": "list", "outcome": "published"}
        page = client.get(reverse("calendar:calendar", args=[ws.pk]), expected)
        assert page.context["sent_count"] == len(page.context["platform_posts"]) == 2
        assert page.context["display_timezone"] == ws.timezone


def test_lazy_slot_save_round_trip_without_queue(client, team):
    from background_task.models import Task

    from apps.calendar.models import PostingSlot, QueueEntry

    user, ws = team
    account = channel(ws)
    count = Task.objects.count()
    result = client.post(
        reverse("calendar:save_posting_slot", args=[ws.pk]),
        {"social_account_id": account.pk, "day_of_week": "2", "time": "08:23"},
        HTTP_HX_REQUEST="true",
    )
    assert result.status_code in (200, 204) and "slotsUpdated" in result["HX-Trigger"]
    assert PostingSlot.objects.filter(social_account=account, day_of_week=2, time="08:23").count() == 1
    page = client.get(
        reverse("calendar:account_slots_partial", args=[ws.pk]),
        {"social_account_id": account.pk},
        HTTP_HX_REQUEST="true",
    )
    assert b"08:23" in page.content and Task.objects.count() == count and not QueueEntry.objects.exists()


def test_picker_groups_not_shared_or_disconnected(client, team):
    user, ws = team
    from apps.members.models import WorkspaceMembership

    other = User.objects.create_user(email="second-analyst@example.com", name="Verena", tos_accepted_at=timezone.now())
    m = WorkspaceMembership.objects.create(workspace=ws, user=other, workspace_role="admin")
    member = user.workspace_memberships.get(workspace=ws)
    first = channel(ws, "first")
    second = channel(ws, "second")
    unavailable = channel(ws, "old", "disconnected")
    hidden = ComposerAccountGroup.objects.create(membership=m, name="Not my group")
    hidden.accounts.add(first)
    mine = ComposerAccountGroup.objects.create(membership=member, name="My group")
    mine.accounts.add(second, unavailable)
    page = client.get(reverse("analytics:combined", args=[ws.pk]), {"accounts": [first.pk, second.pk]})
    picker = page.content.decode().split("data-account-picker")[1].split("</form>")[0]
    assert str(unavailable.pk) not in picker and "Not my group" not in picker and "My group" in picker


def test_attempt_codes():
    from apps.calendar.delivery_history import failure_reason

    assert failure_reason(PublishLog(error_message="(#368)"), "") == "rejected"
    assert failure_reason(PublishLog(error_message="Error #190"), "") == "authorization"
    assert (
        failure_reason(PublishLog(error_message="timeout", response_body='{"error":{"code":1900}}'), "") == "uncertain"
    )
    assert (
        failure_reason(PublishLog(error_message="retry", response_body='{"error":{"code":368,"message":"cut'), "")
        == "rejected"
    )
    assert failure_reason(None, "Error 1900, try again") == "other"


def test_drop_is_reported_without_recipient_or_subject(client, team, settings, caplog):
    user, _ = team
    settings.EMAIL_BACKEND = "apps.common.mail.BudgetedEmailBackend"
    settings.EMAIL_SENDING_ENABLED = False
    client.logout()
    response = client.post(reverse("account_reset_password"), {"email": user.email})
    assert response.status_code == 302 and "Email dropped" in caplog.text
    assert user.email not in caplog.text


@pytest.mark.parametrize("destination", ["/", "/referrals/"])
def test_login_keeps_requested_page(client, destination):
    import secrets

    password = secrets.token_urlsafe(32)
    user = User.objects.create_user(email="next-page@example.com", password=password, tos_accepted_at=timezone.now())
    response = client.post(
        reverse("account_login") + "?next=" + destination, {"login": user.email, "password": password}
    )
    assert response.status_code == 302 and response.url == destination
    loaded = client.get(destination)
    assert loaded.status_code == 200
    assert (b"data-member-home" if destination == "/" else b"data-referral-terms") in loaded.content


@pytest.mark.parametrize("unclear", ["timeout", "unconfirmed", "interrupted", "gateway"])
def test_history_uncertain_is_not_offered_for_bulk_retry(client, team, unclear):
    from apps.calendar.test_publish_selection import Markup
    from apps.social_accounts.error_messages import PUBLISH_INTERRUPTED_MESSAGE, PUBLISH_UNCONFIRMED_MESSAGE

    user, ws = team
    post = Post.objects.create(workspace=ws, author=user, caption="Check the platform before retrying")
    msg = {
        "timeout": "",
        "unconfirmed": PUBLISH_UNCONFIRMED_MESSAGE,
        "interrupted": PUBLISH_INTERRUPTED_MESSAGE,
        "gateway": "",
    }[unclear]
    account = channel(ws, "delayed")
    delayed = PlatformPost.objects.create(post=post, social_account=account, status="failed", publish_error=msg)
    if unclear == "timeout":
        PublishLog.objects.create(platform_post=delayed, error_message="Read timed out")
    if unclear == "gateway":
        PublishLog.objects.create(platform_post=delayed, status_code=504)
    if unclear == "unconfirmed":
        PublishLog.objects.create(platform_post=delayed, error_message="Upload accepted")
    known = PlatformPost.objects.create(post=post, social_account=channel(ws, "known"), status="failed")
    PublishLog.objects.create(platform_post=known, error_message="Read timed out", attempt_number=1)
    PublishLog.objects.create(
        platform_post=known, error_message="Rejected", response_body='{"error":{"code":368}}', attempt_number=2
    )
    sent = PlatformPost.objects.create(
        post=post, social_account=channel(ws, "live"), status="published", published_at=timezone.now()
    )
    result = client.get(reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent"})
    rows = Markup(result).rows()
    assert str(sent.pk) not in rows and rows[str(known.pk)]["data-bulk-publishable"] == "yes"
    assert b'data-reason="uncertain"' in result.content
    assert rows[str(delayed.pk)]["data-bulk-publishable"] == "no"
    from apps.calendar.delivery_history import requires_platform_check

    assert requires_platform_check([known, delayed]) and not requires_platform_check([known, sent])
    assert not PlatformPost.objects.filter(post=post, status="scheduled").exists()


def test_history_first_comment_keeps_generic_notice_not_raw_detail(client, team):
    user, ws = team
    post = Post.objects.create(workspace=ws, author=user, caption="Post with a failed comment")
    PlatformPost.objects.create(
        post=post,
        social_account=channel(ws),
        status="published",
        published_at=timezone.now(),
        first_comment_status="failed",
        first_comment_error="sample-provider-technical-detail",
    )
    client.cookies["ui_lang"] = "en"
    result = client.get(reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent"})
    assert b"First comment failed" in result.content
    assert b"sample-provider-technical-detail" not in result.content


def test_media_fetch_is_not_upload_confirmation():
    from apps.calendar.delivery_history import failure_reason
    from apps.social_accounts.error_messages import PUBLISH_UNCONFIRMED_MESSAGE

    assert failure_reason(None, "Video download timeout") == "media"
    assert failure_reason(None, "Video upload timeout") == "uncertain"
    assert failure_reason(PublishLog(status_code=504, error_message="Media download timed out"), "") == "uncertain"
    assert (
        failure_reason(PublishLog(error_message="Image download timeout"), PUBLISH_UNCONFIRMED_MESSAGE) == "uncertain"
    )


@pytest.mark.parametrize("code,reason", [(190, "authorization"), (368, "rejected"), (1900, "other")])
@pytest.mark.parametrize("cut", [False, True])
def test_message_only_provider_error(client, team, code, reason, cut):
    from apps.calendar.delivery_history import failure_reason

    u, ws = team
    raw = json.dumps({"error": {"message": "not-for-display", "code": code, "detail": "x" * (550 if cut else 5)}})
    post = Post.objects.create(author=u, workspace=ws, title="Message-only response")
    target = PlatformPost.objects.create(post=post, social_account=channel(ws), status="failed")
    log = PublishLog.objects.create(platform_post=target, error_message=f"Facebook API error 400: {raw[:500]}")
    assert not log.response_body and failure_reason(log, "") == reason
    view = client.get(reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent", "outcome": "failed"})
    assert f'data-reason="{reason}"' in view.content.decode() and b"not-for-display" not in view.content


def test_text_only_timeout_and_non_error_data():
    from apps.calendar.delivery_history import failure_reason

    assert failure_reason(PublishLog(error_message="Facebook API error 504: Gateway Timeout"), "") == "uncertain"
    assert (
        failure_reason(
            PublishLog(error_message='Facebook API error 400: {"error":{"error_subcode":190,"code":100}}'), ""
        )
        == "other"
    )
    assert (
        failure_reason(
            PublishLog(error_message='Facebook API error 400: {"error":{"message":"(#190) quota", "code":368}}'), ""
        )
        == "rejected"
    )


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_visible_ranges_keep_combined_accounts(client, team, lang):
    from urllib.parse import parse_qs, urlsplit

    from apps.calendar.test_publish_selection import Markup

    _, ws = team
    client.cookies["ui_lang"] = lang
    ids = {str(channel(ws, key).pk) for key in ["left", "right"]}
    url = reverse("analytics:combined", args=[ws.pk])
    r = client.get(url, {"accounts": sorted(ids), "range": "90"})
    links = {a["data-combined-range"]: a for tag, a in Markup(r).elements if tag == "a" and "data-combined-range" in a}
    assert set(links) == {"7", "30", "90"} and links["90"].get("aria-current") == "page"
    for days, attrs in links.items():
        target = urlsplit(attrs["href"])
        params = parse_qs(target.query)
        assert set(params["accounts"]) == ids and params["range"] == [days]
        page = client.get(attrs["href"])
        assert page.status_code == 200 and {str(t.pk) for t in page.context["chosen"]} == ids
        assert page.context["days"] == int(days)


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_named_data_survives_translation(client, team, lang):
    u, ws = team
    client.cookies["ui_lang"] = lang
    a = channel(ws, "left")
    b = channel(ws, "right")
    a.account_name = "Home"
    a.account_handle = "@Settings"
    a.save()
    group = ComposerAccountGroup.objects.create(membership=u.workspace_memberships.get(), name="Publish")
    group.accounts.add(a)
    for url, params in [
        (reverse("analytics:combined", args=[ws.pk]), {"accounts": [a.pk, b.pk]}),
        (reverse("analytics:account", args=[ws.pk, a.pk]), {}),
        (reverse("social_accounts:list", args=[ws.pk]), {"q": "Home", "group": group.pk}),
    ]:
        body = client.get(url, params).content.decode()
        section = (
            body.split("data-account-picker", 1)[-1].split("</form>", 1)[0]
            if "data-account-picker" in body
            else body.split("data-account-filters", 1)[-1]
        )
        assert ">Publish</option>" in section and ">Home<" in section and "@Settings" in section
        if "data-account-filters" in body:
            action = "断开连接" if lang == "zh" else "Disconnect"
            assert f"{action} <strong>Home</strong>?" in body
    a.account_name = "Home & <Garden>"
    a.save()
    body = client.get(reverse("analytics:combined", args=[ws.pk]), {"accounts": [a.pk, b.pk]}).content.decode()
    assert "Home &amp; &lt;Garden&gt;" in body and "Home & <Garden>" not in body


@pytest.mark.parametrize("language", ["zh", "en"])
def test_fresh_analytics_and_signup_copy(client, team, language):
    _, ws = team
    client.cookies["ui_lang"] = language
    first = channel(ws, "fresh")
    first.account_name = "Home"
    first.save(update_fields=["account_name"])
    page = client.get(reverse("analytics:account", args=[ws.pk, first.pk]))
    assert page.context["is_fresh"] and page.status_code == 200
    text = page.content.decode()
    if language == "zh":
        assert (
            "Awaiting first full sync" not in text
            and " is connected" not in text
            and "We started collecting" not in text
        )
        assert "等待首次完整同步" in text and "Home" in text
    else:
        assert "Awaiting first full sync" in text and " is connected" in text


@pytest.mark.parametrize("language", ["zh", "en"])
def test_signup_does_not_promise_a_platform_count(client, language):
    client.cookies["ui_lang"] = language
    res = client.get(reverse("account_signup"))
    assert res.status_code == 200
    text = res.content.decode()
    assert "10+ platforms" not in text and "10 多个平台" not in text
    assert ("平台授权" if language == "zh" else "platform permissions") in text


def _message_at_limit(code):
    prefix = '{"error":{"message":"'
    middle = '","code":'
    text = prefix + "x" * (500 - len(prefix + middle) - 3) + middle + str(code) + "}}"
    assert text[500] == "0" and json.loads(text)["error"]["code"] == code
    return "Facebook API error 400: " + text[:500]


@pytest.mark.parametrize(
    "message",
    [
        "Facebook API error 504: {}",
        "Facebook API error 408: No response",
        'Instagram API error 504: {"error":{"code":368}}',
        _message_at_limit(1900),
        _message_at_limit(3680),
    ],
)
@pytest.mark.parametrize("surface", ["history", "bulk", "drag"])
def test_uncertain_provider_exception_never_retimes_targets(client, team, monkeypatch, message, surface):
    from apps.calendar import views
    from apps.calendar.test_publish_selection import Markup

    user, ws = team
    post = Post.objects.create(author=user, workspace=ws, caption="Verify at destination")
    unknown = PlatformPost.objects.create(post=post, social_account=channel(ws, "delayed"), status="failed")
    known = PlatformPost.objects.create(post=post, social_account=channel(ws, "declined"), status="failed")
    for target, detail in [(unknown, message), (known, 'Facebook API error 400: {"error":{"code":368}}')]:
        PublishLog.objects.create(platform_post=target, error_message=detail)
    rows = PlatformPost.objects.filter(post=post).order_by("id")
    before = list(rows.values())
    original = Post.objects.values().get(pk=post.pk)

    def refuse_mutation(*args, **kwargs):
        pytest.fail("Unconfirmed delivery reached scheduling; writes forbidden")

    monkeypatch.setattr(PlatformPost, "transition_to", refuse_mutation)
    monkeypatch.setattr(PlatformPost, "save", refuse_mutation)
    monkeypatch.setattr(views, "_bulk_save_platform_posts", refuse_mutation)
    if surface == "history":
        page = client.get(
            reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent", "outcome": "failed"}
        )
        shown = Markup(page).rows()
        assert shown[str(known.pk)]["data-bulk-publishable"] == "yes"
        assert shown[str(unknown.pk)]["data-bulk-publishable"] == "no"
        assert b'data-reason="uncertain"' in page.content and message.encode() not in page.content
    else:
        if surface == "drag":
            url = reverse("calendar:reschedule", args=[ws.pk])
            fields = {
                "platform_post_id": str(unknown.pk),
                "new_datetime": (timezone.now() + timedelta(days=2)).isoformat(),
            }
        else:
            url = reverse("calendar:bulk_platform_action", args=[ws.pk])
            fields = {"action": "publish", "platform_post_ids": [str(known.pk), str(unknown.pk)]}
        response = client.post(url, fields)
        assert response.status_code == 409 and "先到平台核实" in response.json()["error"]
    assert before == list(rows.values()) and original == Post.objects.values().get(pk=post.pk)


@pytest.mark.parametrize("lang", ["zh", "en"])
@pytest.mark.parametrize("raw", ["Settings", "@Settings"])
def test_displayed_handle_search_and_alt(client, team, lang, raw):
    user, ws = team
    client.cookies["ui_lang"] = lang
    home = channel(ws, "home")
    home.account_name = "Home"
    home.account_handle = raw
    home.avatar_url = "https://example.com/avatar.png"
    home.save()
    other = channel(ws, "other")
    group = ComposerAccountGroup.objects.create(membership=user.workspace_memberships.get(), name="Publish")
    group.accounts.add(home, other)
    for query in ("@Settings", "settings", "@sEtTiNgS"):
        response = client.get(reverse("social_accounts:list", args=[ws.pk]), {"q": query, "group": group.pk})
        assert list(response.context["accounts"]) == [home]
        assert 'alt="Home"' in response.content.decode()
    page = client.get(reverse("analytics:combined", args=[ws.pk]), {"accounts": [home.pk, other.pk]})
    picker = page.content.decode().split("data-account-picker", 1)[1].split("</form>", 1)[0]
    assert ">@Settings<" in picker and "@@Settings" not in picker


def test_explicit_codes_keep_retry_semantics_and_no_partial_number_match():
    from apps.calendar.delivery_history import failure_reason

    for text, reason in [
        ('Facebook API error 400: {"error":{"code":368,"message":"cut', "rejected"),
        ('Facebook API error 400: {"error":{"code":190,"message":"cut', "authorization"),
        ('Facebook API error 400: {"error":{"code":3680}}', "other"),
        ("Video download timeout", "media"),
        ('Facebook API error 400: {"error":{"code":"190', "uncertain"),
        ('Facebook API error 400: {"error":{"code":3', "uncertain"),
        ('Facebook API error 400: {"error":{"code":1900,"message":"#368"}}', "other"),
    ]:
        assert failure_reason(PublishLog(error_message=text), "") == reason


@pytest.mark.parametrize("surface", ["history", "drag", "bulk"])
@pytest.mark.parametrize(
    "outcome", ["failed", "unconfirmed", "interrupted", "timeout", "missing", "processing_expired"]
)
def test_async_upload_metadata_is_not_a_failure_response(client, team, monkeypatch, surface, outcome):
    from apps.calendar.test_publish_selection import Markup
    from apps.composer.models import PostMedia
    from apps.media_library.models import MediaAsset
    from apps.social_accounts.error_messages import (
        PUBLISH_CONFIRM_TIMEOUT_MESSAGE,
        PUBLISH_INTERRUPTED_MESSAGE,
        PUBLISH_UNCONFIRMED_MESSAGE,
    )

    user, ws = team
    account = SocialAccount.objects.create(
        workspace=ws,
        platform="tiktok",
        account_platform_id="desk-video",
        account_name="Desk",
        connection_status="connected",
    )
    post = Post.objects.create(workspace=ws, author=user, caption="Upload with a later decision")
    video = MediaAsset.objects.create(
        organization=ws.organization,
        workspace=ws,
        media_type="video",
        mime_type="video/mp4",
        filename="clip.mp4",
        file="test/clip.mp4",
    )
    PostMedia.objects.create(post=post, media_asset=video)
    error = {
        "failed": "TikTok could not process the video (duration_check_failed).",
        "unconfirmed": PUBLISH_UNCONFIRMED_MESSAGE,
        "interrupted": PUBLISH_INTERRUPTED_MESSAGE,
        "timeout": "TikTok API error 504: {}",
        "processing_expired": PUBLISH_CONFIRM_TIMEOUT_MESSAGE,
        "missing": "",
    }[outcome]
    item = PlatformPost.objects.create(
        post=post, social_account=account, status="failed", platform_post_id="test-pending-id", publish_error=error
    )
    # The upload was acknowledged. The later decision updates the row only.
    PublishLog.objects.create(
        platform_post=item, status_code=200, response_body=str({"publish_id": item.platform_post_id})
    )
    allowed = outcome == "failed"
    stored = PlatformPost.objects.values().get(pk=item.pk)
    parent = Post.objects.values().get(pk=post.pk)
    if surface == "history":
        response = client.get(
            reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent", "outcome": "failed"}
        )
        row = Markup(response).rows()[str(item.pk)]
        assert row["data-bulk-publishable"] == ("yes" if allowed else "no")
        assert (b'data-reason="uncertain"' in response.content) is (not allowed)
        assert b"test-pending-id" not in response.content
    else:

        class ReviewedBeforeWriteError(Exception):
            pass

        def stop_before_mutation(self, destination, *args, **kwargs):
            assert self.pk == item.pk and destination == "scheduled"
            raise ReviewedBeforeWriteError

        monkeypatch.setattr(PlatformPost, "transition_to", stop_before_mutation)
        if surface == "drag":
            path = reverse("calendar:reschedule", args=[ws.pk])
            data = {"platform_post_id": str(item.pk), "new_datetime": (timezone.now() + timedelta(days=1)).isoformat()}
        else:
            path = reverse("calendar:bulk_platform_action", args=[ws.pk])
            data = {"action": "publish", "platform_post_ids": [str(item.pk)]}
        if allowed:
            with pytest.raises(ReviewedBeforeWriteError):
                client.post(path, data)
        else:
            response = client.post(path, data)
            assert response.status_code == 409 and "先到平台核实" in response.json()["error"]
    assert PlatformPost.objects.values().get(pk=item.pk) == stored and Post.objects.values().get(pk=post.pk) == parent
    assert PublishLog.objects.filter(platform_post=item).count() == 1
