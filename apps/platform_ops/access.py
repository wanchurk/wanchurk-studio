"""Platform privileges are independent of tenant roles and account sponsorship."""

from django.db.models import Q

from apps.accounts.models import User

from .models import OperatorEntitlement

VIEW_OPERATIONS = "view_operations"
IMPORT_VERIFIED_RECEIPTS = "import_verified_receipts"
MANAGE_REFERRAL_RATE = "manage_referral_rate"
FINANCE_PERMISSIONS = (IMPORT_VERIFIED_RECEIPTS, MANAGE_REFERRAL_RATE)
_PLATFORM_PERMISSIONS = {VIEW_OPERATIONS, *FINANCE_PERMISSIONS}


def _active_staff(user):
    return bool(user and user.is_authenticated and user.is_active and user.is_staff)


def allowed(user, codename):
    """Allow only named platform grants, never an organization/workspace role."""
    code = codename.removeprefix("platform_ops.")
    if code not in _PLATFORM_PERMISSIONS or not _active_staff(user):
        return False
    # Unlike user.has_perm(), do not keep grants cached on an instance across a
    # demotion. A finance grant may be direct or explicitly assigned to a Django group.
    return (
        User.objects.filter(pk=user.pk, is_active=True, is_staff=True)
        .filter(
            Q(is_superuser=True)
            | Q(user_permissions__content_type__app_label="platform_ops", user_permissions__codename=code)
            | Q(groups__permissions__content_type__app_label="platform_ops", groups__permissions__codename=code)
        )
        .exists()
    )


def can_create_operator(user):
    return _active_staff(user) and user.is_superuser


def has_complimentary_access(user):
    # Deliberately no superuser shortcut: oversight is not a billing entitlement.
    return (
        _active_staff(user)
        and OperatorEntitlement.objects.filter(user=user, user__is_active=True, user__is_staff=True).exists()
    )
