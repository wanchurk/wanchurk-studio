"""Independent PostgreSQL sessions exercise the actual import locks and constraints."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import close_old_connections, connections

from tests.test_member_finance import event, historical_user, payload

pytestmark = pytest.mark.django_db(transaction=True)


def race(*actions):
    from apps.member_finance.services import LedgerError

    ready = Barrier(len(actions), timeout=10)

    def run(action):
        close_old_connections()
        conn = connections["default"]
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            ready.wait()
            try:
                return pid, action()
            except LedgerError as exc:
                return pid, exc
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        futures = [pool.submit(run, action) for action in actions]
        outcomes = [f.result(timeout=15) for f in futures]
    assert len({pid for pid, _ in outcomes}) == len(actions)
    return [outcome for _, outcome in outcomes]


def test_racing_identical_files_are_idempotent_in_distinct_sessions():
    from apps.member_finance import models, services

    historical_user("member@example.com")
    data = payload(event())
    results = race(lambda: services.apply_import(data, None), lambda: services.apply_import(data, None))
    assert sorted((r.created, r.duplicates) for r in results) == [(0, 1), (1, 0)]
    assert models.Receipt.objects.count() == 1


def test_racing_cross_account_source_conflict_never_commits_losing_batch():
    from apps.member_finance import models, services

    for account in ["a", "b"]:
        historical_user(f"{account}@example.com")

    def write(account):
        email = f"{account}@example.com"
        return services.apply_import(payload(event(account, email=email), event("shared", email=email)), None)

    results = race(lambda: write("a"), lambda: write("b"))
    errors = [r for r in results if isinstance(r, services.LedgerError)]
    assert len(errors) == 1 and "Row 3" in str(errors[0])
    assert models.Receipt.objects.count() == 2
    assert models.Receipt.objects.values("member_id").distinct().count() == 1


def test_competing_firsts_across_currencies_and_concurrent_refund_cap():
    from apps.member_finance import models, services

    historical_user("member@example.com")

    def first(currency):
        return services.apply_import(payload(event(currency, kind="first_payment", currency=currency)), None)

    results = race(lambda: first("CNY"), lambda: first("USD"))
    assert sum(isinstance(r, services.LedgerError) for r in results) == 1
    sale = models.Receipt.objects.get()

    def refund(tx):
        return services.apply_import(
            payload(event(tx, kind="refund", currency=sale.currency, amount="7", original=sale.transaction_id)), None
        )

    results = race(lambda: refund("r1"), lambda: refund("r2"))
    assert sum(isinstance(r, services.LedgerError) for r in results) == 1
    assert sale.refunds.count() == 1


def test_rate_revision_racing_a_payment_uses_one_serial_history():
    from apps.member_finance import services
    from tests.test_member_finance import T0
    from tests.test_member_finance_reporting import person, referred

    payer, promoter, actor = [person(name) for name in ("member", "p", "operator")]
    referred(payer, promoter)
    services.set_rate(10, T0 - timedelta(days=4), actor)
    import_result, rate_result = race(
        lambda: services.apply_import(payload(event(kind="first_payment")), actor),
        lambda: services.set_rate(40, T0 - timedelta(days=1), actor),
    )
    assert import_result.created == 1
    expected = Decimal("1.00") if isinstance(rate_result, services.LedgerError) else Decimal("4.00")
    assert services.finance_summary(promoter)[0]["commission"] == expected
