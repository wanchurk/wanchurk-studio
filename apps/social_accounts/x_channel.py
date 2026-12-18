"""Opt-in X connections, restricted to one organization unless explicitly expanded."""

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
from django.db import connection, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET

from apps.analytics.signals import suppress_analytics_backfills
from apps.organizations.models import Organization
from apps.ui_zh.language import is_chinese
from providers import x as api
from providers.types import AccountProfile

from .discord import access, current_login, digest, protected
from .models import PlatformVisibility, SocialAccount, XDelivery, XFlow, XGrant
from .x_privacy import CALLBACK


def active_anchor():
    # Expansion must fail closed when the organization owning the original trial goes away.
    key = uuid.UUID(settings.STUDIO_X_ORGANIZATION_ID)
    return key.int != 0 and Organization.objects.filter(pk=key, deleted_at=None, deletion_requested_at=None).exists()


def enabled():
    origin = settings.APP_URL.rstrip("/")
    return bool(
        settings.STUDIO_X_ENABLED
        and not settings.DEBUG
        and not settings.SENTRY_DSN
        and settings.SESSION_ENGINE == "django.contrib.sessions.backends.db"
        and settings.ENCRYPTION_KEY_SALT
        and re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?", origin)
        and urlsplit(origin).hostname
        and re.fullmatch(r"[a-zA-Z0-9._~=-]{12,256}", settings.STUDIO_X_CLIENT_ID)
        and re.fullmatch(r"[!-~]{16,512}", settings.STUDIO_X_CLIENT_SECRET)
        and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", settings.STUDIO_X_ORGANIZATION_ID)
        and (settings.STUDIO_X_SITEWIDE is not True or active_anchor())
    )


def allowed(org_id):
    if not enabled():
        return False
    if isinstance(org_id, uuid.UUID):
        key = org_id
    elif isinstance(org_id, str) and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", org_id):
        key = uuid.UUID(org_id)
    else:
        return False
    return key.int != 0 and (settings.STUDIO_X_SITEWIDE is True or str(key) == settings.STUDIO_X_ORGANIZATION_ID)


def visible():
    return not PlatformVisibility.objects.filter(platform="x", is_visible=False).exists()


def available(org_id):
    return allowed(org_id) and visible()


def stop_on_credits(reason):
    # A 402 is shared by the whole app. Only an administrator can resume it.
    if reason == "credits" and settings.STUDIO_X_SITEWIDE is True:
        PlatformVisibility.objects.update_or_create(platform="x", defaults={"is_visible": False})


@transaction.atomic
def begin(request, workspace_id, account=None):
    if not available(request.workspace.organization_id) or not request.is_secure() or not request.session.session_key:
        raise Http404
    ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "manage_social_accounts")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    callback = settings.APP_URL.rstrip("/") + CALLBACK
    if callback != request.build_absolute_uri(CALLBACK):
        raise PermissionDenied
    cid = settings.STUDIO_X_CLIENT_ID
    generation = None
    if account is not None:
        grant = (
            XGrant.objects.select_for_update()
            .filter(
                account=account,
                workspace_id=ws.pk,
                organization_id=ws.organization_id,
                account__workspace=ws,
                account__platform="x",
            )
            .first()
        )
        if not grant:
            raise Http404
        generation = grant.generation
    XFlow.objects.filter(expires_at__lt=timezone.now()).delete()
    XFlow.objects.create(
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
            "https://x.com/i/oauth2/authorize?"
            + urlencode(
                dict(
                    client_id=cid,
                    redirect_uri=callback,
                    response_type="code",
                    scope=api.SCOPES,
                    state=state,
                    code_challenge_method="S256",
                    code_challenge=challenge,
                )
            )
        )
    )


def same_session(request, flow):
    return bool(
        request.session.session_key
        and request.user.is_authenticated
        and request.user.pk == flow.actor_id
        and secrets.compare_digest(flow.session_hash, digest(request.session.session_key))
        and request.is_secure()
        and flow.callback == settings.APP_URL.rstrip("/") + CALLBACK == request.build_absolute_uri(CALLBACK)
        and flow.client_id == settings.STUDIO_X_CLIENT_ID
        and flow.expires_at > timezone.now()
    )


@transaction.atomic(durable=True)
def consume(request, state):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", state):
        raise PermissionDenied
    flow = XFlow.objects.select_for_update().filter(pk=digest(state), consumed=False).first()
    if not flow or not same_session(request, flow) or not flow.verifier:
        raise PermissionDenied
    XFlow.objects.filter(pk=flow.pk).update(consumed=True, verifier=None)
    return flow


def locked_scope(request, flow):
    ws = access(flow.workspace_id, flow.organization_id, request.user.pk, "manage_social_accounts")
    if (
        not available(flow.organization_id)
        or not same_session(request, flow)
        or not current_login(request, flow)
        or not XFlow.objects.select_for_update().filter(pk=flow.pk, consumed=True).exists()
    ):
        raise PermissionDenied
    if (
        flow.reconnect_id
        and not XGrant.objects.select_for_update()
        .filter(
            account_id=flow.reconnect_id,
            account__platform="x",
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
    XDelivery.objects.filter(account=account, status__in=("scheduled", "processing")).update(
        status=status, completed_at=timezone.now(), attachment=b"", size=0
    )


@transaction.atomic
@sensitive_variables()
def bind(request, flow, target):
    from .views import _create_or_update_account

    ws = locked_scope(request, flow)
    uid, handle, credentials = target
    existing = (
        SocialAccount.objects.select_for_update().filter(workspace=ws, platform="x", account_platform_id=uid).first()
    )
    if flow.reconnect_id:
        if (
            not existing
            or existing.pk != flow.reconnect_id
            or not XGrant.objects.filter(account=existing, remote_id=uid).exists()
        ):
            raise PermissionDenied
    elif existing:
        raise PermissionDenied
    # Organization locks alone cannot serialize the first bind in two different tenants.
    lock_id = int.from_bytes(hashlib.sha256(f"x-bind:{uid}".encode()).digest()[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])
    if (
        XGrant.objects.filter(remote_id=uid)
        .exclude(workspace_id=ws.pk)
        .exclude(account__connection_status="disconnected")
        .exists()
    ):
        raise PermissionDenied
    with suppress_analytics_backfills():
        account = _create_or_update_account(
            workspace_id=ws.pk,
            platform="x",
            profile=AccountProfile(platform_id=uid, name="@" + handle, handle=handle),
            access_token="",
        )
    if existing:
        close_pending(account, "reconnected")
    token, refresh, ttl = credentials
    XGrant.objects.update_or_create(
        account=account,
        defaults=dict(
            workspace_id=ws.pk,
            organization_id=ws.organization_id,
            client_id=flow.client_id,
            remote_id=uid,
            access_token=token,
            refresh_token=refresh,
            expires_at=timezone.now() + timedelta(seconds=ttl),
            generation=uuid.uuid4(),
            connected_by=request.user,
        ),
    )
    XFlow.objects.filter(pk=flow.pk).delete()
    return ws


@require_GET
@sensitive_variables()
def callback(request):
    if not enabled():
        raise Http404
    zh = is_chinese(request)
    try:
        query = request.__dict__.pop("_x_query", None)
        if not query or any(len(v) != 1 for _, v in query.lists()):
            raise PermissionDenied
        flow = consume(request, query.get("state", ""))
        code = query.get("code", "")
        if (
            "error" in query
            or query.get("iss", "https://x.com") not in {"https://x.com", "https://api.x.com"}
            or not re.fullmatch(r"[a-zA-Z0-9._~=-]{1,2048}", code)
        ):
            raise PermissionDenied
        with transaction.atomic():
            locked_scope(request, flow)
        ws = bind(request, flow, api.exchange(flow, code))
    except Exception as error:
        reason = error.reason if isinstance(error, api.XError) else ""
        stop_on_credits(reason)
        messages.error(request, notice(reason, zh))
        return protected(redirect("dashboard"))
    messages.success(request, "X 账号已连接。" if zh else "X account connected.")
    return protected(redirect("social_accounts:list", workspace_id=ws.pk))


def notice(reason, zh):
    options = {
        "credits": ("X API 额度不足，请联系管理员。", "Insufficient X API credits. Contact the administrator."),
        "limited": ("X 暂时限流，请稍后再试。", "X is rate limited. Try later."),
        "forbidden": ("X 拒绝访问，请检查应用和账号权限。", "X denied access. Check app and account permissions."),
        "revoked": ("X 授权失效，请重新连接。", "X authorization expired. Reconnect the account."),
    }
    return options.get(
        reason,
        (
            "未能连接 X。请检查原工作区、名额、账号和离线授权后重试。",
            "Could not connect X. Check the workspace, capacity, account and offline access, then try again.",
        ),
    )[0 if zh else 1]


@transaction.atomic
def disconnect_x(request, account):
    from .views import _disconnect_account

    ws = access(account.workspace_id, request.workspace.organization_id, request.user.pk, "manage_social_accounts")
    account = SocialAccount.objects.select_for_update().get(pk=account.pk, workspace=ws, platform="x")
    if account.connection_status == "disconnected":
        return redirect("social_accounts:list", workspace_id=ws.pk)
    grant = (
        XGrant.objects.select_for_update()
        .filter(account=account, workspace_id=ws.pk, organization_id=ws.organization_id)
        .first()
    )
    if not grant:
        raise Http404
    grant.generation = uuid.uuid4()
    grant.access_token = grant.refresh_token = ""
    grant.save(update_fields=["generation", "access_token", "refresh_token"])
    close_pending(account, "cancelled")
    XFlow.objects.filter(workspace=ws, reconnect_id=account.pk).delete()
    return _disconnect_account(request, account, ws.pk)
