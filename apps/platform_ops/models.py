from django.conf import settings
from django.db import models


class OperatorEntitlement(models.Model):
    """Account-specific site sponsorship. A membership or staff flag is not a grant."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE, related_name="operator_entitlement"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="issued_operator_entitlements"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        permissions = (
            ("view_operations", "View member operations"),
            ("import_verified_receipts", "Import verified receipts"),
            ("manage_referral_rate", "Change the referral rate"),
        )
