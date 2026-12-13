import uuid

from django.conf import settings
from django.db import models


class ReferralCode(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="referral_code")
    code = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)


class Referral(models.Model):
    """Keep the attribution ID for financial history, not deleted users' identities.

    A deleted referrer's code disappears. Neither side of an existing attribution
    is ever reassigned (in particular, not by matching a re-registered email).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    referrer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="referrals_made"
    )
    # Not a foreign key: closing an account must not erase the original accounting subject.
    referrer_subject_id = models.UUIDField(null=True, db_index=True, editable=False)
    referrer_closed_at = models.DateTimeField(null=True, editable=False)
    # Legacy orphans were already detached at upgrade. This upper bound can rule
    # out new earnings; it cannot establish that an earlier payment earned any.
    referrer_closure_observed_at = models.DateTimeField(null=True, editable=False)
    member = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="referral"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self._state.adding and self.referrer_subject_id is None:
            self.referrer_subject_id = self.referrer_id
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~models.Q(referrer=models.F("member")), name="referrals_no_self_referral"),
        ]
