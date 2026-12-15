"""Optimistic precondition shared by the visible checkbox and the locked write."""

from django.utils.crypto import salted_hmac


def bulk_publishable(pp):
    """States a reviewed Publish action may queue (or pull forward)."""
    return (
        pp.is_bulk_selectable
        and not getattr(pp, "requires_platform_check", False)
        and (pp.status == "scheduled" or pp.can_transition_to("scheduled"))
        and not pp.social_account.needs_reconnect
        and pp.social_account.workspace_id == pp.post.workspace_id
    )


def selection_version(pp):
    account = pp.social_account
    # Some worker transitions use queryset.update() without bumping updated_at.
    # Bind the actual state, destination and schedule as well as the edit clocks.
    state = (
        pp.id,
        pp.status,
        pp.scheduled_at,
        pp.updated_at,
        pp.post.updated_at,
        pp.post.scheduled_at,
        account.id,
        account.platform,
        account.account_name,
        account.account_handle,
        account.account_platform_id,
        account.connection_status,
    )
    return salted_hmac("calendar.bulk-review", repr(state)).hexdigest()
