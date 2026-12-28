"""Independent, CSRF-protected editor action. No direct publishing or draft mutation."""

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.decorators import ratelimit

from apps.members.decorators import require_permission, skip_last_workspace_tracking
from apps.social_accounts.models import SocialAccount
from apps.ui_zh.language import is_chinese

from . import page
from .consent import available, check
from .models import Transfer
from .selection import PERMISSIONS, SelectionError, editor_proof, enqueue, prepare


def cards(request, workspace, accounts, post):
    if not available(workspace.organization_id) or not request.is_secure() or not request.session.session_key:
        return []
    permitted = workspace.approval_workflow_mode in ("none", "optional") and all(
        request.workspace_membership.effective_permissions.get(key) is True for key in PERMISSIONS
    )
    items = []
    original = str(post.pk) if post else ""
    marker = page.issue(request, workspace) if permitted and not post else ""
    tab = page.decode(request, workspace, marker)[0] if marker else original
    for account in accounts:
        if account.platform != "tiktok" or account.workspace_id != workspace.pk:
            continue
        item = {"account": account, "permitted": permitted, "proof": "", "page": marker}
        if permitted:
            try:
                channel, gen = check(account)
            except PermissionDenied:
                pass
            else:
                item["proof"] = signing.dumps(
                    [original, editor_proof(request, account, channel, gen, original), tab], salt="tt-inbox-editor"
                )
        items.append(item)
    return items


def allowed(request, workspace_id):
    ws = request.workspace
    if not (
        request.is_secure()
        and request.session.session_key
        and ws.pk == workspace_id
        and available(ws.organization_id)
        and not ws.is_archived
        and not ws.organization.deleted_at
        and not ws.organization.deletion_requested_at
        and request.user.org_memberships.filter(organization_id=ws.organization_id).exists()
    ):
        raise Http404
    return ws


def respond(request, workspace_id, account_id, *, commit):
    allowed(request, workspace_id)
    try:
        if not commit:
            return JsonResponse(prepare(request, account_id))
        transfer = enqueue(request, account_id)
    except SelectionError:
        return JsonResponse({"error": "selection"}, status=400)
    if not transfer:
        return JsonResponse({"error": "duplicate"}, status=409)
    return JsonResponse({"state": "queued"}, status=202)


@skip_last_workspace_tracking
@login_required
@require_permission("create_posts")
@require_POST
@never_cache
@ratelimit(key="user", rate="30/m", block=True)
def preview(request, workspace_id, account_id):
    return respond(request, workspace_id, account_id, commit=False)


@skip_last_workspace_tracking
@login_required
@require_permission("create_posts")
@require_POST
@never_cache
@ratelimit(key="user", rate="30/m", block=True)
def send(request, workspace_id, account_id):
    return respond(request, workspace_id, account_id, commit=True)


MESSAGES = {
    "queued": ("已排队，尚未上传", "Queued, not uploaded yet"),
    "initializing": ("正在申请上传地址", "Preparing the transfer"),
    "uploading": ("正在上传，请勿重复发送", "Uploading. Do not resend."),
    "processing": ("TikTok 处理中，请勿重复发送", "Processing on TikTok. Do not resend."),
    "inbox": ("已发至 TikTok 收件箱，待本人完成", "Sent to TikTok inbox. Finish in the TikTok app."),
    "completed": ("已由本人在 TikTok 完成操作，非 Studio 直发", "Completed in TikTok, not a Studio Direct Post."),
    "failed": ("TikTok 报告传输失败，未自动重传", "TikTok reported a failed transfer. No automatic retry."),
    "blocked": (
        "未传输：权限、审批、素材或授权已变更",
        "Not transferred. Check permissions, approvals, video or connection.",
    ),
    "limited": ("TikTok 已限流或待处理草稿已达上限", "TikTok rate or pending draft limit reached."),
    "authorization": (
        "上传授权不可用，请核对 video.upload 权限",
        "Upload authorization unavailable. Check video.upload.",
    ),
    "unknown": (
        "结果未确认，请勿重传。请在 TikTok 查看通知。",
        "Unconfirmed. Check TikTok notifications. Do not upload again.",
    ),
}


@skip_last_workspace_tracking
@login_required
@require_permission("create_posts")
@require_GET
@never_cache
def history(request, workspace_id, account_id):
    ws = allowed(request, workspace_id)
    account = get_object_or_404(SocialAccount, workspace=ws, pk=account_id, platform="tiktok")
    from django.core.paginator import Paginator

    rows = (
        Transfer.objects.filter(
            workspace=ws, organization_id=ws.organization_id, account_id=account.pk, actor=request.user
        )
        .only("id", "state", "created_at", "reason")
        .order_by("-created_at")
    )
    page = Paginator(rows, 20).get_page(request.GET.get("page"))
    for row in page:
        row.label = MESSAGES.get(row.state, MESSAGES["unknown"])[0 if is_chinese(request) else 1]
    return render(
        request, "tiktok_inbox/history.html", dict(workspace=ws, workspace_id=ws.pk, account=account, page=page)
    )
