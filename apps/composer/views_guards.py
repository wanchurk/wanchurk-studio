"""Scope, lock, approval-gate, and schedule-transition helpers for the Post Composer."""

import uuid
from datetime import datetime

from django.core.exceptions import SuspiciousOperation
from django.db import transaction
from django.http import JsonResponse

from apps.social_accounts.models import SocialAccount

from . import editor_sheet, telegram_guard
from .models import PlatformPost
from .services import _require_approval_gate_passes
from .status import READONLY_STATUSES, derive_post_status
from .views_helpers import (
    _COVER_INPUTS,
    _PUBLISH_COMMITTING_ACTIONS,
    _account_values,
    _chosen_cover,
    _delivery_values,
    _is_valid_uuid,
    _parse_selected_account_ids,
)

_QUEUE_FULL_MSG = "No open posting slot within the scheduling horizon — add posting slots or free one up."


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
    """PlatformPost IDs inside the composer's ``account_scope``, or ``None`` when unscoped."""
    scope = _get_account_scope(request)
    if not scope:
        return None
    return list(post.platform_posts.filter(social_account_id=scope).values_list("id", flat=True))


def _match_scope(children, scope):
    """The PlatformPosts in ``children`` belonging to ``scope``, an account UUID.

    Returns every child when ``scope`` is empty, and none when it is set but
    unparseable. Compares UUID *objects*, never their strings: ``uuid.UUID``
    accepts any case, but ``str()`` of one is always lowercase, so a
    differently-cased ``?account=`` would silently match nothing.
    """
    if not scope:
        return list(children)
    try:
        wanted = uuid.UUID(str(scope))
    except (ValueError, TypeError):
        return []
    return [pp for pp in children if pp.social_account_id == wanted]


def _gated_children(children, scope):
    """The children a read-only decision should weigh, given ``scope``.

    Like ``_match_scope``, except an unmatched scope falls back to the whole
    list. That fallback is load-bearing: without it ``?account=<id of an
    account with no row on this post>`` would leave the caller looking at an
    empty list, which reads as "nothing published here" and reopens a live post
    for editing. An unmatched scope must never be *more* permissive than no
    scope at all.
    """
    return _match_scope(children, scope) or list(children)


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
    children = list(post.platform_posts.only("id", "status", "social_account_id"))
    return _children_are_locked(_gated_children(children, _get_account_scope(request)))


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


def _locked_shared_edit(post, original):
    """Do not carry an internal decision into a changed client or scheduled draft."""
    if post.workspace.approval_workflow_mode not in {"required_internal", "required_internal_and_client"}:
        return False
    if not original or _base_content_snapshot(post) == original:
        return False
    protected = post.platform_posts.select_for_update().filter(
        status__in=("pending_client", "on_hold", "scheduled", "publishing", "failed")
    )
    for row in protected.order_by("pk"):
        if (
            row.platform_specific_caption is None
            and post.caption != original[1]
            or row.platform_specific_title is None
            and post.title != original[0]
            or row.platform_specific_first_comment is None
            and post.first_comment != original[2]
            or tuple(post.tags or []) != original[3]
        ):
            return True
    return False


def _check_ordinary_material(request, post, selected, original):
    from apps.media_library.services import cover_assets
    from apps.ui_zh.language import is_chinese

    chosen = SocialAccount.objects.filter(
        pk__in=selected, workspace=post.workspace, platform__in=_COVER_INPUTS
    ).order_by("pk")
    for account in chosen:
        if account.platform == "youtube" and request.POST.get("action") in _PUBLISH_COMMITTING_ACTIONS:
            continue
        field, _ = _COVER_INPUTS[account.platform]
        cover = _chosen_cover(request.POST, account.platform, str(account.pk), {})
        if cover:
            assets = cover_assets(post.workspace, {field: cover}, lock=True)
            if not assets.get(field) or not editor_sheet.usable(assets.values()):
                return telegram_guard.missing_media(request, channel=False)
    if post._state.adding:
        return None
    post._reviewed_values = {}
    for row in (
        post.platform_posts.select_for_update(of=("self",))
        .select_related("social_account")
        .filter(social_account_id__in=selected)
        .exclude(social_account__platform="telegram")
        .order_by("pk")
    ):
        platform = row.social_account.platform
        prior = (
            row.platform_specific_title,
            row.platform_specific_caption,
            row.platform_specific_first_comment,
            row.platform_extra,
        )
        values = _account_values(
            request.POST,
            post,
            row,
            row.social_account,
            preserve_omitted=row.status not in {"draft", "rejected", "changes_requested"},
        )
        baseline = _delivery_values(platform, original, prior)
        shared = _base_content_snapshot(post)
        effective = _delivery_values(platform, shared, values)
        changed = baseline != effective
        # Clearing an override that matched the old shared value may now
        # expose a different shared value in this very same request.
        changed_override = changed and (
            prior[:3] != values[:3] or baseline != _delivery_values(platform, original, values)
        )
        action = request.POST.get("action")
        if row.status == "approved" and action in {"add_to_queue", "add_to_queue_priority"} and changed:
            text = (
                "请先保存改动并重新送审，再加入队列。"
                if is_chinese(request)
                else "Save the changes and get approval again before adding to the queue."
            )
            return JsonResponse({"errors": {"approval": text}}, status=400)
        if row.status in telegram_guard.LOCKED | {"published", "pending_review"} and changed_override:
            # Failed, unscheduled drafts in a workspace without review may
            # still correct their own settings. Never reuse a past approval.
            repairing = (
                row.status == "failed"
                and action == "save_draft"
                and _get_account_scope(request) == str(row.social_account_id)
                and post.workspace.approval_workflow_mode == "none"
                and not row.scheduled_at
                and not post.scheduled_at
                and not post.queue_entries.exists()
                and not post.approval_actions.filter(action="approved").exists()
            )
            if not repairing:
                return telegram_guard.frozen_error(request)
        if row.status == "approved" and changed:
            if changed_override and (
                action in _DIRECT_SCHEDULE_ACTIONS
                or row.scheduled_at
                or post.scheduled_at
                or post.queue_entries.exists()
            ):
                return _shared_review_error(request)
            if changed_override or action in {"submit_for_approval", "resubmit_for_approval"}:
                post._channel_recheck = {*getattr(post, "_channel_recheck", ()), row.pk}
        # Preserve the exact signed fields when the displayed defaults are equivalent.
        if (
            not changed
            and row.status not in {"draft", "rejected", "changes_requested"}
            and prior[:3] == values[:3]
            and _delivery_values(platform, shared, prior) == effective
        ):
            values = prior
        post._reviewed_values[row.pk] = values
    return None


def _sync_platform_posts(request, post, workspace, initial_status=None):
    """Sync platform post selections from form data.

    When ``initial_status`` is given, newly-created PlatformPost rows are
    initialised to that status (e.g. ``"draft"``, ``"scheduled"``,
    ``"pending_review"``). Existing rows are not touched here — call
    ``_transition_post_children`` separately if you want to move them.
    """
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
        before = (
            pp.status,
            pp.platform_specific_title,
            pp.platform_specific_caption,
            pp.platform_specific_first_comment,
            pp.platform_extra,
        )
        if pp.pk in getattr(post, "_channel_recheck", ()) and request.POST.get("action") not in {
            "submit_for_approval",
            "resubmit_for_approval",
        }:
            pp.transition_to("pending_review")
        proposed = getattr(post, "_reviewed_values", {}).get(pp.pk)
        if proposed is None:
            proposed = _account_values(
                request.POST,
                post,
                pp,
                account,
                preserve_omitted=not _created and pp.status not in {"draft", "rejected", "changes_requested"},
            )
        (
            pp.platform_specific_title,
            pp.platform_specific_caption,
            pp.platform_specific_first_comment,
            pp.platform_extra,
        ) = proposed
        if account.platform == "youtube" and (pp.platform_extra or {}).get("youtube_notice_acknowledged"):
            from .services import youtube_settings_digest

            pp.post = post
            pp.platform_extra = {
                **(pp.platform_extra or {}),
                "youtube_reviewed_material": youtube_settings_digest(pp),
            }

        if before != (
            pp.status,
            pp.platform_specific_title,
            pp.platform_specific_caption,
            pp.platform_specific_first_comment,
            pp.platform_extra,
        ):
            pp.save()


_DIRECT_SCHEDULE_ACTIONS = frozenset({"schedule", "publish_now", "add_to_queue", "add_to_queue_priority"})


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
            for account_id, status in PlatformPost.objects.filter(post_id=post_id).values_list(
                "social_account_id", "status"
            )
        }
    # A selected account with no child yet would be created already scheduled.
    selected = [str(uuid.UUID(a)) for a in _parse_selected_account_ids(request.POST.get("selected_accounts", ""))]
    if any(statuses.get(account_id) not in _PAST_REVIEW_STATUSES for account_id in selected):
        return JsonResponse({"errors": {"approval": message}}, status=400)
    return None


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
        only_ids = {str(x) for x in only}
        children = [pp for pp in children if str(pp.id) in only_ids]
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


def _protect_other_reviews(post, scope):
    """The shared fields cannot be rewritten by a scoped editor behind a sibling's approval."""
    return (
        post.platform_posts.select_for_update()
        .exclude(social_account_id=scope)
        .filter(status__in=("approved", "pending_client", "pending_review", "on_hold", "scheduled", "publishing"))
        .exists()
    )


def _shared_review_error(request):
    return telegram_guard.reject(
        request,
        "Another account is under review or scheduled. Keep the shared fields unchanged or edit the full post.",
        "其他账号稿已送审、批准或排期。请保留共享内容，或打开整篇帖子编辑。",
    )


def _base_content_snapshot(post):
    """Reviewable base content used to detect edits to an approved post."""
    return (post.title, post.caption, post.first_comment, tuple(post.tags or []))


def _other_shared_edits(post, previous):
    return (post.title, post.first_comment, tuple(post.tags or [])) != (previous[0], previous[2], previous[3])


def _revert_approved_to_review(post, previous=None):
    """Option A: editing an approved post's content sends it back for re-approval.

    Silently reverts any ``approved`` children to ``pending_review`` so edited
    content can't publish without a fresh review. (The explicit "Resubmit for
    review" button additionally notifies reviewers; this is the safety net for
    plain saves/autosaves.) Returns the reverted children.
    """
    reverted = []
    rows = post.platform_posts.select_for_update().filter(status="approved").order_by("pk")
    if previous is not None and not _other_shared_edits(post, previous):
        # A NULL caption inherits; an intentionally blank string does not.
        rows = rows.filter(platform_specific_caption__isnull=True)
    for pp in rows:
        if pp.status == "approved" and pp.can_transition_to("pending_review"):
            pp.transition_to("pending_review")
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
            reverted.append(pp)
    return reverted


def _platform_status_map(post):
    """Return ``{platform_post_id: status}`` for HTMX response headers."""
    return {str(pp.id): pp.status for pp in post.platform_posts.all()}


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


def _capture_proposed_publish_at(post, post_id, workspace, form, *, clear_when_blank=True):
    """Set ``post.proposed_publish_at`` from the composer's Schedule Post panel.

    Used by the draft-stage save actions (save draft, submit/resubmit for
    approval) so a proposed time entered in the panel is persisted and shown in
    the drafts/approval lists. Mutates ``post`` in place; the caller persists it.

    A no-op once the post is committed to publishing — ``post.scheduled_at`` is
    set or any child is scheduled/publishing/published — because then the
    date/time inputs reflect the live schedule (pre-filled from ``scheduled_at``)
    and must not be reinterpreted as a proposal.

    ``clear_when_blank`` (default True, for Save Draft where the panel *is* the
    proposed-time editor) clears the proposal when the panel is empty. The
    approval submit/resubmit actions pass False so routing a draft through
    approval with an untouched/absent panel can't silently wipe a proposal an
    agent set via the REST/MCP API.
    """
    already_scheduled = post.scheduled_at is not None or (
        bool(post_id) and post.platform_posts.filter(status__in=["scheduled", "publishing", "published"]).exists()
    )
    if already_scheduled:
        return
    proposed = _combine_schedule_dt(
        workspace,
        form.cleaned_data.get("scheduled_date"),
        form.cleaned_data.get("scheduled_time"),
    )
    if proposed is None and not clear_when_blank:
        return
    post.proposed_publish_at = proposed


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
