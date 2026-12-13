"""One PostgreSQL snapshot for gross cash, refunds and accrued first-payment rewards."""

from uuid import UUID

from django.db import connection

from apps.accounts.models import User
from apps.member_finance.source import LedgerError

# Group the cash and the eligible firsts separately: joining raw refund rows
# would multiply sales, and rounding each refund would systematically drift.
_REPORT = """
WITH scoped AS (
    SELECT * FROM member_finance_receipt /* scope */
), cash AS (
    SELECT currency,
           COALESCE(SUM(amount) FILTER (WHERE kind <> 'refund'), 0.00) AS received,
           COALESCE(SUM(amount) FILTER (WHERE kind = 'refund'), 0.00) AS refunded,
           COUNT(*) FILTER (WHERE counts_as_conversion) AS first_payments,
           COUNT(*) FILTER (WHERE kind = 'renewal') AS renewals
    FROM scoped GROUP BY currency
), accrual AS (
    SELECT first.currency,
           COUNT(*) AS referred_firsts,
           SUM(ROUND((first.amount - COALESCE(refunds.amount, 0.00)) * version.percent / 100, 2)) AS commission,
           COUNT(*) FILTER (WHERE version.percent IS NULL) AS pending_rate
    FROM scoped AS first
    LEFT JOIN LATERAL (
        SELECT SUM(r.amount) AS amount FROM member_finance_receipt AS r
        WHERE r.original_transaction_id = first.transaction_id
    ) AS refunds ON TRUE
    LEFT JOIN LATERAL (
        SELECT rate.percent FROM member_finance_referralrate AS rate
        WHERE rate.effective_at <= first.paid_at ORDER BY rate.effective_at DESC LIMIT 1
    ) AS version ON TRUE
    WHERE first.counts_as_conversion AND first.referrer_subject_id IS NOT NULL
    GROUP BY first.currency
)
SELECT cash.currency, cash.received, cash.refunded, cash.received - cash.refunded AS net,
       COALESCE(accrual.commission, 0.00) AS commission, cash.first_payments, cash.renewals,
       COALESCE(accrual.pending_rate, 0) AS pending_rate /* optional detail */
FROM cash LEFT JOIN accrual USING (currency) ORDER BY cash.currency
"""


def finance_summary(referrer: User | UUID | None = None, *, include_referred_firsts: bool = False) -> list[dict]:
    params = []
    clause = ""
    if referrer is not None:
        key = referrer.pk if isinstance(referrer, User) else referrer
        if not isinstance(key, UUID):
            raise LedgerError("A promoter must be identified by an account UUID.")
        clause = "WHERE referrer_subject_id = %s"
        params.append(key)
    with connection.cursor() as cursor:
        # The number of eligible referred firsts and the subset with no rate must
        # be from the same snapshot. Preserve the public summary's original keys.
        detail = ", COALESCE(accrual.referred_firsts, 0) AS referred_firsts" if include_referred_firsts else ""
        cursor.execute(_REPORT.replace("/* scope */", clause).replace("/* optional detail */", detail), params)
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
