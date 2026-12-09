"""Views for the Post Composer (F-2.1)."""

import base64
import contextlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx
from dateutil import parser as date_parser
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache, caches
from django.core.exceptions import PermissionDenied, SuspiciousOperation, ValidationError
from django.db import models, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, strip_tags
from django.utils.text import get_text_list
from django.views.decorators.http import require_GET, require_POST

from apps.common.validators import (
    is_safe_url,
    parse_and_truncate_tag_string,
    parse_and_truncate_youtube_tag_string,
    safe_xml_fromstring,
)
from apps.media_library.models import MediaAsset
from apps.media_library.validators import ALLOWED_MIME_TYPES, get_accepted_file_types, sniff_mime
from apps.members.decorators import membership_permissions, require_permission, require_post_edit
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup
from apps.workspaces.models import Workspace
from providers import is_video_only, requires_media
from providers.tiktok import VALID_PRIVACY_LEVELS as TIKTOK_PRIVACY_LEVELS

from .account_groups import picker_context
from .account_overrides import (
    changed_approved_copies,
    draft_text_edits,
    draft_text_is_stored,
    reviewable_shared,
    saved_text,
    stored_draft_text,
    submitted_text,
)
from .account_picker import picker_identities
from .forms import ContentCategoryForm, PostForm
from .idea_groups import ensure_idea_groups
from .models import (
    ContentCategory,
    Feed,
    Idea,
    IdeaGroup,
    IdeaMedia,
    PlatformPost,
    Post,
    PostMedia,
    PostTemplate,
    PostVersion,
    Tag,
)
from .pending_media import PendingMedia, handle_pending_conflict
from .publish_modes import DIRECT_ACTIONS, allowed_direct_modes, delivery_edit_requires_review, publish_controls
from .services import (
    _require_approval_gate_passes,
    media_blocker,
    media_change_blocker,
    post_media_types,
    publish_blocker,
    require_publishable,
    usable_media_types,
)
from .status import READONLY_STATUSES, derive_post_status

logger = logging.getLogger(__name__)

MAX_CSV_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB cap on CSV planner imports

# Shown when every posting slot within the lookahead horizon is already taken.
_QUEUE_FULL_MSG = "No open posting slot within the scheduling horizon — add posting slots or free one up."


def _get_workspace(request, workspace_id):
    """Resolve workspace and enforce membership check."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not request.user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    has_membership = WorkspaceMembership.objects.filter(
        user=request.user,
        workspace=workspace,
    ).exists()
    if not has_membership:
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _is_valid_uuid(value):
    try:
        uuid.UUID(value)
    except (ValueError, TypeError):
        return False
    return True


def _parse_selected_account_ids(raw):
    """Split a comma-separated ``selected_accounts`` value into account IDs.

    Non-UUID entries are dropped: they can only come from a crafted or
    corrupted request, and letting them reach a UUIDField lookup raises
    ValidationError (an unhandled 500) instead of being ignored.
    """
    return [s.strip() for s in (raw or "").split(",") if s.strip() and _is_valid_uuid(s.strip())]


def _get_account_scope(request):
    """Return the validated ``account_scope`` POST value, or ``None`` when unscoped.

    The hidden input is server-rendered from a UUID-validated ``?account=``
    param, so a malformed value means a crafted or corrupted request —
    reject it outright (HTTP 400) rather than guessing which rows to touch.
    """
    scope = request.POST.get("account_scope", "").strip()
    if not scope:
        return None
    if not _is_valid_uuid(scope):
        raise SuspiciousOperation("Malformed account_scope.")
    return scope


def _remove_deselected_platform_posts(request, post, selected_ids):
    """Delete PlatformPosts the user deselected in the composer form.

    When the composer was opened scoped to a single account
    (``?account=`` → hidden ``account_scope`` input), the form only renders
    that account, so ``selected_ids`` is NOT the complete desired set —
    restrict deletion to the scoped account to keep siblings intact.
    Published/publishing rows are never deleted by deselection (explicit
    post deletion remains the user's call — see PlatformPost.PROTECTED_STATUSES).
    """
    qs = post.platform_posts.exclude(social_account_id__in=selected_ids)
    scope = _get_account_scope(request)
    if scope:
        qs = qs.filter(social_account_id=scope)
    qs.exclude(status__in=PlatformPost.PROTECTED_STATUSES).delete()


def _scoped_platform_post_ids(request, post):
    """Only selected, still-editable children may receive a direct action."""
    selected = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    rows = post.platform_posts.filter(social_account_id__in=selected).exclude(
        status__in=PlatformPost.PROTECTED_STATUSES
    )
    if scope := _get_account_scope(request):
        rows = rows.filter(social_account_id=scope)
    return list(rows.values_list("pk", flat=True))


def _children_are_locked(children):
    """Whether every one of ``children`` is published or mid-publish.

    The *server's* rule, used by the save and autosave endpoints: a row in
    ``PROTECTED_STATUSES`` can no longer be written, so when they all are there
    is nothing left to save. Deliberately narrower than
    ``_children_are_readonly`` — see there.
    """
    return bool(children) and all(pp.status in PlatformPost.PROTECTED_STATUSES for pp in children)


def _children_are_readonly(children):
    """Whether the composer should stop *offering* to change ``children``.

    The *UI's* rule, and wider than ``_children_are_locked``: a
    partially-published post still holds a writable failed child, so the server
    keeps accepting scoped writes to it, but the aggregate is a finished
    publish and the action bar steps back and points at Clone instead.

    The two rules disagree on exactly that case, on purpose. The UI is the
    stricter side, so the asymmetry only ever hides an affordance — it never
    lets a write through that ``_children_are_locked`` would refuse. Change one
    and you almost certainly need to think about the other.
    """
    return derive_post_status([pp.status for pp in children]) in READONLY_STATUSES


def _is_readonly_write(request, post):
    """Whether every PlatformPost this request would touch has already published.

    Backs the composer's read-only banner on the server: once a post is live (or
    mid-publish) there is nothing left to write, so the save and autosave paths
    must stop rewriting its content and re-stamping ``scheduled_at``.

    Scoped requests (``account_scope``) weigh only that child, mirroring the
    scoped composer: a failed channel on a partially-published post stays
    workable, and Clone remains the retry path for the published ones. A post
    with no children yet (a brand-new draft) is never read-only.
    """
    # Only three columns are needed; skip hydrating captions and platform_extra.
    rows = post.platform_posts.only("id", "status", "social_account_id")
    if scope := _get_account_scope(request):
        children = list(rows.filter(social_account_id=scope))
        # Preserve the existing fail-closed guard for a post whose rows are all live.
        if not children:
            return rows.exists() and not rows.exclude(status__in=PlatformPost.PROTECTED_STATUSES).exists()
        return _children_are_locked(children)
    return _children_are_locked(rows)


def _readonly_rejection(request, post):
    """A 400 for a write to an already-published post, or ``None`` to proceed.

    ``{"errors": {...}}`` is the only shape the composer renders as a readable
    message (see ``onFormSaved`` in compose.html); ``PermissionDenied`` would
    return Django's HTML 403 and degrade to the generic fallback toast.
    """
    if not _is_readonly_write(request, post):
        return None
    return JsonResponse(
        {
            "errors": {
                "status": "This post has already published and can't be edited. Use Clone to repost an editable copy."
            }
        },
        status=400,
    )


def _merge_panel_values(previous, values, display_defaults, *, created):
    """A rendered but untouched settings panel is not an edit to a sibling row."""
    old = previous or {}
    if not created and all(old.get(key, display_defaults.get(key)) == value for key, value in values.items()):
        return old
    # Apply the submitted panel, not a replacement for settings owned by other features.
    return {**old, **values}


def _sync_platform_posts(request, post, workspace, initial_status=None):
    """Sync platform post selections from form data.

    When ``initial_status`` is given, newly-created PlatformPost rows are
    initialised to that status (e.g. ``"draft"``, ``"scheduled"``,
    ``"pending_review"``). Existing rows are not touched here — call
    ``_transition_post_children`` separately if you want to move them.
    """
    if "selected_accounts" not in request.POST and request.POST.get("action", "save_draft") == "save_draft":
        return  # a shared-text-only draft save isn't an explicit deselection
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    _remove_deselected_platform_posts(request, post, selected_ids)
    for acc_id in selected_ids:
        try:
            account = SocialAccount.objects.get(id=acc_id, workspace=workspace)
        except SocialAccount.DoesNotExist:
            continue
        defaults = {}
        if initial_status:
            defaults["status"] = initial_status
        pp, _created = PlatformPost.objects.get_or_create(
            post=post,
            social_account=account,
            defaults=defaults,
        )
        if pp.status in PlatformPost.PROTECTED_STATUSES:
            continue
        updates = {
            f"platform_specific_{field}": value
            for field, value in submitted_text(request.POST, account).items()
            if getattr(pp, f"platform_specific_{field}") != value
        }
        original_extra = pp.platform_extra

        # Per-platform extras
        if account.platform == "facebook" and f"facebook_panel_{acc_id}" in request.POST:
            # Gated on the panel's hidden marker, which the composer renders for
            # every selected Facebook account regardless of media: that keeps a
            # non-composer save from wiping extras it never rendered, while
            # still letting a composer save clear a hint whose video is gone.
            #
            # The Reel selector itself is omitted when the attachment set is not
            # exactly one video. Clearing an earlier choice in that case is what
            # stops removing or replacing media from leaving a stale Reel hint
            # that sends a text or image post to Facebook's Reel endpoint.
            extra = {**(pp.platform_extra or {})}
            facebook_post_type = request.POST.get(f"facebook_post_type_{acc_id}", "").strip()
            media_types = list(post.media_attachments.values_list("media_asset__media_type", flat=True)[:2])
            has_exactly_one_video = media_types == ["video"]
            if facebook_post_type == "reel" and has_exactly_one_video:
                extra["post_type"] = "reel"
            else:
                # Only the deviation from the default is worth storing. A lone
                # video already infers PostType.VIDEO at publish time, so a
                # "video" hint restates what the media says and can only go
                # wrong: if the attachment is later swapped for an image
                # through the media endpoints, the hint would still route it to
                # Facebook's video endpoint. Choosing regular video therefore
                # clears the hint rather than recording it.
                extra.pop("post_type", None)
            pp.platform_extra = extra

        elif account.platform == "youtube" and any(
            f"{key}_{acc_id}" in request.POST
            for key in ("yt_privacy_status", "yt_tags", "yt_made_for_kids", "yt_thumbnail_asset_id")
        ):
            old = original_extra or {}
            raw_tags = request.POST.get(f"yt_tags_{acc_id}", "")
            old_tags = old.get("tags") or []
            # The visible comma-separated projection is lossy for an existing tag containing a comma.
            tags_list = old_tags if raw_tags == ", ".join(old_tags) else parse_and_truncate_youtube_tag_string(raw_tags)
            privacy_status = request.POST.get(f"yt_privacy_status_{acc_id}", "public")
            if privacy_status not in ("public", "unlisted", "private"):
                privacy_status = "public"
            thumb_id = request.POST.get(f"yt_thumbnail_asset_id_{acc_id}", "").strip() or None
            fields = {
                "privacy_status": (privacy_status, "public"),
                "self_declared_made_for_kids": (request.POST.get(f"yt_made_for_kids_{acc_id}") == "true", False),
                "tags": (tags_list, []),
                "thumbnail_asset_id": (thumb_id, None),
            }
            # Untouched display defaults do not replace absent options or erase a saved video format.
            pp.platform_extra = {
                **old,
                **{k: value for k, (value, default) in fields.items() if _created or value != old.get(k, default)},
            }

        elif account.platform == "pinterest" and any(
            f"{key}_{acc_id}" in request.POST
            for key in (
                "pin_board_id",
                "pin_link_url",
                "pin_alt_text",
                "pin_tag_products",
                "pin_allow_comments",
                "pin_show_similar",
                "pin_cover_image_asset_id",
            )
        ):
            board_id = request.POST.get(f"pin_board_id_{acc_id}", "").strip()
            if not board_id:
                board_id = (pp.platform_extra or {}).get("board_id") or None
            pin_values = {
                "board_id": board_id,
                "allow_comments": request.POST.get(f"pin_allow_comments_{acc_id}") == "true",
                "show_similar_products": request.POST.get(f"pin_show_similar_{acc_id}") == "true",
            }
            for field in ("link_url", "alt_text", "tag_products", "cover_image_asset_id"):
                key = f"pin_{field}_{acc_id}"
                if key in request.POST:
                    pin_values[field] = request.POST[key].strip() or None
            pp.platform_extra = _merge_panel_values(
                original_extra, pin_values, {"allow_comments": True, "show_similar_products": True}, created=_created
            )

        elif account.platform == "tiktok" and f"tiktok_privacy_level_{acc_id}" in request.POST:
            # Only rebuild extras when the TikTok panel was part of the form,
            # so non-composer saves can't wipe a previously chosen privacy level.
            privacy = request.POST.get(f"tiktok_privacy_level_{acc_id}", "").strip()
            if privacy not in TIKTOK_PRIVACY_LEVELS:
                # An empty/invalid submit (required-validation bypassed) must
                # not wipe a previously saved choice.
                privacy = (pp.platform_extra or {}).get("privacy_level", "")
            # Comment / Duet / Stitch are independent interaction settings —
            # TikTok's UX guidelines require a separate toggle per interaction,
            # each greyed out on its own when the creator disabled it.
            extra = {
                "disable_comment": request.POST.get(f"tiktok_allow_comment_{acc_id}") != "true",
                "disable_duet": request.POST.get(f"tiktok_allow_duet_{acc_id}") != "true",
                "disable_stitch": request.POST.get(f"tiktok_allow_stitch_{acc_id}") != "true",
                "brand_organic_toggle": request.POST.get(f"tiktok_brand_organic_{acc_id}") == "true",
                "brand_content_toggle": request.POST.get(f"tiktok_brand_content_{acc_id}") == "true",
                "is_aigc": request.POST.get(f"tiktok_is_aigc_{acc_id}") == "true",
            }
            if privacy:
                extra["privacy_level"] = privacy
            # Cover frame timestamp from the composer's frame picker; omitted
            # when blank/invalid so TikTok falls back to the first frame.
            # Parse with int() rather than str.isdigit() — isdigit() accepts
            # non-ASCII digits (e.g. "²", "١٢") that int() then rejects with an
            # unhandled ValueError.
            cover_ms = request.POST.get(f"tiktok_video_cover_timestamp_ms_{acc_id}", "").strip()
            if cover_ms:
                try:
                    cover_ms_val = int(cover_ms)
                except ValueError:
                    cover_ms_val = -1
                if cover_ms_val >= 0:
                    extra["video_cover_timestamp_ms"] = cover_ms_val
            pp.platform_extra = _merge_panel_values(
                original_extra,
                extra,
                {
                    "disable_comment": True,
                    "disable_duet": True,
                    "disable_stitch": True,
                    "brand_organic_toggle": False,
                    "brand_content_toggle": False,
                    "is_aigc": False,
                },
                created=_created,
            )
            if f"tiktok_video_cover_timestamp_ms_{acc_id}" in request.POST and "video_cover_timestamp_ms" not in extra:
                pp.platform_extra = {k: v for k, v in pp.platform_extra.items() if k != "video_cover_timestamp_ms"}

        if pp.platform_extra != original_extra:
            updates["platform_extra"] = pp.platform_extra
        if updates:
            # Don't save a stale status or a sibling field, even if the worker
            # claimed this row after the form or this function read it.
            PlatformPost.objects.filter(pk=pp.pk).exclude(status__in=PlatformPost.PROTECTED_STATUSES).update(
                **updates, updated_at=timezone.now()
            )


def _validate_pinterest_board_selection(request, post, workspace):
    """Selected Pinterest accounts need a board before composer save/submit."""
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not selected_ids:
        return None

    accounts = SocialAccount.objects.filter(id__in=selected_ids, workspace=workspace, platform="pinterest")
    for account in accounts:
        acc_id = str(account.id)
        board_id = request.POST.get(f"pin_board_id_{acc_id}", "").strip()
        if not board_id and post.pk:
            board_id = (
                PlatformPost.objects.filter(post=post, social_account=account)
                .values_list("platform_extra__board_id", flat=True)
                .first()
                or ""
            )
        if not board_id:
            return JsonResponse(
                {"errors": {"pinterest_board": f"Select a Pinterest board for {account.account_name}."}},
                status=400,
            )
    return None


# save_post actions that hand children straight to the publisher. Submit and
# resubmit only start a review, so they are not among them.
_DIRECT_SCHEDULE_ACTIONS = DIRECT_ACTIONS
# A child in one of these has been through review, or is already committed.
_PAST_REVIEW_STATUSES = frozenset({"approved", "scheduled", "publishing", "published", "failed"})


def _approval_gate_rejection(request, workspace, post_id, action):
    """A 400 when ``action`` would commit an unreviewed child where review is required.

    In the required approval modes "every post must be approved ... before it
    can go out" (the approvals settings page). The schedule, queue and
    publish-now actions moved every selected child to ``scheduled`` and created
    new ones already scheduled, so a contributor's draft reached the publisher
    unreviewed. This applies to every role, as the REST /schedule route's gate
    does; selected children that are already approved schedule as before.
    """
    if action not in _DIRECT_SCHEDULE_ACTIONS:
        return None
    try:
        _require_approval_gate_passes(workspace)
    except ValueError as exc:
        message = str(exc)
    else:
        return None

    statuses = {}
    if post_id:
        statuses = {
            str(account_id): status
            for account_id, status in PlatformPost.objects.filter(
                post_id=post_id,
                social_account_id__in=_parse_selected_account_ids(request.POST.get("selected_accounts", "")),
            ).values_list("social_account_id", "status")
        }
    # A selected account with no child yet would be created already scheduled.
    selected = [str(uuid.UUID(a)) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))]
    if any(statuses.get(account_id) not in _PAST_REVIEW_STATUSES for account_id in selected):
        return JsonResponse({"errors": {"approval": message}}, status=400)
    return None


# Actions that commit a post to publishing. A draft may still be waiting for
# its media, so saving one is never blocked on it.
_PUBLISH_COMMITTING_ACTIONS = frozenset(
    {
        "schedule",
        "publish_now",
        "add_to_queue",
        "add_to_queue_priority",
        "submit_for_approval",
        "resubmit_for_approval",
    }
)


def _validate_required_media(request, post, workspace, action, pending_assets):
    """Refuse to schedule a post without the media a selected platform needs.

    TikTok and YouTube publish only video; Instagram and Pinterest need an
    image or a video. Their providers refuse anything else, so such a post can
    only fail — usually after its other platforms have gone out, leaving it
    half-published for the user to repair by hand.
    """
    if action not in _PUBLISH_COMMITTING_ACTIONS:
        return None
    selected_ids = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    if not selected_ids:
        return None

    accounts = list(SocialAccount.objects.filter(id__in=selected_ids, workspace=workspace))
    # Skip the media lookup when no selected platform cares about it.
    if not any(requires_media(account.platform) for account in accounts):
        return None
    media_types = post_media_types(post) | usable_media_types(pending_assets)
    blocked = [account for account in accounts if media_blocker(account, media_types=media_types)]
    if not blocked:
        return None

    # Worded apart from media_blocker's because this form can also be fixed by
    # deselecting the account, and it names every platform at once.
    video_only = sorted({a.get_platform_display() for a in blocked if is_video_only(a.platform)})
    any_media = sorted({a.get_platform_display() for a in blocked if not is_video_only(a.platform)})
    sentences = []
    if video_only:
        sentences.append(f"{get_text_list(video_only, 'and')} can only publish videos.")
    if any_media:
        verb = "needs" if len(any_media) == 1 else "need"
        sentences.append(f"{get_text_list(any_media, 'and')} {verb} an image or a video.")
    # A video satisfies every platform on the list, so ask for one when any
    # video-only platform is among them.
    wanted = "a video" if video_only else "an image or a video"
    which = "that account" if len(blocked) == 1 else "those accounts"
    sentences.append(f"Add {wanted} to this post, or deselect {which}.")
    return JsonResponse({"errors": {"media": " ".join(sentences)}}, status=400)


def _save_version(post, user):
    """Create a PostVersion snapshot."""
    from apps.social_accounts.youtube_compliance import authored_youtube_settings

    version_number = (post.versions.count()) + 1
    snapshot = {
        "title": post.title,
        "caption": post.caption,
        "first_comment": post.first_comment,
        "internal_notes": post.internal_notes,
        "tags": post.tags,
        "status": post.status,
        "scheduled_at": post.scheduled_at.isoformat() if post.scheduled_at else None,
        "platform_posts": [
            {
                "social_account_id": str(pp.social_account_id),
                "platform": pp.social_account.platform,
                "title_override": pp.platform_specific_title,
                "caption_override": pp.platform_specific_caption,
                "first_comment_override": pp.platform_specific_first_comment,
                "platform_extra": authored_youtube_settings(pp.platform_extra)
                if pp.social_account.platform == "youtube"
                else pp.platform_extra or {},
            }
            for pp in post.platform_posts.select_related("social_account")
        ],
        "media": [
            {
                "media_asset_id": str(pm.media_asset_id),
                "position": pm.position,
                "alt_text": pm.alt_text,
            }
            for pm in post.media_attachments.all()
        ],
    }
    PostVersion.objects.create(
        post=post,
        version_number=version_number,
        snapshot=snapshot,
        created_by=user,
    )


def _resolve_queues_for_post(queue_id, workspace, post_data):
    """Resolve the Queues to add a post to.

    Returns a list of Queue objects - one per selected social account when
    no explicit ``queue_id`` is supplied by the composer form. If an explicit
    queue_id is provided it is used exclusively.
    """
    from apps.calendar.models import Queue

    if queue_id:
        queues = Queue.objects.filter(id=queue_id, workspace=workspace, is_active=True)
        if account_id := post_data.get("account_scope"):
            queues = queues.filter(social_account_id=account_id)
        q = queues.first()
        return [q] if q else []

    account_ids = _parse_selected_account_ids(post_data.get("selected_accounts", ""))
    if not account_ids:
        return []

    queues = list(
        Queue.objects.filter(workspace=workspace, is_active=True, social_account_id__in=account_ids).order_by(
            "created_at"
        )
    )
    # De-duplicate by social_account (one queue per account)
    seen = set()
    unique = []
    for q in queues:
        if q.social_account_id in seen:
            continue
        seen.add(q.social_account_id)
        unique.append(q)
    return unique


def _resolve_template_data(template_id, workspace):
    """Resolve a ?template= value into a template_data dict.

    Accepts either a numeric ID for a built-in template (defined in
    apps.composer.builtin_templates.TEMPLATES) or a UUID for a saved
    PostTemplate row. Returns ``None`` if the value is missing, malformed,
    or does not match any template.
    """
    if not template_id:
        return None
    # Built-in templates use numeric IDs.
    try:
        numeric_id = int(template_id)
    except (TypeError, ValueError):
        numeric_id = None
    if numeric_id is not None:
        from apps.composer.builtin_templates import TEMPLATES as BUILTIN_TEMPLATES

        for tpl in BUILTIN_TEMPLATES:
            if tpl.get("id") == numeric_id:
                return {
                    "caption": tpl.get("body", ""),
                    "tags": list(tpl.get("tags", [])),
                }
        return None
    # Fall back to PostTemplate UUID lookup.
    try:
        tpl = PostTemplate.objects.get(id=template_id, workspace=workspace)
    except (PostTemplate.DoesNotExist, ValidationError):
        return None
    return tpl.template_data


# Match the approval services' bundled entry states. A single-row call does not filter them itself.
_REVIEW_ENTRY_STATES = {
    "submit_for_approval": {"draft", "changes_requested", "rejected"},
    "resubmit_for_approval": {"changes_requested", "rejected", "approved"},
}


_COMMITTED_STAGES = ("scheduled", "publishing", "published")

_SAVED_AT = "Saved %(time)s"
_ACCOUNT_DRAFT_HINT = "Account text not saved. Click Save Draft."
_EDITOR_LABELS = {
    "customize": "Customize %(platform)s",
    "override": "%(label)s override",
    "custom_title": "Custom %(label)s…",
    "custom_caption": "Custom %(label)s for this platform…",
    "saved": _SAVED_AT,
    "not_saved": "Not saved yet",
    "account_draft_hint": _ACCOUNT_DRAFT_HINT,
    "save_failed": "Something went wrong. Please try again.",
}


def _proposal_is_locked(post):
    """The proposed time belongs to the whole post, even in an account editor."""
    return post is not None and (
        post.scheduled_at is not None
        or (not post._state.adding and post.platform_posts.filter(status__in=_COMMITTED_STAGES).exists())
    )


def _locked_proposal_rejection(request):
    message = (
        "稿件已进入排期或发布流程，建议时间未保存。请先复制未保存的修改，再刷新页面。"
        if is_chinese(request)
        else "Scheduling or publishing has begun. The proposed time was not saved. Copy any unsaved edits before refreshing."
    )
    return JsonResponse({"errors": {"schedule": message}}, status=409)


def _scoped_composer_times(post, child):
    """Date/time shown in the account editor, also used to spot edits to a shared proposal."""
    if child is None:
        return None, None
    if child.status in _COMMITTED_STAGES:
        return child.scheduled_at or post.scheduled_at, post.proposed_publish_at
    return None, child.scheduled_at or post.proposed_publish_at


@login_required
@require_permission("create_posts")
def compose(request, workspace_id, post_id=None):
    """Render the full-page composer for creating or editing a post."""
    workspace = _get_workspace(request, workspace_id)

    # ?account= scopes the composer to one connected account (calendar links).
    # Validate it up front: a malformed value must behave as "unscoped" rather
    # than leak into UUID lookups (ValidationError → 500) or the hidden
    # account_scope input the save endpoints trust.
    requested_account = request.GET.get("account", "").strip()
    account_filter = str(uuid.UUID(requested_account)) if _is_valid_uuid(requested_account) else ""

    if account_filter:
        request.composer_sidebar_account_id = account_filter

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
        rows = post.platform_posts.select_related("social_account")
        if account_filter:
            rows = rows.filter(social_account_id=account_filter)
        scoped_platform_posts = list(rows)
        committed, proposal = post.scheduled_at, post.proposed_publish_at
        if requested_account:
            child = scoped_platform_posts[0] if account_filter and scoped_platform_posts else None
            committed, proposal = _scoped_composer_times(post, child)
        prefill_dt = committed or proposal
        if prefill_dt:
            local_dt = prefill_dt.astimezone(ZoneInfo(workspace.effective_timezone or "UTC"))
            form.initial["scheduled_date"] = local_dt.strftime("%Y-%m-%d")
            form.initial["scheduled_time"] = local_dt.strftime("%H:%M")
            schedule_prefill_is_proposed = committed is None
        selected_account_ids = [pp.social_account_id for pp in scoped_platform_posts]
        media_attachments = post.media_attachments.select_related("media_asset").all()
        platform_extras = {str(pp.social_account_id): (pp.platform_extra or {}) for pp in scoped_platform_posts}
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
        scoped_platform_posts = []
        selected_account_ids = []
        media_attachments = []
        platform_extras = {}

    # An unopened/abandoned draft is never the next page's selection.
    pending_assets = ()

    # Connected social accounts for this workspace
    social_accounts = (
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        .order_by("platform", "account_name")
    )

    # When opening from calendar with a specific account, show only that account.
    if account_filter:
        social_accounts = social_accounts.filter(id=account_filter)
        if not post_id and social_accounts.exists():
            selected_account_ids = [uuid.UUID(account_filter)]

    # Platform character limits for JS
    char_limits = {}
    editor_label = lookup if is_chinese(request) else str
    identities = picker_identities(social_accounts, request, scoped=bool(account_filter))
    perms = membership_permissions(request)
    workflow_mode = workspace.approval_workflow_mode
    statuses = {pp.social_account_id: pp.status for pp in scoped_platform_posts}
    current_modes = allowed_direct_modes(perms, workflow_mode, statuses.values())
    draft_modes = allowed_direct_modes(perms, workflow_mode, ["draft"])
    # An explicitly removed destination becomes a new draft if picked again on this page.
    offered_modes = set(current_modes | draft_modes)
    for acc in social_accounts:
        cfg = dict(acc.field_config)
        modes = allowed_direct_modes(perms, workflow_mode, [statuses.get(acc.pk, "draft")])
        offered_modes.update(modes)
        cfg["requires_review"] = not modes
        cfg["review_stage"] = statuses.get(acc.pk, "draft")
        cfg["supports_first_comment"] = acc.supports_first_comment()
        # The label reaches Alpine as data and never becomes a text node, so the
        # render-time pass can't see it. Translate here, at the boundary.
        for label_key in ("title_label", "caption_label"):
            if label_key in cfg:
                cfg[label_key] = editor_label(str(cfg[label_key]))
        char_limits[str(acc.id)] = {
            "platform": acc.platform,
            **identities[str(acc.pk)],
            "text_locked": statuses.get(acc.pk) in PlatformPost.PROTECTED_STATUSES,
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

    if account_filter:
        queues = queues.filter(social_account_id=account_filter)

    # Permissions for action buttons
    membership = request.workspace_membership
    can_publish = perms.get("publish_directly", False)
    # Legacy inline reviewer controls act on the whole post, not one delivery.
    can_approve = not account_filter and perms.get("approve_posts", False)
    ws_role = membership.workspace_role if membership else None
    can_view_internal_notes = ws_role not in ("client", "viewer") if ws_role else True

    # "Read-only" describes what the composer is actually *showing*. Opened
    # scoped to one account (``?account=``) only that child's status counts, so
    # a failed channel on a partially-published post stays workable; unscoped,
    # the aggregate decides. Clone is the escape hatch for the published ones.
    # An unrelated account must never reopen a published post. Only a scalar
    # existence check is needed; never fetch or render another account's data.
    post_is_readonly = post is not None and (
        _children_are_readonly(scoped_platform_posts)
        or (bool(account_filter) and not scoped_platform_posts and post.platform_posts.exists())
    )
    has_siblings = bool(
        post and account_filter and post.platform_posts.exclude(social_account_id=account_filter).exists()
    )
    display_status = derive_post_status(statuses.values())

    # A read-only post is done with the workflow — neither button applies.
    show_resubmit_button = not post_is_readonly and any(
        pp.status in _REVIEW_ENTRY_STATES["resubmit_for_approval"] for pp in scoped_platform_posts
    )
    # Returned copies use Resubmit on their own. A fresh draft additionally
    # exposes Submit, whose bundled service also accepts returned copies.
    show_submit_button = (
        workflow_mode != "none" and not post_is_readonly and (not scoped_platform_posts or "draft" in statuses.values())
    )
    # An account's actual schedule and the post-wide proposal have different scopes.
    post_is_scheduled = post is not None and (
        (post.scheduled_at is not None and not account_filter)
        or any(pp.status in _COMMITTED_STAGES for pp in scoped_platform_posts)
    )

    # Approval history and comments for existing posts
    approval_history = []
    post_comments = []
    latest_feedback = None
    if post and (not account_filter or scoped_platform_posts):
        from apps.approvals.models import ApprovalAction

        history = ApprovalAction.objects.filter(post=post)
        if account_filter:
            # A bundled action has no attributable delivery, even on a one-account post.
            history = history.filter(platform_post=scoped_platform_posts[0])
        # Show recent history (bounded) — a heavily-cycled post can accumulate
        # unboundedly many actions; 50 is plenty for the timeline.
        approval_history = list(history.select_related("user").order_by("-created_at")[:50])
        # Most recent reviewer feedback to surface in the edit banner.
        latest_feedback = next(
            (a for a in approval_history if a.action in ("changes_requested", "rejected") and a.comment),
            None,
        )
        if not account_filter:
            from apps.approvals.comments import get_comments_for_post

            post_comments = get_comments_for_post(post, request.user)

    # Workspace tags for the tag dropdown
    all_tags = Tag.objects.for_workspace(workspace.id)

    # Failed platform posts with an error message — shown as a banner so the
    # user can see why a publish failed before retrying.
    failed_platform_posts = [
        pp for pp in scoped_platform_posts if pp.status == PlatformPost.Status.FAILED and pp.publish_error
    ]

    # A first comment that failed leaves the post itself published, so it never
    # shows up in the banner above — without this the post looks fully
    # successful while the comment is silently missing.
    failed_first_comments = [
        pp for pp in scoped_platform_posts if pp.first_comment_status == PlatformPost.FirstCommentStatus.FAILED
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

    context = {
        "workspace": workspace,
        "post": post,
        "form": form,
        "social_accounts": social_accounts,
        "account_picker_rows": [(acc, identities[str(acc.pk)]) for acc in social_accounts],
        "account_picker": picker_context(
            request, social_accounts, identities=identities, scoped=bool(account_filter), readonly=post_is_readonly
        ),
        "blank_requires_review": not draft_modes,
        **publish_controls(
            request,
            current_modes=current_modes,
            offered_modes=offered_modes,
            fresh_blank=post is None
            and not any(key in request.GET for key in ("template", "scheduled_date", "scheduled_time"))
            and (not requested_account or bool(selected_account_ids)),
            proposed=schedule_prefill_is_proposed,
            has_calendar_time=bool(form.initial.get("scheduled_date") or form.initial.get("scheduled_time")),
        ),
        "selected_account_ids": [str(aid) for aid in selected_account_ids],
        "platform_extras": platform_extras,
        "account_overrides": saved_text(scoped_platform_posts),
        "media_attachments": media_attachments,
        "media_items": media_items,
        "char_limits": char_limits,
        "editor_labels": {key: editor_label(text) for key, text in _EDITOR_LABELS.items()},
        "default_first_comment": default_first_comment,
        "default_hashtags": json.dumps(default_hashtags),
        "can_publish": can_publish,
        "can_approve": can_approve,
        "can_view_internal_notes": can_view_internal_notes,
        "is_edit": post is not None,
        "schedule_prefill_is_proposed": schedule_prefill_is_proposed,
        "post_is_scheduled": post_is_scheduled,
        "proposal_locked": _proposal_is_locked(post),
        "post_is_readonly": post_is_readonly,
        "has_scoped_siblings": has_siblings,
        "display_status": display_status,
        "display_status_label": dict(PlatformPost.Status.choices).get(display_status, display_status),
        "categories": categories,
        "queues": queues,
        "template_data_json": json.dumps(template_data) if template_data else "null",
        "workflow_mode": workflow_mode,
        "show_submit_button": show_submit_button,
        "show_resubmit_button": show_resubmit_button,
        "review_entry_states": json.dumps({action: sorted(stages) for action, stages in _REVIEW_ENTRY_STATES.items()}),
        "approval_history": approval_history,
        "latest_feedback": latest_feedback,
        "post_comments": post_comments,
        "pending_assets": pending_assets,
        "pending_editor": uuid.uuid4() if post is None else None,
        "all_tags": all_tags,
        # When opened scoped to one account (?account=), the form only renders
        # that account — the save endpoints use this to leave siblings alone.
        "account_scope": account_filter,
        "failed_platform_posts": failed_platform_posts,
        "failed_first_comments": failed_first_comments,
        "unsplash_enabled": bool(settings.UNSPLASH_ACCESS_KEY and not post_is_readonly and perms.get("upload_media")),
        "unsplash_max_import": UNSPLASH_MAX_IMPORT,
        # The file picker offers what upload_media will accept (it validates by
        # the bytes, through the media library), not every image/* and video/*.
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/compose.html", context)


def _transition_post_children(post, target, *, allow_via_draft=True, only=None):
    """Transition every (or selected) PlatformPost child of *post* to *target*.

    Returns ``(moved, skipped)`` lists of PlatformPost instances. Children
    already in the target state are left alone (counted as moved). For states
    that don't allow a direct transition, an intermediate hop through
    ``draft`` is attempted when ``allow_via_draft`` is True.

    ``only`` may be an iterable of PlatformPost IDs to restrict the operation
    to a subset of children.
    """
    children = post.platform_posts.all()
    if only is not None:
        children = children.filter(pk__in=only)
    moved, skipped = [], []
    for pp in children:
        if pp.status == target:
            moved.append(pp)
            continue
        try:
            if pp.can_transition_to(target):
                pp.transition_to(target)
            elif allow_via_draft and pp.can_transition_to("draft") and target != "draft":
                pp.transition_to("draft")
                if pp.can_transition_to(target):
                    pp.transition_to(target)
                else:
                    skipped.append(pp)
                    continue
            else:
                skipped.append(pp)
                continue
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
            moved.append(pp)
        except ValueError:
            skipped.append(pp)
    return moved, skipped


def _revert_approved_to_review(post, *, only=None):
    """Option A: editing an approved post's content sends it back for re-approval.

    Silently reverts any ``approved`` children to ``pending_review`` so edited
    content can't publish without a fresh review. (The explicit "Resubmit for
    review" button additionally notifies reviewers; this is the safety net for
    plain saves/autosaves.) Returns the reverted children.
    """
    reverted = []
    children = post.platform_posts.all() if only is None else post.platform_posts.filter(pk__in=only)
    for pp in children:
        if pp.status == "approved" and pp.can_transition_to("pending_review"):
            pp.transition_to("pending_review")
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
            reverted.append(pp)
    return reverted


def _shared_edit_rejection(request):
    message = "Open the full composer to change shared fields on a multi-account post."
    return JsonResponse({"errors": {"scope": lookup(message) if is_chinese(request) else message}}, status=400)


def _saved_response(request, post, action, *, text_edits=None):
    """Report the actual operation and only delivery rows visible to this form."""
    rows = post.platform_posts.all()
    if scope := _get_account_scope(request):
        rows = rows.filter(social_account_id=scope)
    states = list(rows.values_list("pk", "social_account_id", "status"))
    perms = membership_permissions(request)
    workflow = post.workspace.approval_workflow_mode
    requires_review = {str(aid): not allowed_direct_modes(perms, workflow, [stage]) for _, aid, stage in states}
    # If new drafts require review, only these retained, eligible rows are exceptions.
    # Otherwise the existing blocked list is complete. Autosave still reports deltas only.
    eligible_only = (
        None
        if allowed_direct_modes(perms, workflow, ["draft"])
        else [aid for aid, required in requires_review.items() if not required]
    )
    draft_confirmation = {}
    if text_edits is not None:
        # Two bounded flags, not copy or account IDs in a header. Confirm from this transaction's rows.
        draft_confirmation["accountTextConfirmed"] = draft_text_is_stored(rows, text_edits)
        selected = {uuid.UUID(aid) for aid in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))}
        draft_confirmation["selectionConfirmed"] = "selected_accounts" in request.POST and selected == {
            aid for _, aid, _ in states
        }
    return HttpResponse(
        status=204,
        headers={
            "HX-Trigger": json.dumps(
                {
                    "postSaved": {
                        **draft_confirmation,
                        "postId": str(post.pk),
                        "status": derive_post_status(stage for _, _, stage in states),
                        "action": action,
                        "reviewStages": {str(aid): stage for _, aid, stage in states},
                        "reviewRequiredFor": [aid for aid, required in requires_review.items() if required],
                        "reviewEligibleOnly": eligible_only,
                    }
                }
            ),
            "X-Platform-Statuses": json.dumps({str(pk): stage for pk, _, stage in states}),
        },
    )


def _combine_schedule_dt(workspace, sched_date, sched_time):
    """Combine the composer's date + time inputs into a workspace-tz-aware datetime.

    Returns ``None`` unless both parts are present. Shared by the real
    schedule (``action='schedule'``) and the draft-stage proposed time so both
    interpret the same Schedule Post panel inputs identically.
    """
    if not (sched_date and sched_time):
        return None
    import zoneinfo

    tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
    return datetime.combine(sched_date, sched_time).replace(tzinfo=tz)


def _capture_proposed_publish_at(post, workspace, form, *, clear_when_blank=True):
    """Set ``post.proposed_publish_at`` from the composer's Schedule Post panel.

    Used by the draft-stage save actions (save draft, submit/resubmit for
    approval) so a proposed time entered in the panel is persisted and shown in
    the drafts/approval lists. Mutates ``post`` in place; the caller persists it.

    Returns False without changes once committed to publishing — ``post.scheduled_at`` is
    set or any child is scheduled/publishing/published — because then the
    date/time inputs reflect the live schedule (pre-filled from ``scheduled_at``)
    and must not be reinterpreted as a proposal.

    ``clear_when_blank`` (default True, for Save Draft where the panel *is* the
    proposed-time editor) clears the proposal when the panel is empty. The
    approval submit/resubmit actions pass False so routing a draft through
    approval with an untouched/absent panel can't silently wipe a proposal an
    agent set via the REST/MCP API.
    """
    if _proposal_is_locked(post):
        return False
    proposed = _combine_schedule_dt(
        workspace,
        form.cleaned_data.get("scheduled_date"),
        form.cleaned_data.get("scheduled_time"),
    )
    if proposed is not None or clear_when_blank:
        post.proposed_publish_at = proposed
    return True


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
@transaction.atomic
def save_post(request, workspace_id, post_id=None):
    """Save or update a post (draft, schedule, or publish action)."""
    workspace = _get_workspace(request, workspace_id)
    action = request.POST.get("action", "save_draft")
    if not post_id and (bound := request.POST.get("_autosave_post_id", "").strip()):
        if not _is_valid_uuid(bound):
            raise SuspiciousOperation("Malformed draft identity.")
        post_id = bound
    pending = PendingMedia(request, workspace) if not post_id else None
    if pending is not None:
        pending.check_form(request.POST)
    pending_assets = pending.assets() if pending is not None else []
    scope = _get_account_scope(request)
    selected = {uuid.UUID(a) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))}
    if scope and selected - {uuid.UUID(scope)}:
        raise SuspiciousOperation("Selected account outside composer scope.")
    if (
        scope
        and selected
        and not SocialAccount.objects.for_workspace(workspace.pk)
        .filter(pk=scope, connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .exists()
    ):
        return JsonResponse({"errors": {"accounts": "Select a connected account in this workspace."}}, status=400)
    if scope and action in _PUBLISH_COMMITTING_ACTIONS and not selected:
        return JsonResponse({"errors": {"accounts": "Select the posting account first."}}, status=400)
    text_edits = draft_text_edits(request.POST, selected) if action == "save_draft" else None
    has_siblings = False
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
        if text_edits:
            # The parent is locked. Check and hold only edited children before any draft writes.
            rows = post.platform_posts.select_for_update().order_by("pk")
            if any(
                pp.status in PlatformPost.PROTECTED_STATUSES and not matches
                for pp, matches in stored_draft_text(rows, text_edits)
            ):
                message = "Draft not saved: account text is read-only. Copy your edits before refreshing."
                return JsonResponse(
                    {"errors": {"account_text": lookup(message) if is_chinese(request) else message}}, status=409
                )
        if _is_readonly_write(request, post):
            # A confirmed proposal is refused in the author's language with the
            # copy-before-refresh hint; the generic read-only 400 only named the
            # post, so the author never learned the proposed time was lost.
            if request.POST.get("time_intent") == "proposal":
                return _locked_proposal_rejection(request)
            return _readonly_rejection(request, post)
        PendingMedia.check_bound_form(post, request.POST)
        has_siblings = bool(scope and post.platform_posts.exclude(social_account_id=scope).exists())
        _orig_content = reviewable_shared(post)
        original_shared = (_orig_content, post.internal_notes, post.category_id)
        form = PostForm(request.POST, instance=post)
    else:
        _orig_content = None
        form = PostForm(request.POST)

    # Before anything is saved: a refused schedule must not half-apply.
    approval_error = _approval_gate_rejection(request, workspace, post_id, action)
    if approval_error is not None:
        return approval_error

    if action in DIRECT_ACTIONS:
        stages = (
            dict(
                PlatformPost.objects.select_for_update()
                .filter(post_id=post_id, social_account_id__in=selected)
                .values_list("social_account_id", "status")
            )
            if post_id
            else {}
        )
        if action not in allowed_direct_modes(
            membership_permissions(request),
            workspace.approval_workflow_mode,
            [stages.get(aid, "draft") for aid in selected],
        ):
            if action == "publish_now" and not membership_permissions(request).get("publish_directly"):
                raise PermissionDenied("You do not have permission to publish directly.")
            return JsonResponse(
                {"errors": {"approval": "This selection is not available for direct publishing."}}, status=400
            )

    if not form.is_valid():
        return JsonResponse({"errors": form.errors}, status=400)

    post = form.save(commit=False)
    if has_siblings and original_shared != (reviewable_shared(post), post.internal_notes, post.category_id):
        return _shared_edit_rejection(request)
    # ModelForm has applied the cleaned shared text in memory; no content or delivery has been written.
    # A legacy shared-only draft retains all its accounts and does not write account overrides.
    retained = selected
    if action == "save_draft" and "selected_accounts" not in request.POST:
        retained = {uuid.UUID(scope)} if scope else None
    changed_approved = (
        changed_approved_copies(post, _orig_content, account_ids=retained, data=request.POST if selected else None)
        if _orig_content is not None
        else set()
    )
    if delivery_edit_requires_review(action, changed_approved):
        message = "Account content changed after approval. Save the draft and submit it for review again."
        return JsonResponse({"errors": {"approval": lookup(message) if is_chinese(request) else message}}, status=400)
    review_from = _REVIEW_ENTRY_STATES.get(action)
    check_shared_time = (
        has_siblings
        and (action == "save_draft" or review_from is not None)
        and ("scheduled_date" in request.POST or "scheduled_time" in request.POST)
    )
    if post_id and scope and (review_from or check_shared_time):
        # The parent is already locked. Check this delivery before any save, audit or reminder update.
        child = post.platform_posts.select_for_update().filter(social_account_id=scope).first()
        if review_from and (child.status if child else "draft") not in review_from:
            message = (
                "此账号当前不能再次送审。请刷新页面查看状态。"
                if is_chinese(request)
                else "This account cannot be submitted for review in its current state. Refresh to see its status."
            )
            return JsonResponse({"errors": {"approval": message}}, status=409)
        if check_shared_time:
            committed, proposal = _scoped_composer_times(post, child)
            shown = committed or proposal
            if shown:
                shown = shown.astimezone(ZoneInfo(workspace.effective_timezone or "UTC")).replace(
                    second=0, microsecond=0
                )
            expected = (shown.date(), shown.time()) if shown else (None, None)
            if (form.cleaned_data["scheduled_date"], form.cleaned_data["scheduled_time"]) != expected:
                return _shared_edit_rejection(request)
    post.workspace = workspace
    if not post_id:
        post.author = request.user

    pinterest_board_error = _validate_pinterest_board_selection(request, post, workspace)
    if pinterest_board_error is not None:
        return pinterest_board_error

    media_error = _validate_required_media(request, post, workspace, action, pending_assets)
    if media_error is not None:
        return media_error

    if action == "save_draft" or review_from is not None:
        explicit_proposal = request.POST.get("time_intent") == "proposal"
        if has_siblings:
            if explicit_proposal:
                return _shared_edit_rejection(request)
        else:
            accepted = _capture_proposed_publish_at(post, workspace, form, clear_when_blank=action == "save_draft")
            if explicit_proposal and not accepted:
                return _locked_proposal_rejection(request)

    def persist_post():
        post.save()
        if pending is not None:
            pending.bind(post, pending_assets)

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
            if not has_siblings:
                post.scheduled_at = aware_dt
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
        if not has_siblings:
            post.scheduled_at = now_dt
            post.proposed_publish_at = None
        post._schedule_propagate_dt = now_dt  # handled after post.save()
        pending_target = "scheduled"
        initial_status = "scheduled"
    elif action == "add_to_queue":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queue_id = request.POST.get("queue_id")
        queues = _resolve_queues_for_post(queue_id, workspace, request.POST)
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        if not has_siblings:
            post.proposed_publish_at = None
        elif (
            post.platform_posts.exclude(social_account_id=scope)
            .filter(status__in=("scheduled", "publishing"), scheduled_at=None)
            .exists()
        ):
            return _shared_edit_rejection(request)
        persist_post()
        # Ensure PlatformPost rows exist for every selected account before the
        # queue service writes per-platform scheduled_at values.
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
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        _save_version(post, request.user)
        if request.htmx:
            return _saved_response(request, post, action)
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action == "add_to_queue_priority":
        from django.db import transaction

        from apps.calendar.services import QueueFullError, add_to_queue

        queue_id = request.POST.get("queue_id")
        queues = _resolve_queues_for_post(queue_id, workspace, request.POST)
        if not queues:
            return JsonResponse({"errors": {"queue": "No active queue found for the selected channel."}}, status=400)
        if not has_siblings:
            post.proposed_publish_at = None
        elif (
            post.platform_posts.exclude(social_account_id=scope)
            .filter(status__in=("scheduled", "publishing"), scheduled_at=None)
            .exists()
        ):
            return _shared_edit_rejection(request)
        persist_post()
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        try:
            # One transaction across every queue (see add_to_queue above).
            with transaction.atomic():
                for q in queues:
                    add_to_queue(post, q, priority=True)
                _transition_post_children(post, "scheduled", only=_scoped_platform_post_ids(request, post))
        except QueueFullError:
            return JsonResponse({"errors": {"queue": _QUEUE_FULL_MSG}}, status=400)
        _save_version(post, request.user)
        if request.htmx:
            return _saved_response(request, post, action)
        return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)
    elif action in _REVIEW_ENTRY_STATES:
        from apps.approvals.services import resubmit_post, submit_for_review

        persist_post()
        _sync_platform_posts(request, post, workspace, initial_status="draft")
        # Invalidate edited approvals independently of the initial submission. Only the service
        # records the submission audit/reminder for its eligible rows. Explicit Resubmit has its own scope.
        if action == "submit_for_approval" and changed_approved:
            _revert_approved_to_review(post, only=changed_approved)
        _save_version(post, request.user)
        target = post.platform_posts.get(social_account_id=scope) if scope else post
        submit = submit_for_review if action == "submit_for_approval" else resubmit_post
        submit(target, request.user, workspace)
        edit_url = reverse("composer:compose_edit", args=[workspace.pk, post.pk])
        if scope:
            edit_url += f"?account={scope}"
        if request.htmx:
            response = _saved_response(request, post, action)
            # Both entry points change which review actions apply. Render the
            # same scope again instead of leaving the pre-submission buttons active.
            response["HX-Redirect"] = edit_url
            return response
        return redirect(edit_url)
    # Fall through (save_draft / unknown action): persist below; existing
    # children are left as-is, new children default to draft via initial_status.

    persist_post()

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

    # An edit invalidating approval and a delivery are mutually exclusive at the pre-write gate.
    if changed_approved:
        _revert_approved_to_review(post, only=changed_approved)
    elif pending_target:
        _transition_post_children(post, pending_target, only=scoped_ids)

    if has_siblings and propagate_dt is not None:
        _sync_parent_schedule(post)

    # Save version
    _save_version(post, request.user)

    # Return appropriate response
    if request.htmx:
        response = _saved_response(request, post, action, text_edits=text_edits)
        return _with_bound_media(response, request, post) if pending_assets else response

    return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)


# Outcomes the publisher records, never editorial choices. A hand-set
# ``published`` stamps ``published_at`` on a post no platform ever received.
_PUBLISHER_ONLY_TARGETS = frozenset({"published", "failed"})


def _sync_parent_schedule(post):
    """Re-derive ``Post.scheduled_at`` unless a committed child still leans on it.

    A scheduled or publishing child with a null ``scheduled_at`` (the chip used
    to commit them that way) publishes at the parent's time through the
    publisher's ``Coalesce(scheduled_at, post__scheduled_at)`` fallback;
    re-deriving the parent from the other children's times would move or clear
    it under that child.
    """
    from .services import sync_post_scheduled_at

    leaning_on_parent = post.platform_posts.filter(
        status__in=("scheduled", "publishing"), scheduled_at__isnull=True
    ).exists()
    if not leaning_on_parent:
        sync_post_scheduled_at(post)


def _unschedule_drafted_child(pp):
    """Persist a child just moved to draft, and take it off the schedule.

    A bare status save left the draft on the calendar at its old time and still
    holding its queue slot. Clears the child's ``scheduled_at`` and drops its
    QueueEntry, as the service's draft path does, then re-derives the parent's
    time (see ``_sync_parent_schedule``). When that leaves the post with no
    committed time, the one it was meant to go out at is kept as the draft-stage
    proposal, so scheduling the child again restores it instead of committing a
    row the publisher can never pick up.
    """
    from apps.calendar.models import QueueEntry

    post = pp.post
    previous_time = pp.scheduled_at or post.scheduled_at
    pp.scheduled_at = None
    with transaction.atomic():
        pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
        QueueEntry.objects.filter(post=post, queue__social_account=pp.social_account).delete()
        _sync_parent_schedule(post)
        if post.scheduled_at is None and post.proposed_publish_at is None and previous_time is not None:
            post.proposed_publish_at = previous_time
            post.save(update_fields=["proposed_publish_at", "updated_at"])


@login_required
@require_permission("create_posts")
@require_POST
def transition_platform_post(request, workspace_id, post_id, platform_post_id):
    """Transition a single PlatformPost to a target editorial status.

    Used by the composer's per-account chip menu so the user can take a single
    social account in/out of draft, schedule, etc. without affecting siblings.
    Permission rules mirror save_post: the caller must be able to edit the post
    at all, ``approve_posts`` is required for any approval-stage target, and
    ``publish_directly`` for scheduled.
    """
    workspace = _get_workspace(request, workspace_id)
    pp = get_object_or_404(
        PlatformPost.objects.select_related("post", "social_account"),
        id=platform_post_id,
        post_id=post_id,
        post__workspace=workspace,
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
            require_publishable(pp)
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


def _autosaved_response(request, post, receipt):
    selected = _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    edits = draft_text_edits(request.POST, selected)
    if not draft_text_is_stored(post.platform_posts.all(), edits):
        message = lookup(_ACCOUNT_DRAFT_HINT) if is_chinese(request) else _ACCOUNT_DRAFT_HINT
    else:
        pattern = lookup(_SAVED_AT) if is_chinese(request) else _SAVED_AT
        message = pattern % {"time": timezone.now().strftime("%H:%M")}
    return HttpResponse(
        format_html('<span class="text-xs text-stone-600">{}</span>', message),
        headers={"HX-Trigger": json.dumps({"autosaved": receipt})},
    )


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
@transaction.atomic
def autosave(request, workspace_id, post_id=None):
    """Auto-save endpoint called every 30 seconds via HTMX.

    On first save for a new post (no post_id), creates the draft and returns
    an HX-Trigger with the new post ID so the client can switch the autosave
    URL to the edit endpoint, preventing duplicate drafts on subsequent ticks.
    """
    workspace = _get_workspace(request, workspace_id)

    scope = _get_account_scope(request)
    if scope and any(
        uuid.UUID(a) != uuid.UUID(scope) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))
    ):
        raise SuspiciousOperation("Selected account outside composer scope.")
    # Reuse the ordinary owner/read-only checks on a bound auto-created draft.
    if not post_id and (bound := request.POST.get("_autosave_post_id", "").strip()):
        if not _is_valid_uuid(bound):
            raise SuspiciousOperation("Malformed draft identity.")
        post_id = bound
    is_new = False
    orig_content = None
    if post_id:
        # A confirmed proposal travels with the timer as well as with Save Draft. Check the same
        # locked parent as an explicit save before changing any shared text.
        proposal = request.POST.get("time_intent") == "proposal"
        post = get_object_or_404(Post.objects.select_for_update(), id=post_id, workspace=workspace)
        # Enforce edit permissions on existing posts
        membership = request.workspace_membership
        perms = membership.effective_permissions if membership else {}
        if post.author != request.user and not perms.get("edit_others_posts", False):
            raise PermissionDenied("You do not have permission to edit this post.")
        if proposal and _proposal_is_locked(post):
            return _locked_proposal_rejection(request)
        # A published post is read-only: silently stop saving rather than
        # overwriting live content every 30 seconds. This returns 200 with the
        # indicator markup on purpose — the response swaps into #autosave-status,
        # so a 4xx here would fire the global error toast on every tick.
        if _is_readonly_write(request, post):
            return HttpResponse('<span class="text-xs text-gray-400">Read-only — not saved</span>')
        PendingMedia.check_bound_form(post, request.POST)
        orig_content = reviewable_shared(post)
    else:
        post = Post(workspace=workspace, author=request.user)
        is_new = True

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
    pending = PendingMedia(request, workspace) if is_new else None
    if pending is not None:
        pending.check_form(request.POST)
    pending_assets = pending.assets() if pending is not None else []

    same = (post.title, post.caption, post.first_comment, post.internal_notes, tuple(post.tags or []))
    if scope and not is_new and same != orig_snapshot and post.platform_posts.exclude(social_account_id=scope).exists():
        message = "Open the full composer to change shared fields on a multi-account post."
        return HttpResponse(lookup(message) if is_chinese(request) else message)
    if is_new and not any(same) and not pending_assets:
        # Nothing typed yet: do not leave an empty draft behind on every visit.
        return HttpResponse('<span class="text-xs text-gray-400">Nothing to save yet</span>')
    if not is_new and same == orig_snapshot:
        # Content untouched (a picker-only tick): no write, so updated_at stays put.
        return _autosaved_response(request, post, {"postId": str(post.id), "isNew": False})

    # A timer writes only shared fields, not the staged selection or any per-account inputs.
    changed_approved = (
        changed_approved_copies(post, orig_content, account_ids=[scope] if scope else None)
        if orig_content is not None
        else set()
    )
    post.save()

    if pending is not None:
        pending.bind(post, pending_assets)

    # Option A: an autosave that changed an approved post's content reverts it to
    # pending_review so edited content can't publish without a fresh review.
    receipt = {"postId": str(post.id), "isNew": is_new}
    if changed_approved:
        reverted = _revert_approved_to_review(post, only=changed_approved)
        if reverted:
            receipt["reviewRequiredFor"] = [
                str(pp.social_account_id) for pp in reverted if not scope or pp.social_account_id == uuid.UUID(scope)
            ]

    response = _autosaved_response(request, post, receipt)
    return _with_bound_media(response, request, post) if pending_assets else response


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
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

    scope = _get_account_scope(request)
    if scope:
        request.composer_sidebar_account_id = scope

    # Build preview data per platform
    previews = []
    if selected_ids:
        accounts = SocialAccount.objects.filter(
            id__in=selected_ids,
            workspace=workspace,
        ).order_by("platform", "account_name", "pk")
        if scope:
            accounts = accounts.filter(pk=scope)
            identities = picker_identities(accounts, request, scoped=True)
        else:
            # Match the full connected picker even when the author selects just one twin.
            # A scoped page above never fetches a sibling to decide how to label its account.
            visible = (
                SocialAccount.objects.for_workspace(workspace.pk)
                .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
                .only("id", "platform", "account_name", "account_handle", "account_platform_id")
            )
            identities = picker_identities(visible, request, scoped=False)
            absent = [account for account in accounts if str(account.pk) not in identities]
            identities.update(picker_identities(absent, request, scoped=True))
        for account in accounts:
            effective = {"title": title, "caption": caption, "first_comment": first_comment}
            for field, value in submitted_text(request.POST, account, preview=True).items():
                if value is not None:
                    effective[field] = value
            effective_caption = effective["caption"]
            char_limit = account.char_limit
            # Counted after escaping, so the badge matches what gets published.
            char_count = account.caption_wire_length(effective_caption)
            field_config = account.field_config
            previews.append(
                {
                    "account": account,
                    "identity": identities[str(account.pk)]["identity"],
                    "title": effective["title"] if field_config["needs_title"] else "",
                    "caption": effective_caption,
                    "first_comment": effective["first_comment"]
                    if effective["first_comment"] and account.supports_first_comment()
                    else "",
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
    media_items = []
    post_id_str = request.POST.get("_autosave_post_id", "")

    if post_id_str:
        try:
            post_obj = Post.objects.get(id=post_id_str, workspace=workspace)
            for att in post_obj.media_attachments.select_related("media_asset").all():
                asset = att.media_asset
                media_items.append(
                    {
                        "url": asset.file.url if asset.file else "",
                        "is_video": asset.is_video,
                        "filename": asset.filename,
                    }
                )
        except Post.DoesNotExist:
            pass

    else:
        for asset in PendingMedia(request, workspace).assets():
            media_items.append(
                {"url": asset.file.url if asset.file else "", "is_video": asset.is_video, "filename": asset.filename}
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
def media_picker(request, workspace_id, post_id=None):
    """Modal picker for selecting media from the library."""
    workspace = _get_workspace(request, workspace_id)
    from apps.media_library.models import MediaAsset

    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)

    assets = MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).order_by(
        "-created_at"
    )[:50]
    return render(
        request,
        "composer/partials/media_picker.html",
        {
            "assets": assets,
            "workspace": workspace,
            "post": post,
        },
    )


@login_required
@require_GET
def thumbnail_picker(request, workspace_id):
    """Modal picker for selecting an image asset as a YouTube thumbnail.

    Image-only, selection dispatches a client-side event; does not attach
    anything server-side.
    """
    workspace = _get_workspace(request, workspace_id)
    from apps.media_library.models import MediaAsset

    assets = (
        MediaAsset.objects.for_workspace(workspace.id)
        .filter(media_type=MediaAsset.MediaType.IMAGE)
        .order_by("-created_at")[:50]
    )
    return render(
        request,
        "composer/partials/thumbnail_picker.html",
        {"assets": assets, "workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def thumbnail_upload(request, workspace_id):
    """Upload an image from the local machine to the media library and return
    its id + URL so the composer can wire it as a YouTube thumbnail.

    Image-only. Returns JSON with asset_id, url, filename.
    """
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file, images_only=True)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)

    url = ""
    if asset.thumbnail:
        url = asset.thumbnail.url
    elif asset.file:
        url = asset.file.url

    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "url": url,
            "filename": asset.filename,
        }
    )


_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# Response chunk size for streamed media. Matches _RangeFileIterator's default
# so the local and object-storage paths behave alike.
_STREAM_CHUNK_SIZE = 64 * 1024


def _iter_and_close(body, chunk_size=_STREAM_CHUNK_SIZE):
    """Yield an object-storage body's chunks, closing it however iteration ends.

    botocore's ``StreamingBody.iter_chunks`` is a bare ``while True: yield``
    with no ``try/finally``, and Django only registers *this* generator's
    ``close`` on the response — so closing the response unwinds the generator
    without ever calling ``StreamingBody.close()``, and the underlying urllib3
    connection is never returned to the pool. A seeking ``<video>`` aborts range
    requests constantly, which is exactly how a pool of 10 runs dry.
    """
    try:
        yield from body.iter_chunks(chunk_size)
    finally:
        with contextlib.suppress(Exception):
            body.close()


# Frame-picker filmstrips are derived from immutable bytes, so this only bounds
# how long a cache entry squats on memory, not how stale it can get.
FILMSTRIP_CACHE_SECONDS = 60 * 60


class _RangeFileIterator:
    """Iterate a bounded byte window of an already-positioned file handle."""

    def __init__(self, file_handle, remaining, chunk_size=64 * 1024):
        self.file_handle = file_handle
        self.remaining = remaining
        self.chunk_size = chunk_size

    def __iter__(self):
        return self

    def __next__(self):
        if self.remaining <= 0:
            raise StopIteration
        data = self.file_handle.read(min(self.chunk_size, self.remaining))
        if not data:
            raise StopIteration
        self.remaining -= len(data)
        return data

    def close(self):
        if hasattr(self.file_handle, "close"):
            self.file_handle.close()


@login_required
@require_GET
def media_stream(request, workspace_id, asset_id):
    """Stream a media asset through the app's own origin, with Range support.

    The composer's frame picker draws video frames onto a canvas, which the
    browser only allows for same-origin (or CORS-approved) media. Object
    storage like S3/R2 serves signed URLs from another origin, usually
    without CORS headers, so the raw file URL would taint the canvas.

    Byte-range requests matter here: without them the browser can't seek a
    <video> beyond what it has buffered (the scrubber and filmstrip clicks
    silently do nothing) and has to download the whole file up front.
    """
    workspace = _get_workspace(request, workspace_id)

    from apps.media_library.models import MediaAsset

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )
    if not asset.file:
        raise Http404
    from apps.media_library.storage import is_s3_backend, open_object_range

    # On object storage, ask for exactly the window the browser asked for.
    # Opening the FieldFile instead would pull the ENTIRE video down before
    # serving a 64 KiB slice — and a seeking <video> issues many such requests,
    # which is how one frame-picker session could exhaust a web dyno.
    remote = is_s3_backend()

    # The DB row can outlive the stored object (lifecycle rule, manual S3
    # deletion); opening/stat-ing it then raises a backend error rather than
    # returning an empty FieldFile, so map that to 404 instead of a 500.
    try:
        size = asset.file.size
        file_handle = None if remote else asset.file.open("rb")
    except Exception:  # noqa: BLE001 - storage backends raise varied errors (OSError, botocore ClientError)
        raise Http404 from None

    content_type = asset.mime_type or "application/octet-stream"
    range_match = _RANGE_HEADER_RE.match(request.headers.get("Range", ""))

    try:
        if range_match and size:
            start_str, end_str = range_match.groups()
            if not start_str:
                # Suffix range: the last N bytes.
                length = min(int(end_str or 0), size)
                start = size - length
                end = size - 1
            else:
                start = int(start_str)
                end = min(int(end_str), size - 1) if end_str else size - 1
            if start >= size or start > end:
                if file_handle is not None:
                    file_handle.close()
                response = HttpResponse(status=416)
                response["Content-Range"] = f"bytes */{size}"
                return response
            if remote:
                body = open_object_range(asset.file.name, start, end)
                response = StreamingHttpResponse(
                    _iter_and_close(body),
                    status=206,
                    content_type=content_type,
                )
            else:
                file_handle.seek(start)
                response = StreamingHttpResponse(
                    _RangeFileIterator(file_handle, end - start + 1),
                    status=206,
                    content_type=content_type,
                )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        elif remote:
            body = open_object_range(asset.file.name)
            response = StreamingHttpResponse(
                _iter_and_close(body),
                content_type=content_type,
            )
            response["Content-Length"] = str(size)
        else:
            response = FileResponse(file_handle, content_type=content_type)
    except FileNotFoundError:
        # Only a vanished object is a 404. Any other exception here is a bug in
        # the range arithmetic or the response construction, and swallowing it
        # as a 404 would hide it from the logs while the frame picker silently
        # did nothing.
        if file_handle is not None:
            file_handle.close()
        raise Http404 from None
    except Exception:
        if file_handle is not None:
            file_handle.close()
        logger.exception("media_stream failed for asset %s", asset.pk)
        raise

    response["Accept-Ranges"] = "bytes"
    # Asset files are immutable per id - let the browser cache the stream so
    # reopening the frame picker doesn't re-download the whole video.
    response["Cache-Control"] = "private, max-age=3600"
    return response


@login_required
@require_GET
def media_filmstrip(request, workspace_id, asset_id):
    """Return evenly-spaced thumbnail frames for the frame-picker filmstrip.

    Extracted server-side with ffmpeg, which seeks each frame via byte ranges
    instead of making the browser download (and decode) most of the video to
    build the strip client-side.
    """
    workspace = _get_workspace(request, workspace_id)

    import os
    import tempfile

    from apps.media_library.models import MediaAsset
    from apps.media_library.services import extract_video_frames, extract_video_metadata
    from apps.media_library.storage import download_to_path

    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(
            workspace_id=workspace.id,
            organization_id=workspace.organization_id,
        ),
        pk=asset_id,
    )
    if asset.media_type != MediaAsset.MediaType.VIDEO or not asset.file:
        raise Http404

    # An asset's bytes never change once stored, so the strip for a given id is
    # fixed. Worth caching: building it costs a full download plus eight ffmpeg
    # runs inside a single web request, and the picker gets reopened a lot.
    # Its own bounded alias, not the shared default cache: these entries are
    # base64 JPEGs, big enough that 300 of them would be a memory problem of
    # exactly the kind this endpoint was changed to avoid.
    filmstrip_cache = caches["filmstrip"]
    cache_key = f"composer:filmstrip:{asset.pk}"
    cached = filmstrip_cache.get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    # Mirror media_library's video pipeline: pull the file to one local temp
    # file, then run all the ffmpeg seeks against it. Extracting each frame
    # straight from the (remote) signed URL re-opens the connection and
    # re-reads the moov atom every time - on R2 that was ~1.5s per frame.
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=f".{asset.file_extension}", delete=False) as tmp:
            tmp_path = tmp.name
        download_to_path(asset.file, tmp_path)
    except Exception:  # noqa: BLE001 - storage backends raise varied errors when the object is gone
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise Http404 from None

    try:
        duration = asset.duration or extract_video_metadata(tmp_path).get("duration_seconds") or 0
        if not duration:
            return JsonResponse({"error": "Could not read video duration."}, status=502)

        count = 8
        timestamps = [round(duration * (i + 0.5) / count, 3) for i in range(count)]
        jpegs = extract_video_frames(tmp_path, timestamps, width=160)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)

    frames = [
        {"time": t, "dataUrl": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}
        for t, jpg in zip(timestamps, jpegs, strict=False)
        if jpg
    ]
    if not frames:
        return JsonResponse({"error": "Could not extract frames."}, status=502)
    payload = {"frames": frames, "duration": duration}
    filmstrip_cache.set(cache_key, payload, FILMSTRIP_CACHE_SECONDS)
    return JsonResponse(payload)


UNSPLASH_API_BASE = "https://api.unsplash.com"
UNSPLASH_IMAGE_HOST = "https://images.unsplash.com/"
UNSPLASH_NOT_CONFIGURED = (
    "Unsplash is not configured. Add UNSPLASH_ACCESS_KEY to your environment to enable stock-photo search."
)
UNSPLASH_MAX_IMPORT = 10
UNSPLASH_MAX_IMAGE_BYTES = 15 * 1024 * 1024


def _as_str(value):
    """Coerce an external/client JSON field to a string.

    Client- and Unsplash-supplied payloads can carry ``null`` (or numbers)
    where we expect a URL/text, so guard before ``.startswith()`` or feeding
    a model's non-null string column - otherwise an ``AttributeError`` (or
    IntegrityError) turns a should-fail-gracefully path into a 500.
    """
    return value if isinstance(value, str) else ""


@login_required
@require_GET
def unsplash_search(request, workspace_id):
    """Proxy an Unsplash photo search so the API key stays server-side.

    Returns results trimmed to what the composer modal needs. Grid images are
    hotlinked from the Unsplash CDN per their API guidelines.
    """
    _get_workspace(request, workspace_id)

    if not settings.UNSPLASH_ACCESS_KEY:
        return JsonResponse({"error": UNSPLASH_NOT_CONFIGURED}, status=503)

    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse({"error": "Missing search query"}, status=400)

    try:
        resp = httpx.get(
            f"{UNSPLASH_API_BASE}/search/photos",
            params={"query": query, "page": 1, "per_page": 24},
            headers={
                "Authorization": f"Client-ID {settings.UNSPLASH_ACCESS_KEY}",
                "Accept-Version": "v1",
            },
            timeout=10.0,
        )
    except httpx.RequestError:
        return JsonResponse({"error": "Could not reach Unsplash. Try again."}, status=502)

    if resp.status_code in (401, 403):
        return JsonResponse({"error": "Unsplash rejected the API key. Check UNSPLASH_ACCESS_KEY."}, status=502)
    if resp.status_code == 429:
        return JsonResponse({"error": "Unsplash rate limit reached. Try again in a few minutes."}, status=429)
    if resp.status_code != 200:
        return JsonResponse({"error": "Unsplash search failed. Try again."}, status=502)

    # A 200 with a malformed body or an unexpected result shape (e.g. a bare
    # list or null instead of an object) must surface as a friendly 502, not
    # an unhandled 500.
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected Unsplash response shape")
        results = [
            {
                "id": p["id"],
                "thumb": p["urls"]["small"],
                "full": p["urls"]["regular"],
                "width": p.get("width"),
                "height": p.get("height"),
                "color": p.get("color"),
                "alt": p.get("alt_description") or p.get("description") or "",
                "photographer": p["user"]["name"],
                "photographer_url": p["user"]["links"]["html"],
                "photo_url": p["links"]["html"],
                "download_location": p["links"]["download_location"],
            }
            for p in data.get("results", [])
        ]
        total = data.get("total", 0)
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({"error": "Unexpected response from Unsplash. Try again."}, status=502)
    return JsonResponse({"results": results, "total": total})


@login_required
@require_permission("create_posts")
@require_permission("upload_media")
@require_POST
@handle_pending_conflict
def unsplash_import(request, workspace_id, post_id=None):
    """Download selected Unsplash photos server-side and attach them as media.

    Mirrors upload_media: attaches to the post when post_id is given, else
    queues in the pending-media session. Hits each photo's download_location
    first, as Unsplash's guidelines require when a photo is actually used.
    """
    workspace = _get_workspace(request, workspace_id)

    if not settings.UNSPLASH_ACCESS_KEY:
        return JsonResponse({"error": UNSPLASH_NOT_CONFIGURED}, status=503)

    try:
        payload = json.loads(request.body)
        photos = payload["photos"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request body"}, status=400)

    if not isinstance(photos, list) or not photos:
        return JsonResponse({"error": "No photos selected"}, status=400)
    if len(photos) > UNSPLASH_MAX_IMPORT:
        return JsonResponse({"error": f"Select at most {UNSPLASH_MAX_IMPORT} photos per import."}, status=400)

    from django.core.files.base import ContentFile

    from apps.media_library.models import MediaAsset
    from apps.media_library.quotas import StorageQuotaExceededError, enforce_storage_quota

    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        require_post_edit(request, post)
    else:
        PendingMedia(request, workspace).require_editor()

    auth_headers = {"Authorization": f"Client-ID {settings.UNSPLASH_ACCESS_KEY}"}
    new_assets = []
    failed = 0
    quota_exceeded = False

    # follow_redirects is OFF: the host allowlist below is only meaningful if a
    # 30x can't bounce the request to an internal address (SSRF). One pooled
    # client reuses connections across the per-photo registration + download.
    with httpx.Client(follow_redirects=False, timeout=30.0) as client:
        for photo in photos:
            if not isinstance(photo, dict):
                failed += 1
                continue
            photo_id = _as_str(photo.get("id")).strip()
            download_location = _as_str(photo.get("download_location"))
            fallback_url = _as_str(photo.get("full"))
            # The client supplies these URLs - only ever fetch from Unsplash hosts.
            if not photo_id or not download_location.startswith(f"{UNSPLASH_API_BASE}/"):
                failed += 1
                continue

            content = None
            content_type = ""
            try:
                # Register the download (required by Unsplash API guidelines);
                # the response carries the actual file URL to fetch. A non-JSON
                # body here must fail this one photo, not the whole request.
                dl_resp = client.get(download_location, headers=auth_headers, timeout=10.0)
                image_url = ""
                if dl_resp.status_code == 200:
                    # A non-JSON or non-object body must fail this one photo,
                    # not 500 the whole request.
                    with contextlib.suppress(ValueError, AttributeError):
                        image_url = _as_str(dl_resp.json().get("url"))
                if not image_url:
                    image_url = fallback_url
                if not image_url.startswith(UNSPLASH_IMAGE_HOST):
                    failed += 1
                    continue

                # Stream and cap the download so a huge (or mis-declared) body
                # can't be buffered whole - reject before exceeding the limit.
                with client.stream("GET", image_url) as img_resp:
                    content_type = img_resp.headers.get("content-type", "")
                    declared = img_resp.headers.get("content-length", "")
                    if (
                        img_resp.status_code != 200
                        or not content_type.startswith("image/")
                        or (declared.isdigit() and int(declared) > UNSPLASH_MAX_IMAGE_BYTES)
                    ):
                        failed += 1
                        continue
                    buf = bytearray()
                    for chunk in img_resp.iter_bytes():
                        buf += chunk
                        if len(buf) > UNSPLASH_MAX_IMAGE_BYTES:
                            break
                    if len(buf) > UNSPLASH_MAX_IMAGE_BYTES:
                        failed += 1
                        continue
                    content = bytes(buf)
            except httpx.HTTPError:
                failed += 1
                continue

            try:
                enforce_storage_quota(workspace.organization, len(content))
            except StorageQuotaExceededError:
                quota_exceeded = True
                break

            filename = f"unsplash-{photo_id}.jpg"
            asset = MediaAsset.objects.create(
                organization=workspace.organization,
                workspace=workspace,
                uploaded_by=request.user,
                file=ContentFile(content, name=filename),
                filename=filename,
                media_type=MediaAsset.MediaType.IMAGE,
                mime_type=content_type,
                file_size=len(content),
                source="unsplash",
                source_url=_as_str(photo.get("photo_url")),
                attribution=f"Photo by {_as_str(photo.get('photographer')) or 'Unknown'} on Unsplash",
                alt_text=_as_str(photo.get("alt")),
            )
            new_assets.append(asset)

    if not new_assets:
        if quota_exceeded:
            return JsonResponse(
                {"error": "Storage quota exceeded. Free up space or upgrade your plan."},
                status=413,
            )
        return JsonResponse({"error": "Could not import the selected photos."}, status=502)

    # Download outside the post lock; publish the successful attachment set
    # together so a reviewer cannot confirm a half-imported carousel.
    attachments = _attach_assets_for_composer(request, workspace, new_assets, post)
    if post is not None:
        html = render_to_string(
            "composer/partials/media_list.html",
            {"media_attachments": attachments, "post": post, "workspace": workspace},
            request=request,
        )
    else:
        html = render_to_string(
            "composer/partials/media_list_pending.html",
            {"pending_assets": new_assets, "workspace": workspace},
            request=request,
        )

    return JsonResponse(
        {
            "html": html,
            "assets": [{"id": str(a.id), "url": a.file.url} for a in new_assets],
            "failed": failed,
        }
    )


@login_required
@require_GET
def pinterest_boards(request, workspace_id, account_id):
    """Fetch Pinterest boards for board selection in the composer."""
    workspace = _get_workspace(request, workspace_id)
    account = get_object_or_404(SocialAccount, id=account_id, workspace=workspace, platform="pinterest")

    from apps.credentials.models import resolve_platform_credentials
    from providers import get_provider

    # .env is dominant; admin-entered org credentials are the fallback.
    credentials = resolve_platform_credentials("pinterest", workspace.organization_id)

    provider = get_provider("pinterest", credentials)

    # Refresh token if expiring
    access_token = account.oauth_access_token
    if account.token_expires_at and account.is_token_expiring_soon:
        try:
            access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception:
            return JsonResponse({"error": "Token refresh failed"}, status=502)

    try:
        boards = provider.get_boards(access_token)
    except Exception:
        return JsonResponse({"error": "Failed to fetch boards"}, status=502)

    return JsonResponse({"boards": [{"id": b.get("id"), "name": b.get("name")} for b in boards]})


@login_required
@require_GET
def tiktok_creator_info(request, workspace_id, account_id):
    """Fetch TikTok creator info for the composer's TikTok settings panel.

    TikTok's integration guidelines require querying this fresh before each
    post: the allowed privacy levels depend on the app's audit status and the
    creator's account settings.
    """
    workspace = _get_workspace(request, workspace_id)
    account = get_object_or_404(SocialAccount, id=account_id, workspace=workspace, platform="tiktok")

    from apps.credentials.models import resolve_platform_credentials
    from providers import get_provider

    credentials = resolve_platform_credentials("tiktok", workspace.organization_id)
    provider = get_provider("tiktok", credentials)

    # This endpoint enriches the composer panel; the real privacy/audit gate is
    # enforced at publish time. When the creator-info lookup can't run (no
    # token, expired token, TikTok API down), degrade to a 200 with empty
    # options and let the panel fall back to its defaults, rather than logging
    # a 5xx in the browser on every composer load.
    def _unavailable(reason):
        return JsonResponse(
            {
                "available": False,
                "error": reason,
                "creator_nickname": "",
                "privacy_level_options": [],
                "comment_disabled": False,
                "duet_disabled": False,
                "stitch_disabled": False,
                "max_video_post_duration_sec": None,
            }
        )

    # Refresh token if expiring
    access_token = account.oauth_access_token
    if account.token_expires_at and account.is_token_expiring_soon:
        try:
            access_token = account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception:
            return _unavailable("Token refresh failed")

    try:
        info = provider.query_creator_info(access_token)
    except Exception:
        return _unavailable("Failed to fetch creator info")

    return JsonResponse(
        {
            "available": True,
            "creator_nickname": info.get("creator_nickname", ""),
            "privacy_level_options": info.get("privacy_level_options") or [],
            "comment_disabled": bool(info.get("comment_disabled")),
            "duet_disabled": bool(info.get("duet_disabled")),
            "stitch_disabled": bool(info.get("stitch_disabled")),
            "max_video_post_duration_sec": info.get("max_video_post_duration_sec"),
        }
    )


@contextlib.contextmanager
def _media_edit(request, workspace, post_id):
    """Serialize saved-post attachment changes with the calendar's locked review."""
    with transaction.atomic():
        post = get_object_or_404(Post.objects.select_for_update(), pk=post_id, workspace=workspace)
        require_post_edit(request, post)
        yield post


def _record_media_change(post):
    # The shared attachment set is part of every account's reviewed content.
    # Advance the existing parent edit clock, not one clock per checkbox.
    post.save(update_fields=["updated_at"])
    _revert_approved_to_review(post)


def _append_post_media(post, assets):
    """Append missing assets in order. The caller holds the parent lock."""
    existing = {pm.media_asset_id: pm for pm in post.media_attachments.filter(media_asset__in=assets)}
    last = post.media_attachments.aggregate(last=models.Max("position"))["last"] or 0
    new = []
    for asset in assets:
        if asset.pk not in existing:
            pm = PostMedia(post=post, media_asset=asset, position=last + len(new) + 1)
            existing[asset.pk] = pm
            new.append(pm)
    if new:
        PostMedia.objects.bulk_create(new)
        _record_media_change(post)
    return [existing[asset.pk] for asset in assets]


@login_required
@require_permission("create_posts")
@require_POST
def attach_media(request, workspace_id, post_id):
    """Attach a media asset to a post."""
    workspace = _get_workspace(request, workspace_id)
    with _media_edit(request, workspace, post_id) as post:
        media_asset_id = request.POST.get("media_asset_id")
        if not media_asset_id:
            return JsonResponse({"error": "media_asset_id required"}, status=400)
        asset = get_object_or_404(
            MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id), id=media_asset_id
        )
        attachments = _append_post_media(post, [asset])

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": attachments,
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
def attach_pending_media(request, workspace_id):
    """Attach a library media asset as pending (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)
    media_asset_id = request.POST.get("media_asset_id")

    if not media_asset_id:
        return JsonResponse({"error": "media_asset_id required"}, status=400)

    pending = PendingMedia(request, workspace)
    pending.require_editor()
    asset = get_object_or_404(
        MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id),
        id=media_asset_id,
    )

    if str(asset.pk) in pending.items:
        return HttpResponse(status=204)
    pending.add([asset])

    response = render(
        request,
        "composer/partials/media_list_pending.html",
        {
            "pending_assets": [asset],
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


def _with_bound_media(response, request, post):
    # The same document stays open. Replace pending remove buttons with the
    # saved relationship's own URL, including on the first timer receipt.
    html = render_to_string(
        "composer/partials/media_list.html",
        {
            "workspace": post.workspace,
            "post": post,
            "media_attachments": post.media_attachments.select_related("media_asset"),
        },
        request=request,
    )
    response.status_code = 200
    response.write(format_html('<div id="media-list" hx-swap-oob="innerHTML">{}</div>', html))
    return response


def _attach_assets_for_composer(request, workspace, assets, post=None):
    if post is None:
        PendingMedia(request, workspace).add(assets, fresh=True)
        return []

    # After binding, the post URL identifies the only attachment destination.
    with _media_edit(request, workspace, post.pk) as locked_post:
        return _append_post_media(locked_post, assets)


class _UploadRejectedError(Exception):
    """A composer upload failed validation; ``status`` is the HTTP code to answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _store_composer_upload(request, workspace, uploaded_file, *, images_only=False):
    """Store a composer or idea upload through the media library's own validation.

    ``create_asset`` sniffs the real type from the bytes, renames the stored
    file to the extension those bytes justify, and enforces the storage quota.
    Building the ``MediaAsset`` by hand trusted the client's Content-Type and
    kept the uploader's filename, so "probe.html" claimed as image/jpeg landed
    in the public media tree as text/html.

    Raises ``PermissionDenied`` without ``upload_media`` (the media library's
    own upload route requires it) and ``_UploadRejectedError`` for a file that fails
    validation.
    """
    from apps.media_library.quotas import StorageQuotaExceededError
    from apps.media_library.services import create_asset
    from apps.media_library.tasks import process_media_asset

    if not membership_permissions(request).get("upload_media", False):
        raise PermissionDenied("Permission denied: upload_media")

    if images_only and sniff_mime(uploaded_file) not in ALLOWED_MIME_TYPES["image"]:
        raise _UploadRejectedError("Only image files are allowed")

    try:
        asset = create_asset(
            organization=workspace.organization,
            workspace=workspace,
            uploaded_file=uploaded_file,
            uploaded_by=request.user,
            source="upload",
        )
    except ValidationError as exc:
        raise _UploadRejectedError(" ".join(exc.messages)) from exc
    except StorageQuotaExceededError as exc:
        raise _UploadRejectedError("Storage quota exceeded.", status=413) from exc

    process_media_asset(str(asset.id))
    return asset


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
def upload_media(request, workspace_id, post_id=None):
    """Upload a file directly from the composer and optionally attach to a post."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file")

    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    # Authorise the post before anything is stored, so a refused attach can't
    # leave an orphaned asset behind.
    post = None
    if post_id:
        post = get_object_or_404(Post, id=post_id, workspace=workspace)
        require_post_edit(request, post)
    else:
        PendingMedia(request, workspace).require_editor()

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)

    attachments = _attach_assets_for_composer(request, workspace, [asset], post)
    if post is not None:
        response = render(
            request,
            "composer/partials/media_list.html",
            {
                "media_attachments": attachments,
                "post": post,
                "workspace": workspace,
            },
        )
    else:
        response = render(
            request,
            "composer/partials/media_list_pending.html",
            {
                "pending_assets": [asset],
                "workspace": workspace,
            },
        )

    response["X-Uploaded-Asset-Id"] = str(asset.id)
    response["X-Uploaded-Asset-Url"] = asset.file.url
    return response


@login_required
@require_permission("create_posts")
@require_POST
def remove_media(request, workspace_id, post_id, media_id):
    """Remove a media attachment from a post."""
    workspace = _get_workspace(request, workspace_id)
    with _media_edit(request, workspace, post_id) as post:
        attachment = PostMedia.objects.filter(id=media_id, post=post).first()
        if attachment is not None:
            # A scheduled video-only channel or pin must keep its required media.
            reason = media_change_blocker(post, media_types_after=post_media_types(post, excluding=attachment))
            if reason:
                return HttpResponse(reason, status=400, content_type="text/plain")
            attachment.delete()
            _record_media_change(post)

    response = render(
        request,
        "composer/partials/media_list.html",
        {
            "media_attachments": post.media_attachments.select_related("media_asset").all(),
            "post": post,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


def _asset_in_use(asset):
    """Whether any post or idea still references ``asset``."""
    return (
        PostMedia.objects.filter(media_asset=asset).exists()
        or IdeaMedia.objects.filter(media_asset=asset).exists()
        or Idea.objects.filter(media_asset=asset).exists()
    )


@login_required
@require_permission("create_posts")
@require_POST
@handle_pending_conflict
def remove_pending_media(request, workspace_id, asset_id):
    """Remove a pending media asset (before post is saved)."""
    workspace = _get_workspace(request, workspace_id)

    from apps.media_library.services import delete_asset

    pending = PendingMedia(request, workspace)
    pending.check_form(request.POST)
    pending_assets = [asset for asset in pending.assets() if asset.pk != asset_id]
    if pending.remove(str(asset_id)):
        asset = MediaAsset.objects.filter(id=asset_id, workspace=workspace, uploaded_by=request.user).first()
        if asset and not _asset_in_use(asset):
            with contextlib.suppress(Exception):
                delete_asset(asset)

    response = render(
        request,
        "composer/partials/media_list_pending.html",
        {
            "pending_assets": pending_assets,
            "workspace": workspace,
        },
    )
    response["HX-Trigger"] = "previewUpdate"
    return response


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


# ---------------------------------------------------------------------------
# Create landing page & Idea CRUD
# ---------------------------------------------------------------------------


def _idea_columns(workspace, tag=None):
    """Build Kanban columns from IdeaGroup for a workspace, optionally filtered by tag."""
    groups = ensure_idea_groups(workspace.id)

    ideas_qs = (
        Idea.objects.for_workspace(workspace.id)
        .select_related("author", "media_asset")
        .prefetch_related("media_attachments__media_asset")
        .order_by("position", "-created_at")
    )
    if tag:
        ideas_qs = ideas_qs.filter(tags__contains=[tag])

    grouped_ideas = {str(grp.id): [] for grp in groups}
    for idea in ideas_qs:
        _prepare_idea_for_kanban(idea)

        group_key = str(idea.group_id) if idea.group_id else ""
        if group_key in grouped_ideas:
            grouped_ideas[group_key].append(idea)

    columns = []
    for grp in groups:
        columns.append(
            {
                "id": str(grp.id),
                "key": str(grp.id),
                "label": grp.name,
                "ideas": grouped_ideas.get(str(grp.id), []),
            }
        )

    # All workspace tags from the Tag model
    all_tags = list(Tag.objects.for_workspace(workspace.id).values_list("name", flat=True))

    return columns, all_tags


def _parse_media_asset_ids(raw_ids):
    """Parse ordered media ids from CSV, preserving order and removing duplicates."""
    ordered = []
    seen = set()
    for token in (raw_ids or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            normalized = str(uuid.UUID(token))
        except (ValueError, TypeError, AttributeError):
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _build_idea_media_payload(idea):
    """Build ordered media payload and attachment list for Kanban rendering."""
    attachments = [att for att in idea.media_attachments.all() if att.media_asset_id and att.media_asset]
    media_payload = []
    for att in attachments:
        asset = att.media_asset
        media_payload.append(
            {
                "asset_id": str(asset.id),
                "url": asset.file.url if asset.file else "",
                "filename": asset.filename,
                "media_type": asset.media_type,
                "position": att.position,
            }
        )

    # Legacy fallback for ideas that only have the old single media pointer.
    if not media_payload and idea.media_asset_id and idea.media_asset:
        media_payload.append(
            {
                "asset_id": str(idea.media_asset_id),
                "url": idea.media_asset.file.url if idea.media_asset.file else "",
                "filename": idea.media_asset.filename,
                "media_type": idea.media_asset.media_type,
                "position": 0,
            }
        )
    return media_payload, attachments


def _prepare_idea_for_kanban(idea):
    """Attach computed media/tag fields used by Kanban templates."""
    media_payload, attachments = _build_idea_media_payload(idea)
    idea.media_payload_json = json.dumps(media_payload)
    idea.tags_payload_json = json.dumps(idea.tags or [])
    idea.media_count = len(media_payload)
    idea.cover_media = attachments[0].media_asset if attachments else idea.media_asset
    return idea


def _render_idea_card_fragment(request, idea):
    """Render a single Kanban idea card fragment."""
    _prepare_idea_for_kanban(idea)
    return render_to_string(
        "composer/partials/idea_card.html",
        {
            "idea": idea,
            "group_id": str(idea.group_id) if idea.group_id else "",
        },
        request=request,
    )


def _render_kanban_column_fragment(request, group):
    """Render a single Kanban column fragment."""
    return render_to_string(
        "composer/partials/kanban_column.html",
        {
            "col": {
                "id": str(group.id),
                "key": str(group.id),
                "label": group.name,
                "ideas": [],
            },
        },
        request=request,
    )


def _wants_json_response(request):
    """Detect whether mutation endpoint should return JSON payload."""
    accept = request.headers.get("Accept", "")
    return "application/json" in accept.lower()


def _normalize_media_asset_ids(raw_ids="", extra_ids=None):
    """Normalize media IDs from mixed inputs while preserving first-seen order."""
    chunks = []
    if isinstance(raw_ids, str):
        chunks.append(raw_ids)
    elif raw_ids:
        chunks.extend(str(item) for item in raw_ids)
    if extra_ids:
        chunks.extend(str(item) for item in extra_ids)
    return _parse_media_asset_ids(",".join(chunks))


def _sync_idea_media_attachments(idea, workspace, ordered_asset_ids):
    """Synchronize IdeaMedia rows to match ordered ids and keep cover pointer aligned."""
    from apps.media_library.models import MediaAsset

    normalized_ids = _normalize_media_asset_ids(ordered_asset_ids)
    if normalized_ids:
        valid_assets = set(
            str(aid)
            for aid in MediaAsset.objects.filter(workspace=workspace, id__in=normalized_ids).values_list(
                "id", flat=True
            )
        )
        ordered_ids = [aid for aid in normalized_ids if aid in valid_assets]
    else:
        ordered_ids = []

    existing_attachments = list(idea.media_attachments.all())
    existing = {str(att.media_asset_id): att for att in existing_attachments}
    ids_to_keep = set(ordered_ids)
    ids_to_delete = [att.id for att in existing_attachments if str(att.media_asset_id) not in ids_to_keep]
    if ids_to_delete:
        IdeaMedia.objects.filter(id__in=ids_to_delete).delete()

    to_create = []
    to_update = []
    now = timezone.now()
    for position, asset_id in enumerate(ordered_ids):
        attachment = existing.get(asset_id)
        if attachment:
            if attachment.position != position:
                attachment.position = position
                attachment.updated_at = now
                to_update.append(attachment)
            continue
        to_create.append(
            IdeaMedia(
                idea=idea,
                media_asset_id=asset_id,
                position=position,
            )
        )

    if to_create:
        IdeaMedia.objects.bulk_create(to_create)
    if to_update:
        IdeaMedia.objects.bulk_update(to_update, ["position", "updated_at"])

    cover_id = ordered_ids[0] if ordered_ids else None
    current_cover_id = str(idea.media_asset_id) if idea.media_asset_id else None
    if current_cover_id != cover_id:
        idea.media_asset_id = cover_id
        idea.save(update_fields=["media_asset", "updated_at"])


@login_required
@require_permission("create_posts")
def create_landing(request, workspace_id):
    """Render the Create landing page with Ideas Kanban board."""
    from apps.composer.builtin_templates import (
        CATEGORIES,
        get_all_templates,
        get_featured_templates,
    )

    workspace = _get_workspace(request, workspace_id)
    tab = request.GET.get("tab", "ideas")
    tag = request.GET.get("tag")

    columns, all_tags = _idea_columns(workspace, tag)

    feeds = Feed.objects.for_workspace(workspace.id)

    context = {
        "workspace": workspace,
        "tab": tab,
        "columns": columns,
        "all_tags": all_tags,
        "active_tag": tag,
        "featured_templates": get_featured_templates(),
        "builtin_templates": get_all_templates(),
        "template_categories": CATEGORIES,
        "feeds": feeds,
        "media_input_accept": get_accepted_file_types("image", "video"),
    }
    return render(request, "composer/create_landing.html", context)


@login_required
@require_permission("create_posts")
@require_POST
def idea_upload_media(request, workspace_id):
    """Upload media for Idea modals and return an asset id for reliable save binding."""
    workspace = _get_workspace(request, workspace_id)
    uploaded_file = request.FILES.get("file") or request.FILES.get("media")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    try:
        asset = _store_composer_upload(request, workspace, uploaded_file)
    except _UploadRejectedError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "asset_id": str(asset.id),
            "filename": asset.filename,
            "url": asset.file.url if asset.file else "",
            "size": asset.file_size,
            "media_type": asset.media_type,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create(request, workspace_id):
    """Create a new idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    title = request.POST.get("title", "").strip()
    description = request.POST.get("description", "").strip()
    tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    if not title:
        return HttpResponse("Title is required.", status=400)

    # Assign to the specified group or default to the first group
    group_id = request.POST.get("group")
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
    else:
        group = IdeaGroup.objects.for_workspace(workspace.id).order_by("position").first()

    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))

    # Handle media: pre-uploaded IDs (preferred), direct multipart upload fallback,
    # or legacy single pre-uploaded asset id.
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    media_asset_id = request.POST.get("media_asset_id", "").strip()
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    elif not media_asset_ids and media_asset_id:
        from apps.media_library.models import MediaAsset

        legacy_asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
        if legacy_asset:
            media_asset_ids.append(str(legacy_asset.id))

    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea = Idea.objects.create(
            workspace=workspace,
            author=request.user,
            title=title,
            description=description,
            tags=tags,
            group=group,
            status=Idea.Status.UNASSIGNED,
            media_asset_id=media_asset_ids[0] if media_asset_ids else None,
        )

        if has_multi_media_payload or media_asset_ids:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, tags)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_edit(request, workspace_id, idea_id):
    """Edit an existing idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    previous_group_id = str(idea.group_id) if idea.group_id else ""

    idea.title = request.POST.get("title", idea.title).strip()
    idea.description = request.POST.get("description", idea.description).strip()
    idea.tags = parse_and_truncate_tag_string(request.POST.get("tags", ""))

    group_id = request.POST.get("group", "").strip()
    if group_id:
        group = IdeaGroup.objects.filter(id=group_id, workspace=workspace).first()
        if group:
            idea.group = group

    # Handle media attachments:
    # - preferred: ordered media_asset_ids list
    # - fallback: legacy single media_asset_id + remove_media
    has_multi_media_payload = "media_asset_ids" in request.POST
    media_asset_ids = _normalize_media_asset_ids(request.POST.get("media_asset_ids", ""))
    uploaded_file = request.FILES.get("media") or request.FILES.get("file")
    uploaded_asset = None
    if uploaded_file:
        try:
            uploaded_asset = _store_composer_upload(request, workspace, uploaded_file)
        except _UploadRejectedError as exc:
            return HttpResponse(str(exc), status=exc.status)
        media_asset_ids.append(str(uploaded_asset.id))
    media_asset_ids = _normalize_media_asset_ids(media_asset_ids)

    with transaction.atomic():
        idea.save(update_fields=["title", "description", "tags", "group", "updated_at"])

        if has_multi_media_payload:
            _sync_idea_media_attachments(idea, workspace, media_asset_ids)
        else:
            media_asset_id = request.POST.get("media_asset_id", "").strip()
            remove_media = request.POST.get("remove_media") == "true"

            if uploaded_asset:
                _sync_idea_media_attachments(idea, workspace, [str(uploaded_asset.id)])
            elif media_asset_id:
                from apps.media_library.models import MediaAsset

                asset = MediaAsset.objects.filter(id=media_asset_id, workspace=workspace).first()
                if asset:
                    _sync_idea_media_attachments(idea, workspace, [str(asset.id)])
            elif remove_media:
                _sync_idea_media_attachments(idea, workspace, [])

    # Sync any new tags to the Tag model
    _sync_tags_to_model(workspace, idea.tags)

    if _wants_json_response(request):
        idea = (
            Idea.objects.for_workspace(workspace.id)
            .select_related("media_asset")
            .prefetch_related("media_attachments__media_asset")
            .get(id=idea.id)
        )
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea.id),
                "previous_group_id": previous_group_id,
                "group_id": str(idea.group_id) if idea.group_id else "",
                "tags": idea.tags or [],
                "card_html": _render_idea_card_fragment(request, idea),
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_create_post(request, workspace_id, idea_id):
    """Create a new draft post from an idea and return composer redirect metadata."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(
        Idea.objects.for_workspace(workspace.id)
        .select_related("media_asset")
        .prefetch_related("media_attachments__media_asset"),
        id=idea_id,
    )

    tags = []
    if isinstance(idea.tags, list):
        tags = [tag.strip() for tag in idea.tags if isinstance(tag, str) and tag.strip()]

    ordered_media_asset_ids = []
    seen_media_ids = set()
    for attachment in idea.media_attachments.all():
        if not attachment.media_asset_id:
            continue
        media_id = str(attachment.media_asset_id)
        if media_id in seen_media_ids:
            continue
        seen_media_ids.add(media_id)
        ordered_media_asset_ids.append(media_id)

    # Legacy fallback: old ideas may only have the single media pointer set.
    if not ordered_media_asset_ids and idea.media_asset_id:
        ordered_media_asset_ids.append(str(idea.media_asset_id))

    connected_accounts = list(
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .order_by("platform", "account_name", "id")
    )

    with transaction.atomic():
        post = Post.objects.create(
            workspace=workspace,
            author=request.user,
            title=idea.title or "",
            caption=idea.description or "",
            tags=tags,
        )

        if ordered_media_asset_ids:
            PostMedia.objects.bulk_create(
                [
                    PostMedia(
                        post=post,
                        media_asset_id=asset_id,
                        position=index,
                    )
                    for index, asset_id in enumerate(ordered_media_asset_ids)
                ]
            )

        if connected_accounts:
            PlatformPost.objects.bulk_create(
                [
                    PlatformPost(
                        post=post,
                        social_account=account,
                    )
                    for account in connected_accounts
                ]
            )

        idea.post = post
        idea.save(update_fields=["post", "updated_at"])

    from django.urls import reverse

    compose_url = reverse("composer:compose_edit", kwargs={"workspace_id": workspace.id, "post_id": post.id})
    return JsonResponse(
        {
            "ok": True,
            "post_id": str(post.id),
            "compose_url": compose_url,
        }
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_delete(request, workspace_id, idea_id):
    """Delete an idea via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    group_id = str(idea.group_id) if idea.group_id else ""
    idea.delete()

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "idea_id": str(idea_id),
                "group_id": group_id,
            }
        )

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "ideaChanged"},
    )


@login_required
@require_permission("create_posts")
@require_POST
def idea_move(request, workspace_id, idea_id):
    """Move an idea to a new column/position via HTMX (drag-and-drop)."""
    workspace = _get_workspace(request, workspace_id)
    idea = get_object_or_404(Idea, id=idea_id, workspace=workspace)
    new_group_id = request.POST.get("group")
    new_position = request.POST.get("position")

    # Support both group-based and legacy status-based moves
    if new_group_id:
        group = IdeaGroup.objects.filter(id=new_group_id, workspace=workspace).first()
        if group:
            idea.group = group
    else:
        new_status = request.POST.get("status")
        if new_status and new_status in dict(Idea.Status.choices):
            idea.status = new_status
    if new_position is not None:
        with contextlib.suppress(ValueError, TypeError):
            idea.position = int(new_position)
    idea.save()

    # No HX-Trigger here - the frontend handles the move optimistically
    return HttpResponse(status=204)


@login_required
@require_permission("create_posts")
@require_GET
def idea_board(request, workspace_id):
    """Return the Kanban board partial for HTMX refresh."""
    workspace = _get_workspace(request, workspace_id)
    tag = request.GET.get("tag")
    columns, all_tags = _idea_columns(workspace, tag)

    return render(
        request,
        "composer/partials/kanban_board.html",
        {
            "workspace": workspace,
            "columns": columns,
            "all_tags": all_tags,
            "active_tag": tag,
        },
    )


# ---------------------------------------------------------------------------
# Idea Group CRUD (Kanban columns)
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_create(request, workspace_id):
    """Create a new Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        if _wants_json_response(request):
            return JsonResponse({"error": "Name is required."}, status=400)
        return HttpResponse("Name is required.", status=400)

    max_pos = IdeaGroup.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"] or 0
    group = IdeaGroup.objects.create(workspace=workspace, name=name, position=max_pos + 1)

    if _wants_json_response(request):
        return JsonResponse(
            {
                "ok": True,
                "group_id": str(group.id),
                "group_name": group.name,
                "column_html": _render_kanban_column_fragment(request, group),
            }
        )

    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_delete(request, workspace_id, group_id):
    """Delete an empty Kanban column via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    group = get_object_or_404(IdeaGroup, id=group_id, workspace=workspace)

    if group.ideas.exists():
        if _wants_json_response(request):
            return JsonResponse({"error": "Column must be empty before deleting."}, status=400)
        return HttpResponse("Column must be empty before deleting.", status=400)

    deleted_group_id = str(group.id)
    group.delete()
    if _wants_json_response(request):
        return JsonResponse({"ok": True, "group_id": deleted_group_id})
    return HttpResponse(status=204, headers={"HX-Trigger": "ideaChanged"})


@login_required
@require_permission("create_posts")
@require_POST
def idea_group_reorder(request, workspace_id):
    """Reorder Kanban columns. Expects JSON body: {"order": ["uuid1", "uuid2", ...]}."""
    workspace = _get_workspace(request, workspace_id)
    try:
        data = json.loads(request.body)
        order = data.get("order", [])
    except (json.JSONDecodeError, AttributeError):
        return HttpResponse("Invalid JSON.", status=400)

    if not order:
        return HttpResponse(status=204)

    groups = {str(g.id): g for g in IdeaGroup.objects.for_workspace(workspace.id)}
    for position, group_id in enumerate(order):
        group = groups.get(group_id)
        if group and group.position != position:
            group.position = position
            group.save(update_fields=["position"])

    return HttpResponse(status=204)


# ---------------------------------------------------------------------------
# Content Categories CRUD
# ---------------------------------------------------------------------------


@login_required
def category_list(request, workspace_id):
    """Settings page for managing content categories."""
    workspace = _get_workspace(request, workspace_id)
    categories = ContentCategory.objects.for_workspace(workspace.id)
    form = ContentCategoryForm()
    perms = membership_permissions(request)

    return render(
        request,
        "composer/categories.html",
        {
            "workspace": workspace,
            "categories": categories,
            "form": form,
            # Mirror the decorators on category_create and category_edit/delete.
            "can_create_categories": perms.get("create_posts", False),
            "can_edit_categories": perms.get("create_posts", False) and perms.get("edit_others_posts", False),
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def category_create(request, workspace_id):
    """Create a new content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    form = ContentCategoryForm(request.POST)

    if not form.is_valid():
        return HttpResponse("Invalid data.", status=400)

    category = form.save(commit=False)
    category.workspace = workspace
    max_pos = ContentCategory.objects.for_workspace(workspace.id).aggregate(models.Max("position"))["position__max"]
    category.position = (max_pos or 0) + 1
    category.save()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


@login_required
@require_permission("create_posts")
@require_permission("edit_others_posts")
@require_POST
def category_edit(request, workspace_id, category_id):
    """Edit a content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    category = get_object_or_404(ContentCategory, id=category_id, workspace=workspace)
    form = ContentCategoryForm(request.POST, instance=category)

    if not form.is_valid():
        return HttpResponse("Invalid data.", status=400)

    form.save()
    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


@login_required
@require_permission("create_posts")
@require_permission("edit_others_posts")
@require_POST
def category_delete(request, workspace_id, category_id):
    """Delete a content category via HTMX."""
    workspace = _get_workspace(request, workspace_id)
    category = get_object_or_404(ContentCategory, id=category_id, workspace=workspace)
    category.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "categoryChanged"},
    )


# ---------------------------------------------------------------------------
# Post Templates
# ---------------------------------------------------------------------------


@login_required
def template_list(request, workspace_id):
    """Settings page for managing post templates."""
    workspace = _get_workspace(request, workspace_id)
    templates = list(PostTemplate.objects.for_workspace(workspace.id).select_related("created_by"))

    return render(
        request,
        "composer/templates_list.html",
        {
            "workspace": workspace,
            "templates": templates,
            "deletable_template_ids": {tpl.id for tpl in templates if _can_delete_template(request, tpl)},
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def save_as_template(request, workspace_id, post_id):
    """Save the current post as a reusable template."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(Post, id=post_id, workspace=workspace)

    name = request.POST.get("template_name", "").strip()
    if not name:
        name = f"Template from {post.caption_snippet or 'post'}"

    description = request.POST.get("template_description", "").strip()

    template_data = {
        "caption": post.caption,
        "first_comment": post.first_comment,
        "category_id": str(post.category_id) if post.category_id else None,
        "tags": post.tags,
        "platform_account_ids": [str(pp.social_account_id) for pp in post.platform_posts.all()],
        "media_asset_ids": [str(pm.media_asset_id) for pm in post.media_attachments.all()],
    }

    PostTemplate.objects.create(
        workspace=workspace,
        name=name,
        description=description,
        template_data=template_data,
        created_by=request.user,
    )

    if request.htmx:
        return HttpResponse(
            status=204,
            headers={"HX-Trigger": "templateSaved"},
        )
    return redirect("composer:compose_edit", workspace_id=workspace.id, post_id=post.id)


def _can_delete_template(request, tpl):
    """Templates are shared: the creator may delete their own, anyone else needs ``edit_others_posts``."""
    perms = membership_permissions(request)
    if not perms.get("create_posts", False):
        return False
    return tpl.created_by_id == request.user.id or perms.get("edit_others_posts", False)


@login_required
@require_permission("create_posts")
@require_POST
def template_delete(request, workspace_id, template_id):
    """Delete a post template."""
    workspace = _get_workspace(request, workspace_id)
    tpl = get_object_or_404(PostTemplate, id=template_id, workspace=workspace)
    if not _can_delete_template(request, tpl):
        raise PermissionDenied("You do not have permission to delete this template.")
    tpl.delete()

    return HttpResponse(
        status=204,
        headers={"HX-Trigger": "templateChanged"},
    )


@login_required
@require_GET
def template_picker(request, workspace_id):
    """HTMX partial returning list of templates for the picker modal."""
    workspace = _get_workspace(request, workspace_id)
    templates = PostTemplate.objects.for_workspace(workspace.id).select_related("created_by")

    return render(
        request,
        "composer/partials/template_picker.html",
        {
            "workspace": workspace,
            "templates": templates,
        },
    )


@login_required
@require_GET
def use_template(request, workspace_id, template_id):
    """Redirect to composer with template data pre-filled."""
    workspace = _get_workspace(request, workspace_id)
    get_object_or_404(PostTemplate, id=template_id, workspace=workspace)

    from django.urls import reverse

    compose_url = reverse("composer:compose", kwargs={"workspace_id": workspace.id})
    return redirect(f"{compose_url}?template={template_id}")


# ---------------------------------------------------------------------------
# CSV Import
# ---------------------------------------------------------------------------


@login_required
@require_permission("create_posts")
def csv_upload(request, workspace_id):
    """Render CSV upload page or handle file upload and show column mapping."""
    workspace = _get_workspace(request, workspace_id)

    if request.method == "POST" and request.FILES.get("csv_file"):
        import csv
        import io

        csv_file = request.FILES["csv_file"]
        if csv_file.size and csv_file.size > MAX_CSV_UPLOAD_BYTES:
            return render(
                request,
                "composer/csv_import.html",
                {"workspace": workspace, "error": "CSV file too large (max 5 MB)."},
            )
        decoded = csv_file.read().decode("utf-8-sig")
        reader = csv.reader(io.StringIO(decoded))
        rows = list(reader)

        if not rows:
            return render(
                request,
                "composer/csv_import.html",
                {"workspace": workspace, "error": "CSV file is empty."},
            )

        headers = rows[0]
        preview_rows = rows[1:6]  # First 5 data rows

        # Auto-detect column mapping
        field_map = {
            "date": ["date", "publish_date", "scheduled_date"],
            "time": ["time", "publish_time", "scheduled_time"],
            "platforms": ["platform", "platforms", "channel", "channels"],
            "caption": ["caption", "text", "content", "message", "body"],
            "media_url": ["media_url", "media", "image_url", "image", "video_url"],
            "category": ["category", "content_category", "type"],
            "tags": ["tags", "labels", "tag"],
            "first_comment": ["first_comment", "comment"],
        }

        auto_mapping = {}
        for col_idx, header in enumerate(headers):
            header_lower = header.strip().lower().replace(" ", "_")
            for field, aliases in field_map.items():
                if header_lower in aliases:
                    auto_mapping[field] = col_idx
                    break

        # Store CSV in session for the next step
        request.session[f"csv_import_{workspace.id}"] = {
            "headers": headers,
            "rows": rows[1:],  # Exclude header
            "filename": csv_file.name,
        }

        return render(
            request,
            "composer/partials/csv_mapping.html",
            {
                "workspace": workspace,
                "headers": headers,
                "preview_rows": preview_rows,
                "auto_mapping": auto_mapping,
                "field_choices": list(field_map.keys()),
            },
        )

    return render(
        request,
        "composer/csv_import.html",
        {"workspace": workspace},
    )


@login_required
@require_permission("create_posts")
@require_POST
def csv_preview(request, workspace_id):
    """Validate CSV rows with the selected column mapping and show preview."""
    workspace = _get_workspace(request, workspace_id)
    csv_data = request.session.get(f"csv_import_{workspace.id}")

    if not csv_data:
        return HttpResponse("No CSV data found. Please upload again.", status=400)

    # Parse column mapping from POST
    mapping = {}
    for field in ["date", "time", "platforms", "caption", "media_url", "category", "tags", "first_comment"]:
        col_idx = request.POST.get(f"map_{field}", "")
        if col_idx != "":
            import contextlib

            with contextlib.suppress(ValueError, TypeError):
                mapping[field] = int(col_idx)

    rows = csv_data["rows"]
    errors = []
    valid_count = 0

    from apps.social_accounts.models import SocialAccount

    valid_platforms = {p[0].lower() for p in SocialAccount.Platform.choices}
    connected_accounts = set(
        SocialAccount.objects.for_workspace(workspace.id)
        .filter(connection_status=SocialAccount.ConnectionStatus.CONNECTED)
        .values_list("platform", flat=True)
    )

    for row_idx, row in enumerate(rows, start=2):  # Row 2 = first data row
        row_errors = []

        # Validate date
        if "date" in mapping:
            date_val = row[mapping["date"]].strip() if mapping["date"] < len(row) else ""
            if date_val:
                try:
                    from datetime import date as date_cls

                    date_cls.fromisoformat(date_val)
                except ValueError:
                    row_errors.append(f"Invalid date format '{date_val}' (expected YYYY-MM-DD)")
            else:
                row_errors.append("Date is empty")

        # Validate platforms
        if "platforms" in mapping:
            platforms_val = row[mapping["platforms"]].strip() if mapping["platforms"] < len(row) else ""
            if platforms_val:
                for p in platforms_val.split(","):
                    p = p.strip().lower()
                    if p and p not in valid_platforms:
                        row_errors.append(f"Unknown platform '{p}'")
                    elif p and p not in connected_accounts:
                        row_errors.append(f"Platform '{p}' is not connected")

        # Validate caption
        if "caption" in mapping:
            caption_val = row[mapping["caption"]].strip() if mapping["caption"] < len(row) else ""
            if not caption_val:
                row_errors.append("Caption is empty")

        if row_errors:
            errors.append({"row": row_idx, "errors": row_errors})
        else:
            valid_count += 1

    # Store mapping in session
    request.session[f"csv_mapping_{workspace.id}"] = mapping

    return render(
        request,
        "composer/partials/csv_validation.html",
        {
            "workspace": workspace,
            "total_rows": len(rows),
            "valid_count": valid_count,
            "errors": errors[:50],  # Show max 50 errors
            "has_more_errors": len(errors) > 50,
        },
    )


@login_required
@require_permission("create_posts")
@require_POST
def csv_confirm_import(request, workspace_id):
    """Kick off the CSV import as a background job."""
    workspace = _get_workspace(request, workspace_id)
    csv_data = request.session.get(f"csv_import_{workspace.id}")
    mapping = request.session.get(f"csv_mapping_{workspace.id}")

    if not csv_data or not mapping:
        return HttpResponse("No CSV data found. Please upload again.", status=400)

    from apps.social_accounts.models import SocialAccount

    rows = csv_data["rows"]
    created_count = 0
    error_count = 0
    # Dated rows for platforms a CSV row can never satisfy: it carries no
    # media and no Pinterest board. Those are kept as drafts at their date
    # rather than scheduled to fail, and the result screen says so.
    drafted_count = 0
    drafted_platforms: set[str] = set()
    # Where the workspace requires approval nothing goes out unreviewed, so
    # dated rows land as drafts on their date, for the team to submit.
    try:
        _require_approval_gate_passes(workspace)
    except ValueError:
        review_required = True
    else:
        review_required = False

    for row in rows:
        try:
            caption = row[mapping["caption"]].strip() if "caption" in mapping and mapping["caption"] < len(row) else ""
            if not caption:
                error_count += 1
                continue

            post = Post(
                workspace=workspace,
                author=request.user,
                caption=caption,
            )
            initial_pp_status = "draft"

            # Date + time
            if "date" in mapping and mapping["date"] < len(row):
                date_str = row[mapping["date"]].strip()
                time_str = ""
                if "time" in mapping and mapping["time"] < len(row):
                    time_str = row[mapping["time"]].strip()

                if date_str:
                    import zoneinfo

                    ws_tz = workspace.effective_timezone or "UTC"
                    tz = zoneinfo.ZoneInfo(ws_tz)
                    from datetime import time as time_cls

                    d = datetime.strptime(date_str, "%Y-%m-%d").date()
                    t = datetime.strptime(time_str, "%H:%M").time() if time_str else time_cls(9, 0)
                    naive_dt = datetime.combine(d, t)
                    post.scheduled_at = naive_dt.replace(tzinfo=tz)
                    initial_pp_status = "draft" if review_required else "scheduled"

            # First comment
            if "first_comment" in mapping and mapping["first_comment"] < len(row):
                post.first_comment = row[mapping["first_comment"]].strip()

            # Tags
            if "tags" in mapping and mapping["tags"] < len(row):
                tags_raw = row[mapping["tags"]].strip()
                if tags_raw:
                    post.tags = [t.strip() for t in tags_raw.split(",") if t.strip()]

            # Category
            if "category" in mapping and mapping["category"] < len(row):
                cat_name = row[mapping["category"]].strip()
                if cat_name:
                    cat, _ = ContentCategory.objects.get_or_create(
                        workspace=workspace,
                        name=cat_name,
                        defaults={"color": "#3B82F6"},
                    )
                    post.category = cat

            post.save()

            # Platforms
            if "platforms" in mapping and mapping["platforms"] < len(row):
                platforms_str = row[mapping["platforms"]].strip()
                if platforms_str:
                    for p in platforms_str.split(","):
                        p = p.strip().lower()
                        accounts = SocialAccount.objects.filter(
                            workspace=workspace,
                            platform=p,
                            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
                        )
                        for acc in accounts:
                            status = initial_pp_status
                            if status == "scheduled" and publish_blocker(acc, media_types=set()):
                                status = "draft"
                            _pp, created = PlatformPost.objects.get_or_create(
                                post=post,
                                social_account=acc,
                                defaults={
                                    "status": status,
                                    "scheduled_at": post.scheduled_at,
                                },
                            )
                            if created and status != initial_pp_status:
                                drafted_count += 1
                                drafted_platforms.add(acc.get_platform_display())

            created_count += 1
        except Exception:
            error_count += 1

    # Clean up session data
    request.session.pop(f"csv_import_{workspace.id}", None)
    request.session.pop(f"csv_mapping_{workspace.id}", None)

    return render(
        request,
        "composer/partials/csv_progress.html",
        {
            "workspace": workspace,
            "created_count": created_count,
            "error_count": error_count,
            "total_rows": len(rows),
            "drafted_count": drafted_count,
            "drafted_platforms": get_text_list(sorted(drafted_platforms), "and"),
            "review_required": review_required,
        },
    )


# ---------------------------------------------------------------------------
# Tag CRUD (JSON API endpoints)
# ---------------------------------------------------------------------------


def _sync_tags_to_model(workspace, tag_names):
    """Ensure Tag records exist for all given tag names in a workspace."""
    if not tag_names:
        return
    existing = set(Tag.objects.for_workspace(workspace.id).filter(name__in=tag_names).values_list("name", flat=True))
    new_tags = [Tag(workspace=workspace, name=name) for name in tag_names if name not in existing]
    if new_tags:
        Tag.objects.bulk_create(new_tags, ignore_conflicts=True)


@login_required
@require_GET
def tag_list(request, workspace_id):
    """Return workspace tags as JSON, optionally filtered by search query."""
    workspace = _get_workspace(request, workspace_id)
    q = request.GET.get("q", "").strip().lower()
    tags = Tag.objects.for_workspace(workspace.id)
    if q:
        tags = tags.filter(name__icontains=q)
    tag_data = [{"id": str(t.id), "name": t.name} for t in tags[:50]]
    return JsonResponse(tag_data, safe=False)


@login_required
@require_permission("create_posts")
@require_POST
def tag_create(request, workspace_id):
    """Create a new tag and return it as JSON."""
    workspace = _get_workspace(request, workspace_id)
    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "Tag name is required."}, status=400)
    tag, created = Tag.objects.get_or_create(workspace=workspace, name=name)
    return JsonResponse({"id": str(tag.id), "name": tag.name, "created": created})


# ── Feeds ──────────────────────────────────────────────────────────────────


FEED_EVENTS_PAGE_SIZE = 15
FEED_EVENTS_CACHE_TTL_SECONDS = 10 * 60
_IMG_SRC_RE = re.compile(r"""<img[^>]+src=["']([^"']+)["']""", re.IGNORECASE)


def _feed_events_cache_key(workspace_id):
    return f"composer:feed-events:{workspace_id}"


def _normalize_selected_feed_id(selected_feed_id, feeds):
    valid_feed_ids = {str(feed.id) for feed in feeds}
    if selected_feed_id in valid_feed_ids:
        return selected_feed_id
    return "all"


def _coerce_positive_int(value, default=0):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _xml_local_name(tag):
    """Return local XML tag name without namespace."""
    if not tag:
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    if ":" in tag:
        return tag.split(":", 1)[-1].lower()
    return tag.lower()


def _first_child(element, *names):
    wanted = {name.lower() for name in names}
    for child in element:
        if _xml_local_name(child.tag) in wanted:
            return child
    return None


def _first_child_text(element, *names):
    child = _first_child(element, *names)
    if child is None:
        return ""
    return (child.text or "").strip()


def _extract_atom_link(entry):
    for child in entry:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "").strip().lower()
        if href and rel in ("", "alternate"):
            return href
    for child in entry:
        if _xml_local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if href:
            return href
    return ""


def _extract_image_url(entry, summary_raw):
    for node in entry.iter():
        name = _xml_local_name(node.tag)
        if name not in {"thumbnail", "content", "enclosure"}:
            continue
        url = (node.attrib.get("url") or node.attrib.get("href") or node.attrib.get("src") or "").strip()
        media_type = (node.attrib.get("type") or "").lower()
        medium = (node.attrib.get("medium") or "").lower()
        if url and (name == "thumbnail" or medium == "image" or media_type.startswith("image/") or not media_type):
            return url

    if summary_raw:
        match = _IMG_SRC_RE.search(summary_raw)
        if match:
            return match.group(1)
    return ""


def _clean_summary(raw_summary):
    if not raw_summary:
        return ""
    return re.sub(r"\s+", " ", strip_tags(raw_summary)).strip()


def _parse_published_at(raw_value):
    if not raw_value:
        return None
    with contextlib.suppress(ValueError, TypeError, OverflowError):
        parsed = date_parser.parse(raw_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _parse_feed_document(xml_content):
    """Parse RSS/Atom document into metadata and raw entries.

    Uses safe_xml_fromstring to bound size and reject DTD/entity-bearing
    payloads (billion-laughs defence).
    """
    if isinstance(xml_content, str):
        xml_content = xml_content.encode("utf-8", errors="replace")
    root = safe_xml_fromstring(xml_content)
    if root is None:
        return None

    root_name = _xml_local_name(root.tag)
    if root_name == "rss":
        channel = _first_child(root, "channel")
        if channel is None:
            return None
        entries = [child for child in channel if _xml_local_name(child.tag) == "item"]
        return {
            "title": _first_child_text(channel, "title"),
            "website_url": _first_child_text(channel, "link"),
            "entries": entries,
            "entry_kind": "rss",
        }

    if root_name == "feed":
        entries = [child for child in root if _xml_local_name(child.tag) == "entry"]
        return {
            "title": _first_child_text(root, "title"),
            "website_url": _extract_atom_link(root),
            "entries": entries,
            "entry_kind": "atom",
        }

    if root_name == "rdf":
        channel = _first_child(root, "channel")
        entries = [child for child in root if _xml_local_name(child.tag) == "item"]
        return {
            "title": _first_child_text(channel, "title") if channel is not None else "",
            "website_url": _first_child_text(channel, "link") if channel is not None else "",
            "entries": entries,
            "entry_kind": "rss",
        }

    return None


def _build_event_from_entry(feed, parsed_feed, entry):
    kind = parsed_feed["entry_kind"]
    if kind == "atom":
        raw_title = _first_child_text(entry, "title")
        raw_link = _extract_atom_link(entry)
        raw_summary = _first_child_text(entry, "summary") or _first_child_text(entry, "content")
        raw_published = (
            _first_child_text(entry, "published")
            or _first_child_text(entry, "updated")
            or _first_child_text(entry, "issued")
        )
    else:
        raw_title = _first_child_text(entry, "title")
        raw_link = _first_child_text(entry, "link")
        raw_summary = (
            _first_child_text(entry, "description")
            or _first_child_text(entry, "summary")
            or _first_child_text(entry, "content")
        )
        raw_published = (
            _first_child_text(entry, "pubDate")
            or _first_child_text(entry, "published")
            or _first_child_text(entry, "updated")
            or _first_child_text(entry, "date")
        )

    title = raw_title or parsed_feed["title"] or feed.name or "Untitled"
    link = raw_link or parsed_feed["website_url"] or feed.website_url
    summary = _clean_summary(raw_summary)
    image_url = _extract_image_url(entry, raw_summary)
    published_at = _parse_published_at(raw_published)
    event_id = (link or f"{feed.id}:{title}:{raw_published}").strip()
    return {
        "event_id": event_id,
        "feed_id": str(feed.id),
        "feed_name": feed.name,
        "feed_favicon_url": feed.favicon_url,
        "feed_website_url": feed.website_url or parsed_feed["website_url"],
        "title": title,
        "link": link,
        "summary": summary,
        "image_url": image_url,
        "published_at": published_at,
    }


def _safe_fetch_feed(url, headers, *, timeout=8.0, max_redirects=5):
    """Fetch *url* with manual redirect handling, re-validating each hop with
    is_safe_url. Returns (response, final_url) on success or (None, None) on
    any reject path (initial-URL failed SSRF check, intermediate hop failed
    SSRF check, broken redirect, transport error).
    """
    if not is_safe_url(url):
        return None, None
    current_url = url
    try:
        response = httpx.get(current_url, headers=headers, timeout=timeout, follow_redirects=False)
    except httpx.RequestError:
        return None, None
    for _ in range(max_redirects):
        if response.status_code not in (301, 302, 303, 307, 308):
            return response, current_url
        location = response.headers.get("Location")
        if not location:
            return None, None
        next_url = urljoin(current_url, location)
        if not is_safe_url(next_url):
            return None, None
        try:
            response = httpx.get(next_url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.RequestError:
            return None, None
        current_url = next_url
    # Too many redirects.
    return None, None


def _fetch_feed_events_for_workspace(feeds):
    """Fetch and aggregate recent events across all workspace feeds.

    Each feed is re-validated against is_safe_url at fetch time (not just at
    add time), and redirects are followed manually with per-hop SSRF checks.
    This closes the DNS-rebind / redirect-bait window that would otherwise
    let a previously-valid feed URL reach internal hosts on subsequent polls.
    """
    if not feeds:
        return []

    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        "User-Agent": "wanchurk-studio RSS Reader/1.0",
    }
    all_events = []
    for feed in feeds:
        response, _final_url = _safe_fetch_feed(feed.url, headers)
        if response is None or response.status_code >= 400:
            continue
        parsed_feed = _parse_feed_document(response.content)
        if not parsed_feed:
            continue
        for entry in parsed_feed["entries"][:50]:
            all_events.append(_build_event_from_entry(feed, parsed_feed, entry))

    deduped_events = []
    seen = set()
    for event in all_events:
        dedupe_key = (event["feed_id"], event["event_id"])
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deduped_events.append(event)

    deduped_events.sort(
        key=lambda event: event["published_at"] or datetime(1970, 1, 1, tzinfo=UTC),
        reverse=True,
    )
    return deduped_events


def _get_cached_workspace_feed_events(workspace, feeds, force_refresh=False):
    """Return cached feed events and last refresh time for workspace feeds."""
    cache_key = _feed_events_cache_key(workspace.id)
    signature = tuple((str(feed.id), feed.url, feed.name, feed.website_url) for feed in feeds)
    cached = cache.get(cache_key)
    if cached and not force_refresh and cached.get("signature") == signature:
        return cached.get("events", []), cached.get("fetched_at")

    events = _fetch_feed_events_for_workspace(feeds)
    fetched_at = timezone.now()
    cache.set(
        cache_key,
        {
            "signature": signature,
            "events": events,
            "fetched_at": fetched_at,
        },
        FEED_EVENTS_CACHE_TTL_SECONDS,
    )
    return events, fetched_at


def _filter_events_for_feed(events, selected_feed_id):
    if selected_feed_id == "all":
        return events
    return [event for event in events if event["feed_id"] == selected_feed_id]


def _build_feed_events_context(workspace, selected_feed_id="all", offset=0):
    feeds = list(Feed.objects.for_workspace(workspace.id))
    selected_feed_id = _normalize_selected_feed_id(selected_feed_id, feeds)
    selected_feed = next((feed for feed in feeds if str(feed.id) == selected_feed_id), None)
    events, last_refreshed_at = _get_cached_workspace_feed_events(workspace, feeds)
    filtered_events = _filter_events_for_feed(events, selected_feed_id)
    page_events = filtered_events[offset : offset + FEED_EVENTS_PAGE_SIZE]
    next_offset = offset + FEED_EVENTS_PAGE_SIZE
    has_more = len(filtered_events) > next_offset
    return {
        "feeds": feeds,
        "selected_feed_id": selected_feed_id,
        "selected_feed": selected_feed,
        "events": page_events,
        "next_offset": next_offset,
        "has_more": has_more,
        "last_refreshed_at": last_refreshed_at,
        "total_event_count": len(filtered_events),
    }


def _render_feeds_tab(
    request,
    workspace,
    *,
    show_add_modal=False,
    add_rss_url="",
    add_error="",
    selected_feed_id="all",
):
    """Render the feeds tab partial with modal state and first event page."""
    context = _build_feed_events_context(workspace, selected_feed_id=selected_feed_id, offset=0)
    context.update(
        {
            "workspace": workspace,
            "show_add_modal": show_add_modal,
            "add_rss_url": add_rss_url,
            "add_error": add_error,
        }
    )
    return render(request, "composer/partials/feeds_tab.html", context)


def _validate_rss_url(rss_url):
    """Validate that a URL points to a reachable RSS/Atom XML feed."""
    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        "User-Agent": "wanchurk-studio RSS Validator/1.0",
    }
    response, _final_url = _safe_fetch_feed(rss_url, headers)
    if response is None:
        return False, "Could not reach this URL. Please check the link and try again.", {}

    if response.status_code >= 400:
        return False, "This URL could not be loaded as a feed.", {}

    parsed_feed = _parse_feed_document(response.content)
    if not parsed_feed:
        return False, "This URL is reachable, but it does not appear to be a valid RSS/Atom feed.", {}

    return (
        True,
        "",
        {
            "title": parsed_feed.get("title", "").strip(),
            "website_url": parsed_feed.get("website_url", "").strip(),
        },
    )


@login_required
@require_permission("create_posts")
@require_GET
def feed_list(request, workspace_id):
    """Return the feeds tab partial (empty state or feed list)."""
    workspace = _get_workspace(request, workspace_id)
    selected_feed_id = request.GET.get("feed_id", "all")
    is_append = request.GET.get("append") == "1"
    offset = _coerce_positive_int(request.GET.get("offset"), default=0)

    if is_append:
        context = _build_feed_events_context(workspace, selected_feed_id=selected_feed_id, offset=offset)
        context.update(
            {
                "workspace": workspace,
                "show_empty": False,
            }
        )
        return render(request, "composer/partials/feed_events_batch.html", context)

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_POST
def feed_add(request, workspace_id):
    """Add a feed subscription to the workspace."""
    from django.core.exceptions import ValidationError
    from django.core.validators import URLValidator

    workspace = _get_workspace(request, workspace_id)
    rss_url = request.POST.get("rss_url", "").strip()
    name = request.POST.get("name", "").strip()
    website_url = request.POST.get("website_url", "").strip()
    source = request.POST.get("source", "")
    category = request.POST.get("category", "wanchurk-favorites")
    selected_feed_id = request.POST.get("feed_id", "all")
    derived_metadata = {}

    if not rss_url:
        if source == "explore":
            return HttpResponse("Feed URL is required.", status=400)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Feed URL is required.",
            selected_feed_id=selected_feed_id,
        )

    validator = URLValidator()
    try:
        validator(rss_url)
    except ValidationError:
        if source == "explore":
            return HttpResponse("Invalid URL.", status=400)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Invalid URL.",
            selected_feed_id=selected_feed_id,
        )

    if source != "explore":
        is_valid_rss, validation_error, derived_metadata = _validate_rss_url(rss_url)
        if not is_valid_rss:
            return _render_feeds_tab(
                request,
                workspace,
                show_add_modal=True,
                add_rss_url=rss_url,
                add_error=validation_error,
                selected_feed_id=selected_feed_id,
            )

    if Feed.objects.for_workspace(workspace.id).filter(url=rss_url).exists():
        # Already subscribed - if from explore, just re-render explore view
        if source == "explore":
            return _render_explore(request, workspace, category)
        return _render_feeds_tab(
            request,
            workspace,
            show_add_modal=True,
            add_rss_url=rss_url,
            add_error="Already subscribed to this feed.",
            selected_feed_id=selected_feed_id,
        )

    resolved_name = name or derived_metadata.get("title") or rss_url
    resolved_website_url = website_url or derived_metadata.get("website_url", "")
    Feed.objects.create(
        workspace=workspace,
        name=resolved_name,
        url=rss_url,
        website_url=resolved_website_url,
        added_by=request.user,
    )
    cache.delete(_feed_events_cache_key(workspace.id))

    if source == "explore":
        response = _render_explore(request, workspace, category)
        response["HX-Trigger"] = "feedsUpdated"
        return response

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_POST
def feed_delete(request, workspace_id, feed_id):
    """Remove a feed subscription."""
    workspace = _get_workspace(request, workspace_id)
    selected_feed_id = request.POST.get("feed_id", "all")
    feed = get_object_or_404(Feed, id=feed_id, workspace=workspace)
    feed.delete()
    cache.delete(_feed_events_cache_key(workspace.id))

    return _render_feeds_tab(request, workspace, selected_feed_id=selected_feed_id)


@login_required
@require_permission("create_posts")
@require_GET
def feed_explore(request, workspace_id):
    """Return the explore feeds modal content for a given category."""
    workspace = _get_workspace(request, workspace_id)
    category = request.GET.get("category", "wanchurk-favorites")
    return _render_explore(request, workspace, category)


def _render_explore(request, workspace, category):
    """Shared helper to render the explore feeds partial."""
    from .curated_feeds import get_feed_categories, get_feeds_for_category

    subscribed_urls = set(Feed.objects.for_workspace(workspace.id).values_list("url", flat=True))
    curated = get_feeds_for_category(category)
    for feed in curated:
        feed["subscribed"] = feed["rss"] in subscribed_urls

    return render(
        request,
        "composer/partials/feeds_explore.html",
        {
            "workspace": workspace,
            "categories": get_feed_categories(),
            "active_category": category,
            "curated_feeds": curated,
        },
    )
