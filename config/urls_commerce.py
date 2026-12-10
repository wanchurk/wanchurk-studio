"""Add the manual commerce inbox to the normal site without changing its other routes."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import include, path
from django.views.decorators.http import require_safe

from apps.commerce import views as commerce_views
from apps.members.decorators import membership_permissions


@login_required
@require_safe
def current_shop_inbox(request):
    """Reuse the current workspace for the bookmark; never choose a different shop."""
    if request.workspace is None:
        return redirect("dashboard")
    if not membership_permissions(request).get("use_inbox"):
        raise PermissionDenied
    return redirect("commerce:inbox", workspace_id=request.workspace.pk)


urlpatterns = [
    path("commerce/", current_shop_inbox, name="local_commerce_home"),
    # Platform push (TikTok Shop, Amazon, ...) once an adapter verifies signatures.
    path("commerce/webhook/<uuid:shop_id>/", commerce_views.webhook, name="commerce_webhook"),
    path("workspace/<uuid:workspace_id>/commerce/inbox/", include("apps.commerce.urls")),
    path("", include("config.urls")),
]
