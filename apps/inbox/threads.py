"""Commit one Threads batch only against the connection it was read from."""

from django.db import transaction
from django.utils import timezone

from apps.social_accounts.models import SocialAccount

from .models import InboxMessage


@transaction.atomic
def store(engine, account, messages, *, history=False):
    from apps.composer.models import PlatformPost

    current = SocialAccount.objects.select_for_update().get(pk=account.pk)
    if (
        current.connection_status != "connected"
        or current.platform != "threads"
        or current.account_platform_id != account.account_platform_id
        or current.workspace_id != account.workspace_id
        or current.oauth_access_token != account.oauth_access_token
    ):
        raise ValueError("Threads connection changed during sync")
    if not history and (
        account.inbox_initial_backfill_cursor != current.inbox_initial_backfill_cursor
        or current.inbox_last_polled_at != account.inbox_last_polled_at
    ):
        return
    related = dict(
        PlatformPost.objects.filter(
            social_account=current,
            post__workspace_id=current.workspace_id,
            status="published",
            platform_post_id__in={m.extra["post_id"] for m in messages},
        ).values_list("platform_post_id", "pk")
    )
    scoped = InboxMessage.objects.filter(workspace_id=current.workspace_id, social_account=current)
    existing = {
        key: (ws, extra)
        for key, ws, extra in InboxMessage.objects.filter(
            social_account=current, platform_message_id__in=[m.platform_message_id for m in messages]
        ).values_list("platform_message_id", "workspace_id", "extra")
    }
    answered = getattr(messages, "answered", set())
    for msg in messages:
        root = msg.extra["post_id"]
        prior = existing.get(msg.platform_message_id)
        if prior and (
            prior[0] != current.workspace_id
            or any(prior[1].get(k) != msg.extra[k] for k in ("post_id", "parent_id", "threads_owner"))
        ):
            raise ValueError("Inconsistent Threads identity")
        engine._upsert_message(
            current,
            msg,
            notify=not history
            and msg.timestamp >= current.connected_at
            and (root, msg.platform_message_id) not in answered,
            related_post_id=related.get(root),
        )
    # A reverse-chronological page may deliver a child before its parent.
    for root, key in answered:
        original = scoped.select_for_update().filter(platform_message_id=key, extra__post_id=root).first()
        if original and not original.extra.get("threads_answered"):
            original.extra = {**original.extra, "threads_answered": True}
            if original.status == InboxMessage.Status.UNREAD:
                original.status = InboxMessage.Status.OPEN
            original.save(update_fields=["extra", "status"])
    for msg in messages:
        root = msg.extra["post_id"]
        parent = msg.extra["parent_id"]
        thread = scoped.filter(extra__post_id=root)
        key = msg.platform_message_id
        pk = thread.values_list("pk", flat=True).get(platform_message_id=key)
        thread.filter(extra__parent_id=key, parent_message__isnull=True).update(parent_message_id=pk)
        if parent != root:
            parent_pk = thread.filter(platform_message_id=parent).values_list("pk", flat=True).first()
            if parent_pk:
                thread.filter(pk=pk, parent_message__isnull=True).update(parent_message_id=parent_pk)
    if not history:
        current.inbox_last_polled_at = timezone.now()
        current.inbox_initial_backfill_cursor = messages.next_page_token
        if not messages.next_page_token:
            current.inbox_last_deep_sweep_at = current.inbox_last_polled_at
        current.save(
            update_fields=["inbox_last_polled_at", "inbox_initial_backfill_cursor", "inbox_last_deep_sweep_at"]
        )
