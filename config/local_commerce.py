"""Extra workspace routes for the explicitly selected, loopback-only shop preview."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http.request import split_domain_port
from django.shortcuts import redirect
from django.urls import include, path
from django.views.decorators.http import require_safe

from apps.members.decorators import membership_permissions


@login_required
@require_safe
def current_shop_inbox(request):
    """A local bookmark: reuse the current workspace, never choose a different shop."""
    if request.workspace is None:
        return redirect("dashboard")
    if not membership_permissions(request).get("use_inbox"):
        raise PermissionDenied
    return redirect("commerce:inbox", workspace_id=request.workspace.pk)


urlpatterns = [
    path("commerce/", current_shop_inbox, name="local_commerce_home"),
    path("workspace/<uuid:workspace_id>/commerce/inbox/", include("apps.commerce.urls")),
    path("", include("config.urls")),
]


def local_commerce_routes(get_response):
    """Do not show the preview when the same dev server is accessed via a tunnel."""

    def middleware(request):
        forwarded = any(
            key.startswith("HTTP_X_FORWARDED_")
            or key in {"HTTP_FORWARDED", "HTTP_VIA", "HTTP_X_REAL_IP", "HTTP_CF_CONNECTING_IP"}
            for key in request.META
        )
        if not forwarded and split_domain_port(request.get_host())[0] in {"localhost", "127.0.0.1", "[::1]"}:
            request.urlconf = __name__
        return get_response(request)

    return middleware
