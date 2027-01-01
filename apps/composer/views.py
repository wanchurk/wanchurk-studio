"""Core editor views (compose, save_post) and compatibility exports for the Post Composer."""

import contextlib
import json
import uuid
from datetime import datetime

import httpx
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.media_library.validators import get_accepted_file_types
from apps.members.decorators import require_permission
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import page as inbox_page
from apps.ui_zh.middleware import lookup

from . import editor_sheet, telegram_guard
from .account_groups import groups_for
from .forms import PostForm
from .models import ContentCategory, PlatformPost, Post, Tag
from .services import require_publishable
from .views_catalog_csv import MAX_CSV_UPLOAD_BYTES, _sync_tags_to_model
from .views_feeds import _validate_rss_url
from .views_guards import (
    _DIRECT_SCHEDULE_ACTIONS,
    _QUEUE_FULL_MSG,
    _approval_gate_rejection,
    _base_content_snapshot,
    _capture_proposed_publish_at,
    _check_ordinary_material,
    _children_are_readonly,
    _combine_schedule_dt,
    _gated_children,
    _get_account_scope,
    _locked_shared_edit,
    _match_scope,
    _platform_status_map,
    _protect_other_reviews,
    _readonly_rejection,
    _revert_approved_to_review,
    _scoped_platform_post_ids,
    _shared_review_error,
    _sync_platform_posts,
    _transition_post_children,
)
from .views_helpers import (
    _PUBLISH_COMMITTING_ACTIONS,
    _composer_media_types,
    _get_workspace,
    _is_valid_uuid,
    _parse_selected_account_ids,
    _resolve_queues_for_post,
    _resolve_template_data,
    _save_version,
    _validate_pinterest_board_selection,
    _validate_required_media,
    _youtube_commit_error,
)
from .views_media_attach import _asset_in_use
from .views_post_actions import (
    autosave,
    clone_post_view,
    drafts_list,
    post_delete,
    preview,
    transition_platform_post,
)
from .views_unsplash import UNSPLASH_MAX_IMPORT

__all__ = [
    "MAX_CSV_UPLOAD_BYTES",
    "UNSPLASH_MAX_IMPORT",
    "_asset_in_use",
    "_composer_media_types",
    "_save_version",
    "_validate_rss_url",
    "autosave",
    "clone_post_view",
    "compose",
    "drafts_list",
    "httpx",
    "post_delete",
    "preview",
    "require_publishable",
    "save_post",
    "transition_platform_post",
]


@login_required
@require_permission("create_posts")
def compose(request, workspace_id, post_id=None):
    """Render the full-page composer for creating or editing a post."""
    workspace = _get_workspace(request, workspace_id)

    # ?account= scopes the composer to one connected account (calendar links).
    # Validate it up front: a malformed value must behave as "unscoped" rather
    # than leak into UUID lookups (ValidationError → 500) or the hidden
    # account_scope input the save endpoints trust.
    account_filter = request.GET.get("account", "").strip()
    if account_filter and not _is_valid_uuid(account_filter):
        account_filter = ""
    if (
        account_filter
        and not post_id
        and SocialAccount.objects.filter(workspace=workspace, pk=account_filter, platform="wordpress").exists()
    ):
        return redirect("social_accounts:wp_editor", workspace_id=workspace.pk, account_id=account_filter)
    if (
        account_filter
        and not post_id
        and SocialAccount.objects.filter(workspace=workspace, pk=account_filter, platform="x").exists()
    ):
        return redirect("social_accounts:x_publish", workspace_id=workspace.id, account_id=account_filter)
    if (
        account_filter
        and not post_id
        and SocialAccount.objects.filter(workspace=workspace, pk=account_filter, platform="discord").exists()
    ):
        return redirect("social_accounts:discord_publish", workspace_id=workspace.id, account_id=account_filter)

    # True when the Schedule Post panel is pre-filled from a draft's *proposed*
    # time rather than a committed schedule — the composer uses this to keep the
    # primary action as "Save Draft" instead of arming "schedule for real".
    schedule_prefill_is_proposed = False

    # Load existing post or prepare a blank one
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        # Enforce edit permissions: authors can edit their own posts,
        # but editing another user's post requires edit_others_posts.
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        form = PostForm(instance=post)
        # Prefer a committed schedule; fall back to a draft-stage proposal so
        # the Schedule Post panel shows whichever time the post carries.
        prefill_dt = post.scheduled_at or post.proposed_publish_at
        if prefill_dt:
            import zoneinfo

            tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
            local_dt = prefill_dt.astimezone(tz)
            form.initial["scheduled_date"] = local_dt.strftime("%Y-%m-%d")
            form.initial["scheduled_time"] = local_dt.strftime("%H:%M")
            schedule_prefill_is_proposed = post.scheduled_at is None
        # One fetch serves selected ids, extras, and the status checks below.
        platform_post_list = list(post.platform_posts.select_related("social_account"))
        # Matched strictly: the scoped form renders and selects only this account,
        # so an unmatched ?account= must select nothing. The read-only gate below
        # reuses the same match but falls back to every child — see _gated_children.
        scoped_platform_posts = _match_scope(platform_post_list, account_filter)
        selected_account_ids = [pp.social_account_id for pp in scoped_platform_posts]
        saved_channels = (post.editor_state or {}).get("captions", {})
        if saved_channels and not account_filter:
            selected_account_ids.extend(
                SocialAccount.objects.filter(workspace=workspace, pk__in=saved_channels.keys())
                .exclude(pk__in=selected_account_ids)
                .values_list("pk", flat=True)
            )
        media_attachments = post.media_attachments.select_related("media_asset").all()
        platform_extras = {str(pp.social_account_id): (pp.platform_extra or {}) for pp in platform_post_list}
        template_data = None
    else:
        post = None
        # Pre-fill scheduled date/time from query params (e.g. when coming from calendar "+" CTA)
        initial = {}
        qs_date = request.GET.get("scheduled_date")
        qs_time = request.GET.get("scheduled_time")
        if qs_date:
            with contextlib.suppress(ValueError):
                initial["scheduled_date"] = datetime.strptime(qs_date, "%Y-%m-%d").date().isoformat()
        if qs_time:
            parsed_time = None
            for fmt in ("%H:%M", "%H:%M:%S"):
                try:
                    parsed_time = datetime.strptime(qs_time, fmt).time()
                    break
                except ValueError:
                    continue
            if parsed_time is not None:
                initial["scheduled_time"] = parsed_time.strftime("%H:%M")
        # Resolve ?template=<id> into template_data (supports both built-in int IDs
        # and PostTemplate UUIDs). Seed caption so it pre-fills the form.
        template_data = _resolve_template_data(request.GET.get("template"), workspace)
        if template_data and template_data.get("caption"):
            initial["caption"] = template_data["caption"]
        form = PostForm(initial=initial)
        platform_post_list = []
        scoped_platform_posts = []
        selected_account_ids = []
        media_attachments = []
        platform_extras = {}

    # Clear any stale pending media from previous compose sessions.
    # Each compose page load starts fresh; the upload flow re-populates
    # the session as the user adds files.
    from apps.media_library.models import MediaAsset

    pending_assets = MediaAsset.objects.none()

    from apps.social_accounts.discord import available as discord_available
    from apps.social_accounts.wordpress import available as wp_available
    from apps.social_accounts.x_channel import available as x_available

    wp_channels = SocialAccount.objects.none()
    if not post_id and not account_filter and wp_available():
        wp_channels = SocialAccount.objects.filter(
            workspace=workspace,
            platform="wordpress",
            connection_status="connected",
            wordpressgrant__workspace_id=workspace.pk,
            wordpressgrant__organization_id=workspace.organization_id,
        ).order_by("account_name")
    x_channels = SocialAccount.objects.none()
    if not post_id and not account_filter and x_available(workspace.organization_id):
        x_channels = SocialAccount.objects.filter(
            workspace=workspace,
            platform="x",
            connection_status="connected",
            xgrant__workspace_id=workspace.pk,
            xgrant__organization_id=workspace.organization_id,
        ).order_by("account_name")
    discord_channels = SocialAccount.objects.none()
    if not post_id and not account_filter and discord_available():
        discord_channels = (
            SocialAccount.objects.for_workspace(workspace.id)
            .filter(
                platform="discord",
                connection_status="connected",
                discordgrant__workspace_id=workspace.id,
                discordgrant__organization_id=workspace.organization_id,
            )
            .order_by("account_name")
        )

    # Connected social accounts for this workspace
    social_accounts = (
        SocialAccount.objects.for_workspace(workspace.id)
        .exclude(platform__in=("discord", "x", "wordpress"))
        .filter(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        .order_by("platform", "account_name")
    )

    # When opening from calendar with a specific account, show only that account.
    if account_filter:
        social_accounts = social_accounts.filter(id=account_filter)
        if not post_id and social_accounts.exists():
            selected_account_ids = [account_filter]

    # An existing disconnected channel still needs its caption-mode field.
    # Preserve its editor metadata without offering it in the account picker.
    char_limits = {}
    editor_accounts = list(social_accounts)
    if post and selected_account_ids:
        editor_accounts.extend(
            SocialAccount.objects.filter(workspace=workspace, platform="telegram", pk__in=selected_account_ids).exclude(
                connection_status=SocialAccount.ConnectionStatus.CONNECTED
            )
        )
    for acc in editor_accounts:
        cfg = dict(acc.field_config)
        cfg["supports_first_comment"] = acc.supports_first_comment()
        # The label reaches Alpine as data and never becomes a text node, so the
        # render-time pass can't see it. Translate here, at the boundary.
        for label_key in ("title_label", "caption_label"):
            if label_key in cfg:
                cfg[label_key] = lookup(str(cfg[label_key]))
        char_limits[str(acc.id)] = {
            "platform": acc.platform,
            "limit": acc.char_limit,
            # Each of these costs two characters once the provider escapes it,
            # so the live counter can charge for them as the user types.
            "escaped_chars": acc.escaped_chars,
            "name": acc.account_name or acc.account_handle,
            "youtube_url": f"https://www.youtube.com/channel/{acc.account_platform_id}"
            if acc.platform == "youtube"
            else "",
            **cfg,
        }

    # Workspace defaults
    default_first_comment = workspace.default_first_comment
    default_hashtags = workspace.default_hashtags

    # Categories for dropdown
    categories = ContentCategory.objects.for_workspace(workspace.id)

    # Queues for "Add to Queue" action
    from apps.calendar.models import Queue

    queues = (
        Queue.objects.for_workspace(workspace.id).filter(is_active=True).select_related("social_account", "category")
    )

    # Permissions for action buttons
    membership = request.workspace_membership
    perms = membership.effective_permissions if membership else {}
    can_publish = perms.get("publish_directly", False)
    can_approve = perms.get("approve_posts", False)
    ws_role = membership.workspace_role if membership else None
    can_view_internal_notes = ws_role not in ("client", "viewer") if ws_role else True

    # "Read-only" describes what the composer is actually *showing*. Opened
    # scoped to one account (``?account=``) only that child's status counts, so
    # a failed channel on a partially-published post stays workable; unscoped,
    # the aggregate decides. Clone is the escape hatch for the published ones.
    # _gated_children, not the strict match: an ?account= that names no row on
    # this post falls back to every child rather than reading as "nothing here".
    post_is_readonly = post is not None and _children_are_readonly(_gated_children(platform_post_list, account_filter))

    # Scoped away from the live channels, the composer would otherwise give no
    # sign they exist — and the caption being edited is shared with them. Name
    # them so the edit isn't made in ignorance of an already-published channel.
    scoped_ids = {pp.id for pp in scoped_platform_posts}
    live_siblings = (
        [pp for pp in platform_post_list if pp.id not in scoped_ids and pp.status in PlatformPost.PROTECTED_STATUSES]
        if not post_is_readonly
        else []
    )

    # Approval workflow context
    workflow_mode = workspace.approval_workflow_mode
    # A read-only post is done with the workflow — neither button applies.
    show_resubmit_button = (
        not post_is_readonly
        and not any(pp.status == "draft" for pp in scoped_platform_posts)
        and any(pp.status in ("changes_requested", "rejected", "approved") for pp in scoped_platform_posts)
    )
    # Fresh drafts get "Submit for Approval"; posts already in the workflow
    # (changes-requested / rejected / approved-but-edited) get "Resubmit" instead.
    show_submit_button = workflow_mode != "none" and not show_resubmit_button and not post_is_readonly
    # Once the post is committed to publishing, the Schedule Post panel re-times
    # a live schedule; while still a draft it captures a *proposed* time on save.
    # Mirror _capture_proposed_publish_at's guard exactly (scheduled_at OR a
    # committed child) so the hint, the JS schedule-arming, and the save path
    # never disagree.
    post_is_scheduled = post is not None and (
        post.scheduled_at is not None
        or any(pp.status in ("scheduled", "publishing", "published") for pp in platform_post_list)
    )

    # Approval history and comments for existing posts
    approval_history = []
    post_comments = []
    latest_feedback = None
    if post:
        from apps.approvals.models import ApprovalAction

        # Show recent history (bounded) — a heavily-cycled post can accumulate
        # unboundedly many actions; 50 is plenty for the timeline.
        approval_history = list(
            ApprovalAction.objects.filter(post=post).select_related("user").order_by("-created_at")[:50]
        )
        # Most recent reviewer feedback to surface in the edit banner.
        latest_feedback = next(
            (a for a in approval_history if a.action in ("changes_requested", "rejected") and a.comment),
            None,
        )
        from apps.approvals.comments import get_comments_for_post

        post_comments = get_comments_for_post(post, request.user)

    # Workspace tags for the tag dropdown
    all_tags = Tag.objects.for_workspace(workspace.id)

    # Failed platform posts with an error message — shown as a banner so the
    # user can see why a publish failed before retrying.
    failed_platform_posts = [
        pp for pp in platform_post_list if pp.status == PlatformPost.Status.FAILED and pp.publish_error
    ]

    # A first comment that failed leaves the post itself published, so it never
    # shows up in the banner above — without this the post looks fully
    # successful while the comment is silently missing.
    failed_first_comments = [
        pp for pp in platform_post_list if pp.first_comment_status == PlatformPost.FirstCommentStatus.FAILED
    ]

    # Build media_items for the initial preview render
    media_items = []
    for att in media_attachments:
        asset = att.media_asset
        media_items.append(
            {
                "url": asset.file.url if asset.file else "",
                "is_video": asset.is_video,
                "filename": asset.filename,
            }
        )
    if not media_items:
        for asset in pending_assets:
            media_items.append(
                {
                    "url": asset.file.url if asset.file else "",
                    "is_video": asset.is_video,
                    "filename": asset.filename,
                }
            )

    # Resolve thumbnail/cover image URLs for per-account assets already saved
    thumb_ids = [
        extra.get("thumbnail_asset_id") for extra in platform_extras.values() if extra.get("thumbnail_asset_id")
    ]
    cover_ids = [
        extra.get("cover_image_asset_id") for extra in platform_extras.values() if extra.get("cover_image_asset_id")
    ]
    all_asset_ids = [aid for aid in thumb_ids + cover_ids if aid]
    asset_url_map = {}
    if all_asset_ids:
        for asset in MediaAsset.objects.filter(id__in=all_asset_ids, workspace=workspace):
            url = ""
            if asset.thumbnail:
                url = asset.thumbnail.url
            elif asset.file:
                url = asset.file.url
            asset_url_map[str(asset.id)] = url
    for _acc_id, extra in platform_extras.items():
        tid = extra.get("thumbnail_asset_id")
        if tid and tid in asset_url_map:
            extra["thumbnail_url"] = asset_url_map[tid]
        cid = extra.get("cover_image_asset_id")
        if cid and cid in asset_url_map:
            extra["cover_image_url"] = asset_url_map[cid]

    from apps.tiktok_inbox.views import cards

    inbox_cards = [] if post_is_readonly else cards(request, workspace, social_accounts, post)
    groups_ctx = groups_for(request, social_accounts, scoped=bool(account_filter), readonly=post_is_readonly)
    recovery = editor_sheet.recovery_state(post) if not post_is_readonly else ""
    context = {
        "workspace": workspace,
        "post": post,
        "form": form,
        "social_accounts": social_accounts,
        "composer_sheet": editor_sheet.issue(
            request,
            workspace,
            post,
            recovery=recovery,
            targets=selected_account_ids if post and not account_filter else (),
        ),
        "missing_draft_media": bool(recovery),
        "channel_review_required": any(
            pp.status in ("pending_review", "pending_client") for pp in scoped_platform_posts
        ),
        "discord_channels": discord_channels,
        "wp_channels": wp_channels,
        "x_channels": x_channels,
        "tiktok_inboxes": inbox_cards,
        "tiktok_inbox_sendable": any(item["proof"] for item in inbox_cards),
        "inbox_page": next((item["page"] for item in inbox_cards if item["proof"]), ""),
        "account_groups": groups_ctx["groups"],
        "can_manage_account_groups": groups_ctx["can_manage"],
        "account_groups_url": reverse("composer:account_groups", kwargs={"workspace_id": workspace.id}),
        "selected_account_ids": [str(aid) for aid in selected_account_ids],
        "platform_extras": platform_extras,
        "channel_titles": {
            str(row.social_account_id): row.platform_specific_title
            for row in scoped_platform_posts
            if row.platform_specific_title is not None
        },
        "channel_captions": {
            **(
                {
                    k: v
                    for k, v in saved_channels.items()
                    if v is not None and k in {str(i) for i in selected_account_ids}
                }
                if post
                else {}
            ),
            **{
                str(row.social_account_id): row.platform_specific_caption
                for row in scoped_platform_posts
                if row.platform_specific_caption is not None
            },
        },
        "youtube_overrides": {
            str(pp.social_account_id): {
                "title": pp.platform_specific_title or "",
                "caption": pp.platform_specific_caption,
                "first_comment": pp.platform_specific_first_comment,
            }
            for pp in scoped_platform_posts
            if pp.social_account.platform == "youtube"
            and (
                pp.platform_specific_title is not None
                or pp.platform_specific_caption is not None
                or pp.platform_specific_first_comment is not None
            )
        },
        "media_attachments": media_attachments,
        "media_items": media_items,
        "char_limits": char_limits,
        "default_first_comment": default_first_comment,
        "default_hashtags": json.dumps(default_hashtags),
        "can_publish": can_publish,
        "can_approve": can_approve,
        "can_view_internal_notes": can_view_internal_notes,
        "is_edit": post is not None,
        "schedule_prefill_is_proposed": schedule_prefill_is_proposed,
        "post_is_scheduled": post_is_scheduled,
        "post_is_readonly": post_is_readonly,
        "live_siblings": live_siblings,
        "categories": categories,
        "queues": queues,
        "template_data_json": json.dumps(template_data) if template_data else "null",
        "workflow_mode": workflow_mode,
        "show_submit_button": show_submit_button,
        "show_resubmit_button": show_resubmit_button,
        "approval_history": approval_history,
        "latest_feedback": latest_feedback,
        "post_comments": post_comments,
        "pending_assets": pending_assets,
        "all_tags": all_tags,
        # When opened scoped to one account (?account=), the form only renders
        # that account — the save endpoints use this to leave siblings alone.
        "account_scope": account_filter if (post_id and account_filter) else "",
        "failed_platform_posts": failed_platform_posts,
        "failed_first_comments": failed_first_comments,
        "unsplash_enabled": bool(settings.UNSPLASH_ACCESS_KEY and not post_is_readonly and perms.get("upload_media")),
        "unsplash_max_import": UNSPLASH_MAX_IMPORT,
        # The file picker offers what upload_media will accept (it validates by
        # the bytes, through the media library), not every image/* and video/*.
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    response = render(request, "composer/compose.html", context)
    if inbox_cards:
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "same-origin"
    return response


@login_required
@require_permission("create_posts")
@require_POST
@transaction.atomic
def save_post(request, workspace_id, post_id=None):
    """Save or update a post (draft, schedule, or publish action)."""
    workspace = _get_workspace(request, workspace_id)
    inbox_page.validate_form(request, workspace, post_id)
    conflict = editor_sheet.claim(request, workspace, post_id)
    if conflict is not None:
        return conflict
    action = request.POST.get("action", "save_draft")
    selected = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if SocialAccount.objects.filter(workspace=workspace, platform="wordpress", id__in=selected).exists():
        from apps.ui_zh.language import is_chinese

        return HttpResponse(
            "请使用 WordPress 文章编辑器。" if is_chinese(request) else "Use the WordPress article editor.", status=400
        )
    if SocialAccount.objects.filter(workspace=workspace, platform="x", id__in=selected).exists():
        from apps.ui_zh.language import is_chinese

        return HttpResponse(
            "请使用 X 专用编辑器。" if is_chinese(request) else "Use the dedicated X composer.", status=400
        )
    if SocialAccount.objects.filter(workspace=workspace, platform="discord", id__in=selected).exists():
        from apps.ui_zh.language import is_chinese

        return HttpResponse(
            "请使用 Discord 频道编辑器。" if is_chinese(request) else "Use the Discord channel composer.", status=400
        )

    if post_id:
        post = get_object_or_404(Post.objects.select_for_update(), id=post_id, workspace=workspace)
        # Enforce edit permissions: authors can edit their own, others need edit_others_posts
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        # Reject before the form binds, so an already-published post is never
        # mutated in memory. Catches every action, including the ``save_draft``
        # default a POST with no ``action`` falls back to.
        readonly_error = _readonly_rejection(request, post)
        if readonly_error is not None:
            return readonly_error
        stale = editor_sheet.stale(request, post)
        if stale is not None:
            return stale
        _orig_content = _base_content_snapshot(post)
        form = PostForm(request.POST, instance=post)
    else:
        _orig_content = None
        form = PostForm(request.POST)

    # Before anything is saved: a refused schedule must not half-apply.
    scope = _get_account_scope(request)
    if (
        scope
        and action in {"submit_for_approval", "resubmit_for_approval"}
        and (
            not post_id
            or len(selected) != 1
            or uuid.UUID(selected[0]) != uuid.UUID(scope)
            or not post.platform_posts.filter(social_account_id=scope).exists()
        )
    ):
        return HttpResponse(status=409)
    approval_error = _approval_gate_rejection(request, workspace, post_id, action)
    if approval_error is not None:
        return approval_error

    if SocialAccount.objects.filter(workspace=workspace, platform="youtube", pk__in=selected).exists():
        for field in ("title", "caption", "first_comment"):
            form.fields[field].strip = False
    if not form.is_valid():
        return JsonResponse({"errors": form.errors}, status=400)

    post = form.save(commit=False)
    post.workspace = workspace
    if post_id and scope and _orig_content != _base_content_snapshot(post) and _protect_other_reviews(post, scope):
        return _shared_review_error(request)
    if not post_id:
        post.author = request.user
        if hasattr(request, "composer_new_id"):
            post.pk = request.composer_new_id
    if post.editor_state and "captions" in post.editor_state:
        post.editor_state = {
            **post.editor_state,
            "captions": {k: v for k, v in post.editor_state["captions"].items() if scope and k != scope},
        }
    # Resolve both generations of form before *any* branch saves a parent.
    # Unrelated session picks must stay untouched, including on a full queue.
    is_commit = action in _PUBLISH_COMMITTING_ACTIONS
    assets = editor_sheet.submission_assets(request, post, workspace)

    pinterest_board_error = _validate_pinterest_board_selection(request, post, workspace)
    if pinterest_board_error is not None:
        return pinterest_board_error

    media_error = _validate_required_media(request, post, workspace, action)
    if media_error is not None:
        return media_error
    if assets is None or (is_commit and not editor_sheet.usable(assets)):
        is_channel = SocialAccount.objects.filter(workspace=workspace, platform="telegram", pk__in=selected).exists()
        return telegram_guard.missing_media(request, channel=is_channel)
    uploads = [] if post_id else assets
    editor_sheet.mark_writer(request, post)

    channel_queues = (
        _resolve_queues_for_post(request.POST.get("queue_id"), workspace, request.POST)
        if action in {"add_to_queue", "add_to_queue_priority"}
        else []
    )
    channel_error = telegram_guard.check_form(
        request,
        post,
        workspace,
        _orig_content,
        direct=action in _DIRECT_SCHEDULE_ACTIONS,
        committing=is_commit,
        assets=assets,
        ids=_parse_selected_account_ids(request.POST.get("selected_accounts", "")),
        scope=_get_account_scope(request),
        queues=channel_queues,
    )
    if channel_error is not None:
        return channel_error
    if post_id and _locked_shared_edit(post, _orig_content):
        return telegram_guard.frozen_error(request)
    ordinary_error = _check_ordinary_material(request, post, selected, _orig_content)
    if ordinary_error is not None:
        return ordinary_error

    youtube_error = _youtube_commit_error(request, workspace, selected, post, action)
    if youtube_error is not None:
        return youtube_error

    # Handle action — note that Post itself no longer carries an editorial
    # status: every transition below operates on the PlatformPost children,
    # which is why we sync those before/after running it.
    pending_target = None  # what to transition existing children to after sync
    initial_status = "draft"  # default status for newly created PlatformPosts

    if action == "schedule":
        aware_dt = _combine_schedule_dt(
            workspace,
            form.cleaned_data.get("scheduled_date"),
            form.cleaned_data.get("scheduled_time"),
        )
        if aware_dt:
            if aware_dt <= timezone.now():
                return JsonResponse(
                    {"errors": {"schedule": "Scheduled time must be in the future."}},
                    status=400,
                )
            post.scheduled_at = aware_dt
            # A committed schedule supersedes any draft-stage proposal.
            post.proposed_publish_at = None
            # Propagate the manually chosen time to every PlatformPost so all
            # selected platforms publish at the same moment.
            post._schedule_propagate_dt = aware_dt  # handled after post.save()
            pending_target = "scheduled"
            initial_status = "scheduled"
        else:
            return JsonResponse({"errors": {"schedule": "Date and time required."}}, status=400)
    elif action == "publish_now":
        # Server-side permission check - only roles with publish_directly can bypass approval
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if not perms.get("publish_directly", False):
            raise PermissionDenied("You do not have permission to publish directly.")
        now_dt = timezone.now()
        post.scheduled_at = now_dt
        post.proposed_publish_at = None
        post._schedule_propagate_dt = now_dt  # handled after post.save()
        pending_target = "scheduled"
        initial_status = "scheduled"
    elif action == "add_to_queue":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queues = channel_queues
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        # Queueing assigns real per-platform slots below — drop any proposal.
        post.proposed_publish_at = None
        post.save()
        # Ensure PlatformPost rows exist for every selected account before the
        # queue service writes per-platform scheduled_at values.
        telegram_guard.attach_first_uploads(request, post, uploads, queued=True)
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        # "Next Available" always places the post in the queue's soonest open
        # slot. It deliberately ignores the Schedule-panel date/time: those
        # inputs are prefilled from the post's own scheduled_at/proposed time
        # when editing, and treating them as a floor would push the post past
        # the true next slot.
        try:
            # One transaction across every queue: if a later queue is full, the
            # earlier queues' slot writes roll back instead of leaving a child
            # half-queued.
            with transaction.atomic():
                for q in queues:
                    add_to_queue(post, q)
                # Transition every child whose scheduled_at was filled in.
                _transition_post_children(post, "scheduled", only=_scoped_platform_post_ids(request, post))
        except QueueFullError:
            # The sheet UUID must be reusable. Roll back parent, post media,
            # deliveries and all slot assignments, not just the last queue.
            transaction.set_rollback(True)
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        if uploads:
            editor_sheet.consume(request, workspace, [str(asset.pk) for asset in uploads])
        _save_version(post, request.user)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "add_to_queue_priority":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queues = channel_queues
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        # Queueing assigns real per-platform slots below — drop any proposal.
        post.proposed_publish_at = None
        post.save()
        telegram_guard.attach_first_uploads(request, post, uploads, queued=True)
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        try:
            # One transaction across every queue (see add_to_queue above).
            with transaction.atomic():
                for q in queues:
                    add_to_queue(post, q, priority=True)
                _transition_post_children(post, "scheduled", only=_scoped_platform_post_ids(request, post))
        except QueueFullError:
            # The sheet UUID must be reusable. Roll back parent, post media,
            # deliveries and all slot assignments, not just the last queue.
            transaction.set_rollback(True)
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        if uploads:
            editor_sheet.consume(request, workspace, [str(asset.pk) for asset in uploads])
        _save_version(post, request.user)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action in {"submit_for_approval", "resubmit_for_approval"}:
        # Save post first so it has a PK, then delegate to approval service
        _capture_proposed_publish_at(post, post_id, workspace, form, clear_when_blank=False)
        post.save()
        # Sync platform posts before submitting
        telegram_guard.attach_first_uploads(request, post, uploads)
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        _save_version(post, request.user)
        from apps.approvals.services import resubmit_post, submit_for_review

        scope = _get_account_scope(request)
        if scope:
            # The parent may contain already approved siblings. Route even a
            # stale resubmit button by the selected row's locked current state.
            target = post.platform_posts.select_for_update().get(social_account_id=scope)
            if target.status == "draft":
                submit_for_review(target, request.user, workspace)
            elif target.status in {"changes_requested", "rejected", "approved"}:
                resubmit_post(target, request.user, workspace)
        else:
            # An older full form can say Resubmit even though a draft was
            # added later. Resolve targets from the locked rows, not the label.
            rows = list(post.platform_posts.select_for_update().order_by("pk"))
            changed_ids = getattr(post, "_channel_recheck", set())
            has_pending_work = any(r.status in {"draft", "changes_requested", "rejected"} for r in rows)
            if has_pending_work or changed_ids:
                submit_for_review(post, request.user, workspace, composer_changes=changed_ids)
            elif action == "resubmit_for_approval" and rows and all(r.status == "approved" for r in rows):
                resubmit_post(post, request.user, workspace)
        if request.htmx:
            return HttpResponse(
                status=204,
                headers={
                    "HX-Trigger": json.dumps({"postSaved": {"postId": str(post.id), "status": post.status}}),
                    "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
                },
            )
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "save_draft":
        # The Schedule Post panel doubles as the proposed-time picker for a
        # draft; capture it (or clear it when blank) before the save below.
        _capture_proposed_publish_at(post, post_id, workspace, form)
    # Fall through (save_draft / unknown action): persist below; existing
    # children are left as-is, new children default to draft via initial_status.

    post.save()

    telegram_guard.attach_first_uploads(request, post, uploads)

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, post.tags)

    # Handle recurring post creation
    make_recurring = request.POST.get("make_recurring")
    if make_recurring and action == "schedule" and post.scheduled_at:
        from apps.calendar.models import RecurrenceRule

        frequency = request.POST.get("recurrence_frequency", "weekly")
        interval_str = request.POST.get("recurrence_interval", "1")
        end_date_str = request.POST.get("recurrence_end_date", "")
        try:
            interval_val = int(interval_str)
        except (ValueError, TypeError):
            interval_val = 1
        end_date_val = None
        if end_date_str:
            try:
                from datetime import date as date_cls

                end_date_val = date_cls.fromisoformat(end_date_str)
            except (ValueError, TypeError):
                pass
        RecurrenceRule.objects.update_or_create(
            post=post,
            defaults={
                "frequency": frequency,
                "interval": interval_val,
                "end_date": end_date_val,
                "is_active": True,
            },
        )

    # Sync platform posts (newly-created rows inherit ``initial_status`` for
    # this action — e.g. "scheduled" for schedule/publish_now, "draft" for
    # save_draft).
    _sync_platform_posts(request, post, workspace, initial_status=initial_status)

    # Propagate manually-chosen schedule/publish_now datetimes to every
    # PlatformPost now that they exist — except published/publishing rows
    # (their schedule is history) and, in scoped mode, siblings outside the
    # ``?account=`` scope.
    scoped_ids = _scoped_platform_post_ids(request, post)
    propagate_dt = getattr(post, "_schedule_propagate_dt", None)
    if propagate_dt is not None:
        propagate_qs = post.platform_posts.exclude(status__in=PlatformPost.PROTECTED_STATUSES)
        if scoped_ids is not None:
            propagate_qs = propagate_qs.filter(id__in=scoped_ids)
        propagate_qs.update(scheduled_at=propagate_dt)

    # Option A: editing an approved post's reviewable content sends it back for
    # re-approval so edits can't publish un-reviewed. Run this BEFORE applying any
    # publish target — otherwise a schedule/publish_now in the *same* save would
    # push the just-edited (no-longer-approved) content straight to scheduled.
    # Only ``approved`` children are reverted; anything else is a no-op.
    content_changed = _orig_content is not None and _base_content_snapshot(post) != _orig_content
    reverted_ids = {str(pp.id) for pp in _revert_approved_to_review(post, _orig_content)} if content_changed else set()

    # Move existing children to the requested target state (no-op for save_draft —
    # children that are already mid-workflow stay put). Children just reverted for
    # re-review are excluded so a same-save publish action can't drag them back
    # out of review.
    if pending_target:
        if reverted_ids:
            candidates = scoped_ids if scoped_ids is not None else [pp.id for pp in post.platform_posts.all()]
            target_only = [pid for pid in candidates if str(pid) not in reverted_ids]
        else:
            target_only = scoped_ids
        _transition_post_children(post, pending_target, only=target_only)

    # Save version
    _save_version(post, request.user)

    # Return appropriate response
    if request.htmx:
        return HttpResponse(
            status=204,
            headers={
                "HX-Trigger": json.dumps(
                    {
                        "postSaved": {
                            "postId": str(post.id),
                            "status": post.status,
                        }
                    }
                ),
                "X-Platform-Statuses": json.dumps(_platform_status_map(post)),
            },
        )

    return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
