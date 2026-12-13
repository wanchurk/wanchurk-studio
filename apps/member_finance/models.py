"""Offline financial records. A receipt is a source event, not a payment request."""

from django.conf import settings
from django.db import models


class Receipt(models.Model):
    class Kind(models.TextChoices):
        FIRST_PAYMENT = "first_payment", "First payment"
        RENEWAL = "renewal", "Renewal"
        REFUND = "refund", "Refund"

    class Currency(models.TextChoices):
        USD = "USD"
        CNY = "CNY"

    transaction_id = models.CharField(max_length=128, unique=True)
    # Live account pointers may only be detached. Stable, non-identifying UUIDs
    # protect history from both account closure and reuse of the same email.
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="verified_receipts"
    )
    member_subject_id = models.UUIDField(editable=False)
    kind = models.CharField(max_length=13, choices=Kind.choices)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, choices=Currency.choices)
    paid_at = models.DateTimeField()
    imported_at = models.DateTimeField(auto_now_add=True)
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    imported_by_subject_id = models.UUIDField(null=True, editable=False)
    original_transaction = models.ForeignKey(
        "self", to_field="transaction_id", null=True, blank=True, on_delete=models.PROTECT, related_name="refunds"
    )
    counts_as_conversion = models.BooleanField(default=False, editable=False)
    referrer_subject_id = models.UUIDField(null=True, db_index=True, editable=False)
    referral_record_id = models.UUIDField(null=True, editable=False)
    referred_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["member_subject_id"], condition=models.Q(kind="first_payment"), name="finance_one_first"
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="finance_positive_amount"),
            models.CheckConstraint(condition=models.Q(currency__in=["USD", "CNY"]), name="finance_known_currency"),
            models.CheckConstraint(
                condition=models.Q(counts_as_conversion=False) | models.Q(kind="first_payment"),
                name="finance_conversion_first",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    referrer_subject_id__isnull=True, referral_record_id__isnull=True, referred_at__isnull=True
                )
                | (
                    models.Q(
                        referrer_subject_id__isnull=False,
                        referral_record_id__isnull=False,
                        referred_at__isnull=False,
                        referred_at__lt=models.F("paid_at"),
                    )
                    & ~models.Q(referrer_subject_id=models.F("member_subject_id"))
                ),
                name="finance_prior_attribution",
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=["first_payment", "renewal"], original_transaction__isnull=True)
                | (
                    models.Q(kind="refund", original_transaction__isnull=False)
                    & ~models.Q(transaction_id=models.F("original_transaction_id"))
                ),
                name="finance_refund_has_original",
            ),
        ]
        indexes = [models.Index(fields=["member_subject_id", "kind", "paid_at"], name="finance_member_history")]


class ReferralRate(models.Model):
    percent = models.DecimalField(max_digits=5, decimal_places=2)
    effective_at = models.DateTimeField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    actor_subject_id = models.UUIDField(editable=False)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["effective_at"], name="finance_rate_instant"),
            models.CheckConstraint(condition=models.Q(percent__gte=0, percent__lte=100), name="finance_rate_range"),
        ]
