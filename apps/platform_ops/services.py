from allauth.account.models import EmailAddress
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import transaction

from apps.accounts.models import User

from .access import FINANCE_PERMISSIONS, VIEW_OPERATIONS, can_create_operator
from .models import OperatorEntitlement


class EmailInUseError(Exception):
    pass


def email_in_use(email):
    return (
        User.objects.filter(email__iexact=email).exists() or EmailAddress.objects.filter(email__iexact=email).exists()
    )


@transaction.atomic
def issue_operator(*, creator, form):
    # Serialize issuance with revocation of the creator's staff/superuser flags.
    creator = User.objects.select_for_update().filter(pk=creator.pk).first()
    if not can_create_operator(creator):
        raise PermissionDenied
    if email_in_use(form.cleaned_data["email"]):
        raise EmailInUseError

    user = form.save(commit=False)  # Django's creation form has already hashed the password.
    user.is_active, user.is_staff, user.is_superuser = True, True, False
    # Never get_or_create/update an existing identity. Both public allauth signup and this
    # form lowercase the email before INSERT, so the User.email UNIQUE index arbitrates a race.
    # Its post_save also provisions the private org + workspace in this same transaction.
    user.save(force_insert=True)
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=False)
    OperatorEntitlement.objects.create(user=user, created_by=creator)
    granted = [VIEW_OPERATIONS, *(code for code in FINANCE_PERMISSIONS if form.cleaned_data[code])]
    user.user_permissions.add(
        *(Permission.objects.get_by_natural_key(code, "platform_ops", "operatorentitlement") for code in granted)
    )
    if form.cleaned_data["view_site_users"]:
        user.user_permissions.add(Permission.objects.get_by_natural_key("view_user", "accounts", "user"))
        granted.append("accounts.view_user")
    LogEntry.objects.log_actions(
        user_id=creator.pk,
        queryset=[user],
        action_flag=ADDITION,
        change_message=f"Created complimentary administrator; permissions: {', '.join(granted)}.",
    )
    return user
