"""Verified money only; all accounts and source identifiers here are synthetic."""

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import User

pytestmark = pytest.mark.django_db
HEADER = ("transaction_id", "member_email", "kind", "amount", "currency", "paid_at", "original_transaction_id")
T0 = datetime(2025, 1, 10, 12, tzinfo=UTC)
OLD_ROW_ERROR = (
    "Row 3 (old): payment predates this account's registration; reconcile the original member before importing."
)


def payload(*rows):
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return text.getvalue().encode()


def event(
    tx="source-1",
    *,
    email="member@example.com",
    kind="renewal",
    amount="10.00",
    currency="USD",
    days=0,
    original="",
    paid_at=None,
):
    instant = T0 + timedelta(days=days) if paid_at is None else paid_at
    return (tx, email, kind, amount, currency, instant.isoformat(), original)


def historical_user(email, **fields):
    user = User.objects.create_user(email=email, **fields)
    user.created_at = T0 - timedelta(days=30)
    user.save(update_fields=["created_at"])
    return user


@pytest.fixture
def member():
    return historical_user("Member@example.com")


@pytest.fixture
def operator():
    return historical_user("operator@example.com", is_staff=True)


def test_verified_renewal_preview_then_atomic_apply_and_replay(member, operator):
    from apps.member_finance import models, services

    data = payload(event(), event())
    preview = services.preview_import(data)
    assert (preview.created, preview.duplicates) == (1, 1)
    assert not models.Receipt.objects.exists()
    result = services.apply_import(data, operator)
    assert (result.created, result.duplicates) == (1, 1)
    row = models.Receipt.objects.get()
    assert (row.transaction_id, row.member, row.kind) == ("source-1", member, "renewal")
    assert (row.amount, row.currency, row.paid_at, row.imported_by) == (Decimal("10.00"), "USD", T0, operator)
    again = services.apply_import(data, None)
    assert (again.created, again.duplicates) == (0, 2)
    assert models.Receipt.objects.get().imported_by == operator


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (0, ""),
        (0, " id"),
        (0, "x" * 129),
        (0, "id\x00"),
        (1, "not-an-email"),
        (1, "x" * 255),
        (2, "payment"),
        (2, "RENEWAL"),
        (3, "0"),
        (3, "-1"),
        (3, "+1"),
        (3, "NaN"),
        (3, "Infinity"),
        (3, "1e2"),
        (3, "1.001"),
        (3, " 1.00"),
        (3, "1000000000000.00"),
        (4, "usd"),
        (4, "BTC"),
        (5, "2025-01-10"),
        (5, "2025-01-10T12:00:00"),
        (5, "2025-02-30T12:00:00Z"),
        (5, "2025-01-10T12:00:00+00:70"),
        (5, "9999-01-10T12:00:00Z"),
        (5, "2025-01-10T12:00:00.1234567Z"),
        (6, "unexpected-parent"),
    ],
)
def test_invalid_csv_fields_are_atomic_and_identify_source_row(member, operator, field, value):
    from apps.member_finance import models, services

    invalid = list(event("bad"))
    invalid[field] = value
    data = payload(event("good"), invalid)
    for read_or_write in (services.preview_import, lambda p: services.apply_import(p, operator)):
        with pytest.raises(services.LedgerError, match=r"(?i)row 3\b"):
            read_or_write(data)
    assert not models.Receipt.objects.exists()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        payload(),
        payload(event()).replace(b"member_email", b"member"),
        payload(event()).replace(b"amount,currency", b"currency,amount"),
        payload(event()[:-1]),
        payload(event() + ("extra",)),
        payload(event()) + b"\r\n",
        payload(event()) + b'"unterminated',
        payload(event()) + b"\xff",
        b"X" * (256 * 1024 + 1),
        payload(*[event()] * 501),
    ],
    ids=[
        "empty",
        "header-only",
        "wrong-header",
        "header-order",
        "short-row",
        "long-row",
        "blank-row",
        "quotes",
        "encoding",
        "bytes",
        "rows",
    ],
)
def test_invalid_csv_envelopes_rejected_without_writes(member, operator, data):
    from apps.member_finance import models, services

    with pytest.raises(services.LedgerError):
        services.apply_import(data, operator)
    assert not models.Receipt.objects.exists()


def test_inclusive_amount_id_time_and_file_boundaries(member, operator):
    from apps.member_finance import models, services

    row = list(event("A" * 128, amount="999999999999.99", currency="CNY"))
    row[5] = "2025-01-10T20:00:00+08:00"
    result = services.apply_import(b"\xef\xbb\xbf" + payload(*[row] * 500), operator)
    assert (result.created, result.duplicates) == (1, 499)
    assert models.Receipt.objects.get().paid_at == T0


@pytest.mark.parametrize("change", ["member", "kind", "amount", "currency", "instant"])
@pytest.mark.parametrize("existing", [True, False], ids=["posted", "same-file"])
def test_global_source_identity_conflicts_reject_every_row(member, operator, change, existing):
    from apps.member_finance import models, services

    historical_user("other@example.com")
    altered = event(
        "key",
        **{
            "member": {"email": "other@example.com"},
            "kind": {"kind": "first_payment"},
            "amount": {"amount": "11"},
            "currency": {"currency": "CNY"},
            "instant": {"days": 1},
        }[change],
    )
    original = event("key")
    if existing:
        services.apply_import(payload(original), operator)
    data = payload(event("unrelated"), *([] if existing else [original]), altered)
    for check in [services.preview_import, lambda p: services.apply_import(p, operator)]:
        with pytest.raises(services.LedgerError, match=rf"Row {3 if existing else 4}\b.*key"):
            check(data)
    assert models.Receipt.objects.count() == int(existing)


def test_semantically_identical_source_replay_and_email_reassignment(member, operator):
    from apps.member_finance import models, services

    services.apply_import(payload(event()), operator)
    row = list(event(email="MEMBER@example.com", amount="10"))
    row[5] = "2025-01-10T04:00:00-08:00"
    assert services.apply_import(payload(row), None).duplicates == 1
    member.email = "renamed@example.com"
    member.save(update_fields=["email"])
    assert services.apply_import(payload(event(email=member.email)), None).duplicates == 1
    User.objects.create_user(email="member@example.com")
    with pytest.raises(services.LedgerError, match="Row 2"):
        services.apply_import(payload(row), operator)
    assert models.Receipt.objects.get().member_id == member.pk


def test_unknown_then_ambiguous_member_email_fails_closed_at_apply(member, operator):
    from apps.member_finance import models, services

    with pytest.raises(services.LedgerError, match="Row 3"):
        services.apply_import(payload(event(), event("bad", email="missing@example.com")), operator)
    assert services.preview_import(payload(event())).created == 1
    User.objects.create_user(email="MEMBER@example.com")
    with pytest.raises(services.LedgerError, match=r"Row 2.*ambiguous"):
        services.apply_import(payload(event()), operator)
    assert not models.Receipt.objects.exists()


def test_late_arriving_true_first_must_precede_every_renewal_across_currencies(member, operator):
    from apps.member_finance import models, services

    services.apply_import(payload(event("late-renewal", currency="CNY", days=5)), operator)
    for days in (5, 6):
        with pytest.raises(services.LedgerError, match="Row 3"):
            services.apply_import(
                payload(event("another-renewal", days=7), event("wrong", kind="first_payment", days=days)), operator
            )
    assert models.Receipt.objects.count() == 1
    services.apply_import(payload(event("original", kind="first_payment")), operator)
    for bad in [
        event("early", days=-1),
        event("tie"),
        event("second-first", kind="first_payment", currency="CNY", days=1),
    ]:
        with pytest.raises(services.LedgerError, match="Row 2"):
            services.apply_import(payload(bad), operator)
    assert models.Receipt.objects.count() == 2


def test_refund_can_precede_original_in_file_and_full_refund_does_not_reset_first(member, operator):
    from apps.member_finance import models, services

    first = event("original", kind="first_payment", amount="2.01")
    refund = event("back-2", kind="refund", amount="1.01", original="original", days=3)
    data = payload(refund, event("back-1", kind="refund", amount="1", original="original"), first, refund)
    assert (services.preview_import(data).created, models.Receipt.objects.count()) == (3, 0)
    assert services.apply_import(data, operator).duplicates == 1
    assert models.Receipt.objects.get(transaction_id="back-2").original_transaction.transaction_id == "original"
    assert services.apply_import(data, operator).duplicates == 4
    with pytest.raises(services.LedgerError, match="Row 2"):
        services.apply_import(payload(event("another-first", kind="first_payment", currency="CNY", days=10)), operator)


@pytest.mark.parametrize(
    "invalid", ["missing", "self", "absent", "refund", "other-member", "currency", "early", "cap", "source-conflict"]
)
def test_refund_validation_matches_original_and_preserves_whole_batch(member, operator, invalid):
    from apps.member_finance import models, services

    historical_user("other@example.com")
    services.apply_import(
        payload(event("sale"), event("sale-2"), event("prior", kind="refund", original="sale", amount="8", days=1)),
        operator,
    )
    kwargs = {
        "missing": {"original": ""},
        "self": {"original": "bad"},
        "absent": {"original": "no-sale"},
        "refund": {"original": "prior"},
        "other-member": {"email": "other@example.com"},
        "currency": {"currency": "CNY"},
        "early": {"days": -1},
        "cap": {"amount": "2.01"},
        "source-conflict": {"original": "sale-2", "amount": "8", "days": 1},
    }[invalid]
    row = event(
        "prior" if invalid == "source-conflict" else "bad",
        **({"kind": "refund", "original": "sale", "amount": "2", "days": 2} | kwargs),
    )
    data = payload(event("unrelated"), row)
    for check in [services.preview_import, lambda p: services.apply_import(p, operator)]:
        with pytest.raises(services.LedgerError, match="Row 3"):
            check(data)
    assert models.Receipt.objects.count() == 3


def test_database_enforces_one_first_across_currencies_and_positive_money(member, operator):
    from apps.member_finance import models, services

    services.apply_import(payload(event("original", kind="first_payment")), operator)
    defaults = dict(
        transaction_id="bad",
        member=member,
        member_subject_id=member.pk,
        kind="renewal",
        amount=1,
        currency="CNY",
        paid_at=T0,
    )
    for invalid in [
        {"kind": "first_payment"},
        {"kind": "refund"},
        {"kind": "other"},
        {"amount": 0},
        {"currency": "BTC"},
    ]:
        with pytest.raises(IntegrityError), transaction.atomic():
            models.Receipt.objects.create(**(defaults | invalid))


def test_hard_delete_anonymizes_financial_history_without_partial_account_closure(member, operator):
    from apps.member_finance import models, services
    from apps.members.models import OrgMembership
    from apps.organizations.models import Organization

    data = payload(event("sale", kind="first_payment"), event("refund", kind="refund", original="sale", amount="2"))
    services.apply_import(data, operator)
    row = models.Receipt.objects.get(transaction_id="refund")
    row.amount = Decimal("11.00")
    for mutate in [
        row.save,
        lambda: models.Receipt.objects.filter(pk=row.pk).update(amount=12),
        row.delete,
        lambda: models.Receipt.objects.filter(pk=row.pk).update(member=None, amount=9),
    ]:
        with pytest.raises(IntegrityError), transaction.atomic():
            mutate()
    member_id, actor_id = member.pk, operator.pk
    for user in [member, operator]:
        org = OrgMembership.objects.get(user=user).organization
        org_id = org.pk
        org.hard_delete(requesting_user=user)
        assert not Organization.objects.filter(pk=org_id).exists()
        assert not User.objects.filter(pk=user.pk).exists()
    row.refresh_from_db()
    assert (row.member_id, row.member_subject_id, row.imported_by_id, row.imported_by_subject_id) == (
        None,
        member_id,
        None,
        actor_id,
    )
    assert (row.original_transaction.transaction_id, row.amount) == ("sale", Decimal("2"))
    replacement = User.objects.create_user(email="Member@example.com")
    for attempt in [data, payload(event("new-refund", kind="refund", original="sale", amount="1"))]:
        with pytest.raises(services.LedgerError):
            services.apply_import(attempt, None)
    for changes in [{"member": replacement}, {"member_subject_id": replacement.pk}, {"imported_by_subject_id": None}]:
        with pytest.raises(IntegrityError), transaction.atomic():
            models.Receipt.objects.filter(pk=row.pk).update(**changes)
    new_sale = payload(event("new-sale", kind="first_payment", paid_at=timezone.now()))
    assert services.apply_import(new_sale, None).created == 1
    assert models.Receipt.objects.get(transaction_id="new-sale").member_subject_id == replacement.pk
    other = User.objects.create_user(email="unrelated@example.com")
    other.delete()
    assert models.Receipt.objects.count() == 3


def test_review_identity_digest_is_stable_across_order_repeats_and_prior_posting(member, operator):
    from apps.member_finance import services

    a, b = event("a"), event("b", email=operator.email)
    preview = services.preview_import(payload(a, b))
    assert len(preview.identity_digest) == 64
    assert services.preview_import(payload(b, a, a)).identity_digest == preview.identity_digest
    services.apply_import(payload(a), operator)
    accepted = services.apply_import(payload(a, b), operator, expected_identity_digest=preview.identity_digest)
    assert (accepted.created, accepted.duplicates, accepted.identity_digest) == (1, 1, preview.identity_digest)


def test_confirm_revalidates_reviewed_member_ids_before_any_write(member, operator):
    from apps.member_finance import models, services

    replacement = historical_user("alternate@example.com")
    data = payload(event("unaffected", email=operator.email), event("id"))
    review = services.preview_import(data)
    member.delete()
    replacement.email = "member@example.com"
    replacement.save(update_fields=["email"])
    current = services.preview_import(data)
    assert (current.created, current.duplicates) == (review.created, review.duplicates)
    assert current.identity_digest != review.identity_digest
    for token in [review.identity_digest, "", "x" * 64]:
        with pytest.raises(services.LedgerError, match="transaction-to-member mapping changed"):
            services.apply_import(data, operator, expected_identity_digest=token)
    assert not models.Receipt.objects.exists()
    services.apply_import(data, operator, expected_identity_digest=current.identity_digest)
    assert models.Receipt.objects.get(transaction_id="id").member_subject_id == replacement.pk


@pytest.mark.parametrize("kind", ["first_payment", "renewal"])
@pytest.mark.parametrize("already_reviewed", [False, True], ids=["before-first-preview", "after-preview"])
def test_old_payment_rejected_after_email_reuse(member, operator, kind, already_reviewed):
    from apps.member_finance import models, services

    data = payload(event("unaffected", email=operator.email), event("old", kind=kind))
    review = services.preview_import(data) if already_reviewed else None
    old_subject = member.pk
    member.delete()
    replacement = User.objects.create_user(email="Member@example.com")
    assert replacement.pk != old_subject

    for check in [services.preview_import, lambda p: services.apply_import(p, operator)]:
        with pytest.raises(services.LedgerError) as exc:
            check(data)
        assert str(exc.value) == OLD_ROW_ERROR
    if review is not None:
        with pytest.raises(services.LedgerError) as exc:
            services.apply_import(data, operator, expected_identity_digest=review.identity_digest)
        assert str(exc.value) == OLD_ROW_ERROR
    assert not models.Receipt.objects.exists()

    paid_at = timezone.now()
    assert paid_at > replacement.created_at
    genuine = payload(event("genuine", kind="first_payment", paid_at=paid_at))
    current = services.preview_import(genuine)
    assert services.apply_import(genuine, operator, expected_identity_digest=current.identity_digest).created == 1
    row = models.Receipt.objects.get()
    assert (row.transaction_id, row.member_subject_id, row.paid_at, row.counts_as_conversion) == (
        "genuine",
        replacement.pk,
        paid_at,
        True,
    )


def test_confirmation_rechecks_database_registration_even_with_same_reviewed_uuid(member, operator):
    from apps.member_finance import models, services

    data = payload(event("unaffected", email=operator.email), event("old"))
    review = services.preview_import(data)
    User.objects.filter(pk=member.pk).update(created_at=T0 + timedelta(microseconds=1))
    with pytest.raises(services.LedgerError) as exc:
        services.apply_import(data, operator, expected_identity_digest=review.identity_digest)
    assert str(exc.value) == OLD_ROW_ERROR
    assert not models.Receipt.objects.exists()


@pytest.mark.parametrize("kind", ["first_payment", "renewal"])
def test_new_payment_at_exact_registration_instant_is_eligible(member, operator, kind):
    from apps.member_finance import models, services

    data = payload(event(kind=kind, paid_at=member.created_at))
    review = services.preview_import(data)
    assert services.apply_import(data, operator, expected_identity_digest=review.identity_digest).created == 1
    assert models.Receipt.objects.get().paid_at == member.created_at


def test_exact_replay_of_existing_charge_predating_registration_is_read_only(operator):
    from apps.member_finance import models, services

    member = User.objects.create_user(email="member@example.com")
    legacy = models.Receipt.objects.create(
        transaction_id="legacy",
        member=member,
        member_subject_id=member.pk,
        kind="renewal",
        amount=10,
        currency="USD",
        paid_at=T0,
    )
    data = payload(event("legacy"))
    review = services.preview_import(data)
    assert (review.created, review.duplicates) == (0, 1)
    assert services.apply_import(data, operator, expected_identity_digest=review.identity_digest) == review
    row = models.Receipt.objects.get()
    assert (row.pk, row.member_subject_id, row.imported_at, row.imported_by_id) == (
        legacy.pk,
        member.pk,
        legacy.imported_at,
        None,
    )
