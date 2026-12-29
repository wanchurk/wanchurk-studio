"""Single-account X outbox. Claim durably before any write; never replay uncertain posts."""

import hashlib
import unicodedata
import uuid
from datetime import timedelta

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
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from apps.media_library.quotas import StorageQuotaExceededError, enforce_storage_quota
from apps.members.decorators import require_permission
from apps.ui_zh.language import is_chinese
from providers import x as api

from .discord import access, digest, protected
from .discord_delivery import attachment as validate_attachment
from .discord_delivery import can_post, schedule
from .error_messages import RECONNECT_MESSAGE
from .models import SocialAccount, XDelivery, XFlow, XGrant
from .x_channel import available, close_pending, enabled, visible

SALT = "single-x-post-v1"


def attachment(files):
    data, name, mime = validate_attachment(files)
    if data and (
        mime not in ("image/jpeg", "image/png", "video/mp4") or (mime != "video/mp4" and len(data) > 5_000_000)
    ):
        raise ValueError
    return data, name, mime


def fingerprint(caption, blob):
    return hashlib.sha256(caption.strip().encode() + b"\x00" + bytes(blob)).hexdigest()


def caption_valid(text):
    # Conservative weights; count URLs literally (no local URL expansion).
    def weight(cp):
        return 1 if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223 or 8242 <= cp <= 8247 else 2

    return (
        not any(x in text for x in ("\x00", "\ufeff", "\ufffe", "\uffff")) and sum(weight(ord(c)) for c in text) <= 280
    )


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
            grant.remote_id,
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
        and account.platform == "x"
        and account.connection_status == "connected"
        and grant.remote_id == account.account_platform_id
        and grant.client_id == settings.STUDIO_X_CLIENT_ID
        and grant.access_token
        and grant.refresh_token
    )


@transaction.atomic
def enqueue(request, account):
    data = request.POST
    allowed = {"ticket", "action", "confirm", "caption", "when", "csrfmiddlewaretoken"}
    # An unselected browser file input may arrive in POST as a single empty field.
    if request.content_type == "multipart/form-data" and data.getlist("attachment") == [""] and not request.FILES:
        allowed.add("attachment")
    if set(data) - allowed or data.get("confirm") != "yes" or any(len(v) != 1 for _, v in data.lists()):
        raise ValueError
    permissions = ["create_posts", "publish_directly"]
    if request.FILES:
        permissions.append("upload_media")
    ws = access(account.workspace_id, request.workspace.organization_id, request.user.pk, *permissions)
    account = SocialAccount.objects.select_for_update().get(pk=account.pk, workspace=ws, platform="x")
    grant = XGrant.objects.select_for_update().filter(account=account).first()
    if not available(ws.organization_id) or not matches(grant, account, ws) or not can_post(ws):
        raise PermissionDenied
    nonce, identity = signing.loads(data.get("ticket", ""), salt=SALT, max_age=3600)
    if request.workspace.effective_timezone != ws.effective_timezone or identity != context_key(request, grant):
        raise PermissionDenied
    if XDelivery.objects.filter(pk=nonce).exists():
        return False
    caption = data.get("caption", "").replace("\r\n", "\n")
    caption = unicodedata.normalize("NFC", caption)
    if not caption_valid(caption):
        raise ValueError
    due = schedule(data, ws)
    blob, name, mime = attachment(request.FILES)
    if not blob and not caption.strip():
        raise ValueError
    key = fingerprint(caption, blob)
    if (
        XDelivery.objects.filter(organization_id=ws.organization_id, fingerprint=key)
        .filter(
            Q(status__in=["scheduled", "sending", "processing", "unknown"])
            | Q(status="published", completed_at__gte=timezone.now() - timedelta(hours=24))
        )
        .exists()
    ):
        return False
    if blob:
        enforce_storage_quota(ws.organization, len(blob))
    XDelivery.objects.create(
        id=nonce,
        actor=request.user,
        workspace=ws,
        organization_id=ws.organization_id,
        account=account,
        generation=grant.generation,
        remote_id=grant.remote_id,
        fingerprint=key,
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
    account = get_object_or_404(SocialAccount, pk=account_id, workspace_id=workspace_id, platform="x")
    with transaction.atomic():
        ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "create_posts")
    if not available(ws.organization_id):
        raise Http404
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
                    "请求已受理或组织中存在相同内容。请核对发布记录。"
                    if zh
                    else "Already queued or duplicate content in this organization. Check post history.",
                    status=409,
                )
            messages.success(
                request,
                "已加入 X 发布队列，请查看下方状态。" if zh else "Queued for X. Check the status below.",
            )
            return redirect("social_accounts:x_publish", workspace_id=workspace_id, account_id=account_id)
    grant = XGrant.objects.filter(account=account, workspace_id=ws.pk, organization_id=ws.organization_id).first()
    if not grant:
        raise Http404
    perms = request.workspace_membership.effective_permissions
    ready = available(ws.organization_id) and matches(grant, account, ws)
    permitted = perms.get("publish_directly") and can_post(ws)
    jobs = (
        XDelivery.objects.filter(workspace=ws, organization_id=ws.organization_id, account=account)
        .defer("attachment")
        .order_by("-created_at")
    )
    if not perms.get("edit_others_posts"):
        jobs = jobs.filter(actor=request.user)
    from django.core.paginator import Paginator

    page = Paginator(jobs, 20).get_page(request.GET.get("page"))
    ticket = signing.dumps([str(uuid.uuid4()), context_key(request, grant)], salt=SALT) if ready and permitted else ""
    response = protected(
        render(
            request,
            "social_accounts/x.html",
            dict(
                account=account,
                workspace=ws,
                workspace_id=ws.pk,
                remote_id=grant.remote_id,
                ready=ready,
                permitted=permitted,
                upload=perms.get("upload_media"),
                ticket=ticket,
                jobs=page,
                can_sync=bool(
                    ready
                    and settings.STUDIO_X_METRICS_ENABLED
                    and perms.get("manage_social_accounts")
                    and perms.get("view_analytics")
                ),
                show_metrics=perms.get("view_analytics"),
                error=error,
                caption=request.POST.get("caption", "")[:2000],
            ),
            status=code,
        )
    )
    # A no-referrer document suppresses the Origin of native form POSTs in Chromium.
    # Preserve CSRF checks; only the OAuth redirects and callback need no-referrer.
    response["Referrer-Policy"] = "same-origin"
    return response


@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def cancel(request, workspace_id, account_id, delivery_id):
    ws = access(workspace_id, request.workspace.organization_id, request.user.pk, "create_posts")
    job = get_object_or_404(
        XDelivery.objects.select_for_update().defer("attachment"),
        pk=delivery_id,
        workspace=ws,
        organization_id=ws.organization_id,
        account_id=account_id,
        account__workspace=ws,
        account__platform="x",
    )
    if not available(ws.organization_id):
        raise Http404
    if job.actor_id != request.user.pk:
        access(ws.pk, ws.organization_id, request.user.pk, "edit_others_posts")
    if job.status not in ("scheduled", "processing"):
        return HttpResponse(
            "无法取消，状态已变更。" if is_chinese(request) else "Status changed. Cannot cancel.", status=409
        )
    finish(job, "cancelled")
    return redirect("social_accounts:x_publish", workspace_id=workspace_id, account_id=account_id)


def finish(job, status, **extra):
    XDelivery.objects.filter(pk=job.pk, status=job.status).update(
        status=status, completed_at=timezone.now(), attachment=b"", size=0, **extra
    )


def due():
    now = timezone.now()
    return XDelivery.objects.filter(status__in=("scheduled", "processing"), due_at__lte=now).filter(
        Q(retry_at=None) | Q(retry_at__lte=now)
    )


@transaction.atomic(durable=True)
def claim(pk):
    if not enabled() or not visible():
        return False
    job = due().select_for_update(skip_locked=True).filter(pk=pk).defer("attachment").first()
    if not job:
        return False
    job.status = "sending"
    job.claimed_at = timezone.now()
    job.save(update_fields=["status", "claimed_at"])
    return True


def lock_target(job, request=None):
    if request is not None:
        permissions = ["manage_social_accounts", "view_analytics", "create_posts"]
        actor = request.user.pk
    else:
        permissions = ["create_posts", "publish_directly"]
        actor = job.actor_id
        if job.size:
            permissions.append("upload_media")
    ws = access(job.workspace_id, job.organization_id, actor, *permissions)
    if not available(ws.organization_id) or (request is None and not can_post(ws)):
        raise PermissionDenied
    if request is not None and job.actor_id != actor:
        access(ws.pk, ws.organization_id, actor, "edit_others_posts")
    account = SocialAccount.objects.select_for_update().filter(pk=job.account_id, workspace=ws, platform="x").first()
    grant = XGrant.objects.select_for_update().filter(account_id=job.account_id, remote_id=job.remote_id).first()
    if (
        not account
        or not grant
        or grant.workspace_id != ws.pk
        or grant.organization_id != ws.organization_id
        or grant.remote_id != account.account_platform_id
        or grant.client_id != settings.STUDIO_X_CLIENT_ID
        or account.connection_status != "connected"
        or (request is None and job.generation != grant.generation)
    ):
        raise PermissionDenied
    access(ws.pk, ws.organization_id, grant.connected_by_id, "manage_social_accounts")
    return account, grant


def invalidate(account, grant):
    grant.access_token = grant.refresh_token = ""
    grant.save(update_fields=["access_token", "refresh_token"])
    SocialAccount.objects.filter(pk=account.pk).update(
        connection_status="error", last_error=RECONNECT_MESSAGE, updated_at=timezone.now()
    )
    close_pending(account, "revoked")


@sensitive_variables()
def fresh_token(account, grant):
    # Called under the same row lock by scheduled posts and explicit metrics reads.
    now = timezone.now()
    if grant.retry_at and grant.retry_at > now:
        raise api.XError("cooldown")
    if not grant.access_token or not grant.refresh_token:
        raise api.XError("revoked")
    if grant.expires_at <= now + timedelta(seconds=90):
        try:
            auth = api.tokens(dict(grant_type="refresh_token", refresh_token=grant.refresh_token))
        except api.XError as exc:
            if exc.reason in ("blocked", "credits", "forbidden", "limited", "control_unknown"):
                raise
            # A timed-out refresh may already have rotated the previous token.
            raise api.XError("revoked") from None
        grant.access_token, grant.refresh_token, ttl = auth
        grant.expires_at = now + timedelta(seconds=ttl)
        grant.save(update_fields=["access_token", "refresh_token", "expires_at"])
    return grant.access_token


def wait_for(grant, wait):
    grant.retry_at = timezone.now() + timedelta(seconds=min(wait, 31536000))
    grant.save(update_fields=["retry_at"])


def rejected(job, account, grant, exc, started):
    reason = exc.reason
    if reason == "revoked":
        invalidate(account, grant)
    if reason == "limited":
        wait_for(grant, exc.wait)
    if reason in ("limited", "cooldown"):
        spent = int(reason == "limited")
        if job.attempts + spent < 3 and exc.wait <= 31536000:
            XDelivery.objects.filter(pk=job.pk, status="sending").update(
                status="processing" if job.media_id else "scheduled",
                attempts=job.attempts + spent,
                retry_at=grant.retry_at,
                claimed_at=None,
                media_id=job.media_id,
            )
            return
        reason = "limited"
    if reason not in ("blocked", "rejected", "revoked", "forbidden", "credits", "limited"):
        reason = "unknown" if started else "media_failed"
    finish(job, reason)


@transaction.atomic(durable=True)
@sensitive_variables()
def deliver(pk):
    # Match the org/account -> delivery order used by disconnect and cancellation.
    snap = XDelivery.objects.filter(pk=pk, status="sending").defer("attachment").first()
    if not snap:
        return
    try:
        account, grant = lock_target(snap)
    except PermissionDenied:
        finish(snap, "blocked")
        return
    job = (
        XDelivery.objects.select_for_update()
        .filter(
            pk=pk,
            actor_id=snap.actor_id,
            workspace_id=snap.workspace_id,
            organization_id=snap.organization_id,
            account=account,
            remote_id=grant.remote_id,
            generation=grant.generation,
            status="sending",
        )
        .first()
    )
    if not job:
        return
    if (
        len(job.attachment) != job.size
        or fingerprint(job.caption, job.attachment) != job.fingerprint
        or bool(job.size) != bool(job.mime)
        or (not job.size and not job.caption.strip())
    ):
        finish(job, "rejected")
        return
    started = False
    try:
        token = fresh_token(account, grant)
        if job.size:
            job.media_id, delay = api.prepare_media(job, token)
            if delay:
                if job.media_checks >= 8:
                    finish(job, "media_failed")
                    return
                XDelivery.objects.filter(pk=pk).update(
                    status="processing",
                    media_id=job.media_id,
                    media_checks=job.media_checks + 1,
                    retry_at=timezone.now() + timedelta(seconds=delay),
                    claimed_at=None,
                )
                return
        started = True
        mid = api.create(job, token)
    except api.XError as exc:
        rejected(job, account, grant, exc, started)
    except Exception:
        finish(job, "unknown" if started else "media_failed")
    else:
        finish(job, "published", post_id=mid, media_id=job.media_id)


def run_due():
    now = timezone.now()
    XFlow.objects.filter(expires_at__lte=now).delete()
    XDelivery.objects.filter(status="sending", claimed_at__lt=now - timedelta(minutes=5)).update(
        status="unknown", completed_at=now, attachment=b"", size=0
    )
    if not enabled():
        return
    pk = due().order_by("due_at", "created_at").values_list("pk", flat=True).first()
    if pk and claim(pk):
        deliver(pk)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="8/m", method="POST", block=True)
@transaction.atomic(durable=True)
@sensitive_variables()
def sync(request, workspace_id, account_id, delivery_id):
    if not settings.STUDIO_X_METRICS_ENABLED or not available(request.workspace.organization_id):
        raise Http404
    if request.POST.getlist("confirm") != ["read"]:
        return HttpResponse(status=400)
    snap = get_object_or_404(
        XDelivery.objects.defer("attachment"),
        pk=delivery_id,
        account_id=account_id,
        workspace_id=workspace_id,
        organization_id=request.workspace.organization_id,
        status="published",
        post_id__isnull=False,
    )
    account, grant = lock_target(snap, request)
    job = get_object_or_404(
        XDelivery.objects.select_for_update().defer("attachment"),
        pk=delivery_id,
        post_id=snap.post_id,
        actor_id=snap.actor_id,
        account=account,
        remote_id=grant.remote_id,
        workspace_id=workspace_id,
        organization_id=grant.organization_id,
        status="published",
    )
    now = timezone.now()
    zh = is_chinese(request)
    if any(t and t > now for t in (grant.metrics_after, grant.retry_at, job.read_after)):
        return HttpResponse(
            "同步间隔未到，未请求 X。" if zh else "Still cooling down. No X request was made.", status=429
        )
    # Serialize all chargeable reads; page views never touch the network.
    grant.metrics_after = now + timedelta(minutes=1)
    grant.save(update_fields=["metrics_after"])
    job.read_after = now + timedelta(minutes=15)
    try:
        token = fresh_token(account, grant)
        result = api.metrics(token, job)
    except Exception as error:
        reason = error.reason if isinstance(error, api.XError) else "invalid"
        if reason == "revoked":
            invalidate(account, grant)
        elif isinstance(error, api.XError) and reason == "limited":
            wait_for(grant, error.wait)
        job.sync_status = reason
    else:
        job.metrics = result
        job.synced_at = timezone.now()
        job.sync_status = "synced"
    job.save(update_fields=["metrics", "synced_at", "sync_status", "read_after"])
    return protected(redirect("social_accounts:x_publish", workspace_id=workspace_id, account_id=account_id))
