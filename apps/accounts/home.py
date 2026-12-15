"""Read-only, identity-scoped summaries for the member landing page."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from allauth.account.models import EmailAddress
from django.conf import settings
from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.calendar.delivery_history import history_filter, history_period
from apps.composer.models import PlatformPost
from apps.members.models import has_org_permission
from apps.social_accounts.models import SocialAccount


def _select_workspace(request):
    # RBAC already checked the remembered membership. Never trust a UUID supplied
    # in the query string, and do not change the user's preference on a home GET.
    membership = request.workspace_membership
    if membership is None:
        membership = (
            request.user.workspace_memberships.filter(workspace__is_archived=False)
            .select_related("workspace__organization", "custom_role")
            .order_by("workspace__name", "pk")
            .first()
        )
    if membership is None:
        return None
    request.workspace_membership = membership
    request.workspace = membership.workspace
    if not request.org_membership or request.org_membership.organization_id != request.workspace.organization_id:
        request.org_membership = request.user.org_memberships.filter(
            organization=request.workspace.organization
        ).first()
    request.org = request.workspace.organization if request.org_membership else None
    return membership


def _billing_summary(request):
    # Billing is optional. Read existing rows only: no get_or_create, Stripe calls,
    # or changes to the credit ledger merely because someone opened the home page.
    if not (
        getattr(settings, "BILLING_ENABLED", False)
        and request.org
        and has_org_permission(request.org_membership, "manage_billing")
    ):
        return None
    subscription = getattr(request.org, "billing_subscription", None)
    account = getattr(request.org, "credit_account", None)
    return {
        "plan": subscription.plan if subscription and subscription.is_active else None,
        "available": account.available if account else 0,
    }


def home_context(request):
    user = request.user
    membership = _select_workspace(request)
    ctx = {
        "email_verified": EmailAddress.objects.filter(user=user, email__iexact=user.email, verified=True).exists(),
        "display_tz": "UTC",
    }
    if not membership:
        return ctx

    workspace = membership.workspace
    try:
        zone = ZoneInfo(workspace.effective_timezone or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo("UTC")
    channels = SocialAccount.objects.for_workspace(workspace.pk)
    if membership.effective_permissions.get("manage_social_accounts"):
        ctx["expired_count"] = SocialAccount.expired_connections(workspace.pk).count()
    deliveries = PlatformPost.objects.filter(post__workspace=workspace, social_account__workspace=workspace)
    period = history_period(request)
    history = history_filter(period, zone)
    status = PlatformPost.Status
    # A single post can have a different state on each connected account.
    counts = deliveries.aggregate(
        draft=Count("pk", filter=Q(status=status.DRAFT)),
        scheduled=Count("pk", filter=Q(status=status.SCHEDULED)),
        published=Count("pk", filter=Q(status=status.PUBLISHED) & history),
        failed=Count("pk", filter=Q(status=status.FAILED) & history),
    )
    upcoming = (
        deliveries.filter(status=status.SCHEDULED)
        .annotate(effective_at=Coalesce("scheduled_at", "post__scheduled_at"))
        .filter(effective_at__gte=timezone.now())
        .select_related("social_account")
        .only("pk", "social_account__account_name", "social_account__platform")
        .order_by("effective_at", "pk")[:3]
    )
    return {
        **ctx,
        "display_tz": zone.key,
        "home_role": membership.get_workspace_role_display(),
        "home_custom_role": membership.custom_role,
        "connected": channels.filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED).count(),
        "counts": counts,
        "history_period": period,
        "upcoming": upcoming,
        "home_billing": _billing_summary(request),
    }
