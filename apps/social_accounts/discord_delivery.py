"""A channel-specific composer. Never borrow session media or a generic draft."""

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from apps.media_library.quotas import StorageQuotaExceededError, enforce_storage_quota
from apps.media_library.validators import sniff_mime, validate_file
from apps.members.decorators import require_permission
from apps.ui_zh.language import is_chinese
from providers import discord as api

from .discord import access, available, deactivate, digest, enabled, global_until, pause, protected, verify_grant
from .models import DiscordDelivery, DiscordFlow, DiscordGrant, SocialAccount

logger = logging.getLogger(__name__)
LIMIT = 10 * 1024 * 1024
EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "application/pdf": "pdf",
}
SALT = "discord-channel-delivery-v1"


def can_post(ws):
    return ws.approval_workflow_mode in ("none", "optional")


def schedule(data, ws):
    now = timezone.now()
    if data.get("action") == "now":
        return now
    if data.get("action") != "schedule":
        raise ValueError
    local = datetime.strptime(data.get("when", ""), "%Y-%m-%dT%H:%M")
    zone = ZoneInfo(ws.effective_timezone)
    due = local.replace(tzinfo=zone)
    if (
        due.utcoffset() != due.replace(fold=1).utcoffset()
        or due <= now
        or due.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local
    ):
        raise ValueError
    return due


def attachment(files):
    if not files:
        return b"", "", ""
    if set(files) != {"attachment"} or len(files.getlist("attachment")) != 1:
        raise ValueError
    item = files["attachment"]
    if not 0 < item.size <= LIMIT:
        raise ValueError
    if item.name.lower().endswith(".txt"):
        mime, ext = "text/plain", "txt"
    else:
        mime = sniff_mime(item)
        if mime not in EXTENSIONS or validate_file(item)[1]:
            raise ValueError
        ext = EXTENSIONS[mime]
    item.seek(0)
    blob = item.read(LIMIT + 1)
    if len(blob) != item.size:
        raise ValueError
    if ext == "txt" and "\x00" in blob.decode("utf-8"):
        raise ValueError
    # Never use an uploaded path or header verbatim in a multipart request.
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", item.name.rsplit(".", 1)[0])[:96].strip("_") or "attachment"
    return blob, stem + "." + ext, mime


def context_key(request, grant):
    return [
        str(x)
        for x in (
            request.user.pk,
            digest(request.session.session_key or ""),
            grant.organization_id,
            grant.workspace_id,
            grant.account_id,
            grant.generation,
            grant.guild_id,
            grant.channel_id,
            grant.client_id,
            request.workspace.effective_timezone,
        )
    ]


def matches(grant, account, ws):
    return bool(
        grant
        and grant.account_id == account.pk
        and grant.workspace_id == account.workspace_id == ws.pk
        and grant.organization_id == ws.organization_id
        and account.platform == "discord"
        and account.connection_status == "connected"
        and grant.channel_id == account.account_platform_id
        and grant.client_id == settings.STUDIO_DISCORD_CLIENT_ID
        and grant.hook_token
    )


@transaction.atomic
def enqueue(request, account):
    data = request.POST
    if any(len(v) != 1 for _, v in data.lists()):
        raise ValueError
    permissions = ["create_posts", "publish_directly"]
    if request.FILES:
        permissions.append("upload_media")
    ws = access(account.workspace_id, request.workspace.organization_id, request.user.pk, *permissions)
    account = SocialAccount.objects.select_for_update().get(pk=account.pk, workspace=ws, platform="discord")
    grant = DiscordGrant.objects.select_for_update().filter(account=account).first()
    if not available() or not matches(grant, account, ws) or not can_post(ws):
        raise PermissionDenied
    nonce, identity = signing.loads(data.get("ticket", ""), salt=SALT, max_age=3600)
    if request.workspace.effective_timezone != ws.effective_timezone or identity != context_key(request, grant):
        raise PermissionDenied
    if DiscordDelivery.objects.filter(pk=nonce).exists():
        return False
    caption = data.get("caption", "").replace("\r\n", "\n")
    if "\x00" in caption or len(caption.encode("utf-16-le")) > 4000:
        raise ValueError
    due = schedule(data, ws)
    blob, name, mime = attachment(request.FILES)
    if not blob and not caption.strip():
        raise ValueError
    if blob:
        enforce_storage_quota(ws.organization, len(blob))
    DiscordDelivery.objects.create(
        id=nonce,
        actor=request.user,
        workspace=ws,
        organization_id=ws.organization_id,
        account=account,
        generation=grant.generation,
        guild_id=grant.guild_id,
        channel_id=grant.channel_id,
        caption=caption,
        due_at=due,
        attachment=blob,
        size=len(blob),
        filename=name,
        mime=mime,
    )
    return True


@login_required
@require_permission("create_posts")
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def publish(request, workspace_id, account_id):
    account = get_object_or_404(SocialAccount, pk=account_id, workspace_id=workspace_id, platform="discord")
    with transaction.atomic():
        ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "create_posts")
    zh = is_chinese(request)
    error = ""
    code = 200
    if request.method == "POST":
        try:
            created = enqueue(request, account)
        except StorageQuotaExceededError:
            error = "组织存储空间不足。" if zh else "Not enough organization storage."
            code = 413
        except (ValueError, ValidationError, signing.BadSignature, KeyError, OverflowError):
            error = (
                "未提交。请核对正文、附件和工作区时间，重新选择附件再试。"
                if zh
                else "Not submitted. Check the message, file and workspace time. Reselect the file before retrying."
            )
            code = 400
        else:
            if not created:
                return HttpResponse(
                    "本次请求已受理，请查看发布记录。" if zh else "Already received. Check delivery history.",
                    status=409,
                )
            messages.success(
                request,
                "已加入频道发送队列，请查看下方状态。"
                if zh
                else "Queued for this channel. Check delivery status below.",
            )
            return redirect("social_accounts:discord_publish", workspace_id=workspace_id, account_id=account_id)
    grant = DiscordGrant.objects.filter(account=account, workspace_id=ws.pk, organization_id=ws.organization_id).first()
    if not grant:
        raise Http404
    perms = request.workspace_membership.effective_permissions
    ready = available() and matches(grant, account, ws)
    permitted = perms.get("publish_directly") and can_post(ws)
    jobs = (
        DiscordDelivery.objects.filter(workspace=ws, organization_id=ws.organization_id, account=account)
        .defer("attachment")
        .order_by("-created_at")
    )
    if not perms.get("edit_others_posts"):
        jobs = jobs.filter(actor=request.user)
    from django.core.paginator import Paginator

    page = Paginator(jobs, 20).get_page(request.GET.get("page"))
    ticket = signing.dumps([str(uuid.uuid4()), context_key(request, grant)], salt=SALT) if ready and permitted else ""
    return protected(
        render(
            request,
            "social_accounts/discord.html",
            dict(
                account=account,
                workspace=ws,
                workspace_id=ws.pk,
                server=grant.guild_id,
                channel=grant.channel_id,
                ready=ready,
                permitted=permitted,
                upload=perms.get("upload_media"),
                ticket=ticket,
                jobs=page,
                error=error,
                caption=request.POST.get("caption", "")[:2000],
            ),
            status=code,
        )
    )


@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def cancel(request, workspace_id, account_id, delivery_id):
    ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "create_posts")
    job = get_object_or_404(
        DiscordDelivery.objects.select_for_update().defer("attachment"),
        pk=delivery_id,
        workspace=ws,
        organization_id=ws.organization_id,
        account_id=account_id,
        account__workspace=ws,
        account__platform="discord",
    )
    if job.actor_id != request.user.pk:
        access(ws.pk, ws.organization_id, request.user.pk, "edit_others_posts")
    if job.status != "scheduled":
        return HttpResponse(
            "无法取消，状态已变更。" if is_chinese(request) else "Status changed. Cannot cancel.", status=409
        )
    finish(job, "cancelled")
    return redirect("social_accounts:discord_publish", workspace_id=workspace_id, account_id=account_id)


def finish(job, status, **extra):
    DiscordDelivery.objects.filter(pk=job.pk, status=job.status).update(
        status=status, completed_at=timezone.now(), attachment=b"", size=0, **extra
    )


def due():
    now = timezone.now()
    return DiscordDelivery.objects.filter(status="scheduled", due_at__lte=now).filter(
        Q(retry_at=None) | Q(retry_at__lte=now)
    )


@transaction.atomic(durable=True)
def claim(pk):
    job = due().select_for_update(skip_locked=True).defer("attachment").filter(pk=pk).first()
    if not job:
        return False
    job.status = "sending"
    job.claimed_at = timezone.now()
    job.attempts += 1
    job.save(update_fields=["status", "claimed_at", "attempts"])
    return True


def permitted_target(job):
    keys = ["create_posts", "publish_directly"]
    if job.size:
        keys.append("upload_media")
    ws = access(job.workspace_id, job.organization_id, job.actor_id, *keys)
    if not can_post(ws) or not available():
        raise PermissionDenied
    account = (
        SocialAccount.objects.select_for_update().filter(pk=job.account_id, workspace=ws, platform="discord").first()
    )
    grant = (
        DiscordGrant.objects.select_for_update()
        .filter(account_id=job.account_id, generation=job.generation, guild_id=job.guild_id, channel_id=job.channel_id)
        .first()
    )
    if not account or not matches(grant, account, ws):
        raise PermissionDenied
    access(ws.pk, ws.organization_id, grant.connected_by_id, "manage_social_accounts")
    return grant


def retry(job, until, *, spent=True):
    if spent and job.attempts >= 4:
        finish(job, "limited")
        return
    DiscordDelivery.objects.filter(pk=job.pk, status="sending").update(
        status="scheduled", retry_at=until, claimed_at=None, attempts=job.attempts if spent else job.attempts - 1
    )


@transaction.atomic
def deliver(pk):
    # The durable claim precedes all I/O. A crash rolls back to 'sending', never 'scheduled'.
    job = DiscordDelivery.objects.select_for_update().filter(pk=pk, status="sending").first()
    if not job:
        return None
    started = False
    try:
        grant = permitted_target(job)
        if grant.retry_at and grant.retry_at > timezone.now():
            retry(job, grant.retry_at, spent=False)
            return None
        if len(job.attachment) != job.size or (not job.size and not job.caption.strip()):
            finish(job, "rejected")
            return None
        verify_grant(grant)
        started = True
        message_id = api.send(grant, job)
    except PermissionDenied:
        finish(job, "blocked")
    except api.RevokedError:
        deactivate(grant)
        finish(job, "revoked")
    except api.LimitedError as limit:
        until = pause(grant, limit)
        if limit.seconds > 31536000:
            finish(job, "limited")
        else:
            retry(job, until, spent=not limit.deferred)
    except api.RejectedError:
        finish(job, "rejected")
    except Exception:
        finish(job, "unknown" if started else "unavailable")
    else:
        finish(job, "published", message_id=message_id)
        return grant, message_id
    return None


def run_due():
    now = timezone.now()
    DiscordFlow.objects.filter(expires_at__lte=now).delete()
    DiscordDelivery.objects.filter(status="sending", claimed_at__lt=now - timedelta(minutes=5)).update(
        status="unknown", completed_at=now, attachment=b"", size=0
    )
    if not enabled() or global_until():
        return
    pk = due().order_by("due_at", "created_at").values_list("pk", flat=True).first()
    if not pk or not claim(pk):
        return
    receipt = deliver(pk)
    if receipt:
        grant, message_id = receipt
        try:
            if api.confirm(grant, message_id):
                DiscordDelivery.objects.filter(pk=pk, status="published", message_id=message_id).update(read_back=True)
        except api.LimitedError as limit:
            pause(grant, limit)
        except Exception:
            # A read failure cannot undo an acknowledged write or authorize a retry.
            return
