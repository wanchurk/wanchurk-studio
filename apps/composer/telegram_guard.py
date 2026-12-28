"""Keep a channel submission atomic with its attachments and review decision."""

import json
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse

from apps.media_library.models import MediaAsset
from apps.members.decorators import membership_permissions
from apps.social_accounts.models import SocialAccount
from apps.social_accounts.telegram_delivery import validate_content
from apps.ui_zh.language import is_chinese
from apps.ui_zh.middleware import lookup
from providers.telegram import ChannelError

from .models import PlatformPost, PostMedia

LOCKED = {"scheduled", "publishing", "pending_client", "on_hold", "failed"}


def reject(request, english, chinese):
    return JsonResponse({"errors": {"telegram": chinese if is_chinese(request) else english}}, status=400)


def review_error(request):
    return reject(
        request,
        "Save changes as a draft and obtain approval again before scheduling this Telegram post.",
        "请将更改保存为草稿并重新审批，再安排 Telegram 发布。",
    )


def frozen_error(request):
    return reject(
        request,
        "Changes not saved. Check the review or schedule first. For a pending post, request changes or create a new draft.",
        "更改未保存。请核对审批或排期；待审稿请联系审核人退回修改，或新建草稿。",
    )


def has_locked_channel(post):
    return post.platform_posts.filter(social_account__platform="telegram", status__in=LOCKED).exists()


class ProtectedMedia(PermissionDenied):
    """A legitimate edit must not silently withdraw another destination."""


def explain_media_lock(view):
    @wraps(view)
    def guarded(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except ProtectedMedia:
            text = (
                "附件未更改。请打开整稿核对发布记录、审批和排期，或复制为新草稿。"
                if is_chinese(request)
                else "Attachments unchanged. Check published copies, approvals and schedules on the full post, or make a new draft."
            )
            # An older open HTMX page renders the response body verbatim.
            # File upload and import callers expect JSON instead.
            if request.headers.get("HX-Request") == "true":
                response = HttpResponse(text, status=403, content_type="text/plain; charset=utf-8")
            else:
                response = JsonResponse({"error": text}, status=403)
            response["X-Composer-Notice"] = "protected-media"
            response["HX-Trigger"] = json.dumps({"showToast": {"tone": "error", "title": text, "duration": 8500}})
            return response

    return guarded


def shared_media_locked(post, *, document_edit=True, whole_sheet=False):
    """Do not let one draft change another destination's approved material."""
    deliveries = list(
        post.platform_posts.select_for_update(of=("self",))
        .order_by("pk")
        .values_list("status", "social_account__platform", "scheduled_at")
    )
    # Published destinations still share the parent's attachments. Use the
    # full locked set for the queue exception, not just the remaining rows.
    rows = [row for row in deliveries if row[0] != "published"]
    # A draft edits the same PostMedia links as its published siblings.
    # Telegram can be on either side, including outside the current sheet.
    if (
        len(rows) < len(deliveries)
        and any(status == "draft" for status, _, _ in rows)
        and any(platform == "telegram" for _, platform, _ in deliveries)
    ):
        return True

    for status, platform, scheduled_at in rows:
        if status not in LOCKED | {"approved", "pending_review"}:
            continue
        if platform == "telegram" or status in {"publishing", "pending_client", "on_hold"}:
            return True
        if len(rows) == 1:
            # A suggested time alone does not make an approved draft live.
            # It can be edited only through the normal re-review path. A
            # required or previously reviewed delivery keeps its exact media.
            queued = post.queue_entries.exists()
            at_risk = status in {"scheduled", "failed"} or scheduled_at or post.scheduled_at or queued
            # A queue assigns a time, not an approval. A single ordinary
            # scheduled row may be edited in place in a no-review workspace
            # only when no approval has ever been recorded for this post.
            if at_risk and (
                post.workspace.approval_workflow_mode != "none"
                or post.approval_actions.filter(action="approved").exists()
                or (queued and (status != "scheduled" or len(deliveries) != 1))
            ):
                return True
            continue
        # Only a deliberate whole-post change may return an unscheduled
        # ordinary approval to pending review. A scoped editor never can.
        if (
            (status == "approved" or (status == "pending_review" and whole_sheet))
            and not document_edit
            and scheduled_at is None
            and not post.scheduled_at
            and not post.queue_entries.exists()
        ):
            continue
        return True
    return False


def channel_caption(data, key, previous=None, *, trim=True):
    field = f"override_caption_{key}"
    if data.get(f"caption_mode_{key}") == "inherit":
        return None
    if field not in data:
        return previous
    return data[field].strip() if trim else data[field]


def staged_assets(workspace, ids):
    rows = (
        MediaAsset.objects.for_workspace_with_shared(workspace.pk, workspace.organization_id)
        .filter(pk__in=ids)
        .select_for_update()
        .order_by("pk")
    )
    by_id = {str(asset.pk): asset for asset in rows}
    if len(by_id) != len(ids) or any(key not in by_id for key in ids):
        return None
    return [by_id[key] for key in ids]


def missing_media(request, *, channel=True):
    message = (
        "无法确认全部已选附件。请重新打开草稿并核对素材后再发布。"
        if is_chinese(request)
        else "Could not verify every selected attachment. Reopen the draft and check its media before publishing."
    )
    from .editor_sheet import native

    response = JsonResponse({"errors": {"telegram" if channel else "media": message}}, status=400)
    if not native(request) and request.headers.get("HX-Request") == "true":
        # The fixed bar in a page opened before upgrade can cover its local
        # error. Use the existing top-level toast, without swapping the draft.
        title = (
            "附件未确认，未保存。请先复制文案，刷新后重新选图。"
            if is_chinese(request)
            else "Unverified attachment. Copy your text, reload and select the media again."
        )
        response["HX-Trigger"] = json.dumps({"showToast": {"tone": "error", "title": title, "duration": 8500}})
    return response


def check_form(request, post, workspace, original, *, direct, committing, assets, ids, scope, queues):
    """Validate the exact per-account text and staged media *before* any post write."""
    from uuid import UUID

    selected = {UUID(key): key for key in ids}
    channels = list(SocialAccount.objects.filter(workspace=workspace, platform="telegram", pk__in=ids))
    existing = {}
    if not post._state.adding:
        existing = {
            row.social_account_id: row
            for row in post.platform_posts.select_for_update()
            .filter(social_account__platform="telegram")
            .order_by("pk")
        }
    if not channels and not existing and not any(q.social_account.platform == "telegram" for q in queues):
        return None
    if len(selected) != len(ids) or (scope and set(selected) - {UUID(scope)}):
        return reject(request, "Check the selected accounts.", "请核对已选账号。")
    if direct and (channels or any(q.social_account.platform == "telegram" for q in queues)):
        if not membership_permissions(request).get("publish_directly"):
            raise PermissionDenied
        if request.POST.get("action") in ("add_to_queue", "add_to_queue_priority") and {
            q.social_account_id for q in queues
        } != set(selected):
            return reject(
                request, "Select an active queue for every selected channel.", "请为每个已选频道启用发布队列。"
            )
    for pk, row in existing.items():
        if not scope and pk not in selected and row.status not in {"draft", "rejected", "changes_requested"}:
            # A sibling may have been added and approved since this page opened.
            return reject(
                request,
                "Channel selection changed. Reload and review the post before saving.",
                "频道选择已变化，请刷新并核对帖子后再保存。",
            )
        previous = row.platform_specific_caption if row.platform_specific_caption is not None else original[1]
        override = row.platform_specific_caption
        if pk in selected:
            override = channel_caption(request.POST, selected[pk], override)
        changed = previous != (post.caption if override is None else override)
        if changed and row.status in LOCKED:
            return frozen_error(request)
        if changed and row.status == "approved":
            if direct or (scope and pk not in selected):
                return review_error(request)
            if pk in selected:
                if not hasattr(post, "_channel_recheck"):
                    post._channel_recheck = set()
                post._channel_recheck.add(row.pk)
        if (
            direct
            and pk in selected
            and row.status in ("pending_client", "pending_review", "on_hold", "publishing", "published")
        ):
            return review_error(request)
    if not channels:
        return None
    if not committing:
        return None
    for account in channels:
        old = existing.get(account.pk)
        proposed = PlatformPost(
            post=post,
            social_account=account,
            platform_specific_caption=channel_caption(
                request.POST, selected[account.pk], old.platform_specific_caption if old else None
            ),
            platform_extra=old.platform_extra if old else {},
        )
        try:
            validate_content(proposed, assets)
        except ChannelError as exc:
            return reject(request, str(exc), lookup(str(exc)))
    return None


def attach_first_uploads(request, post, assets, *, queued=False):
    if assets:
        for i, asset in enumerate(assets):
            PostMedia.objects.create(post=post, media_asset=asset, position=i)
        from . import editor_sheet

        if not queued:
            editor_sheet.consume(request, post.workspace, [str(a.pk) for a in assets])
