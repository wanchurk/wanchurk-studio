from django.contrib import admin
from django.http import Http404

from .middleware import can_use_technical_admin
from .models import OAuthConnection, Session, User


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    """A directory, not an alternative to signup or audited operator issuance."""

    fields = readonly_fields = list_display = search_fields = ("email", "name")
    ordering = ("email",)
    actions = None

    def get_queryset(self, request):
        return super().get_queryset(request).only(*self.fields)

    def lookup_allowed(self, lookup, value, request=None):
        return lookup in self.search_fields

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def has_view_permission(self, request, obj=None):
        return can_use_technical_admin(request.user)

    def history_view(self, request, object_id, extra_context=None):
        # Issuance remains audited, but this directory only serves names and emails.
        raise Http404

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OAuthConnection)
class OAuthConnectionAdmin(admin.ModelAdmin):
    list_display = ("user", "provider", "provider_email", "created_at")
    list_filter = ("provider",)


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ("user", "device_info", "ip_address", "last_active_at", "expires_at")
    list_filter = ("created_at",)
