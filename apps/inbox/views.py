"""Views for the Unified Social Inbox (F-3.1)."""

import logging
import uuid
from datetime import date
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_list_or_404, get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.decorators.vary import vary_on_headers

from apps.members.decorators import membership_permissions, require_permission
from apps.members.models import BUILTIN_ROLE_PERMISSIONS, WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from . import services as inbox_services
from .conversations import (
    MESSAGES_PER_PAGE,
    browser_conversation_key,
    conversation_feed,
    conversation_members,
    selected_conversation_members,
)
from .forms import (
    AssignForm,
    BulkActionForm,
    InternalNoteForm,
    ReplyForm,
    SavedReplyForm,
    SentimentForm,
    SLAConfigForm,
    StatusForm,
)
from .models import (
    InboxMessage,
    InboxReply,
    InboxSLAConfig,
    InternalNote,
    SavedReply,
)

logger = logging.getLogger(__name__)


def _detail_context(workspace, message, *, actor=None):
    """Build the full context needed for the message detail panel."""
    if message.workspace_id != workspace.pk:
        raise Http404
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()
    saved_replies = SavedReply.objects.for_workspace(workspace.id)
    team_members = WorkspaceMembership.objects.filter(
        workspace=workspace,
    ).select_related("user")
    is_dm = message.message_type == InboxMessage.MessageType.DM
    if is_dm:
        incoming = get_list_or_404(
            conversation_members(message)
            .prefetch_related("social_account", "assigned_to")
            .order_by("received_at", "pk")
        )
        message = incoming[-1]
    else:
        incoming = [message]
    member_ids = [item.pk for item in incoming]
    replies = list(
        InboxReply.objects.filter(inbox_message_id__in=member_ids).select_related("author").order_by("created_at", "pk")
    )
    notes = InternalNote.objects.filter(inbox_message_id__in=member_ids).select_related("author")
    # Sent replies sit in the chronological thread; drafts (and failed
    # sends awaiting a retry) are pending work, surfaced by the composer.
    sent_replies = [r for r in replies if r.status == InboxReply.Status.SENT]
    draft_replies = [r for r in replies if r.status != InboxReply.Status.SENT]
    thread = [("incoming", item, item.received_at) for item in incoming] if is_dm else []
    thread.extend(("reply", r, r.sent_at or r.created_at) for r in sent_replies)
    thread.extend(("note", n, n.created_at) for n in notes)
    order = {"incoming": 0, "reply": 1, "note": 2}
    thread.sort(key=lambda entry: (entry[2], order[entry[0]], entry[1].pk))
    child_messages = (
        ()
        if is_dm
        else InboxMessage.objects.filter(workspace=workspace, parent_message=message).select_related("social_account")
    )
    from providers.threads_inbox import link

    return {
        "threads_root": link((message.extra or {}).get("root_url")) if message.platform == "threads" else "",
        "workspace": workspace,
        "message": message,
        "conversation_key": browser_conversation_key(message),
        "thread": thread,
        "is_dm_conversation": is_dm,
        "conversation_count": len(incoming) + len(sent_replies),
        "draft_replies": draft_replies,
        "child_messages": child_messages,
        "sla_config": sla_config,
        "saved_replies": saved_replies,
        "team_members": team_members,
        "reply_form": ReplyForm(),
        "note_form": InternalNoteForm(),
        "status_choices": InboxMessage.Status.choices,
        "attachments": message.attachments,
        "reply_eligibility": inbox_services.reply_eligibility(message, origin="web_inbox", actor=actor),
    }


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


# --- Main Feed ---


@login_required
@require_permission("use_inbox")
@vary_on_headers("HX-Request", "HX-History-Restore-Request", "X-Inbox-Controls")
def inbox_feed(request, workspace_id):
    """Main inbox feed with filtering, pagination, and split-panel layout."""
    workspace = _get_workspace(request, workspace_id)
    context = _feed_context(request, workspace)

    if request.htmx and not request.htmx.history_restore_request:
        # Only the feed controls opt in; other HTMX callers still receive just the rows.
        if request.headers.get("X-Inbox-Controls") == "true":
            return render(request, "inbox/partials/_feed_update.html", context)
        return render(request, "inbox/partials/_message_list.html", context)
    return render(request, "inbox/feed.html", context)


def _valid_uuid_str(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _valid_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _feed_filters(request, workspace=None):
    scope_filter = Q()
    member_filter = Q()

    # View shortcuts
    view = request.GET.get("view", "all")
    if view == "mine":
        member_filter &= Q(assigned_to=request.user)
    elif view == "unassigned":
        member_filter &= Q(assigned_to__isnull=True)
    else:
        view = "all"

    # Filters
    def filter_values(key):
        # A select's empty ("All") option imposes no constraint.
        return [value for value in request.GET.getlist(key) if value]

    platforms = filter_values("platform")
    if platforms:
        scope_filter &= Q(social_account__platform__in=platforms)

    raw_accounts = filter_values("account")
    if raw_accounts:
        valid_uuids = [v for v in raw_accounts if _valid_uuid_str(v)]
        if workspace is not None and valid_uuids:
            ws_account_ids = {
                str(pk)
                for pk in SocialAccount.objects.filter(workspace=workspace, pk__in=valid_uuids).values_list(
                    "pk", flat=True
                )
            }
            accounts = [v for v in valid_uuids if v in ws_account_ids]
        else:
            accounts = valid_uuids
        scope_filter &= Q(social_account_id__in=accounts) if accounts else Q(pk__in=[])
    else:
        accounts = []

    types = filter_values("type")
    if types:
        scope_filter &= Q(message_type__in=types)

    statuses = filter_values("status")
    if statuses:
        member_filter &= Q(status__in=statuses)

    assigned = request.GET.get("assigned")
    if assigned:
        if assigned == "unassigned":
            member_filter &= Q(assigned_to__isnull=True)
        elif _valid_uuid_str(assigned):
            member_filter &= Q(assigned_to_id=assigned)
        else:
            member_filter &= Q(pk__in=[])
            assigned = None

    sentiments = filter_values("sentiment")
    if sentiments:
        member_filter &= Q(sentiment__in=sentiments) & ~Q(social_account__platform="youtube")

    date_from = request.GET.get("date_from")
    if date_from:
        if _valid_iso_date(date_from):
            member_filter &= Q(received_at__date__gte=date_from)
        else:
            member_filter &= Q(pk__in=[])
            date_from = None

    date_to = request.GET.get("date_to")
    if date_to:
        if _valid_iso_date(date_to):
            member_filter &= Q(received_at__date__lte=date_to)
        else:
            member_filter &= Q(pk__in=[])
            date_to = None

    q = request.GET.get("q", "").strip()
    query = {"member_filter": member_filter, "scope_filter": scope_filter, "search": q, "limit": MESSAGES_PER_PAGE}
    return query, {
        "current_view": view,
        "active_filters": {
            "platform": platforms,
            "account": accounts,
            "type": types,
            "status": statuses,
            "assigned": assigned,
            "sentiment": sentiments,
            "date_from": date_from,
            "date_to": date_to,
            "q": q,
        },
    }


def _feed_context(request, workspace):
    query, controls = _feed_filters(request, workspace=workspace)
    messages = conversation_feed(workspace.pk, **query)

    # SLA config for countdown display
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()

    # Evaluated only when rendering the permission-gated bulk assignment controls.
    team_members = _bulk_assignees(workspace).select_related("user").order_by("user__name", "user__email")

    # Connected accounts for filter dropdown
    social_accounts = list(
        SocialAccount.objects.filter(
            workspace=workspace,
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
    )

    feed_path = reverse("inbox:feed", kwargs={"workspace_id": workspace.id})
    af = controls["active_filters"]
    active_accounts = af["account"]
    base_qd = request.GET.copy()
    if active_accounts:
        base_qd.setlist("account", active_accounts)
    else:
        base_qd.pop("account", None)

    all_acc_qd = base_qd.copy()
    all_acc_qd.pop("account", None)
    all_accounts_url = f"{feed_path}?{all_acc_qd.urlencode()}" if all_acc_qd else feed_path

    account_filter_options = []
    for acc in social_accounts:
        acc_id = str(acc.pk)
        selected = acc_id in active_accounts
        next_accs = [a for a in active_accounts if a != acc_id] if selected else [*active_accounts, acc_id]
        qd = base_qd.copy()
        if next_accs:
            qd.setlist("account", next_accs)
        else:
            qd.pop("account", None)
        account_filter_options.append(
            {
                "id": acc_id,
                "label": acc.account_name or acc.account_handle or acc.account_platform_id,
                "platform": acc.platform,
                "selected": selected,
                "toggle_url": f"{feed_path}?{qd.urlencode()}" if qd else feed_path,
            }
        )

    has_active_filters = bool(
        af["q"]
        or af["platform"]
        or af["account"]
        or af["type"]
        or af["status"]
        or af["assigned"]
        or af["sentiment"]
        or af["date_from"]
        or af["date_to"]
    )
    clear_filters_url = (
        f"{feed_path}?{urlencode({'view': request.GET['view']})}" if request.GET.get("view") else feed_path
    )

    return {
        "workspace": workspace,
        "inbox_messages": messages,
        "can_bulk_action": membership_permissions(request).get("reply_from_inbox", False),
        "sla_config": sla_config,
        "team_members": team_members,
        "social_accounts": social_accounts,
        "account_filter_options": account_filter_options,
        "all_accounts_url": all_accounts_url,
        "has_active_filters": has_active_filters,
        "clear_filters_url": clear_filters_url,
        **controls,
    }


# --- Message Detail ---


@login_required
@require_permission("use_inbox")
def message_detail(request, workspace_id, message_id):
    """Message detail with thread, replies, notes, and reply composer."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(
        InboxMessage.objects.select_related("social_account", "assigned_to"),
        id=message_id,
        workspace=workspace,
    )

    # The clicked anchor may already be open, resolved, or archived while an
    # older member is unread. Guard the transition at the database write.
    if message.message_type == InboxMessage.MessageType.DM or message.status == InboxMessage.Status.UNREAD:
        conversation_members(message).filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
        if message.message_type != InboxMessage.MessageType.DM:
            message.refresh_from_db(fields=["status"])

    context = _detail_context(workspace, message, actor=request.user)

    if request.htmx:
        return render(request, "inbox/partials/_message_panel.html", context)
    return render(request, "inbox/message_detail.html", context)


# --- Reply ---


def _get_workspace_reply(workspace, reply_id):
    return get_object_or_404(
        InboxReply.objects.select_related("inbox_message", "inbox_message__social_account", "author"),
        id=reply_id,
        inbox_message__workspace=workspace,
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply(request, workspace_id, message_id):
    """Send a reply via the platform API and record it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    body = form.cleaned_data["body"]
    account = message.social_account

    # A reply is only recorded if the platform accepted it. Recording it
    # regardless would show the team a sent reply the customer never got.
    try:
        reply = inbox_services.send_reply(message=message, body=body, author=request.user, origin="web_inbox")
    except Exception as exc:
        logger.warning(
            "Reply failed: message_id=%s platform=%s error_type=%s", message.id, account.platform, type(exc).__name__
        )
        response = render(
            request,
            "inbox/partials/_reply_error.html",
            {
                "platform_label": account.get_platform_display(),
                "reason": inbox_services.reply_failure_reason(exc),
                "threads_unknown": account.platform == "threads" and message.replies.filter(status="unknown").exists(),
            },
        )
        # htmx does not swap on a 4xx/5xx, so the failure is reported as a
        # normal swap plus a header the composer reads to keep the draft text.
        response["HX-Reply-Failed"] = "1"
        return response

    context = {"reply": reply, "workspace": workspace, "message": message}
    return render(request, "inbox/partials/_reply_item.html", context)


@login_required
@require_permission("use_inbox")
@require_POST
def save_reply_draft(request, workspace_id, message_id):
    """Save a reply as a draft without sending it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    try:
        inbox_services.create_reply_draft(
            message=message,
            body=form.cleaned_data["body"],
            author=request.user,
        )
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)

    message.refresh_from_db()
    return render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply_draft(request, workspace_id, reply_id):
    """Deliver an existing draft reply to the platform."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    failed = False
    try:
        inbox_services.send_reply_now(reply, actor=request.user, origin="web_inbox")
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)
    except Exception:
        # The draft is kept (now in ``failed`` state) so the team can retry
        # or discard it; the re-rendered panel shows it with failed styling.
        logger.exception("Failed to send draft reply %s", reply.id)
        failed = True

    message.refresh_from_db()
    panel = render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )
    if failed:
        panel["HX-Reply-Failed"] = "1"
    return panel


@login_required
@require_permission("use_inbox")
@require_POST
def discard_reply_draft(request, workspace_id, reply_id):
    """Delete a draft (or failed) reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    try:
        inbox_services.discard_reply_draft(reply)
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)

    message.refresh_from_db()
    return render(
        request, "inbox/partials/_message_panel.html", _detail_context(workspace, message, actor=request.user)
    )


# --- Internal Note ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def add_note(request, workspace_id, message_id):
    """Add an internal note to a message."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = InternalNoteForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid note.", status=400)

    note = InternalNote.objects.create(
        inbox_message=message,
        author=request.user,
        body=form.cleaned_data["body"],
    )

    context = {"note": note, "workspace": workspace, "message": message}
    return render(request, "inbox/partials/_note_item.html", context)


# --- Assignment ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def assign_message(request, workspace_id, message_id):
    """Assign a message to a team member."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = AssignForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid assignment.", status=400)

    assigned_to_id = form.cleaned_data.get("assigned_to")
    if assigned_to_id:
        # Verify the user is a workspace member
        membership = (
            WorkspaceMembership.objects.filter(workspace=workspace, user_id=assigned_to_id)
            .select_related("user")
            .first()
        )
        if not membership:
            return HttpResponse("User is not a workspace member.", status=400)
        message.assigned_to = membership.user
    else:
        message.assigned_to = None

    assignee = message.assigned_to
    conversation_members(message).update(assigned_to=assignee)
    context = _detail_context(workspace, message, actor=request.user)
    message = context["message"]

    # Notify the assignee
    if assignee and assignee != request.user:
        notify(
            user=assignee,
            event_type=EventType.NEW_INBOX_MESSAGE,
            title=f"You were assigned a {message.get_message_type_display()}",
            body=f"From {message.sender_name}: {message.body[:100]}",
            data={
                "message_id": str(message.id),
                "workspace_id": str(workspace.id),
            },
        )

    return render(request, "inbox/partials/_message_panel.html", context)


# --- Status ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_status(request, workspace_id, message_id):
    """Change message status."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = StatusForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid status.", status=400)

    message.status = form.cleaned_data["status"]
    conversation_members(message).update(status=message.status)

    context = _detail_context(workspace, message, actor=request.user)
    return render(request, "inbox/partials/_message_panel.html", context)


# --- Sentiment Override ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_sentiment(request, workspace_id, message_id):
    """Override sentiment manually."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    if message.social_account.platform == "youtube":
        return HttpResponse("Sentiment analysis is not available for YouTube.", status=400)
    form = SentimentForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid sentiment.", status=400)

    message.sentiment = form.cleaned_data["sentiment"]
    message.sentiment_source = InboxMessage.SentimentSource.MANUAL
    message.save(update_fields=["sentiment", "sentiment_source"])

    context = {"message": message, "workspace": workspace}
    return render(request, "inbox/partials/_sentiment_badge.html", context)


# --- Bulk Actions ---


def _bulk_assignees(workspace):
    """Active members who can open the inbox (including custom roles)."""
    inbox_roles = [role for role, permissions in BUILTIN_ROLE_PERMISSIONS.items() if permissions.get("use_inbox")]
    return WorkspaceMembership.objects.filter(
        Q(custom_role__isnull=True, workspace_role__in=inbox_roles) | Q(custom_role__permissions__use_inbox=True),
        workspace=workspace,
        user__is_active=True,
    )


@login_required
@require_permission("use_inbox")
@require_permission("reply_from_inbox")
@require_POST
def bulk_action(request, workspace_id):
    """Perform bulk actions on multiple messages."""
    workspace = _get_workspace(request, workspace_id)

    form = BulkActionForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid bulk action.", status=400)

    message_ids = form.cleaned_data["message_ids"]
    action = form.cleaned_data["action"]

    query, _ = _feed_filters(request, workspace=workspace)
    qs = selected_conversation_members(workspace.id, message_ids, **query)

    if action == "mark_read":
        qs.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
    elif action == "resolve":
        qs.exclude(status=InboxMessage.Status.ARCHIVED).update(status=InboxMessage.Status.RESOLVED)
    elif action == "archive":
        qs.update(status=InboxMessage.Status.ARCHIVED)
    elif action == "assign":
        target = form.cleaned_data["value"]
        assignee = _bulk_assignees(workspace).filter(user_id=target)
        # Recheck eligibility in the write itself. An empty selection is still a valid no-op.
        if not qs.filter(Exists(assignee)).update(assigned_to_id=target) and not assignee.exists():
            return HttpResponse("This member is unavailable. Choose another member.", status=400)

    return render(request, "inbox/partials/_message_list.html", _feed_context(request, workspace))


# --- Saved Replies ---


@login_required
@require_permission("manage_workspace_settings")
def saved_replies_list(request, workspace_id):
    """List saved replies for a workspace."""
    workspace = _get_workspace(request, workspace_id)
    replies = SavedReply.objects.for_workspace(workspace.id)

    context = {"workspace": workspace, "saved_replies": replies}
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_create(request, workspace_id):
    """Create a new saved reply."""
    workspace = _get_workspace(request, workspace_id)

    if request.method == "POST":
        form = SavedReplyForm(request.POST)
        if form.is_valid():
            reply = form.save(commit=False)
            reply.workspace = workspace
            reply.created_by = request.user
            reply.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm()

    context = {"workspace": workspace, "form": form}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_edit(request, workspace_id, reply_id):
    """Edit an existing saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)

    if request.method == "POST":
        form = SavedReplyForm(request.POST, instance=reply)
        if form.is_valid():
            form.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm(instance=reply)

    context = {"workspace": workspace, "form": form, "saved_reply": reply}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
@require_POST
def saved_reply_delete(request, workspace_id, reply_id):
    """Delete a saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)
    reply.delete()
    return redirect("inbox:saved_replies", workspace_id=workspace.id)


# --- SLA Config ---


@login_required
@require_permission("manage_workspace_settings")
def sla_config(request, workspace_id):
    """Configure SLA settings for inbox."""
    workspace = _get_workspace(request, workspace_id)
    config, _created = InboxSLAConfig.objects.get_or_create(
        workspace=workspace,
        defaults={"target_response_minutes": 120, "is_active": False},
    )

    if request.method == "POST":
        form = SLAConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            return redirect("inbox:feed", workspace_id=workspace.id)
    else:
        form = SLAConfigForm(instance=config)

    context = {"workspace": workspace, "form": form, "config": config}
    return render(request, "inbox/sla_config.html", context)
