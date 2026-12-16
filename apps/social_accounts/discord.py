"""Session-bound channel authorization. Never persist OAuth bearer credentials."""

import base64
import hashlib
import re
import secrets
import uuid
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET

from apps.accounts.models import User
from apps.analytics.signals import suppress_analytics_backfills
from apps.members.models import CustomRole, OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.ui_zh.language import is_chinese
from apps.workspaces.models import Workspace
from providers import discord as api
from providers.types import AccountProfile

from .discord_privacy import CALLBACK
from .error_messages import RECONNECT_MESSAGE
from .models import DiscordCooldown, DiscordDelivery, DiscordFlow, DiscordGrant, PlatformVisibility, SocialAccount


def enabled():
    origin = settings.APP_URL.rstrip("/")
    return bool(
        settings.STUDIO_DISCORD_ENABLED
        and not settings.DEBUG
        and not settings.SENTRY_DSN
        and settings.SESSION_ENGINE == "django.contrib.sessions.backends.db"
        and settings.ENCRYPTION_KEY_SALT
        and re.fullmatch(r"[1-9][0-9]{16,19}", settings.STUDIO_DISCORD_CLIENT_ID)
        and re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?", origin)
        and urlsplit(origin).hostname
    )


def available():
    return enabled() and not PlatformVisibility.objects.filter(platform="discord", is_visible=False).exists()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def access(workspace_id, org_id, actor_id, *permissions):
    """Refresh and serialize all role decisions. Called inside atomic blocks only."""
    org = (
        Organization.objects.select_for_update().filter(pk=org_id, deleted_at=None, deletion_requested_at=None).first()
    )
    ws = (
        Workspace.objects.select_for_update().filter(pk=workspace_id, organization_id=org_id, is_archived=False).first()
    )
    if not (
        ws
        and org
        and actor_id
        and User.objects.select_for_update().filter(pk=actor_id, is_active=True, tos_accepted_at__isnull=False).exists()
        and OrgMembership.objects.select_for_update().filter(user_id=actor_id, organization=org).exists()
    ):
        raise PermissionDenied
    member = WorkspaceMembership.objects.select_for_update().filter(user_id=actor_id, workspace=ws).first()
    if not member:
        raise PermissionDenied
    if member.custom_role_id:
        role = CustomRole.objects.select_for_update().filter(pk=member.custom_role_id, organization=org).first()
        if not role:
            raise PermissionDenied
        member.custom_role = role
    if not all(member.effective_permissions.get(key) is True for key in permissions):
        raise PermissionDenied
    ws.organization = org
    return ws


def protected(response):
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@transaction.atomic
def begin(request, workspace_id, account=None):
    if not available() or not request.is_secure() or not request.session.session_key:
        raise Http404
    ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "manage_social_accounts")
    if global_until():
        messages.error(
            request,
            "Discord 暂时限流，请稍后再连接。"
            if is_chinese(request)
            else "Discord is rate limited. Try connecting later.",
        )
        return protected(redirect("social_accounts:list", workspace_id=ws.pk))
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    callback = settings.APP_URL.rstrip("/") + CALLBACK
    cid = settings.STUDIO_DISCORD_CLIENT_ID
    generation = None
    if account is not None:
        grant = (
            DiscordGrant.objects.select_for_update()
            .filter(
                account=account,
                workspace_id=ws.pk,
                organization_id=ws.organization_id,
                account__workspace=ws,
                account__platform="discord",
            )
            .first()
        )
        if not grant:
            raise Http404
        generation = grant.generation
    DiscordFlow.objects.filter(expires_at__lt=timezone.now()).delete()
    DiscordFlow.objects.create(
        state_hash=digest(state),
        session_hash=digest(request.session.session_key),
        verifier=verifier,
        actor=request.user,
        workspace=ws,
        organization_id=ws.organization_id,
        client_id=cid,
        callback=callback,
        reconnect_id=account.pk if account else None,
        generation=generation,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return protected(
        redirect(
            "https://discord.com/oauth2/authorize?"
            + urlencode(
                dict(
                    client_id=cid,
                    redirect_uri=callback,
                    response_type="code",
                    scope="webhook.incoming",
                    state=state,
                    code_challenge_method="S256",
                    code_challenge=challenge,
                )
            )
        )
    )


@sensitive_variables()
def current_login(request, flow):
    """Do not rely on request.user cached before the two Discord requests."""
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
    from django.contrib.sessions.models import Session
    from django.utils.crypto import constant_time_compare

    row = (
        Session.objects.select_for_update()
        .filter(session_key=request.session.session_key, expire_date__gt=timezone.now())
        .first()
    )
    data = row.get_decoded() if row else {}
    actor = User.objects.filter(pk=flow.actor_id, is_active=True).first()
    if not (
        actor
        and data.get(SESSION_KEY) == str(actor.pk)
        and data.get(BACKEND_SESSION_KEY) in settings.AUTHENTICATION_BACKENDS
        and constant_time_compare(data.get(HASH_SESSION_KEY, ""), actor.get_session_auth_hash())
    ):
        # Sliding expiration must not re-save the request's stale login at response time.
        from django.contrib.sessions.backends.db import SessionStore

        request.session = SessionStore()
        return False
    return True


def same_session(request, flow):
    return bool(
        request.session.session_key
        and request.user.is_authenticated
        and request.user.pk == flow.actor_id
        and secrets.compare_digest(flow.session_hash, digest(request.session.session_key))
        and request.is_secure()
        and flow.callback == settings.APP_URL.rstrip("/") + CALLBACK == request.build_absolute_uri(CALLBACK)
        and flow.client_id == settings.STUDIO_DISCORD_CLIENT_ID
        and flow.expires_at > timezone.now()
    )


@transaction.atomic(durable=True)
def consume(request, state):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", state):
        raise PermissionDenied
    flow = DiscordFlow.objects.select_for_update().filter(pk=digest(state), consumed=False).first()
    if not flow or not same_session(request, flow) or not flow.verifier:
        raise PermissionDenied
    DiscordFlow.objects.filter(pk=flow.pk).update(consumed=True, verifier=None)
    return flow


def locked_scope(request, flow):
    ws = access(flow.workspace_id, flow.organization_id, request.user.pk, "manage_social_accounts")
    if (
        not available()
        or not same_session(request, flow)
        or not current_login(request, flow)
        or not DiscordFlow.objects.select_for_update().filter(pk=flow.pk, consumed=True).exists()
    ):
        raise PermissionDenied
    if (
        flow.reconnect_id
        and not DiscordGrant.objects.select_for_update()
        .filter(
            account_id=flow.reconnect_id,
            account__platform="discord",
            account__workspace=ws,
            workspace_id=ws.pk,
            organization_id=ws.organization_id,
            generation=flow.generation,
        )
        .exists()
    ):
        raise PermissionDenied
    return ws


def close_pending(account, status):
    DiscordDelivery.objects.filter(account=account, status="scheduled").update(
        status=status, completed_at=timezone.now(), attachment=b"", size=0
    )


@transaction.atomic
@sensitive_variables()
def bind(request, flow, guild, target):
    from .views import _create_or_update_account

    ws = locked_scope(request, flow)
    channel, hook, token = target
    existing = (
        SocialAccount.objects.select_for_update()
        .filter(workspace=ws, platform="discord", account_platform_id=channel)
        .first()
    )
    if flow.reconnect_id:
        if (
            not existing
            or existing.pk != flow.reconnect_id
            or not DiscordGrant.objects.filter(account=existing, guild_id=guild, channel_id=channel).exists()
        ):
            raise PermissionDenied
    elif existing:
        raise PermissionDenied
    # OAuth grants only the verified IDs, not directory access or channel names.
    profile = AccountProfile(platform_id=channel, name=f"Discord · {guild} / #{channel}")
    with suppress_analytics_backfills():
        account = _create_or_update_account(workspace_id=ws.pk, platform="discord", profile=profile, access_token="")
    if existing:
        close_pending(account, "reconnected")
    DiscordGrant.objects.update_or_create(
        account=account,
        defaults=dict(
            workspace_id=ws.pk,
            organization_id=ws.organization_id,
            client_id=flow.client_id,
            guild_id=guild,
            channel_id=channel,
            hook_id=hook,
            hook_token=token,
            generation=uuid.uuid4(),
            connected_by=request.user,
            retry_at=None,
        ),
    )
    DiscordFlow.objects.filter(pk=flow.pk).delete()
    return ws


@require_GET
@sensitive_variables()
def callback(request):
    if not available():
        raise Http404
    try:
        query = request.__dict__.pop("_discord_query", None)
        if not query or any(len(v) != 1 for _, v in query.lists()):
            raise PermissionDenied
        flow = consume(request, query.get("state", ""))
        code, guild = query.get("code", ""), query.get("guild_id", "")
        if (
            "error" in query
            or query.get("iss") != "https://discord.com"
            or not api.snowflake(guild)
            or not re.fullmatch(r"[A-Za-z0-9._~-]{1,512}", code)
        ):
            raise PermissionDenied
        with transaction.atomic():
            locked_scope(request, flow)
        try:
            target = api.exchange(flow, code, guild)
        except api.LimitedError as limit:
            if limit.global_limit and not limit.deferred:
                pause_global(flow.client_id, limit.seconds)
            raise
        ws = bind(request, flow, guild, target)
    except Exception:
        messages.error(
            request,
            "Discord 连接未完成。请检查频道权限、账号名额和登录状态，再从原工作区连接。"
            if is_chinese(request)
            else "Discord was not connected. Check channel permissions, account capacity and sign-in, then start again in the original workspace.",
        )
        return protected(redirect("dashboard"))
    messages.success(request, "Discord 频道已连接。" if is_chinese(request) else "Discord channel connected.")
    return protected(redirect("social_accounts:list", workspace_id=ws.pk))


@transaction.atomic
def disconnect_channel(request, account):
    from .views import _disconnect_account

    ws = access(account.workspace_id, request.workspace.organization_id, request.user.pk, "manage_social_accounts")
    account = SocialAccount.objects.select_for_update().get(pk=account.pk, workspace=ws, platform="discord")
    if account.connection_status == "disconnected":
        return redirect("social_accounts:list", workspace_id=ws.pk)
    grant = DiscordGrant.objects.select_for_update().get(
        account=account, workspace_id=ws.pk, organization_id=ws.organization_id
    )
    grant.generation = uuid.uuid4()
    grant.hook_token = ""
    grant.save(update_fields=["generation", "hook_token"])
    close_pending(account, "cancelled")
    DiscordFlow.objects.filter(workspace=ws, reconnect_id=account.pk).delete()
    return _disconnect_account(request, account, ws.pk)


def deactivate(grant):
    # Ignore an obsolete health check for a webhook replaced during the GET.
    with transaction.atomic():
        account = SocialAccount.objects.select_for_update().filter(pk=grant.account_id, platform="discord").first()
        if (
            not account
            or not DiscordGrant.objects.select_for_update()
            .filter(account=account, generation=grant.generation)
            .exists()
        ):
            return
        account.connection_status = "error"
        account.last_error = RECONNECT_MESSAGE
        account.save(update_fields=["connection_status", "last_error", "updated_at"])
        close_pending(account, "revoked")


def verify_grant(grant):
    api.verify(grant.client_id, grant.guild_id, grant.channel_id, grant.hook_id, grant.hook_token)


def global_until():
    return (
        DiscordCooldown.objects.filter(client_id=settings.STUDIO_DISCORD_CLIENT_ID, retry_at__gt=timezone.now())
        .values_list("retry_at", flat=True)
        .first()
    )


@transaction.atomic
def pause_global(client_id, seconds):
    until = timezone.now() + timedelta(seconds=min(seconds, 31536000))
    row, _ = DiscordCooldown.objects.select_for_update().get_or_create(
        client_id=client_id, defaults={"retry_at": until}
    )
    if row.retry_at < until:
        row.retry_at = until
        row.save(update_fields=["retry_at"])
    return row.retry_at


def pause(grant, limit):
    from django.db.models import Q

    if limit.deferred:
        return global_until() or timezone.now()
    if limit.global_limit:
        return pause_global(grant.client_id, limit.seconds)
    until = timezone.now() + timedelta(seconds=min(limit.seconds, 31536000))
    rows = DiscordGrant.objects.filter(
        client_id=grant.client_id, account_id=grant.account_id, generation=grant.generation
    )
    rows.filter(Q(retry_at__isnull=True) | Q(retry_at__lt=until)).update(retry_at=until)
    return until


def health(account):
    if not available() or account.connection_status != "connected" or global_until():
        return
    grant = DiscordGrant.objects.filter(
        account=account,
        client_id=settings.STUDIO_DISCORD_CLIENT_ID,
        workspace_id=account.workspace_id,
        organization_id=account.workspace.organization_id,
        channel_id=account.account_platform_id,
    ).first()
    if not grant or (grant.retry_at and grant.retry_at > timezone.now()):
        return
    try:
        verify_grant(grant)
    except api.RevokedError:
        deactivate(grant)
    except api.LimitedError as limit:
        pause(grant, limit)
    except (api.RejectedError, api.UnavailableError):
        return
    else:
        SocialAccount.objects.filter(pk=account.pk, discordgrant__generation=grant.generation).update(
            last_health_check_at=timezone.now()
        )
