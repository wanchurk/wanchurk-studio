"""Pinned channel identity, authorization checks, and a commit-before-send fence."""

import hashlib

from django.db import transaction

from apps.composer.models import PlatformPost
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from providers.telegram import (
    INVALID,
    REJECTED,
    UNCERTAIN,
    UNVERIFIED,
    Bot,
    ChannelError,
    RefusedError,
    UnavailableError,
    check_result,
    media_kind,
    message_text,
)

from .models import SocialAccount, TelegramDispatch, TelegramGrant
from .telegram import bot_id, enabled, invalidate, lock_authority


def key_for(pp):
    return hashlib.sha256(f"{pp.post_id}:{pp.social_account.account_platform_id}".encode()).hexdigest()


def validate_content(pp, assets):
    account = pp.social_account
    if not enabled() or account.connection_status != "connected" or account.workspace_id != pp.post.workspace_id:
        raise ChannelError(UNVERIFIED)
    if TelegramDispatch.objects.filter(pk=key_for(pp)).exists():
        raise ChannelError(UNCERTAIN)
    from apps.composer.editor_sheet import matches_intent, usable

    if len(assets) > 1 or not matches_intent(pp.post, assets):
        raise ChannelError(INVALID)
    for item in assets:
        if (
            not item.file
            or (item.workspace_id and item.workspace_id != account.workspace_id)
            or (not item.workspace_id and item.organization_id != account.workspace.organization_id)
            or (item.organization_id and item.organization_id != account.workspace.organization_id)
        ):
            raise ChannelError(INVALID)
        media_kind(item.filename, item.media_type, item.file_size)
    if not usable(assets):
        raise ChannelError(INVALID)
    message_text(pp.effective_caption, (pp.platform_extra or {}).get("link_url"), bool(assets))


def live_grant(pp):
    if not enabled():
        raise ChannelError(UNVERIFIED)
    # Keep the same organization-before-grant lock order as binding and disconnect.
    if (
        not Organization.objects.select_for_update()
        .filter(pk=pp.social_account.workspace.organization_id, deletion_requested_at=None, deleted_at=None)
        .exists()
    ):
        raise ChannelError(UNVERIFIED)
    grant = (
        TelegramGrant.objects.select_for_update()
        .filter(account_id=pp.social_account_id, active=True, bot_id=bot_id())
        .first()
    )
    if not grant:
        raise ChannelError(UNVERIFIED)
    account = (
        SocialAccount.objects.select_for_update()
        .filter(
            pk=pp.social_account_id,
            platform="telegram",
            account_platform_id=str(grant.channel_id),
            workspace_id=grant.workspace_id,
            connection_status="connected",
        )
        .first()
    )
    if (
        not account
        or pp.social_account.account_platform_id != str(grant.channel_id)
        or pp.post.workspace_id != grant.workspace_id
        or account.workspace.organization_id != grant.organization_id
        or account.workspace.is_archived
        or account.workspace.organization.deleted_at
        or account.workspace.organization.is_deletion_pending
    ):
        raise ChannelError(UNVERIFIED)
    member = WorkspaceMembership.objects.filter(
        user_id=grant.approved_by_id, workspace_id=grant.workspace_id, user__is_active=True
    ).first()
    if (
        not member
        or not member.effective_permissions.get("manage_social_accounts")
        or not OrgMembership.objects.filter(
            user_id=grant.approved_by_id, organization_id=grant.organization_id
        ).exists()
    ):
        raise ChannelError(UNVERIFIED)
    if (
        not PlatformPost.objects.select_for_update()
        .filter(
            pk=pp.pk,
            post_id=pp.post_id,
            post__workspace_id=grant.workspace_id,
            social_account=account,
            status="publishing",
        )
        .exists()
    ):
        raise ChannelError(UNVERIFIED)
    return grant


def dispatch(pp, method, params, files, should_stop):
    key = key_for(pp)
    # This must commit independently before any bytes leave the process. A
    # termination in the gap is also uncertain; do not guess that it failed.
    with transaction.atomic(durable=True):
        grant = live_grant(pp)
        _, new = TelegramDispatch.objects.get_or_create(key=key)
        if not new:
            raise ChannelError(UNCERTAIN)
    with transaction.atomic():
        current = live_grant(pp)
        if current.granted_at != grant.granted_at or (should_stop and should_stop()):
            TelegramDispatch.objects.filter(pk=key).delete()
            outcome = UNVERIFIED
        else:
            outcome = deliver(current, key, method, params, files)
    if isinstance(outcome, str):
        raise ChannelError(outcome)
    return outcome


def lock_permission(grant):
    """Re-read after the remote probe and serialize local revocation through the write."""
    if not enabled() or grant.bot_id != bot_id() or not grant.approved_by_id:
        return False
    return lock_authority(grant.organization_id, grant.workspace_id, grant.approved_by_id)


def deliver(grant, key, method, params, files):
    bot = Bot()
    try:
        bot.verify(grant.channel_id, grant.actor_id, grant.bot_id)
    except (RefusedError, UnavailableError) as exc:
        if isinstance(exc, RefusedError):
            invalidate(grant)
        TelegramDispatch.objects.filter(pk=key).delete()
        return UNVERIFIED
    if not lock_permission(grant):
        TelegramDispatch.objects.filter(pk=key).delete()
        return UNVERIFIED
    try:
        result = bot.call(method, {"chat_id": grant.channel_id, **params}, files=files)
        receipt = check_result(grant.channel_id, method, result)
    except RefusedError:
        TelegramDispatch.objects.filter(pk=key).delete()
        return REJECTED
    except Exception:
        return UNCERTAIN
    TelegramDispatch.objects.filter(pk=key).update(message_id=int(receipt.platform_post_id))
    return receipt
