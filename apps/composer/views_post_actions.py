"""Composer platform transition, autosave, preview, drafts, delete, and clone endpoints."""

import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST

from apps.common.validators import parse_and_truncate_tag_string
from apps.members.decorators import can_edit_post, membership_permissions, require_permission, require_post_edit
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import page as inbox_page

from . import editor_sheet, telegram_guard
from .models import PlatformPost, Post, PostMedia
from .services import _require_approval_gate_passes
from .views_guards import (
    _PUBLISHER_ONLY_TARGETS,
    _base_content_snapshot,
    _get_account_scope,
    _is_readonly_write,
    _locked_shared_edit,
    _protect_other_reviews,
    _revert_approved_to_review,
    _shared_review_error,
    _sync_parent_schedule,
    _unschedule_drafted_child,
)
from .views_helpers import _account_caption, _get_workspace, _is_valid_uuid, _parse_selected_account_ids


@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def transition_platform_post(request, workspace_id, post_id, platform_post_id):
    """Transition a single PlatformPost to a target editorial status.

    Used by the composer's per-account chip menu so the user can take a single
    social account in/out of draft, schedule, etc. without affecting siblings.
    Permission rules mirror save_post: the caller must be able to edit the post
    at all, ``approve_posts`` is required for any approval-stage target, and
    ``publish_directly`` for scheduled.
    """
    workspace = _get_workspace(request, workspace_id)
    parent = get_object_or_404(Post.objects.select_for_update(), pk=post_id, workspace=workspace)
    pp = get_object_or_404(
        PlatformPost.objects.select_for_update(of=("self",)).select_related("post", "social_account"),
        id=platform_post_id,
        post=parent,
        social_account__workspace=workspace,
    )
    require_post_edit(request, pp.post)
    target = (request.POST.get("target_status") or "").strip()
    if not target:
        return JsonResponse({"error": "target_status required"}, status=400)
    if target in _PUBLISHER_ONLY_TARGETS:
        return JsonResponse({"error": f"A post can't be marked {target} by hand."}, status=400)

    perms = membership_permissions(request)
    approval_states = {"approved", "pending_review", "pending_client", "changes_requested", "rejected"}
    if target in ("scheduled", "publishing") and not perms.get("publish_directly", False):
        raise PermissionDenied("You do not have permission to schedule this post.")
    if target in approval_states and not perms.get("approve_posts", False) and target != "pending_review":
        raise PermissionDenied("You do not have permission to make approval decisions.")

    if pp.status == target:
        return JsonResponse({"ok": True, "status": pp.status, "noop": True})
    if (
        target in approval_states - {"pending_review"}
        and workspace.approval_workflow_mode == "required_internal_and_client"
    ):
        return telegram_guard.reject(
            request, "Use the approvals list for this review stage.", "请在审批列表中处理当前审核阶段。"
        )
    if target in approval_states - {"pending_review"} and pp.social_account.platform == "telegram":
        # Only a versioned approval action may advance a channel decision.
        return telegram_guard.review_error(request)

    if target in ("scheduled", "publishing"):
        # A draft has not been through review. Where the workspace requires
        # approval, committing one straight to the publisher would skip it —
        # the same gate the REST /schedule route applies via the service.
        # ``approved`` (and a ``failed`` retry, which got there via publishing)
        # has passed the gate already.
        if pp.status == "draft":
            try:
                _require_approval_gate_passes(workspace)
            except ValueError as exc:
                return JsonResponse({"error": str(exc)}, status=400)
        # save_post's own checks never see this endpoint: it moves one row
        # straight to the publisher, so a failed image-only TikTok row could
        # otherwise be "retried" into the same failure.
        try:
            from . import views as _composer_views

            _composer_views.require_publishable(pp)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    if target == "draft":
        try:
            pp.transition_to("draft")
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        _unschedule_drafted_child(pp)
        return JsonResponse({"ok": True, "status": pp.status, "platform_post_id": str(pp.id)})

    publish_at = None
    if target == "scheduled":
        # The publisher only picks a scheduled row whose own time, or else the
        # parent's, is due; one with neither is never published. Take the
        # child's time, then the post's, then the draft-stage proposal (which
        # is where a chip-drafted child's time is kept). A failed row with no
        # time is a retry, so it goes now.
        publish_at = pp.scheduled_at or pp.post.scheduled_at or pp.post.proposed_publish_at
        if publish_at is None and pp.status == "failed":
            publish_at = timezone.now()
        if publish_at is None:
            return JsonResponse(
                {"error": "Pick a publish time in the composer before scheduling this post."}, status=400
            )

    try:
        pp.transition_to(target)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    update_fields = [*PlatformPost.TRANSITION_FIELDS, "updated_at"]
    if publish_at is not None and pp.scheduled_at is None:
        # Pin the time on the child instead of leaning on the parent's.
        pp.scheduled_at = publish_at
        update_fields.append("scheduled_at")
    with transaction.atomic():
        pp.save(update_fields=update_fields)
        if target == "scheduled":
            # Also drops the now-obsolete proposal once a committed time exists.
            _sync_parent_schedule(pp.post)
        # Committing a child to publishing obsoletes any draft-stage proposal.
        if pp.post.proposed_publish_at is not None:
            pp.post.proposed_publish_at = None
            pp.post.save(update_fields=["proposed_publish_at", "updated_at"])
    return JsonResponse({"ok": True, "status": pp.status, "platform_post_id": str(pp.id)})


@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def autosave(request, workspace_id, post_id=None):
    """Auto-save endpoint called every 30 seconds via HTMX.

    On first save for a new post (no post_id), creates the draft and returns
    an HX-Trigger with the new post ID so the client can switch the autosave
    URL to the edit endpoint, preventing duplicate drafts on subsequent ticks.
    """
    workspace = _get_workspace(request, workspace_id)
    inbox_page.validate_form(request, workspace, post_id)

    conflict = editor_sheet.claim(request, workspace, post_id)
    if conflict is not None:
        return conflict
    is_new = False
    orig_content = None
    if post_id:
        post = get_object_or_404(Post.objects.select_for_update(), id=post_id, workspace=workspace)
        # Enforce edit permissions on existing posts
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        # A published post is read-only: silently stop saving rather than
        # overwriting live content every 30 seconds. This returns 200 with the
        # indicator markup on purpose — the response swaps into #autosave-status,
        # so a 4xx here would fire the global error toast on every tick.
        if _is_readonly_write(request, post):
            return HttpResponse('<span class="text-xs text-gray-400">Read-only — not saved</span>')
        orig_content = _base_content_snapshot(post)
    else:
        # Check if a previous autosave already created a draft for this session
        # by looking for the post_id passed from the client
        client_post_id = request.POST.get("_autosave_post_id", "").strip()
        if client_post_id:
            try:
                post = Post.objects.select_for_update().get(id=client_post_id, workspace=workspace)
                require_post_edit(request, post)
                if _is_readonly_write(request, post):
                    return HttpResponse(status=409)
                orig_content = _base_content_snapshot(post)
            except Post.DoesNotExist:
                post = Post(workspace=workspace, author=request.user)
                is_new = True
        else:
            post = Post(workspace=workspace, author=request.user)
            is_new = True

    if not is_new:
        stale = editor_sheet.stale(request, post, continuing_text=not post_id)
        if stale is not None:
            return stale
    # Snapshot before applying the form so an unchanged tick writes nothing.
    orig_snapshot = (
        (post.title, post.caption, post.first_comment, post.internal_notes, tuple(post.tags or []))
        if not is_new
        else None
    )

    for field in ("title", "caption", "first_comment", "internal_notes"):
        if field in request.POST:
            setattr(post, field, request.POST.get(field, ""))
    if "tags" in request.POST:
        post.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    # A picker change is a staged choice, not a save command. Autosave must never
    # create or delete delivery rows: only the explicit save endpoints commit
    # ``selected_accounts`` (see save_post_edit). Otherwise opening an editable
    # post, clearing the picker and waiting for the 30-second tick would silently
    # drop committed deliveries while the user touched nothing.
    pending_ids = editor_sheet.pending(request, workspace) if is_new else []
    same = (post.title, post.caption, post.first_comment, post.internal_notes, tuple(post.tags or []))
    scope = _get_account_scope(request)
    selected = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not is_new:
        if scope and orig_content != _base_content_snapshot(post) and _protect_other_reviews(post, scope):
            return _shared_review_error(request)
        if _locked_shared_edit(post, orig_content):
            return telegram_guard.frozen_error(request)
        if orig_content and orig_content[1] != post.caption and telegram_guard.has_locked_channel(post):
            return telegram_guard.frozen_error(request)
        if editor_sheet.tracks_channel(post, selected):
            current = [
                row.media_asset for row in post.media_attachments.select_for_update().select_related("media_asset")
            ]
            if not editor_sheet.saved_media_match(request, post, current):
                return telegram_guard.missing_media(request)
    else:
        if hasattr(request, "composer_new_id"):
            post.pk = request.composer_new_id
    previous_state = post.editor_state
    if not is_new and "media" not in (previous_state or {}):
        # Seed the first attachment baseline even when the text didn't change.
        # A cascade in the media library must not turn a saved photo into text.
        existing_ids = editor_sheet.media_ids(post)
        if existing_ids:
            editor_sheet.remember(post, existing_ids, passive=True)
    baseline = post.editor_state
    edits = editor_sheet.autosave_captions(request, post, selected, scope)
    if edits is None:
        return telegram_guard.frozen_error(request)
    if is_new and not any(same) and not pending_ids and not post.editor_state:
        return HttpResponse('<span class="text-xs text-gray-400">Nothing to save yet</span>')
    if not is_new and same == orig_snapshot and not edits and baseline == post.editor_state:
        if previous_state != baseline:
            # Lazy media metadata is not a user edit. Do not claim the writer,
            # advance the business timestamp, or invalidate another document.
            post.save(update_fields=["editor_state"])
        return _autosaved(request, post, False)
    staged = telegram_guard.staged_assets(workspace, pending_ids) if pending_ids else []
    if staged is None:
        return telegram_guard.missing_media(request)
    if is_new and (staged or editor_sheet.native(request)):
        editor_sheet.remember(post, pending_ids)
    editor_sheet.mark_writer(request, post)
    post.save()
    for edited in edits:
        edited.save(update_fields=["platform_specific_caption", "updated_at"])

    media_swap = ""
    if is_new and staged:
        for idx, asset in enumerate(staged):
            PostMedia.objects.create(post=post, media_asset=asset, position=idx)
        editor_sheet.consume(request, workspace, pending_ids)
        markup = render_to_string(
            "composer/partials/media_list.html",
            {
                "media_attachments": post.media_attachments.select_related("media_asset"),
                "post": post,
                "workspace": workspace,
            },
            request=request,
        )
        media_swap = f'<div id="media-list" hx-swap-oob="innerHTML">{markup}</div>'

    # Option A: an autosave that changed an approved post's content reverts it to
    # pending_review so edited content can't publish without a fresh review.
    if orig_content is not None and _base_content_snapshot(post) != orig_content:
        _revert_approved_to_review(post, orig_content)

    return _autosaved(request, post, is_new, media_swap)


def _autosaved(request, post, is_new, media_swap=""):
    from apps.ui_zh.language import is_chinese

    target = reverse("composer:compose_edit", args=[post.workspace_id, post.pk])
    detail = {
        "postId": str(post.pk),
        "isNew": is_new,
        **(inbox_page.continuation(request, post.workspace, post) if is_new else {}),
    }
    if is_new:
        detail["reopen"] = target
    label = "重新打开草稿" if is_chinese(request) else "Reopen draft"
    saved = "已保存" if is_chinese(request) else "Saved"
    link = format_html('<a class="underline" data-reopen-draft href="{}">{}</a>', target, label)
    return HttpResponse(
        f'<span class="text-xs text-gray-400">{saved} {timezone.now().strftime("%H:%M")}</span> {link}{media_swap}',
        headers={"HX-Trigger": json.dumps({"autosaved": detail})},
    )


@login_required
@require_permission("create_posts")
@require_POST
def preview(request, workspace_id):
    """Live preview endpoint - renders platform-specific preview from form state.

    Called via HTMX with debounced POST from the composer.
    Stateless - no DB queries except social account lookup.
    """
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "")
    caption = request.POST.get("caption", "")
    first_comment = request.POST.get("first_comment", "")
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))

    # Build preview data per platform
    previews = []
    if selected_ids:
        accounts = SocialAccount.objects.filter(
            id__in=selected_ids,
            workspace=workspace,
        ).order_by("platform")
        for account in accounts:
            override_title_key = f"override_title_{account.id}"
            effective_title = request.POST.get(override_title_key, "") or title
            override_key = f"override_caption_{account.id}"
            override = _account_caption(request.POST, str(account.pk), account.platform, None)
            effective_caption = caption if override is None else override
            effective_comment = first_comment
            if account.platform == "youtube":
                effective_caption = request.POST.get(override_key, caption)
                effective_comment = request.POST.get(f"override_comment_{account.id}", first_comment)
                if request.POST.get(f"yt_first_comment_{account.id}") == "no":
                    effective_comment = ""
            char_limit = account.char_limit
            # Counted after escaping, so the badge matches what gets published.
            char_count = account.caption_wire_length(effective_caption)
            field_config = account.field_config
            previews.append(
                {
                    "account": account,
                    "title": effective_title,
                    "caption": effective_caption,
                    "first_comment": effective_comment,
                    "char_count": char_count,
                    "char_limit": char_limit,
                    "is_over_limit": char_count > char_limit,
                    "truncated_caption": effective_caption[:char_limit]
                    if len(effective_caption) > char_limit
                    else effective_caption,
                    "needs_title": field_config["needs_title"],
                }
            )

    # Gather media for preview - check pending session media or post attachments
    from apps.media_library.models import MediaAsset

    media_items = []
    post_id_str = request.POST.get("_autosave_post_id", "").strip() or request.POST.get("_preview_post_id", "").strip()

    if post_id_str and _is_valid_uuid(post_id_str):
        try:
            post_obj = Post.objects.get(id=post_id_str, workspace=workspace)
            if can_edit_post(request, post_obj):
                for att in post_obj.media_attachments.select_related("media_asset").all():
                    asset = att.media_asset
                    media_items.append(
                        {
                            "url": asset.file.url if asset.file else "",
                            "is_video": asset.is_video,
                            "filename": asset.filename,
                        }
                    )
        except (Post.DoesNotExist, ValidationError):
            pass

    if not media_items and not post_id_str:
        pending_ids = editor_sheet.pending(request, workspace)
        if pending_ids:
            choices = MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).filter(
                id__in=pending_ids
            )
            by_id = {str(item.pk): item for item in choices}
            for picked in pending_ids:
                if picked not in by_id:
                    continue
                asset = by_id[picked]
                media_items.append(
                    {
                        "url": asset.file.url if asset.file else "",
                        "is_video": asset.is_video,
                        "filename": asset.filename,
                    }
                )

    if media_items:
        for row in previews:
            if row["account"].platform == "telegram":
                row.update(
                    char_limit=1024, is_over_limit=row["char_count"] > 1024, truncated_caption=row["caption"][:1024]
                )
    return render(
        request,
        "composer/partials/preview_panel.html",
        {
            "previews": previews,
            "workspace": workspace,
            "media_items": media_items,
        },
    )


@login_required
@require_GET
def drafts_list(request, workspace_id):
    """Use the per-account Publish drafts list, including mixed-status posts."""
    from apps.calendar.views import calendar_view

    return calendar_view(request, workspace_id, mode="list", tab="drafts")


@login_required
@require_permission("create_posts")
@require_POST
def post_delete(request, workspace_id, post_id):
    """Delete a post or a single platform post via HTMX.

    When an ``account`` query parameter is provided, only the PlatformPost for
    that social account is removed.  If it was the last PlatformPost the parent
    Post is deleted as well.  Without the parameter the entire Post (and all
    its PlatformPosts) is deleted.

    Deleting is editing: own posts need ``create_posts``, anyone else's
    ``edit_others_posts`` — the same rule the composer applies to opening them.
    """
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)
    require_post_edit(request, post)

    account_id = request.GET.get("account") or request.POST.get("account")
    if account_id and not _is_valid_uuid(account_id):
        # A malformed id would raise ValidationError in the UUIDField lookup (a 500).
        return HttpResponse("Invalid account.", status=400)
    if account_id:
        pp = get_object_or_404(PlatformPost, post=post, social_account_id=account_id)
        pp.delete()
        # If no platform posts remain, clean up the parent post too.
        if not post.platform_posts.exists():
            post.delete()
    else:
        post.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "postChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def clone_post_view(request, workspace_id, post_id):
    """Clone a post into a fresh draft (Clone / Repost) and open the copy.

    The composer makes published/publishing posts read-only; this is the escape
    hatch to repost — the duplicate starts as a draft with the same content but
    no schedule, so it can be edited and re-queued without touching the original.
    """
    from django.urls import reverse

    from apps.composer.services import clone_post

    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)

    new_post = clone_post(post, author=request.user)
    target = reverse("composer:compose_edit", kwargs={"workspace_id": workspace.id, "post_id": new_post.id})
    if request.htmx:
        return HttpResponse(status=204, headers={"HX-Redirect": target})
    return redirect(target)
