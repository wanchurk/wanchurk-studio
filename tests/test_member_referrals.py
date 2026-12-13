"""Personal referral links are attribution only, not organization invitations."""

import csv
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from html.parser import HTMLParser
from io import StringIO
from queue import Queue
from time import monotonic, sleep

import pytest
from allauth.account.signals import user_signed_up
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance import services as finance
from apps.member_finance.models import Receipt
from apps.member_finance.source import HEADER
from apps.members.models import Invitation, OrgMembership
from apps.platform_ops.models import OperatorEntitlement
from apps.referrals import attribution
from apps.referrals.models import Referral, ReferralCode

pytestmark = pytest.mark.django_db


def _user(name, **kwargs):
    return User.objects.create_user(email=f"{name}@example.com", tos_accepted_at=timezone.now(), **kwargs)


def _entry(tx, member, at, amount, *, currency="USD", kind="first_payment", original=""):
    return tx, member.email, kind, amount, currency, at.isoformat(), original


def _record(actor, *rows):
    # Verified fixture receipts only: the real offline importer, not a payment gateway.
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return finance.apply_import(buf.getvalue().encode(), actor=actor)


def _historical_referral(member, promoter, at):
    # The fixture models a historical signup, not a new account inheriting a former member's receipts.
    User.objects.filter(pk=member.pk).update(created_at=at)
    record = Referral.objects.create(member=member, referrer=promoter)
    Referral.objects.filter(pk=record.pk).update(created_at=at)


def test_personal_code_is_a_durable_random_identifier_per_user(user):
    # The tables and their constraints must come from a real migration.
    assert MigrationRecorder.Migration.objects.filter(app="referrals", name="0001_initial").exists()
    code = ReferralCode.objects.create(user=user)
    other = _user("another-referrer")
    assert isinstance(code.code, uuid.UUID) and code.code.version == 4
    assert code.code != user.pk
    assert ReferralCode.objects.get(user=user).code == code.code
    with pytest.raises(IntegrityError), transaction.atomic():
        ReferralCode.objects.create(user=user)
    with pytest.raises(IntegrityError), transaction.atomic():
        ReferralCode.objects.create(user=other, code=code.code)
    assert ReferralCode.objects.create(user=other).code != code.code


def test_deletion_redacts_the_attribution_without_reusing_it(client, user):
    member = _user("deletable-member")
    link = ReferralCode.objects.create(user=user)
    attribution = Referral.objects.create(referrer=user, member=member)
    assert attribution.created_at is not None
    promoter_pk, member_pk = user.pk, member.pk
    finance.set_rate("10.00", timezone.now() - timedelta(days=1), user)
    sale = _entry("retained-sale", member, timezone.now(), "20.00")
    assert _record(user, sale).created == 1
    original_report = finance.finance_summary(referrer=user)
    assert original_report[0]["commission"] == Decimal("2.00")
    with pytest.raises(IntegrityError), transaction.atomic():
        Referral.objects.create(referrer=_user("other-source"), member=member)
    with pytest.raises(IntegrityError), transaction.atomic():
        Referral.objects.create(referrer=user, member=user)

    # Keep the existing sole-owner veto, then transfer ownership and delete through settings.
    client.force_login(member)
    assert client.post(reverse("accounts:settings"), {"action": "delete_account"}).url == reverse("accounts:settings")
    membership = OrgMembership.objects.get(user=member)
    OrgMembership.objects.create(user=user, organization=membership.organization, org_role=OrgMembership.OrgRole.OWNER)
    assert client.post(reverse("accounts:settings"), {"action": "delete_account"}).url == reverse("account_login")
    attribution.refresh_from_db()
    assert attribution.member_id is None and attribution.referrer_id == user.pk
    replacement = _user("deletable-member")
    assert not Referral.objects.filter(member=replacement).exists()
    receipt = Receipt.objects.get(transaction_id="retained-sale")
    assert (receipt.member_id, receipt.member_subject_id, receipt.referral_record_id) == (
        None,
        member_pk,
        attribution.pk,
    )
    assert finance.finance_summary(referrer=user) == original_report
    # The exact same source ID and email can't book another payment for a replacement account.
    with pytest.raises(finance.LedgerError):
        _record(user, sale)
    assert Receipt.objects.count() == 1

    user.delete()
    attribution.refresh_from_db()
    assert attribution.referrer_id is None and attribution.member_id is None
    assert not ReferralCode.objects.filter(code=link.code).exists()
    assert finance.finance_summary(referrer=promoter_pk) == original_report
    assert finance.finance_summary(referrer=replacement) == []


@pytest.fixture(autouse=True)
def _isolated_auth_cache(settings, mailoutbox):
    # Distinct locmem cache so actual signup/login POSTs retain their real rate limits
    # without adding attempts to this or another test's counters.
    settings.CACHES = {
        **settings.CACHES,
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": str(uuid.uuid4())},
    }
    yield
    assert not mailoutbox, "Referral activity must not generate mail"


def _visit(client, code):
    return client.get(f"/r/{code}/")


def _signup(client, email):
    return client.post(reverse("account_signup"), {"email": email, "password1": "Local-only-referral-fixture!"})


def _assert_private(response):
    directives = {part.strip() for part in response["Cache-Control"].split(",")}
    assert {"private", "no-store"} <= directives


def test_actual_signup_credits_only_the_first_valid_link_and_grants_no_shared_access(client, user):
    first = ReferralCode.objects.create(user=user)
    second = ReferralCode.objects.create(user=_user("second-referrer"))
    # An unknown UUID neither claims the first touch nor overrides it later.
    for code in (uuid.uuid4(), first.code, uuid.uuid4(), second.code):
        response = _visit(client, code)
        assert response.status_code == 302 and response.url == reverse("account_signup")
        _assert_private(response)
        assert "pending_invite_token" not in client.session
    assert not Referral.objects.exists()

    email = "new-signup@example.com"
    response = _signup(client, email)
    assert response.status_code == 302
    member = User.objects.get(email=email)
    assert Referral.objects.get(member=member).referrer_id == user.pk
    assert not OrgMembership.objects.filter(user=member, organization__memberships__user=user).exists()
    assert not member.workspace_memberships.filter(workspace__memberships__user=user).exists()
    assert member.org_memberships.count() == 1  # ordinary default provisioning still ran


@pytest.mark.parametrize("fresh_visit", [False, True], ids=["expired", "new-window"])
def test_referral_lifetime_is_not_extended_by_more_clicks(client, user, monkeypatch, fresh_visit):
    first = ReferralCode.objects.create(user=user)
    next_link = ReferralCode.objects.create(user=_user("new-window"))
    start = timezone.now()
    clock = start
    # Only advance the attribution clock, never the session expiry/allauth clock.
    monkeypatch.setattr(attribution, "now", lambda: clock)
    _visit(client, first.code)
    clock = start + timedelta(days=29)
    _visit(client, next_link.code)
    clock = start + timedelta(days=30)
    if fresh_visit:
        _visit(client, next_link.code)
    response = _signup(client, "next-window@example.com")
    assert response.status_code == 302
    member = User.objects.get(email="next-window@example.com")
    assert list(Referral.objects.filter(member=member).values_list("referrer_id", flat=True)) == (
        [next_link.user_id] if fresh_visit else []
    )
    assert attribution.SESSION_KEY not in client.session


@pytest.mark.parametrize("bad_touch", ["not-a-code", {}, {"code": "not-a-uuid", "at": 0}])
def test_unusable_session_state_does_not_block_signup(client, bad_touch):
    session = client.session
    session[attribution.SESSION_KEY] = bad_touch
    session.save()
    assert _signup(client, "bad-touch@example.com").status_code == 302
    assert User.objects.filter(email="bad-touch@example.com").exists()
    assert not Referral.objects.exists()
    assert attribution.SESSION_KEY not in client.session


def test_admin_created_accounts_and_an_existing_account_login_never_claim_a_referral(client, user):
    link = ReferralCode.objects.create(user=user)
    _visit(client, link.code)
    existing = _user("existing", password="Local-only-existing-fixture!")
    _user("created-staff", is_staff=True)
    assert not Referral.objects.exists()
    session = client.session
    assert attribution.SESSION_KEY in session
    session["pending_invite_token"] = "unrelated-invite"
    session.save()
    response = client.post(
        reverse("account_login"), {"login": existing.email, "password": "Local-only-existing-fixture!"}
    )
    assert response.status_code == 302 and response.wsgi_request.user.pk == existing.pk
    assert attribution.SESSION_KEY not in client.session
    assert client.session["pending_invite_token"] == "unrelated-invite"
    response = _visit(client, link.code)
    assert response.url == reverse("dashboard")
    _assert_private(response)
    assert attribution.SESSION_KEY not in client.session
    assert not Referral.objects.exists()


@pytest.mark.parametrize("change", ["deactivated", "deleted"])
def test_rechecks_referrers_at_signup(client, user, change):
    link = ReferralCode.objects.create(user=user)
    _visit(client, link.code)
    assert attribution.SESSION_KEY in client.session
    if change == "deleted":
        user.delete()
    else:
        User.objects.filter(pk=user.pk).update(is_active=False)
    assert _signup(client, "uncredited@example.com").status_code == 302
    assert User.objects.filter(email="uncredited@example.com").exists()
    assert not Referral.objects.exists()
    assert attribution.SESSION_KEY not in client.session


def test_inactive_link_cannot_reserve_the_first_touch(client, user):
    inactive = _user("inactive-referrer", is_active=False, is_staff=True)
    _visit(client, ReferralCode.objects.create(user=inactive).code)
    assert attribution.SESSION_KEY not in client.session
    _visit(client, ReferralCode.objects.create(user=user).code)
    assert _signup(client, "eligible@example.com").status_code == 302
    assert Referral.objects.get().referrer_id == user.pk


@pytest.mark.parametrize("superuser", [False, True], ids=["staff-promoter", "superuser-promoter"])
def test_an_active_administrator_can_refer_an_ordinary_first_paying_member(client, superuser):
    promoter = _user("staff-promoter", is_staff=True, is_superuser=superuser)
    operator = _user("fixture-operator", is_staff=True)
    OperatorEntitlement.objects.create(user=promoter, created_by=operator)
    finance.set_rate("10.00", timezone.now() - timedelta(days=1), operator)
    promoter_browser = Client()
    promoter_browser.force_login(promoter)
    dashboard = promoter_browser.get(reverse("referrals:home"))
    code = ReferralCode.objects.get(user=promoter).code
    assert _ReferralPanel(dashboard).elements["referral-link"][1]["value"].endswith(f"/r/{code}/")

    _visit(client, code)
    assert attribution.SESSION_KEY in client.session
    assert "pending_invite_token" not in client.session
    assert _signup(client, "new-paying-member@example.com").status_code == 302
    buyer = User.objects.get(email="new-paying-member@example.com")
    assert not buyer.is_staff and not buyer.is_superuser
    assert not OperatorEntitlement.objects.filter(user=buyer).exists()
    assert not buyer.org_memberships.filter(organization__memberships__user=promoter).exists()
    attribution_record = Referral.objects.get(member=buyer)
    assert attribution_record.referrer_id == promoter.pk
    assert _record(operator, _entry("admin-ref-sale", buyer, timezone.now(), "20.00")).created == 1
    receipt = Receipt.objects.get(transaction_id="admin-ref-sale")
    assert (receipt.member_id, receipt.referrer_subject_id, receipt.referral_record_id) == (
        buyer.pk,
        promoter.pk,
        attribution_record.pk,
    )
    dashboard = promoter_browser.get(reverse("referrals:home"))
    text = _ReferralPanel(dashboard).text
    assert "Referred registrations 1" in text and "Paid conversions 1" in text and "USD 2.00 0" in text
    assert buyer.email.encode() not in dashboard.content and operator.email.encode() not in dashboard.content


@pytest.mark.parametrize("case", ["self", "staff", "superuser", "closed"])
def test_signup_receiver_discards_ineligible_attributions(client, user, settings, case):
    request = _visit(client, ReferralCode.objects.create(user=user).code).wsgi_request
    target = user if case == "self" else _user("target", is_staff=case == "staff", is_superuser=case == "superuser")
    if case == "closed":
        settings.SIGNUP_MODE = "closed"
    user_signed_up.send(sender=User, request=request, user=target)
    assert not Referral.objects.exists()
    assert attribution.SESSION_KEY not in request.session


@pytest.mark.parametrize("mode", ["invite", "closed"])
@pytest.mark.parametrize("staff_promoter", [False, True], ids=["member-promoter", "staff-promoter"])
def test_link_alone_cannot_open_restricted_signup(client, settings, mode, staff_promoter):
    settings.SIGNUP_MODE = mode
    settings.CUSTOM_SIGNUP_URL = "/waitlist/"
    promoter = _user("restricted-mode-promoter", is_staff=staff_promoter)
    response = _visit(client, ReferralCode.objects.create(user=promoter).code)
    assert "pending_invite_token" not in client.session
    if mode == "closed":
        assert attribution.SESSION_KEY not in client.session
    assert client.get(response.url).url == "/waitlist/"
    assert _signup(client, "refused@example.com").url == "/waitlist/"
    assert not User.objects.filter(email="refused@example.com").exists()
    assert not Referral.objects.exists()


@pytest.mark.parametrize("invite_first", [False, True])
def test_only_a_separate_real_invitation_can_join_its_own_organization(
    client, user, organization, settings, invite_first
):
    settings.SIGNUP_MODE = "invite"
    link = ReferralCode.objects.create(user=user)
    invite = Invitation.objects.create(
        organization=organization, email="invited@example.com", expires_at=timezone.now() + timedelta(days=2)
    )
    urls = [reverse("members:accept_invite", args=[invite.token]), reverse("referrals:visit", args=[link.code])]
    for url in urls if invite_first else reversed(urls):
        client.get(url)
    assert client.session["pending_invite_token"] == invite.token
    assert _signup(client, invite.email).status_code == 302
    member = User.objects.get(email=invite.email)
    assert Referral.objects.get(member=member).referrer_id == user.pk
    invite.refresh_from_db()
    assert invite.accepted_at is not None
    assert list(member.org_memberships.values_list("organization_id", flat=True)) == [organization.pk]
    assert not member.org_memberships.filter(organization__memberships__user=user).exists()


def test_a_replayed_signup_cannot_reassign_a_member(client, user):
    member = _user("already-attributed")
    original = Referral.objects.create(referrer=user, member=member)
    other = _user("new-source")
    request = _visit(client, ReferralCode.objects.create(user=other).code).wsgi_request
    user_signed_up.send(sender=User, request=request, user=member)
    user_signed_up.send(sender=User, request=request, user=member)
    assert list(Referral.objects.filter(member=member).values_list("id", "referrer_id")) == [(original.pk, user.pk)]


def test_attribution_cannot_move_between_browsers_or_arrive_via_a_query(client, user):
    link = ReferralCode.objects.create(user=user)
    _visit(client, link.code)
    stranger = Client()
    response = stranger.post(
        f"{reverse('account_signup')}?code={link.code}",
        {"email": "other-browser@example.com", "password1": "Local-only-stranger-fixture!"},
    )
    assert response.status_code == 302
    assert not Referral.objects.exists()
    assert _signup(client, "original-browser@example.com").status_code == 302
    assert Referral.objects.get().member.email == "original-browser@example.com"


class _ReferralPanel(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.elements = {}
        self.parts = []
        self.in_panel = False
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "article":
            self.in_panel = True
        if self.in_panel and "id" in attributes:
            self.elements[attributes["id"]] = (tag, attributes)

    def handle_endtag(self, tag):
        if tag == "article":
            self.in_panel = False

    def handle_data(self, data):
        if self.in_panel:
            self.parts.append(data)

    @property
    def text(self):
        return " ".join(" ".join(self.parts).split())


def test_personal_page_requires_login_and_creates_one_selectable_absolute_link(client, user):
    response = client.get("/referrals/")
    assert response.status_code == 302 and response.url == reverse("account_login") + "?next=/referrals/"
    _assert_private(response)
    assert not ReferralCode.objects.exists()
    client.force_login(user)
    client.cookies["ui_lang"] = "en"
    links = []
    for _ in range(2):
        response = client.get("/referrals/", secure=True, HTTP_HOST="studio.example.com")
        assert response.status_code == 200
        _assert_private(response)
        code = ReferralCode.objects.get(user=user).code
        controls = _ReferralPanel(response).elements
        tag, field = controls["referral-link"]
        assert tag == "input" and "readonly" in field and "disabled" not in field
        assert field["value"] == f"https://studio.example.com/r/{code}/"
        links.append(field["value"])
        assert controls["copy-referral-link"][0] == "button"
        assert b"No commission activity yet." in response.content
        assert b"My referrals" in response.content
        assert "base.html" in {t.name for t in response.templates}
    assert links[0] == links[1]
    assert ReferralCode.objects.count() == 1


def test_home_counts_and_currency_balances_are_scoped_to_the_viewer(client, user):
    other = _user("another-promoter")
    operator = _user("rate-operator", is_staff=True)
    members = [_user(f"private-member-{n}") for n in range(5)]
    start = timezone.now() - timedelta(days=5)
    for member in members[:4]:
        _historical_referral(member, user, start)
    _historical_referral(members[-1], other, start)
    paid = start + timedelta(days=3)
    finance.set_rate(100, start + timedelta(days=2), operator)
    _record(
        operator,
        _entry("priced-usd", members[0], paid, "12.30"),
        _entry("renewal", members[0], paid + timedelta(hours=1), "17280.70", kind="renewal"),
        _entry("refund", members[0], paid + timedelta(hours=2), "123.45", kind="refund", original="renewal"),
        _entry("pending-cny", members[1], start + timedelta(days=1), "15.50", currency="CNY"),
        _entry("priced-cny", members[2], paid, "28.70", currency="CNY"),
        _entry("other-promoter", members[-1], paid, "9876.54"),
    )
    finance.set_rate("12.50", start + timedelta(days=4), operator)
    client.cookies["ui_lang"] = "en"
    for viewer, target in ((user, other), (other, user)):
        client.force_login(viewer)
        response = client.get("/referrals/", {"referrer": str(target.pk), "user": str(target.pk), "total": "1"})
        assert response.status_code == 200
        text = _ReferralPanel(response).text
        assert "Current referral rate 12.50%" in text
        assert "accrued, not paid out" in text
        assert all(
            hidden not in text for hidden in ("17293.00", "123.45", "17169.55", "Received", "Refunded", "Renewals")
        )
        for member in members:
            assert member.email.encode() not in response.content
        assert target.email.encode() not in response.content
        if viewer == user:
            assert "Referred registrations 4" in text and "Paid conversions 3" in text
            assert "USD 12.30 0" in text and "CNY 28.70 Partial amount 1" in text
            assert "9876.54" not in text and "41.00" not in text
        else:
            assert "Referred registrations 1" in text and "Paid conversions 1" in text
            assert "USD 9876.54 0" in text
            assert "12.30" not in text and "28.70" not in text


@pytest.mark.parametrize("rate,expected_rate", [(None, "Not configured"), (Decimal("0.00"), "0%")])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_a_rate_pending_amount_is_not_a_zero_accrual(client, user, rate, expected_rate, language):
    # A newer configured rate (even zero) cannot price earlier first payments.
    start = timezone.now() - timedelta(days=5)
    members = [_user(f"rate-member-{n}") for n in range(3)]
    for member in members:
        _historical_referral(member, user, start)
    operator = _user("operator", is_staff=True)
    if rate is not None:
        finance.set_rate(rate, start + timedelta(days=2), operator)
    _record(
        operator,
        _entry("older-usd-1", members[0], start + timedelta(days=1), "5.00"),
        _entry("older-usd-2", members[1], start + timedelta(days=1), "9.00"),
        _entry(
            "later-cny",
            members[2],
            start + timedelta(days=3),
            "10.00",
            currency="CNY",
            kind="first_payment" if rate is not None else "renewal",
        ),
    )
    client.force_login(user)
    client.cookies["ui_lang"] = language
    response = client.get(reverse("referrals:home"))
    assert response.status_code == 200
    panel = _ReferralPanel(response)
    text = panel.text
    if language == "en":
        assert "Accrued commission" in text and "accrued, not paid out" in text
        assert f"Current referral rate {expected_rate}" in text
        assert "USD Rate pending 2" in text
    else:
        assert "专属推广链接" in text and "复制链接" in text
        assert "币种 应计返利" in text and "不代表已打款" in text
        assert "当前返利比例 " + ("尚未配置" if rate is None else "0%") in text
        assert "USD 费率待定 2" in text and "Rate pending" not in text
    assert "USD 0.00" not in text and "CNY 0.00 0" in text
    code = ReferralCode.objects.get(user=user).code
    assert panel.elements["referral-link"][1]["value"].endswith(f"/r/{code}/")


@pytest.mark.django_db(transaction=True)
def test_signup_survives_a_referrer_deleted_while_attribution_is_binding(client):
    # A normal snapshot can still see a referrer whose DELETE hasn't committed.
    # Confirm their in-flight deletion cannot turn an unrelated signup into a 500.
    if connection.vendor != "postgresql":
        pytest.skip("This interleaving uses PostgreSQL transaction locks.")
    owner = _user("closing-referrer")
    _visit(client, ReferralCode.objects.create(user=owner).code)
    pid_queue = Queue()

    def signup():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid_queue.put(cursor.fetchone()[0])
            visitor = Client()
            visitor.cookies.update(client.cookies)
            return _signup(visitor, "signup-during-deletion@example.com").status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            owner.delete()
            result = pool.submit(signup)
            pid = pid_queue.get(timeout=5)
            deadline = monotonic() + 5
            with connection.cursor() as cursor:
                while not result.done():
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break  # release the deletion only once the signup actually overlaps it
                    assert monotonic() < deadline, "Signup did not reach the pending deletion"
                    sleep(0.01)
        assert result.result(timeout=5) == 302
    assert User.objects.filter(email="signup-during-deletion@example.com").exists()
    assert not Referral.objects.exists()
