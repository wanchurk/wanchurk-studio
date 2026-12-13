"""Cash, conversion attribution and accrued (never paid) commission are separate."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.member_finance import services
from apps.platform_ops.models import OperatorEntitlement
from apps.referrals.models import Referral
from tests.test_member_finance import T0, event, historical_user, payload

pytestmark = pytest.mark.django_db


def person(name, **fields):
    return historical_user(f"{name}@example.com", **fields)


def referred(member, promoter, at=T0 - timedelta(days=4)):
    ref = Referral.objects.create(member=member, referrer=promoter)
    Referral.objects.filter(pk=ref.pk).update(created_at=at)
    return ref


def report(currency, received, refunded, net, commission, first, renewals, pending):
    return dict(
        currency=currency,
        received=Decimal(received),
        refunded=Decimal(refunded),
        net=Decimal(net),
        commission=Decimal(commission),
        first_payments=first,
        renewals=renewals,
        pending_rate=pending,
    )


def test_reports_net_first_commission_after_cumulative_refunds_without_mixing_currencies():
    member, promoter, other, cny, other_promoter, actor = [
        person(n) for n in ("member", "p", "other", "cny", "p2", "operator")
    ]
    referred(member, promoter)
    referred(cny, other_promoter)
    services.set_rate(Decimal("50.00"), T0 - timedelta(days=1), actor)
    entries = [
        event("first", kind="first_payment", amount="1"),
        event("renew", amount="8", days=2),
        event("renew-back", kind="refund", original="renew", amount="2", days=3),
        event("organic", kind="first_payment", amount="3", email=other.email),
        event("cny", kind="first_payment", amount="10", currency="CNY", email=cny.email),
    ]
    services.apply_import(payload(*entries), actor)
    assert services.finance_summary(promoter) == [report("USD", "9", "2", "7", ".50", 1, 1, 0)]
    for i, expected in enumerate([".50", ".49", ".49"]):
        services.apply_import(
            payload(event(f"back-{i}", kind="refund", original="first", amount="0.01", days=4)), actor
        )
        assert services.finance_summary(promoter)[0]["commission"] == Decimal(expected)
    assert services.finance_summary(referrer=promoter) == [report("USD", "9", "2.03", "6.97", ".49", 1, 1, 0)]
    assert services.finance_summary(other_promoter) == [report("CNY", "10", "0", "10", "5", 1, 0, 0)]
    assert services.finance_summary() == [
        report("CNY", "10", "0", "10", "5", 1, 0, 0),
        report("USD", "12", "2.03", "9.97", ".49", 2, 1, 0),
    ]
    services.apply_import(payload(event("final", kind="refund", original="first", amount="0.97", days=5)), actor)
    assert services.finance_summary(promoter)[0]["commission"] == Decimal("0.00")


def test_renewal_is_never_a_first_not_even_when_only_a_renewal_was_imported():
    member, promoter = person("member"), person("p")
    referred(member, promoter)
    services.apply_import(payload(event("earliest-known", amount="9", days=1)), None)
    assert services.finance_summary(promoter) == [report("USD", "9", "0", "9", "0", 0, 1, 0)]
    services.apply_import(payload(event("backfilled-true-first", kind="first_payment", currency="CNY")), None)
    assert services.finance_summary(promoter)[0] == report("CNY", "10", "0", "10", "0", 1, 0, 1)


def test_referral_must_precede_payment_and_staff_sponsorship_is_not_a_conversion():
    from apps.member_finance.models import Receipt

    promoter, actor = person("p"), person("operator", is_staff=True)
    late, tie, sponsored, staff, superpromoter, ordinary = [
        person(n) for n in ("late", "tie", "sponsored", "staff", "p2", "ordinary")
    ]
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    OperatorEntitlement.objects.create(user=staff, created_by=actor)
    superpromoter.is_superuser = True
    superpromoter.save(update_fields=["is_superuser"])
    OperatorEntitlement.objects.create(user=sponsored, created_by=actor)
    referred(late, promoter, T0 + timedelta(seconds=1))
    referred(tie, promoter, T0)
    referred(sponsored, promoter)
    referred(staff, promoter)
    referred(ordinary, superpromoter)
    assert not Receipt.objects.exists()
    services.set_rate(100, T0, actor)
    services.apply_import(
        payload(
            *(
                event(f"tx-{i}", email=user.email, kind="first_payment")
                for i, user in enumerate([late, tie, sponsored, staff, ordinary])
            )
        ),
        actor,
    )
    assert services.finance_summary(promoter) == []
    assert services.finance_summary(superpromoter) == [report("USD", "10", "0", "10", "10", 1, 0, 0)]
    assert services.finance_summary() == [report("USD", "50", "0", "50", "10", 3, 0, 0)]
    # A later correction to a referral record cannot create a past commission on replay.
    Referral.objects.filter(member=late).update(created_at=T0 - timedelta(days=20))
    assert services.apply_import(payload(event("tx-0", email=late.email, kind="first_payment")), actor).duplicates == 1
    assert services.finance_summary(promoter) == []


def test_staff_sponsored_promoter_earns_on_actual_unsponsored_payers_only():
    promoter = person("staff-promoter", is_staff=True)
    OperatorEntitlement.objects.create(user=promoter)
    payer = person("member", is_staff=True)  # a paid customer, not sponsored
    referred(payer, promoter)
    services.set_rate(10, T0, promoter)
    services.apply_import(payload(event(kind="first_payment")), promoter)
    assert services.finance_summary(promoter) == [report("USD", "10", "0", "10", "1", 1, 0, 0)]


def test_unset_rate_stays_pending_until_initial_backdate_deliberate_zero_is_accrued():
    from apps.member_finance.models import ReferralRate

    member, promoter, later, actor = [person(n) for n in ("member", "p", "later", "operator")]
    referred(member, promoter)
    referred(later, promoter)
    services.apply_import(payload(event("old", kind="first_payment")), None)
    assert services.finance_summary(promoter) == [report("USD", "10", "0", "10", "0", 1, 0, 1)]
    first_rate = services.set_rate("0.00", T0 - timedelta(days=1), actor)
    assert (first_rate.percent, first_rate.actor, first_rate.effective_at) == (
        Decimal("0"),
        actor,
        T0 - timedelta(days=1),
    )
    assert services.finance_summary(promoter)[0]["pending_rate"] == 0
    with pytest.raises(services.LedgerError):
        services.set_rate(99, T0, actor)
    next_date = T0 + timedelta(days=2)
    services.set_rate(100, next_date, actor)
    services.apply_import(payload(event("new", kind="first_payment", email=later.email, days=2)), actor)
    assert services.finance_summary(promoter) == [report("USD", "20", "0", "20", "10", 2, 0, 0)]
    services.apply_import(payload(event("new-back", kind="refund", email=later.email, original="new", days=3)), actor)
    with pytest.raises(services.LedgerError):
        services.set_rate(5, next_date, actor)
    assert ReferralRate.objects.count() == 2
    assert services.finance_summary(promoter) == [report("USD", "20", "10", "10", "0", 2, 0, 0)]


@pytest.mark.parametrize(
    "bad", [-1, 101, float("nan"), 0.1, True, None, "NaN", "Infinity", "1e2", "12.345", "100.01", Decimal("1E-1000000")]
)
def test_invalid_rate_is_never_rounded_or_written(bad):
    from apps.member_finance.models import ReferralRate

    with pytest.raises(services.LedgerError):
        services.set_rate(bad, T0, person("operator"))
    assert not ReferralRate.objects.exists()


def test_invalid_rate_date_and_actor_rejected_without_touching_history():
    from apps.member_finance.models import ReferralRate

    actor = person("operator")
    for when, who in [
        (T0, None),
        (T0, User(email="unsaved@example.com")),
        (T0.replace(tzinfo=None), actor),
        (timezone.now() + timedelta(days=1), actor),
        ("2025-01-01", actor),
    ]:
        with pytest.raises(services.LedgerError):
            services.set_rate(1, when, who)
    assert not ReferralRate.objects.exists()


def test_posted_attribution_and_rate_history_survive_deletion_and_email_reuse():
    from apps.member_finance.models import Receipt, ReferralRate

    member, promoter, actor = [person(n) for n in ("member", "p", "operator")]
    promo_id, actor_id = promoter.pk, actor.pk
    attribution = referred(member, promoter)
    version = services.set_rate("12.50", T0 - timedelta(days=1), actor)
    data = payload(event("p1", kind="first_payment"), event("r1", kind="refund", original="p1", amount="2", days=2))
    services.apply_import(data, actor)
    before = services.finance_summary(promoter)
    assert before == [report("USD", "10", "2", "8", "1", 1, 0, 0)]
    for user in [member, promoter, actor]:
        user.delete()
    version.refresh_from_db()
    assert (version.actor_id, version.actor_subject_id) == (None, actor_id)
    assert set(Receipt.objects.values_list("referrer_subject_id", "referral_record_id")) == {(promo_id, attribution.pk)}
    replacement = User.objects.create_user(email="p@example.com")
    assert services.finance_summary(replacement) == []
    assert services.finance_summary() == services.finance_summary(promo_id) == before
    for change in [{"percent": 13}, {"effective_at": T0}, {"actor": replacement}, {"actor_subject_id": replacement.pk}]:
        with pytest.raises(IntegrityError), transaction.atomic():
            ReferralRate.objects.filter(pk=version.pk).update(**change)
    with pytest.raises(IntegrityError), transaction.atomic():
        version.delete()
    with pytest.raises(IntegrityError), transaction.atomic():
        Receipt.objects.filter(transaction_id="p1").update(referrer_subject_id=replacement.pk)


def test_closed_member_refund_uses_original_subject_not_registered_replacement():
    from apps.member_finance.models import Receipt

    member, promoter, actor = [person(n) for n in ("member", "p", "operator")]
    referred(member, promoter)
    original_subject = member.pk
    services.set_rate(50, T0, actor)
    services.apply_import(payload(event("original", kind="first_payment")), actor)
    refund = payload(event("refund", email="", kind="refund", amount="4", original="original", days=1))
    open_review = services.preview_import(refund)
    member.delete()
    replacement = User.objects.create_user(email="member@example.com")
    with pytest.raises(services.LedgerError):
        services.apply_import(
            payload(event("wrong", email=replacement.email, kind="refund", amount="1", original="original")), actor
        )
    assert services.preview_import(refund).identity_digest == open_review.identity_digest
    result = services.apply_import(refund, actor, expected_identity_digest=open_review.identity_digest)
    assert (result.created, services.apply_import(refund, actor).duplicates) == (1, 1)
    row = Receipt.objects.get(transaction_id="refund")
    assert (row.member_id, row.member_subject_id, row.referrer_subject_id) == (None, original_subject, promoter.pk)
    assert services.finance_summary(promoter) == [report("USD", "10", "4", "6", "3", 1, 0, 0)]
    for bad in [{"original": "missing"}, {"original": "refund"}, {"currency": "CNY"}, {"amount": "6.01"}, {"days": -1}]:
        with pytest.raises(services.LedgerError, match="Row 2"):
            services.apply_import(
                payload(event("bad", **({"email": "", "kind": "refund", "original": "original", "amount": "1"} | bad))),
                actor,
            )
    for kind in ["first_payment", "renewal"]:
        with pytest.raises(services.LedgerError, match="Row 2"):
            services.apply_import(payload(event("missing-member", kind=kind, email="")), actor)
    assert not Receipt.objects.filter(member=replacement).exists()


def test_refund_without_email_can_reference_later_charge_in_same_verified_file():
    from apps.member_finance.models import Receipt

    payer = person("member")
    data = payload(event("refund", email="", kind="refund", original="sale", amount="2"), event("sale"))
    assert services.apply_import(data, None).created == 2
    assert Receipt.objects.get(transaction_id="refund").member_id == payer.pk
