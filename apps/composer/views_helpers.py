"""Shared domain validation and platform-field helpers for the Post Composer."""

import uuid

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.text import get_text_list

from apps.common.validators import parse_and_truncate_youtube_tag_string
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers import is_video_only, requires_media
from providers.tiktok import VALID_PRIVACY_LEVELS as TIKTOK_PRIVACY_LEVELS

from . import editor_sheet, telegram_guard
from .models import PlatformPost, PostTemplate, PostVersion
from .services import media_blocker, post_media_types, usable_media_types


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


def _account_caption(data, key, platform, previous):
    if platform == "telegram" or f"caption_mode_{key}" in data:
        return telegram_guard.channel_caption(data, key, previous, trim=platform == "telegram")
    # Old ordinary panels sent empty hidden controls for untouched accounts.
    return data.get(f"override_caption_{key}", "").strip() or previous


_COVER_INPUTS = {
    "youtube": ("thumbnail_asset_id", "yt_thumbnail_asset_id"),
    "pinterest": ("cover_image_asset_id", "pin_cover_image_asset_id"),
}


def _chosen_cover(data, platform, key, extra):
    field, prefix = _COVER_INPUTS[platform]
    name = f"{prefix}_{key}"
    if name not in data:
        return (extra or {}).get(field)
    return data[name].strip().lower() or None


def _composer_extra(data, post, account, previous):
    """Project only the panel sent for this destination. Missing fields are not a reset."""
    acc_id = str(account.pk)
    platform = account.platform
    extra = dict(previous)
    if platform == "facebook" and f"facebook_panel_{acc_id}" in data:
        media = list(post.media_attachments.values_list("media_asset__media_type", flat=True)[:2])
        if data.get(f"facebook_post_type_{acc_id}", "").strip() == "reel" and media == ["video"]:
            extra["post_type"] = "reel"
        else:
            extra.pop("post_type", None)
    elif platform == "youtube":
        if f"yt_privacy_status_{acc_id}" in data:
            privacy = data[f"yt_privacy_status_{acc_id}"]
            if privacy in ("public", "unlisted", "private"):
                extra["privacy_status"] = privacy
        if f"yt_tags_{acc_id}" in data:
            extra["tags"] = parse_and_truncate_youtube_tag_string(data[f"yt_tags_{acc_id}"])
        if f"yt_made_for_kids_{acc_id}" in data or f"yt_panel_{acc_id}" in data:
            extra["self_declared_made_for_kids"] = data.get(f"yt_made_for_kids_{acc_id}") == "true"
        if f"yt_thumbnail_asset_id_{acc_id}" in data:
            extra["thumbnail_asset_id"] = _chosen_cover(data, platform, acc_id, previous)
    elif platform == "pinterest":
        board_id = data.get(f"pin_board_id_{acc_id}", "").strip()
        if board_id:
            extra["board_id"] = board_id
        for field in ("link_url", "alt_text", "tag_products"):
            key = f"pin_{field}_{acc_id}"
            if key in data:
                extra[field] = data[key].strip() or None
        for field, prefix in (("allow_comments", "pin_allow_comments"), ("show_similar_products", "pin_show_similar")):
            key = f"{prefix}_{acc_id}"
            if key in data or f"pin_panel_{acc_id}" in data:
                extra[field] = data.get(key) == "true"
        if f"pin_cover_image_asset_id_{acc_id}" in data:
            extra["cover_image_asset_id"] = _chosen_cover(data, platform, acc_id, previous)
    elif platform == "tiktok" and f"tiktok_privacy_level_{acc_id}" in data:
        # Only rebuild extras when the TikTok panel was part of the form,
        # so non-composer saves can't wipe a previously chosen privacy level.
        privacy = data.get(f"tiktok_privacy_level_{acc_id}", "").strip()
        if privacy not in TIKTOK_PRIVACY_LEVELS:
            # An empty/invalid submit (required-validation bypassed) must
            # not wipe a previously saved choice.
            privacy = previous.get("privacy_level", "")
        # Comment / Duet / Stitch are independent interaction settings —
        # TikTok's UX guidelines require a separate toggle per interaction,
        # each greyed out on its own when the creator disabled it.
        extra = {
            **previous,
            "disable_comment": data.get(f"tiktok_allow_comment_{acc_id}") != "true",
            "disable_duet": data.get(f"tiktok_allow_duet_{acc_id}") != "true",
            "disable_stitch": data.get(f"tiktok_allow_stitch_{acc_id}") != "true",
            "brand_organic_toggle": data.get(f"tiktok_brand_organic_{acc_id}") == "true",
            "brand_content_toggle": data.get(f"tiktok_brand_content_{acc_id}") == "true",
            "is_aigc": data.get(f"tiktok_is_aigc_{acc_id}") == "true",
        }
        if privacy:
            extra["privacy_level"] = privacy
        # Cover frame timestamp from the composer's frame picker; omitted
        # when blank/invalid so TikTok falls back to the first frame.
        # Parse with int() rather than str.isdigit() — isdigit() accepts
        # non-ASCII digits (e.g. "²", "١٢") that int() then rejects with an
        # unhandled ValueError.
        cover_ms = data.get(f"tiktok_video_cover_timestamp_ms_{acc_id}", "").strip()
        if f"tiktok_video_cover_timestamp_ms_{acc_id}" in data:
            extra.pop("video_cover_timestamp_ms", None)
        if cover_ms:
            try:
                cover_ms_val = int(cover_ms)
            except ValueError:
                cover_ms_val = -1
            if cover_ms_val >= 0:
                extra["video_cover_timestamp_ms"] = cover_ms_val
    return extra


def _account_values(data, post, row, account, *, preserve_omitted=False):
    key = str(account.pk)
    if account.platform == "youtube":
        if preserve_omitted:
            extra = dict(row.platform_extra or {})
            if f"yt_privacy_status_{key}" in data:
                privacy = data[f"yt_privacy_status_{key}"]
                if privacy in ("public", "unlisted", "private"):
                    extra["privacy_status"] = privacy
            if f"yt_tags_{key}" in data:
                extra["tags"] = parse_and_truncate_youtube_tag_string(data[f"yt_tags_{key}"])
            if f"yt_made_for_kids_{key}" in data:
                extra["self_declared_made_for_kids"] = data.get(f"yt_made_for_kids_{key}") == "true"
            if f"yt_thumbnail_asset_id_{key}" in data:
                extra["thumbnail_asset_id"] = _chosen_cover(data, "youtube", key, row.platform_extra or {})
            title = (
                (data[f"override_title_{key}"] or None)
                if f"override_title_{key}" in data
                else row.platform_specific_title
            )
            caption = data.get(f"override_caption_{key}", row.platform_specific_caption)
            comment = (
                (data[f"override_comment_{key}"] or None)
                if f"override_comment_{key}" in data
                else row.platform_specific_first_comment
            )
            return (title, caption, comment, extra)
        override_title = data.get(f"override_title_{key}", "")
        choices = _youtube_choices(data, key)
        committing = data.get("action") in _PUBLISH_COMMITTING_ACTIONS
        custom_comment = data.get(f"override_comment_{key}")
        if not committing:
            # Saving a draft never signs a publication or resolves a missing decision.
            choices["youtube_notice_acknowledged"] = False
            choices["youtube_first_comment_approved"] = False
        first_comment = custom_comment if not committing or choices["youtube_first_comment_approved"] else ""
        tags_list = parse_and_truncate_youtube_tag_string(data.get(f"yt_tags_{key}", ""))
        thumb_id = data.get(f"yt_thumbnail_asset_id_{key}", "").strip() or None
        extra = {
            **choices,
            "tags": tags_list,
            "thumbnail_asset_id": thumb_id,
        }
        return (
            override_title if override_title else None,
            data.get(f"override_caption_{key}"),
            first_comment,
            extra,
        )

    def override(field, existing):
        name = f"override_{field}_{key}"
        if name not in data:
            return existing
        return data[name].strip() or None

    return (
        override("title", row.platform_specific_title),
        _account_caption(data, key, account.platform, row.platform_specific_caption),
        override("comment", row.platform_specific_first_comment),
        _composer_extra(data, post, account, row.platform_extra or {}),
    )


def _delivery_values(platform, shared, fields):
    """Compare the values the publisher uses, including inherited tags and optional panel defaults."""
    title, caption, comment, extra = fields
    options = {"tags": list(shared[3])}
    if platform == "youtube":
        options.update(thumbnail_asset_id=None)
    elif platform == "pinterest":
        options.update(
            allow_comments=True,
            show_similar_products=True,
            link_url=None,
            alt_text=None,
            tag_products=None,
            cover_image_asset_id=None,
        )
    options.update(extra or {})
    if platform == "youtube":
        options.pop("youtube_reviewed_material", None)
    return (
        shared[0] if title is None else title,
        shared[1] if caption is None else caption,
        shared[2] if comment is None else comment,
        options,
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


def _youtube_choices(data, account_id):
    """Never infer consent or an audience from a missing, duplicate or stale field."""
    from providers.youtube import VISIBILITY

    def one(field):
        values = data.getlist(f"yt_{field}_{account_id}")
        return values[0] if len(values) == 1 else None

    privacy = one("privacy_status")
    return {
        "privacy_status": privacy if privacy in VISIBILITY else "",
        "self_declared_made_for_kids": {"true": True, "false": False}.get(one("made_for_kids")),
        "youtube_notice_acknowledged": one("upload_notice") == "yes",
        "youtube_first_comment_approved": one("first_comment") == "yes",
    }


def _youtube_commit_error(request, workspace, selected, post, action):
    if action not in _PUBLISH_COMMITTING_ACTIONS:
        return None
    from apps.ui_zh.language import is_chinese
    from apps.ui_zh.middleware import translate_text
    from providers.youtube import upload_issue

    channels = SocialAccount.objects.filter(workspace=workspace, platform="youtube", pk__in=selected)
    approved_unchanged = set()
    if not post._state.adding and action in {"add_to_queue", "add_to_queue_priority"}:
        recheck = getattr(post, "_channel_recheck", set())
        approved_unchanged = set(
            post.platform_posts.filter(social_account_id__in=channels, status="approved")
            .exclude(pk__in=recheck)
            .values_list("social_account_id", flat=True)
        )
    for account_id in channels.values_list("pk", flat=True):
        if account_id in approved_unchanged:
            continue
        title = request.POST.get(f"override_title_{account_id}", "") or post.title
        description = request.POST.get(f"override_caption_{account_id}", post.caption)
        comment = request.POST.get(f"override_comment_{account_id}", post.first_comment)
        raw_tags = request.POST.get(f"yt_tags_{account_id}", "")
        tags = [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
        thumb = request.POST.get(f"yt_thumbnail_asset_id_{account_id}", "").strip()
        if thumb and (
            not _is_valid_uuid(thumb)
            or not MediaAsset.objects.filter(pk=thumb, workspace=workspace, media_type=MediaAsset.MediaType.IMAGE)
            .exclude(file="")
            .exists()
        ):
            issue = "Choose a valid YouTube thumbnail from this workspace."
        elif comment and request.POST.getlist(f"yt_first_comment_{account_id}") not in (["yes"], ["no"]):
            issue = "Choose whether to post the first comment on this YouTube video."
        elif (
            tags != parse_and_truncate_youtube_tag_string(raw_tags)
            or len(",".join(tags)) + 2 * sum(" " in tag for tag in tags) > 500
        ):
            issue = "Remove duplicate or oversized YouTube tags before scheduling."
        else:
            issue = upload_issue(title, description, _youtube_choices(request.POST, account_id))
        if issue:
            return JsonResponse(
                {"errors": {"youtube": translate_text(issue) if is_chinese(request) else issue}}, status=400
            )
    return None


def _composer_media_types(request, post, workspace) -> set[str]:
    """Usable media types on the post plus the uploads waiting to be attached."""
    media_types = post_media_types(post)
    # A post that has never been saved keeps its uploads in the session until
    # save_post attaches them, after this check has run.
    if post._state.adding:
        pending_ids = editor_sheet.pending(request, workspace)
        media_types |= usable_media_types(
            MediaAsset.objects.for_workspace_with_shared(workspace.id, workspace.organization_id).filter(
                id__in=pending_ids
            )
        )
    return media_types


def _validate_required_media(request, post, workspace, action):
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
    from . import views as _composer_views

    media_types = _composer_views._composer_media_types(request, post, workspace)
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
        q = Queue.objects.filter(id=queue_id, workspace=workspace, is_active=True).first()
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
