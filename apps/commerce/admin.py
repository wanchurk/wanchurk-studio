"""Read-mostly admin for shops, threads and sync history.

Credentials are never shown: the field is excluded and replaced by the key names
only, so a support screen can confirm "a token is configured" without leaking it.
"""

from django.contrib import admin

from .models import ConversationMessage, OrderSnapshot, Shop, SupportConversation, SyncRun


class ConversationMessageInline(admin.TabularInline):
    model = ConversationMessage
    extra = 0
    readonly_fields = ("direction", "body", "author_label", "external_id", "delivery_status", "created_at")
    can_delete = False


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ("name", "platform", "channel", "is_active", "sync_enabled", "last_sync_at")
    list_filter = ("platform", "channel", "is_active", "sync_enabled")
    search_fields = ("name", "external_id")
    exclude = ("credentials",)
    readonly_fields = ("credential_keys", "last_sync_at", "created_at", "updated_at")

    @admin.display(description="Configured credential keys")
    def credential_keys(self, obj):
        return ", ".join(sorted(obj.credentials or {})) or "—"


@admin.register(SupportConversation)
class SupportConversationAdmin(admin.ModelAdmin):
    list_display = ("subject", "shop", "status", "buyer_alias", "unread_count", "last_message_at")
    list_filter = ("status", "platform", "channel")
    search_fields = ("subject", "buyer_alias", "order_reference", "external_id")
    inlines = (ConversationMessageInline,)


@admin.register(OrderSnapshot)
class OrderSnapshotAdmin(admin.ModelAdmin):
    list_display = ("order_reference", "shop", "status", "amount", "currency", "fetched_at")
    list_filter = ("status",)
    search_fields = ("order_reference", "buyer_label")


@admin.register(SyncRun)
class SyncRunAdmin(admin.ModelAdmin):
    list_display = ("started_at", "shop", "source", "status", "fetched", "created", "updated")
    list_filter = ("status", "source")
    readonly_fields = [f.name for f in SyncRun._meta.fields]
