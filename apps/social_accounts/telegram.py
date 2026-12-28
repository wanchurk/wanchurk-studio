"""Short-lived, two-sided Telegram channel authorization."""

import hashlib
import json
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, models, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.members.decorators import require_permission, skip_last_workspace_tracking
from apps.members.models import OrgMembership
from apps.organizations.models import Organization
from apps.ui_zh.language import is_chinese
from apps.workspaces.models import Workspace
from providers.telegram import Bot, RefusedError, UnavailableError, allowed

from .models import PlatformVisibility, SocialAccount, TelegramGrant, TelegramPairing, TelegramUpdate


def enabled() -> bool:
    return bool(
        settings.STUDIO_TELEGRAM_ENABLED
        and not settings.DEBUG
        and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{1,28}[bB][oO][tT]", settings.STUDIO_TELEGRAM_BOT)
        and re.fullmatch(r"[1-9][0-9]{4,14}:[a-zA-Z0-9_-]{30,100}", settings.STUDIO_TELEGRAM_TOKEN)
        and re.fullmatch(r"[a-zA-Z0-9_-]{32,256}", settings.STUDIO_TELEGRAM_WEBHOOK_SECRET)
        and urlsplit(settings.APP_URL).scheme == "https"
        and urlsplit(settings.APP_URL).netloc
    )


def bot_id():
    return int(settings.STUDIO_TELEGRAM_TOKEN.partition(":")[0])


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def scope(request, workspace_id):
    from .views import _require_channel_manager

    if not enabled() or PlatformVisibility.objects.filter(platform="telegram", is_visible=False).exists():
        raise Http404
    _require_channel_manager(request.user, workspace_id)
    org = request.workspace.organization
    if (
        request.workspace.pk != workspace_id
        or request.org != org
        or org.is_deletion_pending
        or org.deleted_at
        or not OrgMembership.objects.filter(user=request.user, organization=org).exists()
    ):
        raise PermissionDenied
    return org


@never_cache
@transaction.atomic
def begin(request, workspace_id, account=None):
    org = scope(request, workspace_id)
    nonce = secrets.token_urlsafe(32)
    now = timezone.now()
    TelegramPairing.objects.filter(expires__lte=now).delete()
    TelegramPairing.objects.filter(user=request.user, workspace_id=workspace_id).delete()
    TelegramPairing.objects.create(
        user=request.user,
        organization=org,
        workspace_id=workspace_id,
        reconnect_id=account.pk if account else None,
        bot_id=bot_id(),
        start_digest=digest(nonce),
        request_id=secrets.randbelow(2**31 - 1) + 1,
        expires=now + timedelta(minutes=10),
        chinese=is_chinese(request),
    )
    url = f"https://t.me/{settings.STUDIO_TELEGRAM_BOT}?start={nonce}"
    response = render(request, "social_accounts/telegram.html", {"start_url": url, "workspace_id": workspace_id})
    response["Referrer-Policy"] = "no-referrer"
    return response


def picker(pair):
    rights = dict.fromkeys(
        (
            "is_anonymous",
            "can_delete_messages",
            "can_manage_video_chats",
            "can_restrict_members",
            "can_promote_members",
            "can_change_info",
            "can_invite_users",
            "can_post_stories",
            "can_edit_stories",
            "can_delete_stories",
            "can_edit_messages",
            "can_manage_direct_messages",
            "can_send_welcome_messages",
        ),
        False,
    )
    rights.update(can_manage_chat=True, can_post_messages=True)
    request = {
        "request_id": pair.request_id,
        "chat_is_channel": True,
        "user_administrator_rights": {**rights, "can_promote_members": True},
        "bot_administrator_rights": rights,
    }
    button = {"text": "选择频道" if pair.chinese else "Choose channel", "request_chat": request}
    return {"keyboard": [[button]], "resize_keyboard": True, "one_time_keyboard": True}


def reply(actor, text, markup):
    # Telegram accepts a method as the webhook response. There is no delivery
    # receipt for this private UI, so never mark a grant based on the response.
    return JsonResponse(
        {"method": "sendMessage", "chat_id": actor, "text": text, "protect_content": True, "reply_markup": markup}
    )


def valid_id(value):
    return type(value) is int and 0 < value < 2**52


def private_message(msg):
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    actor = sender.get("id")
    if (
        not valid_id(actor)
        or chat.get("id") != actor
        or chat.get("type") != "private"
        or sender.get("is_bot") is not False
        or any(k in msg for k in ("forward_origin", "forward_date", "via_bot", "sender_chat", "business_connection_id"))
    ):
        return None
    live = TelegramPairing.objects.select_for_update().filter(bot_id=bot_id(), expires__gt=timezone.now())
    start = re.fullmatch(r"/start ([A-Za-z0-9_-]{43})", msg.get("text", ""))
    if start:
        pair = live.filter(actor_id=None, start_digest=digest(start[1])).first()
        if pair is None:
            return None
        pair.actor_id = actor
        pair.save(update_fields=["actor_id"])
        text = (
            "只选择你能授权的频道，授予机器人发帖权限。若不是本人发起，请忽略。"
            if pair.chinese
            else "Choose a channel you can authorize. Grant only Post Messages. Ignore this if you did not start the request."
        )
        return reply(actor, text, picker(pair))
    shared = msg.get("chat_shared") or {}
    rid, channel = shared.get("request_id"), shared.get("chat_id")
    if not valid_id(rid) or type(channel) is not int or not -(2**52) < channel < 0:
        return None
    pair = live.filter(actor_id=actor, request_id=rid, channel_id=None).first()
    if not pair:
        return None
    try:
        profile = Bot().verify(channel, actor, bot_id())
    except (UnavailableError, RefusedError):
        text = (
            "未能核对授权，请检查频道管理权限和机器人的发帖权限后重试。"
            if pair.chinese
            else "Check your channel admin rights and grant only Post Messages to the bot, then choose again."
        )
        return reply(actor, text, picker(pair))
    proof = secrets.token_urlsafe(32)
    pair.proof_digest = digest(proof)
    pair.channel_id = channel
    pair.title = profile.name
    pair.handle = profile.handle or ""
    pair.save(update_fields=["channel_id", "title", "handle", "proof_digest"])
    path = reverse("social_accounts:telegram_confirm", args=[pair.workspace_id, pair.pk])
    url = settings.APP_URL.rstrip("/") + path + "#" + proof
    label = "回到工作区确认" if pair.chinese else "Return to workspace"
    text = (
        "尚未绑定。请用你发起连接的账号返回确认。请勿转发。"
        if pair.chinese
        else "Not connected yet. Return using the account that started this request. Never forward this link."
    )
    return reply(actor, text, {"inline_keyboard": [[{"text": label, "url": url}]]})


@csrf_exempt
@never_cache
def webhook(request):
    if not enabled():
        raise Http404
    if request.method != "POST":
        return HttpResponse(status=405)
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(supplied.encode(), settings.STUDIO_TELEGRAM_WEBHOOK_SECRET.encode()):
        return HttpResponse(status=403)
    if request.content_type != "application/json" or len(request.body) > 65536:
        return HttpResponse(status=400)
    try:
        update = json.loads(request.body)
        uid = update.get("update_id")
        if type(uid) is not int or not 0 <= uid < 2**63:
            return HttpResponse(status=400)
        with transaction.atomic():
            _, fresh = TelegramUpdate.objects.get_or_create(key=f"{bot_id()}:{uid}")
            if not fresh:
                return HttpResponse(status=204)
            if uid % 100 == 0:
                TelegramUpdate.objects.filter(seen_at__lt=timezone.now() - timedelta(days=3)).delete()
            for key in ("my_chat_member", "chat_member"):
                if key in update:
                    membership_change(update[key])
                    return HttpResponse(status=204)
            if "message" in update:
                response = private_message(update["message"])
                if response is not None:
                    return response
    except (ValueError, AttributeError, TypeError, RecursionError):
        return HttpResponse(status=400)
    return HttpResponse(status=204)


@transaction.atomic
def disconnect_channel(request, account, remove):
    from apps.composer.models import PlatformPost

    from .views import _require_channel_manager

    org = Organization.objects.select_for_update().get(workspaces__pk=account.workspace_id)
    _require_channel_manager(request.user, account.workspace_id)
    if request.org != org or not OrgMembership.objects.filter(organization=org, user=request.user).exists():
        raise PermissionDenied
    TelegramPairing.objects.filter(workspace_id=account.workspace_id).filter(
        models.Q(channel_id=int(account.account_platform_id))
        | models.Q(reconnect_id=account.pk)
        | models.Q(channel_id__isnull=True, user=request.user)
    ).delete()
    TelegramGrant.objects.select_for_update().filter(account=account).first()
    account = get_object_or_404(
        SocialAccount.objects.select_for_update(), pk=account.pk, workspace_id=account.workspace_id, platform="telegram"
    )
    if PlatformPost.objects.filter(social_account=account, status="publishing").exists():
        return HttpResponse(
            "正在发布，请稍后重试。" if is_chinese(request) else "Publishing is in progress. Please try again shortly.",
            status=409,
        )
    return remove(request, account, account.workspace_id)


def invalidate(grant):
    from apps.calendar.models import QueueEntry
    from apps.composer.models import PlatformPost

    from .error_messages import PUBLISH_RECONNECT_MESSAGE

    grant.active = False
    grant.save(update_fields=["active"])
    SocialAccount.objects.filter(pk=grant.account_id, platform="telegram").update(
        connection_status=SocialAccount.ConnectionStatus.ERROR, last_error=PUBLISH_RECONNECT_MESSAGE
    )
    # A hold on one platform would block its siblings. Fail this channel only.
    pending = PlatformPost.objects.filter(social_account_id=grant.account_id, status="scheduled")
    pending.update(
        status="failed", next_retry_at=None, publish_error=PUBLISH_RECONNECT_MESSAGE, updated_at=timezone.now()
    )
    QueueEntry.objects.filter(queue__social_account_id=grant.account_id).delete()


def check_channel_health(account):
    """Do not run OAuth refresh, subscription recovery or an anonymous profile probe."""
    if not enabled():
        return
    grant = TelegramGrant.objects.filter(account=account, active=True, bot_id=bot_id()).first()
    if not grant or str(grant.channel_id) != account.account_platform_id or grant.workspace_id != account.workspace_id:
        return
    revoked = False
    try:
        Bot().verify(grant.channel_id, grant.actor_id, grant.bot_id)
    except UnavailableError:
        return
    except RefusedError:
        revoked = True
    with transaction.atomic():
        current = (
            TelegramGrant.objects.select_for_update()
            .filter(pk=grant.pk, active=True, granted_at=grant.granted_at)
            .first()
        )
        if not current:
            return
        if revoked:
            invalidate(current)
            return
        SocialAccount.objects.filter(pk=account.pk, platform="telegram", connection_status="connected").update(
            last_health_check_at=timezone.now(), last_error=""
        )


def membership_change(event):
    chat = event.get("chat") or {}
    if chat.get("type") != "channel" or type(chat.get("id")) is not int:
        return
    data = event.get("new_chat_member") or {}
    uid = (data.get("user") or {}).get("id")
    if not valid_id(uid) or allowed(data, uid, bot_id()):
        return
    channel = chat["id"]
    # Telegram timestamps have second precision. In the same second fail closed;
    # an older event cannot revoke an independently reverified grant.
    when = event.get("date")
    if type(when) is not int or not 0 < when <= int(timezone.now().timestamp()) + 60:
        return
    cutoff = timezone.datetime.fromtimestamp(when + 1, tz=timezone.get_current_timezone())
    pending = TelegramPairing.objects.filter(
        channel_id=channel, bot_id=bot_id(), expires__lt=cutoff + timedelta(minutes=10)
    )
    if uid != bot_id():
        pending = pending.filter(actor_id=uid)
    pending.delete()
    grant = TelegramGrant.objects.select_for_update().filter(channel_id=channel, bot_id=bot_id(), active=True).first()
    if grant and grant.granted_at < cutoff and uid in (grant.bot_id, grant.actor_id):
        invalidate(grant)


def lock_authority(org_id, workspace_id, user_id):
    """Re-read and lock every source of local authority up to the commit."""
    from apps.members.models import CustomRole, WorkspaceMembership

    org = Organization.objects.select_for_update().filter(pk=org_id).first()
    if not org or org.deleted_at or org.is_deletion_pending:
        return False
    if not OrgMembership.objects.select_for_update().filter(user_id=user_id, organization_id=org_id).exists():
        return False
    member = (
        WorkspaceMembership.objects.select_for_update()
        .filter(
            user_id=user_id,
            user__is_active=True,
            workspace_id=workspace_id,
            workspace__organization_id=org_id,
            workspace__is_archived=False,
        )
        .first()
    )
    if not member:
        return False
    if member.custom_role_id:
        role = CustomRole.objects.select_for_update().filter(pk=member.custom_role_id, organization_id=org_id).first()
        if not role:
            return False
        member.custom_role = role
    return bool(member.effective_permissions.get("manage_social_accounts"))


@transaction.atomic
def bind(request, org, pair_id):
    from apps.members.models import WorkspaceMembership

    from .views import _create_or_update_account

    locked = Organization.objects.select_for_update().get(pk=org.pk)
    ws = Workspace.objects.select_for_update().get(pk=request.workspace.pk, organization=locked, is_archived=False)
    if locked.is_deletion_pending or locked.deleted_at:
        raise PermissionDenied
    if not OrgMembership.objects.select_for_update().filter(organization=locked, user=request.user).exists():
        raise PermissionDenied
    member = WorkspaceMembership.objects.select_for_update().filter(workspace=ws, user=request.user).first()
    if not member or not member.effective_permissions.get("manage_social_accounts"):
        raise PermissionDenied
    pair = get_object_or_404(
        TelegramPairing.objects.select_for_update(),
        pk=pair_id,
        user=request.user,
        organization=locked,
        workspace=ws,
        bot_id=bot_id(),
        expires__gt=timezone.now(),
        channel_id__isnull=False,
    )
    proof = request.POST.get("proof", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", proof) or not secrets.compare_digest(pair.proof_digest, digest(proof)):
        raise PermissionDenied
    profile = Bot().verify(pair.channel_id, pair.actor_id, pair.bot_id)
    if profile.name != pair.title or (profile.handle or "") != pair.handle or pair.expires <= timezone.now():
        raise RefusedError
    if not lock_authority(locked.pk, ws.pk, request.user.pk):
        raise PermissionDenied
    prior = TelegramGrant.objects.select_for_update().filter(channel_id=pair.channel_id).first()
    if prior and (prior.workspace_id != ws.id or prior.organization_id != locked.id):
        raise RefusedError
    if pair.reconnect_id and (not prior or prior.account_id != pair.reconnect_id):
        raise RefusedError
    if (
        prior
        and not SocialAccount.objects.filter(
            pk=prior.account_id, workspace=ws, platform="telegram", account_platform_id=profile.platform_id
        ).exists()
    ):
        raise RefusedError
    account = _create_or_update_account(workspace_id=ws.id, platform="telegram", profile=profile, access_token="")
    TelegramGrant.objects.update_or_create(
        account=account,
        defaults=dict(
            bot_id=pair.bot_id,
            actor_id=pair.actor_id,
            channel_id=pair.channel_id,
            approved_by=request.user,
            organization_id=locked.pk,
            workspace_id=ws.pk,
            active=True,
        ),
    )
    pair.delete()


@login_required
@skip_last_workspace_tracking
@require_permission("manage_social_accounts")
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("proof")
@never_cache
def confirm(request, workspace_id, pair_id):
    org = scope(request, workspace_id)
    pair = get_object_or_404(
        TelegramPairing,
        pk=pair_id,
        user=request.user,
        workspace_id=workspace_id,
        organization=org,
        bot_id=bot_id(),
        expires__gt=timezone.now(),
        channel_id__isnull=False,
    )
    failed = False
    if request.method == "POST":
        try:
            bind(request, org, pair_id)
        except (UnavailableError, RefusedError, IntegrityError, Workspace.DoesNotExist):
            failed = True
        else:
            return redirect("social_accounts:list", workspace_id=workspace_id)
    response = render(
        request,
        "social_accounts/telegram_confirm.html",
        dict(
            pair=pair,
            suffix=str(pair.channel_id)[-6:],
            workspace_id=workspace_id,
            failed=failed,
            zh=is_chinese(request),
        ),
        status=409 if failed else 200,
    )
    response["Referrer-Policy"] = "no-referrer"
    return response
