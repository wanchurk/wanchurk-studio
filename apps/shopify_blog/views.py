"""An isolated draft rehearsal. There are no merchant credentials or network clients here."""

from functools import wraps
from html import escape

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.members.decorators import skip_last_workspace_tracking

from . import editor, lifecycle
from .models import SandboxBlogTarget, SandboxDraft, SandboxDraftRequest, SandboxMerchant, SandboxSchedule
from .transport import DraftRejectedError, receive_hidden_draft


def has_sandbox_permission(request, workspace_id, permission):
    ws = getattr(request, "workspace", None)
    membership = getattr(request, "workspace_membership", None)
    org_member = getattr(request, "org_membership", None)
    return bool(
        request.user.is_authenticated
        and request.user.is_active
        and ws
        and ws.pk == workspace_id
        and membership
        and membership.workspace_id == ws.pk
        and membership.user_id == request.user.pk
        and org_member
        and org_member.organization_id == ws.organization_id
        and org_member.user_id == request.user.pk
        and (not membership.custom_role_id or membership.custom_role.organization_id == ws.organization_id)
        and membership.effective_permissions.get(permission)
    )


def sandbox_endpoint(method, permission, *, session_control=False):
    def decorate(view):
        checked_method = require_http_methods([method])(lifecycle.guard(view, session_control=session_control))

        @skip_last_workspace_tracking
        @never_cache
        @wraps(view)
        def handle(request, workspace_id, **kwargs):
            if not settings.STUDIO_SHOPIFY_BLOG_SANDBOX_ENABLED:
                raise Http404
            ws = request.workspace
            if not has_sandbox_permission(request, workspace_id, permission):
                raise PermissionDenied
            if ws.is_archived or ws.organization.deleted_at or ws.organization.is_deletion_pending:
                raise Http404
            return checked_method(request, ws, **kwargs)

        return handle

    return decorate


@sandbox_endpoint("GET", "create_posts")
@ensure_csrf_cookie
def catalog(request, workspace):
    rows = (
        SandboxBlogTarget.objects.filter(workspace=workspace, protected_fixture=True)
        .exclude(
            shop__in=SandboxMerchant.objects.filter(workspace=workspace)
            .exclude(principal=request.user, organization_id=workspace.organization_id)
            .values("shop")
        )
        .order_by("shop", "blog_id")
        .values("shop", "blog_id", "bound")
    )
    return JsonResponse({"mode": "synthetic", "targets": list(rows)})


@sandbox_endpoint("POST", "manage_social_accounts")
def bind(request, workspace, shop, blog_id):
    # Select a provisioned tuple; never accept a shop URL or create a target from the request.
    if (
        set(request.POST) - {"csrfmiddlewaretoken"}
        or request.FILES
        or request.content_type not in ("application/x-www-form-urlencoded", "multipart/form-data")
    ):
        return JsonResponse({"error": "unexpected_binding_input"}, status=400)
    if not SandboxBlogTarget.objects.filter(
        workspace=workspace, shop=shop, blog_id=blog_id, protected_fixture=True
    ).update(bound=True):
        raise Http404
    return JsonResponse({"mode": "synthetic", "bound": True})


@sandbox_endpoint("GET", "create_posts", session_control=True)
@ensure_csrf_cookie
def merchant_session(request, workspace, shop):
    return JsonResponse(lifecycle.session_data(request.sandbox_merchant))


def _change_session(request, active):
    if editor.form_keys(request, set()) != set() or lifecycle.REQUEST_ID in request.headers:
        return lifecycle.refused("unexpected_session_input", 400)
    return lifecycle.transition(request, request.sandbox_merchant, active=active)


@sandbox_endpoint("POST", "manage_social_accounts", session_control=True)
def authorize(request, workspace, shop):
    return _change_session(request, True)


@sandbox_endpoint("POST", "manage_social_accounts", session_control=True)
def revoke(request, workspace, shop):
    return _change_session(request, False)


@sandbox_endpoint("POST", "create_posts")
def reconcile(request, workspace, shop, blog_id, request_id):
    merchant = request.sandbox_merchant
    if merchant is None:
        raise Http404
    if editor.form_keys(request, set()) != set():
        return lifecycle.refused("unexpected_inquiry_input", 400)
    op = get_object_or_404(
        SandboxDraftRequest.objects.select_for_update(),
        pk=request_id,
        merchant=merchant,
        generation=merchant.generation,
        author=request.user,
        target__workspace=workspace,
        target__shop=shop,
        target__blog_id=blog_id,
        target__bound=True,
        target__protected_fixture=True,
    )
    return lifecycle.inquiry(op)


class DraftForm(forms.Form):
    title = forms.CharField(max_length=255)
    body = forms.CharField(max_length=32000)


@sandbox_endpoint("POST", "create_posts")
def create_draft(request, workspace, shop, blog_id):
    target = get_object_or_404(
        SandboxBlogTarget.objects.select_for_update(),
        workspace=workspace,
        shop=shop,
        blog_id=blog_id,
        protected_fixture=True,
        bound=True,
    )
    form = DraftForm(request.POST)
    if (
        request.FILES
        or set(request.POST) - {*form.fields, "csrfmiddlewaretoken"}
        or any(len(request.POST.getlist(k)) != 1 for k in form.fields)
        or not form.is_valid()
    ):
        return JsonResponse({"error": "invalid_draft_input"}, status=400)
    article = {
        "blogId": f"gid://shopify/Blog/{target.blog_id}",
        "author": {"name": "Studio sandbox"},
        "title": form.cleaned_data["title"],
        "body": escape(form.cleaned_data["body"]),
        "isPublished": False,
    }
    try:
        if request.sandbox_merchant is not None:
            return lifecycle.submit(request, target, article)
        draft = receive_hidden_draft(target, request.user, article)
    except DraftRejectedError:
        return JsonResponse({"error": "sandbox_draft_refused"}, status=409)
    return JsonResponse({"mode": "synthetic", "state": "hidden_draft", "id": str(draft.pk)}, status=201)


def _owned_draft(request, workspace, shop, blog_id, draft_id, *, lock=False):
    drafts = SandboxDraft.objects.select_related("target")
    return get_object_or_404(
        drafts.select_for_update() if lock else drafts,
        pk=draft_id,
        author=request.user,
        target__workspace=workspace,
        target__shop=shop,
        target__blog_id=blog_id,
        target__bound=True,
        target__protected_fixture=True,
    )


@sandbox_endpoint("GET", "create_posts")
def read_draft(request, workspace, shop, blog_id, draft_id):
    draft = _owned_draft(request, workspace, shop, blog_id, draft_id)
    cover = editor.cover_state(draft, workspace)
    return JsonResponse(
        {
            "mode": "synthetic",
            "state": "hidden_draft",
            "id": str(draft.pk),
            "article": draft.article_input,
            "editor": {
                "seo_title": draft.seo_title,
                "seo_description": draft.seo_description,
                "cover_status": cover,
                "cover_asset_id": str(draft.cover_asset_id) if cover == "verified" else None,
                "cover_sha256": draft.cover_sha256 if cover == "verified" else None,
            },
            "local_schedule": editor.schedule_payload(SandboxSchedule.objects.filter(draft=draft).first()),
        }
    )


@sandbox_endpoint("POST", "create_posts")
@transaction.atomic
def edit_draft(request, workspace, shop, blog_id, draft_id):
    draft = _owned_draft(request, workspace, shop, blog_id, draft_id, lock=True)
    form = editor.EditorForm(request.POST)
    keys = editor.form_keys(request, set(form.fields))
    if not keys or not form.is_valid():
        return JsonResponse({"error": "invalid_editor_input"}, status=400)
    fields = []
    if "cover_asset_id" in keys:
        asset_id = form.cleaned_data["cover_asset_id"]
        digest = editor.verified_cover_digest(workspace, asset_id, lock=True) if asset_id else ""
        if digest is None:
            return JsonResponse({"error": "cover_unavailable"}, status=400)
        draft.cover_asset_id = asset_id
        draft.cover_sha256 = digest
        fields.extend(["cover_asset_id", "cover_sha256"])
    for key in ("seo_title", "seo_description"):
        if key in keys:
            setattr(draft, key, form.cleaned_data[key])
            fields.append(key)
    draft.save(update_fields=fields)
    return JsonResponse({"mode": "synthetic", "id": str(draft.pk), "state": "hidden_draft"})


@sandbox_endpoint("POST", "create_posts")
@transaction.atomic
def schedule_draft(request, workspace, shop, blog_id, draft_id):
    draft = _owned_draft(request, workspace, shop, blog_id, draft_id, lock=True)
    if editor.form_keys(request, {"local_time"}) != {"local_time"}:
        return JsonResponse({"error": "invalid_schedule_input"}, status=400)
    if SandboxSchedule.objects.filter(draft=draft).exists():
        return JsonResponse({"error": "already_scheduled_locally"}, status=409)
    try:
        zone = editor.merchant_zone(draft.target)
        due = editor.merchant_due(request.POST["local_time"], zone)
    except editor.ScheduleInputError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    if editor.cover_state(draft, workspace, lock=True) == "unavailable":
        return JsonResponse({"error": "cover_unavailable"}, status=409)
    plan = SandboxSchedule.objects.create(draft=draft, due_utc=due, timezone_name=zone)
    return JsonResponse(
        {"mode": "synthetic", "state": "hidden_draft", "local_schedule": editor.schedule_payload(plan)}, status=201
    )


@sandbox_endpoint("POST", "create_posts")
@transaction.atomic
def cancel_schedule(request, workspace, shop, blog_id, draft_id, schedule_id):
    draft = _owned_draft(request, workspace, shop, blog_id, draft_id, lock=True)
    if editor.form_keys(request, set()) != set():
        return JsonResponse({"error": "unexpected_cancel_input"}, status=400)
    # A stale tab cannot cancel a replacement schedule, another author's draft, or a sibling blog.
    removed, _ = SandboxSchedule.objects.filter(pk=schedule_id, draft=draft).delete()
    if not removed:
        return JsonResponse({"error": "schedule_not_current"}, status=409)
    return JsonResponse({"mode": "synthetic", "state": "hidden_draft", "local_schedule": None})
