"""Give existing hand-keyed conversations a shop and a first thread message.

Before this app had shops, a conversation carried ``platform`` + ``shop_name``
as loose text and its whole story in ``body``. After 0003 those two facts became
a ``Shop`` row and the story became one ``ConversationMessage``, so anything
created earlier needs the link rebuilt here — otherwise the triage screen would
show an empty thread for every old ticket.
"""

from django.db import migrations
from django.utils import timezone


def backfill(apps, schema_editor):
    Shop = apps.get_model("commerce", "Shop")
    SupportConversation = apps.get_model("commerce", "SupportConversation")
    ConversationMessage = apps.get_model("commerce", "ConversationMessage")

    shops: dict[tuple, object] = {}
    for conversation in SupportConversation.objects.all().iterator():
        key = (conversation.workspace_id, conversation.platform, conversation.shop_name)
        shop = shops.get(key)
        if shop is None:
            shop, _ = Shop.objects.get_or_create(
                workspace_id=conversation.workspace_id,
                platform=conversation.platform,
                name=conversation.shop_name,
                defaults={"channel": "manual", "is_active": True, "sync_enabled": False},
            )
            shops[key] = shop
        if conversation.shop_id != shop.pk:
            conversation.shop_id = shop.pk
            conversation.save(update_fields=["shop"])

        if not ConversationMessage.objects.filter(conversation_id=conversation.pk).exists():
            message = ConversationMessage.objects.create(
                conversation_id=conversation.pk,
                direction="inbound",
                body=conversation.body,
                author_label=conversation.buyer_alias or "",
                delivery_status="received",
            )
            # auto_now_add ignores any explicit value, so pin the original time.
            ConversationMessage.objects.filter(pk=message.pk).update(created_at=conversation.created_at)
            SupportConversation.objects.filter(pk=conversation.pk).update(
                last_message_at=conversation.created_at,
                unread_count=0,
            )


def unbackfill(apps, schema_editor):
    """Nothing to undo: 0003 drops the columns this filled in."""


class Migration(migrations.Migration):
    dependencies = [("commerce", "0003_syncrun_supportconversation_assignee_and_more")]

    operations = [migrations.RunPython(backfill, unbackfill)]
