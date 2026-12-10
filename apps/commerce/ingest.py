"""Turn normalised inbound conversations into rows, idempotently.

Every channel — manual, CSV, IMAP, a platform webhook, a future API poll — ends
up here. Ingest is deliberately dumb: it trusts the adapter for parsing and only
owns deduplication, thread ordering and the unread/last-message bookkeeping that
the triage screen reads.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from .channels.base import InboundConversation
from .models import ConversationMessage, Shop, SupportConversation, SyncRun


@dataclass
class IngestResult:
    conversation: SupportConversation
    created: bool
    new_messages: int


def _fallback_external_id(inbound: InboundConversation) -> str:
    """Build a stable key when the platform gave none.

    Without it every re-import of the same CSV would duplicate rows, so the
    order reference plus buyer is used as a poor-man's identity.
    """
    parts = [inbound.order_reference.strip(), inbound.buyer_label.strip(), inbound.subject.strip()]
    joined = "|".join(p for p in parts if p)
    return joined[:191]


@transaction.atomic
def ingest_conversation(shop: Shop, inbound: InboundConversation) -> IngestResult:
    """Create or extend one conversation. Safe to call twice with the same payload."""
    external_id = (inbound.external_id or _fallback_external_id(inbound))[:191]
    first = inbound.messages[0] if inbound.messages else None

    lookup = {"shop": shop, "external_id": external_id} if external_id else None
    conversation: SupportConversation | None = None
    if lookup:
        conversation = SupportConversation.objects.filter(**lookup).first()

    created = conversation is None
    if conversation is None:
        conversation = SupportConversation(
            workspace_id=shop.workspace_id,
            shop=shop,
            platform=shop.platform,
            channel=shop.channel,
            shop_name=shop.name,
            subject=inbound.subject[:140],
            buyer_alias=inbound.buyer_label[:100],
            order_reference=inbound.order_reference[:100],
            body=(first.body if first else inbound.subject)[:6000],
            external_id=external_id,
            tags=list(inbound.tags or []),
        )
        conversation.save()

    new_messages = 0
    for message in inbound.messages:
        if (
            message.external_id
            and ConversationMessage.objects.filter(conversation=conversation, external_id=message.external_id).exists()
        ):
            continue
        ConversationMessage.objects.create(
            conversation=conversation,
            direction=message.direction,
            body=message.body[:6000],
            author_label=message.author_label[:100],
            external_id=message.external_id[:191],
            attachments=list(message.attachments or []),
            sent_at=message.sent_at,
        )
        new_messages += 1

    if new_messages:
        inbound_count = sum(1 for m in inbound.messages if m.direction == "inbound")
        SupportConversation.objects.filter(pk=conversation.pk).update(
            last_message_at=timezone.now(),
            unread_count=conversation.unread_count + inbound_count,
            updated_at=timezone.now(),
        )
        conversation.refresh_from_db()

    return IngestResult(conversation=conversation, created=created, new_messages=new_messages)


def run_sync(shop: Shop, *, source: str) -> tuple[SyncRun, list[IngestResult]]:
    """Pull everything the shop's adapter offers and record what happened."""
    from .channels import get_adapter

    run = SyncRun.objects.create(workspace_id=shop.workspace_id, shop=shop, source=source)
    results: list[IngestResult] = []
    try:
        adapter = get_adapter(shop.channel)
        for inbound in adapter.fetch(shop, since=shop.last_sync_at):
            results.append(ingest_conversation(shop, inbound))
    except Exception as exc:  # noqa: BLE001 - recorded, then surfaced to the operator
        run.status = SyncRun.Status.FAILED
        run.error = f"{type(exc).__name__}: {exc}"[:2000]
    else:
        run.status = SyncRun.Status.OK
    finally:
        run.fetched = len(results)
        run.created = sum(1 for r in results if r.created)
        run.updated = sum(1 for r in results if not r.created)
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "fetched", "created", "updated", "error", "finished_at"])

    Shop.objects.filter(pk=shop.pk).update(last_sync_at=timezone.now())
    return run, results
