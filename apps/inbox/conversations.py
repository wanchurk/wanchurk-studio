"""Selectors for the web inbox. A DM thread never spans workspaces or receiving accounts."""

from collections import defaultdict
from hashlib import sha256

from django.db.models import Case, Count, F, FilteredRelation, Max, Q, Subquery, TextField, Value, When, Window
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce, Concat, Greatest, Lower, NullIf, RowNumber

from .models import InboxMessage, InboxReply

MESSAGES_PER_PAGE = 50

# Only use fields populated by a provider; never the display name, the business's
# webhook recipient.id, or a conversation_id (which doesn't identify a person).
# These peer shapes and their precedence mirror reply_policy.recipient_id.
_PEER_FIELDS = ("recipient_id", "sender", "from", "sender_id")
_SINGLE = "item:"


def _metadata_id(key):
    # On the project's PostgreSQL JSONField only an object contains {}. An
    # object without an id falls through; a scalar peer never falls through to
    # a mutable handle, even if it is malformed and must remain a singleton.
    path = f"extra__{key}"
    return NullIf(
        Case(When(**{f"{path}__contains": {}}, then=KT(f"{path}__id")), default=KT(path), output_field=TextField()),
        Value(""),
    )


def _keyed(messages):
    peer = Coalesce(
        *(_metadata_id(key) for key in _PEER_FIELDS),
        F("sender_handle"),
        output_field=TextField(),
    )
    # Keep IDs case-sensitive and byte-for-byte intact. Missing IDs, placeholders,
    # and malformed values (e.g. an object or a display name with spaces) stand alone.
    valid_peer = (
        Q(message_type=InboxMessage.MessageType.DM, _peer__regex=r"^[\w@.+:/=-]+$")
        & ~Q(_peer_lower__in=("unknown", "anonymous", "none", "null", "undefined", "true", "false", "n/a", "-", "0"))
        & ~Q(_peer=F("social_account__account_platform_id"))
        & ~Q(_peer=F("social_account__webhook_target_id"))
    )
    single = Concat(Value(_SINGLE), Cast("pk", TextField()))
    return messages.alias(_peer=peer, _peer_lower=Lower(peer)).annotate(
        _thread_key=Case(
            When(Q(extra__is_echo=True) | Q(extra__message__is_echo=True), then=single),
            When(valid_peer, then=Concat(Value("peer:"), F("_peer"))),
            default=single,
            output_field=TextField(),
        )
    )


def browser_conversation_key(message):
    """Stable, opaque UI identity; message URLs and mutations still use authorized UUIDs."""
    key = message._thread_key if message.message_type == InboxMessage.MessageType.DM else f"{_SINGLE}{message.pk}"
    return sha256(f"{message.workspace_id}:{message.social_account_id}:{key}".encode()).hexdigest()


def _selected_keys(keys):
    """A bounded selection of (account, thread key) pairs; don't cross-pair accounts."""
    singles = []
    by_account = defaultdict(set)
    for account_id, key in keys:
        if key.startswith(_SINGLE):
            singles.append(key.removeprefix(_SINGLE))
        else:
            by_account[account_id].add(key)
    selected = Q(pk__in=singles)
    for account_id, peers in by_account.items():
        selected |= Q(social_account_id=account_id, message_type=InboxMessage.MessageType.DM, _thread_key__in=peers)
    return selected


def _latest_per_thread(messages, *ordering):
    return (
        messages.alias(_rank=Window(RowNumber(), partition_by=["social_account_id", "_thread_key"], order_by=ordering))
        .filter(_rank=1)
        .order_by()
    )


def conversation_members(message):
    """Resolve even an old link using exactly the same key as the feed."""
    messages = InboxMessage.objects.for_workspace(message.workspace_id)
    if message.message_type != InboxMessage.MessageType.DM:
        return messages.filter(pk=message.pk)
    peers = _keyed(messages.filter(message_type=message.message_type, social_account_id=message.social_account_id))
    key = peers.filter(pk=message.pk).order_by().values("_thread_key")
    return peers.filter(_thread_key=Subquery(key))


def _feed_page(workspace_id, member_filter, *, limit, scope_filter=None, search=""):
    """Group before the limit. Only thread-invariant account/platform/type filters go in WHERE."""
    messages = _keyed(InboxMessage.objects.for_workspace(workspace_id).filter(scope_filter or Q())).order_by()
    public = messages.alias(
        sent=FilteredRelation(
            "replies", condition=Q(message_type=InboxMessage.MessageType.DM, replies__status=InboxReply.Status.SENT)
        ),
    )
    sent_at = Coalesce("sent__sent_at", "sent__created_at")
    groups = public.values("social_account_id", "_thread_key").annotate(
        incoming_count=Count("pk", distinct=True),
        unread_count=Count("pk", distinct=True, filter=Q(status=InboxMessage.Status.UNREAD)),
        sent_count=Count("sent"),
        last_in=Max("received_at"),
        last_out=Max(sent_at),
        activity_at=Greatest(F("last_in"), Coalesce("last_out", "last_in")),
    )
    if search:
        member_filter &= (
            Q(body__icontains=search)
            | Q(sender_name__icontains=search)
            | Q(sender_handle__icontains=search)
            | Q(sent__body__icontains=search)
        )
    if member_filter:
        # HAVING keeps the complete thread for counts and ordering, even if
        # the matching message is much older than the preview.
        groups = groups.alias(matches=Count("pk", filter=member_filter)).filter(matches__gt=0)
    return messages, public, sent_at, groups.order_by("-activity_at", "social_account_id", "_thread_key")[:limit]


def selected_conversation_members(workspace_id, message_ids, **feed_filters):
    """Recheck group keys, not previews: an older anchor is valid only while its thread is on this page."""
    messages, _, _, groups = _feed_page(workspace_id, **feed_filters)
    visible_keys = set(groups.values_list("social_account_id", "_thread_key"))
    requested = messages.filter(pk__in=message_ids).order_by().values_list("social_account_id", "_thread_key")
    return messages.filter(_selected_keys(visible_keys.intersection(requested)))


def conversation_feed(workspace_id, member_filter, *, limit, scope_filter=None, search=""):
    messages, public, sent_at, groups = _feed_page(
        workspace_id, member_filter, limit=limit, scope_filter=scope_filter, search=search
    )
    page = {(g["social_account_id"], g["_thread_key"]): g for g in groups}
    if not page:
        return []

    # The maximum timestamps are already known. Rank only candidate anchors /
    # previews (ties broken by PK), not all historical bodies in these threads.
    rows = _latest_per_thread(
        messages.filter(_selected_keys(page), received_at__in={g["last_in"] for g in page.values()}).select_related(
            "social_account", "assigned_to"
        ),
        F("received_at").desc(),
        F("pk").desc(),
    )
    anchors = {(m.social_account_id, m._thread_key): m for m in rows}
    outgoing = {key: g["last_out"] for key, g in page.items() if g["last_out"] == g["activity_at"]}
    latest_replies = _latest_per_thread(
        public.alias(_sent_at=sent_at).filter(_selected_keys(outgoing), _sent_at__in=set(outgoing.values())),
        sent_at.desc(),
        F("sent__pk").desc(),
    ).values_list("social_account_id", "_thread_key", "sent__body")
    previews = {(account_id, key): body for account_id, key, body in latest_replies}
    result = []
    for key, group in page.items():
        if (anchor := anchors.get(key)) is None:  # Deleted between the two reads.
            continue
        anchor.conversation_key = browser_conversation_key(anchor)
        anchor.conversation_count = group["incoming_count"] + group["sent_count"]
        anchor.conversation_unread = group["unread_count"]
        anchor.conversation_activity_at = group["activity_at"]
        anchor.conversation_last_outgoing = key in previews
        anchor.conversation_preview = previews.get(key, anchor.body)
        result.append(anchor)
    return result
