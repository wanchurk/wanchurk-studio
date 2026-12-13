"""Historical referral accounting with synthetic accounts and verified test receipts only."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance import services
from apps.member_finance.models import Receipt
from apps.referrals.models import Referral
from tests.test_console_lists import document, elements, hrefs, rows, text
from tests.test_member_finance import T0, event, historical_user, payload
from tests.test_member_finance_reporting import referred, report

pytestmark = pytest.mark.django_db


def test_unbooked_first_paid_before_closure_accrues_to_the_original_subject():
    payer = historical_user("member@example.com")
    promoter = historical_user("old-promoter@example.com")
    old_id = promoter.pk
    link = referred(payer, promoter)
    services.set_rate("25", T0, payer)
    data = payload(event("late-first", kind="first_payment", amount="80"))
    preview = services.preview_import(data)
    promoter.delete()
    replacement = User.objects.create_user(promoter.email)
    assert replacement.pk != old_id
    result = services.apply_import(data, payer, expected_identity_digest=preview.identity_digest)
    assert (result.created, result.duplicates) == (1, 0)
    first = Receipt.objects.get()
    assert (first.referrer_subject_id, first.referral_record_id) == (old_id, link.pk)
    assert services.finance_summary(old_id) == [report("USD", "80", "0", "80", "20", 1, 0, 0)]
    assert services.finance_summary(replacement) == []

    services.apply_import(
        payload(
            event("late-renewal", amount="60", days=1),
            event("return-renewal", email="", kind="refund", amount="10", original="late-renewal", days=2),
            event("return-first", email="", kind="refund", amount="20", original="late-first", days=3),
        ),
        payer,
    )
    assert services.finance_summary(old_id) == [report("USD", "140", "30", "110", "15", 1, 1, 0)]
    assert services.finance_summary()[0]["commission"] == Decimal("15.00")
    assert services.apply_import(data, payer).duplicates == 1


@pytest.mark.parametrize("evidence", ["registration", "receipt", "both"])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_closed_promoter_drilldown_uses_only_evidenced_uuid(client, evidence, language):
    desk = User.objects.create_superuser("desk@example.com", tos_accepted_at=timezone.now())
    promoter = historical_user("old-promoter@example.com", name="Former Private Name")
    payer = historical_user("member@example.com")
    other = historical_user("unrelated@example.com")
    old_id = promoter.pk
    link = referred(payer, promoter)
    services.apply_import(payload(event("unrelated-cash", email=other.email)), desk)
    if evidence != "registration":
        services.set_rate(25, T0, desk)
        services.apply_import(payload(event("scoped-first", kind="first_payment", amount="80")), desk)
    if evidence == "receipt":
        link.delete()  # Historical receipt alone, independently of any live registration.
    promoter.delete()
    replacement = User.objects.create_user(
        promoter.email, name="Replacement Private Name", tos_accepted_at=timezone.now()
    )
    client.force_login(desk)
    client.cookies["ui_lang"] = language
    scoped = reverse("member_ops:promoter", args=[old_id])
    response = client.get(scoped)
    page = document(response, "推荐人明细" if language == "zh" else "Referrer report")
    assert ("已注销账号" if language == "zh" else "Closed account") in text(page)
    assert str(old_id) in text(page)
    assert "unrelated-cash" not in text(page) and other.email not in text(page)
    for private in (promoter.email, promoter.name, replacement.name):
        assert private.encode() not in response.content
    assert response.context["people"].paginator.count == (0 if evidence == "receipt" else 1)
    assert response.context["receipts"].paginator.count == (0 if evidence == "registration" else 1)
    assert ("scoped-first" in text(page)) == (evidence != "registration")
    if evidence != "registration":
        assert ["USD", "80.00", "0.00", "80.00", "1", "0", "20.00", "0"] in rows(page)
    if evidence != "receipt":
        for name in ("member_ops:referrals", "member_ops:dashboard"):
            listing = client.get(reverse(name))
            assert (
                scoped in hrefs(parse_html(listing.content.decode())) and promoter.email.encode() not in listing.content
            )
    for key in (replacement.pk, payer.pk, uuid4()):
        assert client.get(reverse("member_ops:promoter", args=[key])).status_code == 404
    client.force_login(replacement)
    assert client.get(scoped).status_code == 403
    personal = client.get(reverse("referrals:home"))
    assert personal.status_code == 200
    assert personal.context["balances"] == [] and personal.context["registrations"] == 0
    for private in (str(old_id), payer.email, "scoped-first"):
        assert private.encode() not in personal.content


@pytest.fixture
def legacy_links(transactional_db):
    """Real 0001 schema and immutable receipts; never suspend a ledger constraint."""
    before = [("referrals", "0001_initial")]
    after = [("referrals", "0002_retained_promoter")]
    migration = MigrationExecutor(connection)
    migration.migrate(before)
    old_referral = migration.loader.project_state(before).apps.get_model("referrals", "Referral")
    prior = T0 - timedelta(days=4)
    live = historical_user("live-source@example.com")
    closed, conflicting = uuid4(), uuid4()
    links = {}
    try:
        for label in ("live", "unique", "conflict", "unproven"):
            buyer = historical_user(f"{label}@example.com")
            record = old_referral.objects.create(member_id=buyer.pk, referrer_id=live.pk if label == "live" else None)
            old_referral.objects.filter(pk=record.pk).update(created_at=prior)
            links[label] = (record.pk, buyer)
            # Snapshot order: two renewals for one original subject, versus two
            # conflicting historical subjects for a different registration.
            for index, subject in enumerate(
                {"unique": [closed, closed], "conflict": [closed, conflicting]}.get(label, [])
            ):
                Receipt.objects.create(
                    transaction_id=f"{label}-renew-{index}",
                    member=buyer,
                    member_subject_id=buyer.pk,
                    kind=Receipt.Kind.RENEWAL,
                    amount=40,
                    currency="USD",
                    paid_at=T0 + timedelta(days=index + 1),
                    referrer_subject_id=subject,
                    referral_record_id=record.pk,
                    referred_at=prior,
                )
        financial_before = list(Receipt.objects.order_by("pk").values())
    finally:
        MigrationExecutor(connection).migrate(after)
    assert list(Receipt.objects.order_by("pk").values()) == financial_before
    return links, live, closed


def test_migration_backfills_only_a_live_fk_or_a_single_evidenced_subject(legacy_links):
    links, live, closed = legacy_links
    for label, expected in (("live", live.pk), ("unique", closed), ("conflict", None), ("unproven", None)):
        retained = Referral.objects.get(pk=links[label][0])
        assert (retained.referrer_subject_id, retained.referrer_closed_at) == (expected, None)


def test_old_attributed_renewal_proves_a_backfilled_first_not_a_later_charge(legacy_links):
    links, actor, closed = legacy_links
    record, buyer = links["unique"]
    services.set_rate(25, T0, actor)
    batch = payload(
        event("proven-first", email=buyer.email, kind="first_payment", amount="80"),
        event("later-cash", email=buyer.email, days=10),
    )
    assert services.preview_import(batch).created == services.apply_import(batch, actor).created == 2
    first, later = [Receipt.objects.get(transaction_id=key) for key in ("proven-first", "later-cash")]
    assert (first.referrer_subject_id, first.referral_record_id) == (closed, record)
    assert later.referrer_subject_id is None and services.finance_summary(closed)[0]["commission"] == Decimal("20")


def test_new_cash_after_a_legacy_closure_was_observed_is_not_held_for_review(legacy_links):
    links, actor, _ = legacy_links
    _, buyer = links["unproven"]
    data = payload(event("new-after-upgrade", email=buyer.email, kind="first_payment", paid_at=timezone.now()))
    assert services.preview_import(data).created == services.apply_import(data, actor).created == 1
    row = Receipt.objects.get(transaction_id="new-after-upgrade")
    assert row.member_subject_id == buyer.pk and row.counts_as_conversion and row.referrer_subject_id is None


@pytest.mark.parametrize("case", ["unproven", "conflict"])
def test_uncertain_legacy_first_stops_the_file_for_manual_reconciliation(legacy_links, case):
    links, actor, _ = legacy_links
    record, buyer = links[case]
    # The repeated good row makes the CSV row number different from its index among new receipts.
    good = event("good-cash", email=actor.email)
    batch = payload(good, good, event("needs-review", email=buyer.email, kind="first_payment"))
    for operation in (services.preview_import, lambda data: services.apply_import(data, actor)):
        with pytest.raises(services.LedgerError) as error:
            operation(batch)
        assert str(error.value) == (
            "Row 4 (needs-review): historical referral evidence is incomplete; manually reconcile the original "
            "promoter and closure time before importing."
        )
    assert not Receipt.objects.filter(transaction_id__in=["good-cash", "needs-review"]).exists()
    # Cash, a refund of that exact cash, and a first at (not after) registration
    # are not lost commission. They can be booked without inventing a promoter.
    at = Referral.objects.get(pk=record).created_at
    ordinary = payload(
        event("valid-cash", email=buyer.email, days=3),
        event("valid-return", email="", kind="refund", original="valid-cash", amount="2", days=4),
        event("before-attribution", email=buyer.email, kind="first_payment", paid_at=at),
    )
    assert services.apply_import(ordinary, actor).created == 3
    assert not Receipt.objects.filter(
        transaction_id__in=["valid-cash", "valid-return", "before-attribution"], referrer_subject_id__isnull=False
    ).exists()


@pytest.mark.parametrize("lang,notice", [("en", "Review historical attribution"), ("zh", "请人工核对历史推荐归属")])
def test_console_flags_incomplete_history_without_guessing_a_subject(client, legacy_links, lang, notice):
    links, live, closed = legacy_links
    desk = User.objects.create_superuser("desk@example.com", tos_accepted_at=timezone.now())
    client.force_login(desk)
    client.cookies["ui_lang"] = lang
    listing = client.get(reverse("member_ops:referrals"))
    assert listing.status_code == 200
    registered = list(elements(parse_html(listing.content.decode()), "tr"))
    for case, subject in (("conflict", None), ("unproven", None), ("unique", closed), ("live", live.pk)):
        row = next(row for row in registered if links[case][1].email in text(row))
        assert (notice in text(row)) == (case != "live")
        assert hrefs(row) == ({reverse("member_ops:promoter", args=[subject])} if subject else set())
    data = payload(event("review-first", email=links["unproven"][1].email, kind="first_payment"))
    response = client.post(
        reverse("member_ops:import_receipts"), {"mode": "preview", "file": SimpleUploadedFile("fixture.csv", data)}
    )
    assert (
        response.status_code == 400
        and response.context["error_row"] == "2"
        and response.context["error_tx"] == "review-first"
    )
    assert ("请先人工核对" if lang == "zh" else "manually reconcile") in text(parse_html(response.content.decode()))
    assert (
        b'name="ticket"' not in response.content and not Receipt.objects.filter(transaction_id="review-first").exists()
    )


def test_closure_cuts_off_new_earnings_at_the_exact_instant_but_not_refunds():
    promoter = historical_user("closed@example.com")
    old_id = promoter.pk
    buyers = [historical_user(f"buyer-{n}@example.com") for n in range(3)]
    for buyer in buyers:
        referred(buyer, promoter)
    services.set_rate(25, T0, buyers[0])
    User.objects.filter(pk=old_id).delete()
    (cutoff,) = (
        Referral.objects.filter(referrer_subject_id=old_id).values_list("referrer_closed_at", flat=True).distinct()
    )
    assert cutoff is not None
    data = payload(
        *(
            event(
                f"first-{offset}",
                email=buyer.email,
                kind="first_payment",
                amount="80",
                paid_at=cutoff + timedelta(microseconds=offset),
            )
            for offset, buyer in zip((-1, 0, 1), buyers, strict=True)
        )
    )
    assert services.preview_import(data).created == services.apply_import(data, buyers[0]).created == 3
    assert dict(Receipt.objects.values_list("transaction_id", "referrer_subject_id")) == {
        "first--1": old_id,
        "first-0": None,
        "first-1": None,
    }
    services.apply_import(
        payload(
            event("after-close-renewal", email=buyers[0].email, paid_at=timezone.now()),
            event(
                "after-close-return", email="", kind="refund", original="first--1", amount="20", paid_at=timezone.now()
            ),
        ),
        buyers[0],
    )
    assert services.finance_summary(old_id) == [report("USD", "80", "20", "60", "15", 1, 0, 0)]
