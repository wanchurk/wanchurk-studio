"""Inbound webhook receivers for Facebook/Instagram, YouTube, WhatsApp, and LINE."""

import base64
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit

from apps.credentials.models import resolve_app_secret, resolve_app_secrets
from apps.social_accounts.models import SocialAccount
from providers.meta_messaging import message_timestamp, normalize_attachments

from .models import InboxMessage
from .sentiment import analyze_sentiment

logger = logging.getLogger(__name__)


# --- Meta (Facebook + Instagram) shared helpers ---


def _meta_verify(request, configured_token: str):
    """Handle Meta webhook verification handshake.

    Meta hits this endpoint with hub.mode=subscribe + hub.verify_token + hub.challenge.
    We compare the supplied token to the one configured for this endpoint and echo
    the challenge on match.
    """
    mode = request.GET.get("hub.mode")
    token = request.GET.get("hub.verify_token")
    challenge = request.GET.get("hub.challenge", "")

    if not configured_token:
        logger.error("Webhook verify token not configured. Rejecting verification.")
        return HttpResponseForbidden("Webhook verify token not configured.")

    if mode == "subscribe" and token == configured_token:
        return HttpResponse(challenge, content_type="text/plain")
    return HttpResponseForbidden("Verification failed.")


def _verify_meta_signature(body: bytes, signature_header: str, app_secret: str) -> bool:
    """Verify HMAC-SHA256 signature (X-Hub-Signature-256) from Meta."""
    if not app_secret:
        logger.error("Meta app_secret not configured. Cannot verify webhook.")
        return False

    expected = (
        "sha256="
        + hmac.new(
            app_secret.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected, signature_header)


def _meta_receive(request, platforms: list[str]):
    """Validate the HMAC signature and dispatch incoming Meta webhook events.

    A delivery is signed by exactly one Meta app. We accept the request only if
    the signature matches a configured app secret, then process events *only* for
    accounts whose owning org's secret actually signed the body (see
    ``_process_meta_events``) — so one org's secret can never authorize writes
    into another org's accounts.
    """
    signature = request.headers.get("X-Hub-Signature-256", "")
    candidate_secrets = resolve_app_secrets(*platforms)
    valid_secrets = {secret for secret in candidate_secrets if _verify_meta_signature(request.body, signature, secret)}
    if not valid_secrets:
        logger.warning("Meta webhook: signature did not match any configured app secret.")
        return HttpResponseForbidden("Invalid signature.")

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        logger.warning("Invalid JSON in Meta webhook payload.")
        return HttpResponse("Bad request", status=400)

    _process_meta_events(payload, platforms, valid_secrets)
    return HttpResponse("OK", status=200)


def _process_meta_events(payload: dict, platforms: list[str], valid_secrets: set[str]):
    """Process Meta (Facebook/Instagram) webhook events into InboxMessages.

    An event is processed only for SocialAccounts whose platform is in
    `platforms` AND whose owning org's app secret signed this delivery (i.e. is in
    `valid_secrets`). This binds each event to the org that owns the signing app,
    preventing one org's secret from forging events into another org's accounts.
    """
    for entry in payload.get("entry", []):
        page_id = entry.get("id")
        if not page_id:
            continue

        accounts = SocialAccount.objects.filter(
            account_platform_id=page_id,
            platform__in=platforms,
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        ).select_related("workspace__organization")

        for account in accounts:
            account_secret = resolve_app_secret(account.platform, account.workspace.organization_id)
            if not account_secret or account_secret not in valid_secrets:
                logger.warning(
                    "Meta webhook: signature not valid for account %s's org app; skipping event.",
                    account.id,
                )
                continue

            for change in entry.get("changes", []):
                _handle_facebook_change(account, change)

            for messaging in entry.get("messaging", []):
                _handle_facebook_messaging(account, messaging)


# --- Webhook entry points ---


@csrf_exempt
@ratelimit(key="ip", rate="60/m", block=True)
@require_http_methods(["GET", "POST"])
def facebook_webhook(request):
    """Facebook & Instagram (Facebook Login) webhook endpoint.

    GET:  Verification handshake (hub.mode, hub.verify_token, hub.challenge).
    POST: Incoming events with HMAC-SHA256 signature in X-Hub-Signature-256.
    """
    if request.method == "GET":
        return _meta_verify(request, settings.FACEBOOK_WEBHOOK_VERIFY_TOKEN)
    # Facebook + Instagram (Facebook Login) share one Meta app.
    return _meta_receive(request, platforms=["facebook", "instagram"])


@csrf_exempt
@ratelimit(key="ip", rate="60/m", block=True)
@require_http_methods(["GET", "POST"])
def instagram_login_webhook(request):
    """Instagram (Direct, via Instagram Login) webhook endpoint.

    Separate from `facebook_webhook` because it uses its own verify token and
    its own app secret (the Instagram App is distinct from the parent Meta App
    when authenticating via Instagram Login).
    """
    if request.method == "GET":
        return _meta_verify(request, settings.INSTAGRAM_LOGIN_WEBHOOK_VERIFY_TOKEN)
    return _meta_receive(request, platforms=["instagram_login"])


# --- Event handlers (shared between facebook + instagram_login) ---


def _handle_facebook_change(account, change: dict):
    """Handle a single change event from a Page or Instagram subscription.

    Facebook and Instagram name and shape these differently: a Page sends
    ``feed``/``mention`` with the body under ``message``, while Instagram sends
    ``comments``/``mentions`` with the body under ``text`` and the author's
    ``username`` in place of a name.
    """
    field = change.get("field", "")
    value = change.get("value", {})

    if field == "feed":
        _upsert_facebook_comment(account, value)
    elif field == "mention":
        _upsert_facebook_mention(account, value)
    elif field == "comments":
        _upsert_instagram_comment(account, value)
    elif field == "mentions":
        _upsert_instagram_mention(account, value)


def _is_own_activity(account, from_data: dict) -> bool:
    """True when the account itself authored this item.

    Replying from the inbox posts a real comment, which the platform then sends
    straight back to us as a new event. Without this guard a team's own answers
    reappear as fresh customer comments, notify everyone again, and start an SLA
    clock on themselves.
    """
    author_id = str((from_data or {}).get("id") or "")
    if not author_id:
        return False
    return author_id in {
        str(account.account_platform_id),
        str(account.webhook_target_id or ""),
    }


# The ``feed`` field carries every change to a Page's timeline, not just
# comments: reactions, shares, the Page's own posts, edits and deletions all
# arrive on it. ``item`` says what changed and ``verb`` says how. A reaction on
# a comment carries ``comment_id`` too, so without this gate it lands in the
# inbox as an empty-bodied "comment".
FACEBOOK_FEED_ADD_VERBS = {"add"}
FACEBOOK_FEED_EDIT_VERBS = {"edit", "edited"}
FACEBOOK_FEED_REMOVE_VERBS = {"remove", "hide", "block", "mute"}


def _facebook_comment_extra(value: dict) -> dict:
    """Normalize a feed comment payload into the shape the inbox expects.

    Two normalizations matter downstream:

    * ``stored_post_id`` matches ``PlatformPost.platform_post_id`` so
      ``related_post`` links, exactly as the poll path produces it.
    * ``parent_id`` is dropped when it names the post rather than a parent
      *comment*. Facebook reports the post id there for every top-level
      comment, and ``reply_to_comment`` would then answer on the post's own
      edge — publishing a new top-level comment instead of a threaded reply.
    """
    from providers.facebook import FacebookProvider

    post_id = str(value.get("post_id", ""))
    extra = {
        **value,
        "stored_post_id": FacebookProvider._stored_post_id(post_id),
        "source": "webhook",
    }
    parent_id = str(value.get("parent_id") or "")
    if parent_id and parent_id in {post_id, extra["stored_post_id"]}:
        extra.pop("parent_id", None)
    return extra


def _instagram_comment_extra(value: dict, *, reply_edge: str) -> dict:
    """Normalize an Instagram comment or mention payload for the inbox.

    Instagram nests the media under ``value["media"]["id"]`` (flat ``media_id``
    on a mention) where a Page sends a flat ``post_id``. ``_related_post_key``
    only reads ``stored_post_id``/``post_id``, so without this every Instagram
    comment stores a NULL related_post even though PlatformPost holds that exact
    media id — Instagram ids carry no page prefix to strip, so the two match
    directly and both keys are the same value.
    """
    media_id = str((value.get("media") or {}).get("id") or value.get("media_id") or "")
    extra = {**value, "reply_edge": reply_edge, "source": "webhook"}
    if media_id:
        extra["post_id"] = media_id
        extra["stored_post_id"] = media_id
    # A parent_id naming the media or the comment itself is not a parent
    # *comment*; replying on it would publish a new top-level comment instead of
    # a threaded reply.
    parent_id = str(value.get("parent_id") or "")
    if parent_id and parent_id not in {str(value.get("id") or ""), media_id}:
        extra["parent_id"] = parent_id
    else:
        extra.pop("parent_id", None)
    return extra


def _upsert_facebook_comment(account, value: dict):
    """Upsert a Facebook comment from a webhook event."""
    # Both default leniently: an older or variant payload shape that omits them
    # is still a comment being added, which is how this used to behave.
    if value.get("item", "comment") != "comment":
        return

    comment_id = value.get("comment_id") or value.get("id")
    if not comment_id:
        return

    verb = value.get("verb", "add")
    if verb in FACEBOOK_FEED_REMOVE_VERBS:
        # A deleted or hidden comment should stop its SLA clock rather than
        # sit in the inbox waiting for a reply that can no longer be posted.
        InboxMessage.objects.filter(
            social_account=account,
            platform_message_id=str(comment_id),
        ).update(status=InboxMessage.Status.ARCHIVED)
        return
    if verb not in FACEBOOK_FEED_ADD_VERBS | FACEBOOK_FEED_EDIT_VERBS:
        logger.debug("Ignoring Facebook feed comment event with verb %r", verb)
        return

    from_data = value.get("from", {})
    if _is_own_activity(account, from_data):
        return

    text = value.get("message", "")
    extra = _facebook_comment_extra(value)

    if verb in FACEBOOK_FEED_EDIT_VERBS:
        # An edit of a comment we already hold must replace the stored text, or
        # the team answers wording the customer has already taken back. Falls
        # through to the create path when we have never seen the comment.
        existing = InboxMessage.objects.filter(
            social_account=account,
            platform_message_id=str(comment_id),
        )
        if existing.update(body=text, extra=extra):
            # Re-classify only rows we classified ourselves. A human who set the
            # sentiment by hand outranks the classifier, and silently recomputing
            # it would also leave sentiment_source claiming "manual".
            existing.filter(sentiment_source=InboxMessage.SentimentSource.AUTO).update(
                sentiment=analyze_sentiment(text)
            )
            return

    _create_if_new(
        account=account,
        platform_message_id=str(comment_id),
        message_type=InboxMessage.MessageType.COMMENT,
        sender_name=from_data.get("name", "Unknown"),
        sender_id=from_data.get("id", ""),
        body=text,
        extra=extra,
    )


def _upsert_facebook_mention(account, value: dict):
    """Upsert a Facebook mention from a webhook event."""
    mention_id = value.get("post_id") or value.get("id")
    if not mention_id:
        return

    from_data = value.get("from", {})
    text = value.get("message", "")

    _create_if_new(
        account=account,
        platform_message_id=str(mention_id),
        message_type=InboxMessage.MessageType.MENTION,
        sender_name=from_data.get("name", "Unknown"),
        sender_id=from_data.get("id", ""),
        body=text,
        # Same normalization as comments: without ``stored_post_id`` the
        # related_post lookup compares a page-scoped id against the stripped
        # form PlatformPost stores and can only ever miss.
        extra=_facebook_comment_extra(value),
    )


def _upsert_instagram_comment(account, value: dict):
    """Upsert an Instagram comment from a webhook event."""
    comment_id = value.get("id")
    if not comment_id:
        return

    from_data = value.get("from", {})
    if _is_own_activity(account, from_data):
        return

    _create_if_new(
        account=account,
        platform_message_id=str(comment_id),
        message_type=InboxMessage.MessageType.COMMENT,
        sender_name=from_data.get("username", "Unknown"),
        sender_id=from_data.get("id", ""),
        body=value.get("text", ""),
        extra=_instagram_comment_extra(value, reply_edge="comment"),
    )


# Instagram's mention payload carries only IDs, never the text, so the inbox
# item is a pointer rather than a quote of what was said.
INSTAGRAM_MENTION_PLACEHOLDER = "You were mentioned on Instagram. Open the post to read the mention."


def _upsert_instagram_mention(account, value: dict):
    """Upsert an Instagram mention from a webhook event.

    A mention arrives either on a comment (``comment_id``) or in a media
    caption (``media_id`` only). The two are answered on different edges, so
    record which one applies — replying to a caption mention on the comment
    ``replies`` edge fails.
    """
    comment_id = value.get("comment_id")
    media_id = value.get("media_id")
    mention_id = comment_id or media_id
    if not mention_id:
        return

    _create_if_new(
        account=account,
        platform_message_id=str(mention_id),
        message_type=InboxMessage.MessageType.MENTION,
        sender_name="Instagram",
        sender_id="",
        body=INSTAGRAM_MENTION_PLACEHOLDER,
        extra=_instagram_comment_extra(value, reply_edge="comment" if comment_id else "media"),
    )


@transaction.atomic
def _handle_facebook_messaging(account, messaging: dict):
    """Handle a Facebook/Instagram messaging event (DM)."""
    message_data = messaging.get("message", {})
    mid = message_data.get("mid")
    if not mid:
        return

    sender = messaging.get("sender", {})
    if message_data.get("is_echo") or _is_own_activity(account, sender):
        return
    sender_id = str(sender.get("id") or "")
    if not sender_id:
        return
    if message_data.get("is_deleted"):
        existing = (
            InboxMessage.objects.select_for_update()
            .filter(social_account=account, platform_message_id=str(mid), message_type="dm")
            .first()
        )
        if existing:
            existing.body = ""
            existing.extra = {**existing.extra, "is_deleted": True, "attachments": []}
            existing.save(update_fields=["body", "extra"])
        return
    text = message_data.get("text") or ""
    stamp = message_timestamp(messaging.get("timestamp"))
    extra = {
        **messaging,
        "sender_id": sender_id,
        "platform_timestamp": stamp.isoformat() if stamp else None,
        "attachments": normalize_attachments(message_data.get("attachments", [])),
        "is_unsupported": bool(message_data.get("is_unsupported")),
    }
    if messaging.get("conversation_id"):
        extra["conversation_id"] = str(messaging["conversation_id"])

    _create_if_new(
        account=account,
        platform_message_id=str(mid),
        message_type=InboxMessage.MessageType.DM,
        sender_name=sender.get("name", sender.get("id", "Unknown")),
        sender_id=sender_id,
        body=text,
        extra=extra,
        received_at=stamp,
    )


def _create_if_new(
    account,
    platform_message_id: str,
    message_type: str,
    sender_name: str,
    sender_id: str,
    body: str,
    extra: dict,
    received_at=None,
):
    """Create InboxMessage if it doesn't already exist (deduplication)."""
    from django.utils import timezone

    from .tasks import _related_post_key

    defaults = {
        "workspace": account.workspace,
        "message_type": message_type,
        "sender_name": sender_name,
        "sender_handle": sender_id,  # Platform user ID as fallback handle
        "body": body,
        "sentiment": "" if account.platform == "youtube" else analyze_sentiment(body),
        "extra": extra,
        "received_at": received_at or timezone.now(),
    }

    # Link back to the post being commented on, matching what the poll does.
    post_key = _related_post_key(extra)
    if post_key:
        from apps.composer.models import PlatformPost

        related_id = (
            PlatformPost.objects.filter(social_account=account, platform_post_id=post_key)
            .values_list("id", flat=True)
            .first()
        )
        if related_id:
            defaults["related_post_id"] = related_id

    obj, created = InboxMessage.objects.get_or_create(
        social_account=account,
        platform_message_id=platform_message_id,
        defaults=defaults,
    )
    if created:
        from .tasks import InboxSyncEngine

        InboxSyncEngine()._notify_new_message(obj)


# --- YouTube PubSubHubbub ---


@csrf_exempt
@ratelimit(key="ip", rate="60/m", block=True)
@require_http_methods(["GET", "POST"])
def youtube_webhook(request):
    """YouTube PubSubHubbub webhook endpoint.

    GET:  Subscription verification (echo hub.challenge).
    POST: Atom feed notification about a video, not a viewer comment.
    """
    if request.method == "GET":
        challenge = request.GET.get("hub.challenge", "")
        return HttpResponse(challenge, content_type="text/plain")

    # Verify HMAC - reject if secret is not configured
    webhook_secret = settings.YOUTUBE_WEBHOOK_SECRET
    if not webhook_secret:
        logger.error("YOUTUBE_WEBHOOK_SECRET is not configured. Rejecting webhook POST.")
        return HttpResponseForbidden("Webhook secret not configured.")

    signature = request.headers.get("X-Hub-Signature", "")
    expected = (
        "sha1="
        + hmac.new(
            webhook_secret.encode(),
            request.body,
            hashlib.sha1,
        ).hexdigest()
    )
    if not hmac.compare_digest(expected, signature):
        logger.warning("Invalid YouTube webhook signature.")
        return HttpResponseForbidden("Invalid signature.")

    # Video uploads and metadata changes are not comments. Do not persist,
    # score or notify on their titles. Poll verified comment threads instead.
    return HttpResponse("OK", status=200)


# --- WhatsApp Cloud API ---


def _whatsapp_receive(request):
    """Validate and process a WhatsApp Cloud API webhook delivery.

    Same HMAC check as the Meta endpoints. Events are processed only for
    accounts whose org's WhatsApp app secret signed the body, so one org's
    secret cannot write into another org's inbox.
    """
    signature = request.headers.get("X-Hub-Signature-256", "")
    candidate_secrets = resolve_app_secrets("whatsapp")
    valid_secrets = {s for s in candidate_secrets if _verify_meta_signature(request.body, signature, s)}
    if not valid_secrets:
        logger.warning("WhatsApp webhook: signature did not match any configured app secret.")
        return HttpResponseForbidden("Invalid signature.")

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        logger.warning("Invalid JSON in WhatsApp webhook payload.")
        return HttpResponse("Bad request", status=400)

    _process_whatsapp_events(payload, valid_secrets)
    return HttpResponse("OK", status=200)


def _process_whatsapp_events(payload: dict, valid_secrets: set[str]):
    """Turn inbound WhatsApp text messages into InboxMessages.

    Each change carries ``value.metadata.phone_number_id``, which identifies the
    connected SocialAccount. Delivery statuses are ignored here.
    """
    from providers.whatsapp import parse_inbound_messages

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            if not phone_number_id:
                continue

            accounts = SocialAccount.objects.filter(
                account_platform_id=phone_number_id,
                platform="whatsapp",
                connection_status=SocialAccount.ConnectionStatus.CONNECTED,
            ).select_related("workspace__organization")

            for account in accounts:
                account_secret = resolve_app_secret("whatsapp", account.workspace.organization_id)
                if not account_secret or account_secret not in valid_secrets:
                    logger.warning(
                        "WhatsApp webhook: signature not valid for account %s's org app; skipping.",
                        account.id,
                    )
                    continue
                for msg in parse_inbound_messages(value):
                    _create_if_new(
                        account=account,
                        platform_message_id=msg.platform_message_id,
                        message_type=InboxMessage.MessageType.DM,
                        sender_name=msg.sender_name,
                        sender_id=msg.sender_id,
                        body=msg.text,
                        extra={
                            **msg.extra,
                            "sender_id": msg.sender_id,
                            "platform_timestamp": msg.timestamp.isoformat(),
                        },
                        received_at=msg.timestamp,
                    )


@csrf_exempt
@ratelimit(key="ip", rate="60/m", block=True)
@require_http_methods(["GET", "POST"])
def whatsapp_webhook(request):
    """WhatsApp Cloud API webhook.

    GET:  Subscription handshake (hub.mode, hub.verify_token, hub.challenge).
    POST: Inbound events, signed with X-Hub-Signature-256.
    """
    if request.method == "GET":
        return _meta_verify(request, settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN)
    return _whatsapp_receive(request)


# --- LINE Messaging API (default-closed test receiver) ---


def _verify_line_signature(body: bytes, signature_header: str, channel_secret: str) -> bool:
    """Verify HMAC-SHA256 signature (base64 digest in X-Line-Signature) from LINE."""
    if not channel_secret or not channel_secret.strip() or not signature_header:
        return False
    expected = base64.b64encode(
        hmac.new(
            channel_secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    return hmac.compare_digest(expected, signature_header)


def _line_message_body(message: dict) -> tuple[str, str]:
    """Return ``(message_type, summary_body)`` for a LINE message payload."""
    msg_type = str(message.get("type") or "").strip().lower()
    if msg_type == "text":
        return msg_type, str(message.get("text") or "")
    if msg_type == "file":
        file_name = str(message.get("fileName") or "").strip()
        return msg_type, f"[LINE file: {file_name}]" if file_name else "[LINE file]"
    if msg_type in {"image", "video", "audio", "sticker", "location"}:
        return msg_type, f"[LINE {msg_type}]"
    return msg_type, f"[LINE {msg_type}]" if msg_type else ""


def _handle_line_event(account, destination: str, event: dict):
    """Persist an inbound LINE message event with idempotent deduplication."""
    if event.get("type") != "message":
        return
    message = event.get("message")
    if not isinstance(message, dict):
        return

    webhook_event_id = str(event.get("webhookEventId") or "").strip()
    message_id = str(message.get("id") or "").strip()
    platform_message_id = webhook_event_id or message_id
    if not platform_message_id:
        return

    if (
        message_id
        and InboxMessage.objects.filter(
            social_account=account,
            extra__line_message_id=message_id,
        ).exists()
    ):
        return

    source = event.get("source")
    source_dict = source if isinstance(source, dict) else {}
    source_type = str(source_dict.get("type") or "").strip()
    sender_id = str(source_dict.get("userId") or source_dict.get("groupId") or source_dict.get("roomId") or "").strip()
    sender_name = sender_id or "LINE User"

    msg_type, body = _line_message_body(message)
    stamp = message_timestamp(event.get("timestamp"))
    delivery_context = event.get("deliveryContext")
    is_redelivery = bool(delivery_context.get("isRedelivery")) if isinstance(delivery_context, dict) else False

    # Explicit allowlist: never persist or echo replyToken, tokens, or raw secrets.
    extra: dict[str, object] = {
        "source": "webhook",
        "platform": "line",
        "destination": destination,
        "event_type": "message",
        "line_message_type": msg_type,
        "is_redelivery": is_redelivery,
    }
    if webhook_event_id:
        extra["webhook_event_id"] = webhook_event_id
    if message_id:
        extra["line_message_id"] = message_id
    if source_type:
        extra["source_type"] = source_type
    if sender_id:
        extra["sender_id"] = sender_id
    if stamp is not None:
        extra["platform_timestamp"] = stamp.isoformat()
    if msg_type == "sticker":
        if message.get("packageId"):
            extra["sticker_package_id"] = str(message["packageId"])
        if message.get("stickerId"):
            extra["sticker_id"] = str(message["stickerId"])
    elif msg_type == "file" and message.get("fileName"):
        extra["file_name"] = str(message["fileName"])

    _create_if_new(
        account=account,
        platform_message_id=platform_message_id,
        message_type=InboxMessage.MessageType.DM,
        sender_name=sender_name,
        sender_id=sender_id,
        body=body,
        extra=extra,
        received_at=stamp,
    )


def _process_line_events(payload: dict, valid_secrets: set[str]):
    """Process inbound LINE webhook events strictly bound to owning org accounts."""
    events = payload.get("events") or []
    if not events:
        return
    destination = payload.get("destination")
    if not isinstance(destination, str) or not destination.strip():
        return
    destination = destination.strip()

    accounts = SocialAccount.objects.filter(
        account_platform_id=destination,
        platform="line",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    ).select_related("workspace__organization")

    for account in accounts:
        account_secret = resolve_app_secret("line", account.workspace.organization_id)
        if not account_secret or account_secret not in valid_secrets:
            logger.warning(
                "LINE webhook: signature not valid for account %s's org channel; skipping.",
                account.id,
            )
            continue
        for event in events:
            if isinstance(event, dict):
                _handle_line_event(account, destination, event)


def _line_receive(request):
    """Validate raw-body HMAC-SHA256 X-Line-Signature and dispatch LINE events."""
    signature = request.headers.get("X-Line-Signature", "")
    candidate_secrets = resolve_app_secrets("line")
    valid_secrets = {secret for secret in candidate_secrets if _verify_line_signature(request.body, signature, secret)}
    if not valid_secrets:
        logger.warning("LINE webhook: signature did not match any configured channel secret.")
        return HttpResponseForbidden("Invalid signature.")

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("LINE webhook: invalid JSON payload.")
        return HttpResponse("Bad request", status=400)

    if not isinstance(payload, dict):
        logger.warning("LINE webhook: payload root must be a JSON object.")
        return HttpResponse("Bad request", status=400)

    events = payload.get("events", [])
    if not isinstance(events, list):
        logger.warning("LINE webhook: events field is not a list.")
        return HttpResponse("Bad request", status=400)

    if not events:
        return HttpResponse("OK", status=200)

    _process_line_events(payload, valid_secrets)
    return HttpResponse("OK", status=200)


@csrf_exempt
@ratelimit(key="ip", rate="60/m", block=True)
def line_webhook(request):
    """LINE Messaging API webhook endpoint (default-closed test receiver).

    When ``STUDIO_LINE_WEBHOOK_ENABLED`` is False (default), returns 404 for
    every HTTP method without touching the database or verifying signatures.
    When enabled, accepts only POST deliveries signed with HMAC-SHA256 in
    ``X-Line-Signature``.
    """
    if not getattr(settings, "STUDIO_LINE_WEBHOOK_ENABLED", False):
        return HttpResponse(status=404)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    return _line_receive(request)
