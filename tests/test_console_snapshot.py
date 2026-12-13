"""The finance total and its 'rate pending' denominator must come from one database snapshot."""

from datetime import timedelta

import pytest

from apps.member_finance import services
from apps.member_portal.views import _financial_totals
from apps.referrals.models import Referral
from tests.test_member_finance import T0, event, historical_user, payload


@pytest.mark.django_db
def test_financial_totals_read_one_snapshot_including_referred_firsts(django_assert_num_queries):
    promoter, buyer, direct = [
        historical_user(f"{key}@example.com") for key in ("report-promoter", "report-buyer", "report-direct")
    ]
    referred = Referral.objects.create(member=buyer, referrer=promoter)
    Referral.objects.filter(pk=referred.pk).update(created_at=T0 - timedelta(days=1))
    services.apply_import(
        payload(
            event("booked", kind="first_payment", email=buyer.email),
            event("organic", kind="first_payment", email=direct.email),
        ),
        None,
    )
    with django_assert_num_queries(1):
        (row,) = _financial_totals()
    assert (row["referred_firsts"], row["first_payments"], row["pending_rate"], row["commission"]) == (1, 2, 1, 0)
    with django_assert_num_queries(1):
        (scoped,) = _financial_totals(promoter.pk)
    assert scoped["referred_firsts"] == scoped["first_payments"] == scoped["pending_rate"] == 1
    assert "referred_firsts" not in services.finance_summary()[0]


@pytest.mark.django_db
def test_console_explains_eligible_first_count_separately_from_money(client, user):
    user.is_superuser = user.is_staff = True
    user.save(update_fields=["is_superuser", "is_staff"])
    client.force_login(user)
    client.cookies["ui_lang"] = "zh"
    page = client.get("/operations/finance/")
    assert page.status_code == 200
    assert "享有赠送权益的会员即使实际付款，也只计入收款金额，不计入首付人数。" in page.content.decode()
