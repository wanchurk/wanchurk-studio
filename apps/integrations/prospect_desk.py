"""Workspace shortcut only. The desk still authenticates every user independently."""

import re

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseRedirect
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from apps.common.extensions import register_context
from apps.members.decorators import skip_last_workspace_tracking

_DNS_NAME = re.compile(r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def _separate_origin(request, origin):
    # Never send a Studio domain cookie to the desk, even for sibling hosts.
    if not origin or settings.SESSION_COOKIE_DOMAIN or settings.CSRF_COOKIE_DOMAIN:
        return False
    host = request.get_host().lower()
    if f"{request.scheme}://{host}" != settings.APP_URL.rstrip("/"):
        return False
    if request.is_secure():
        return bool(_DNS_NAME.fullmatch(origin) and len(origin) <= 261 and origin[8:] != host.split(":")[0])

    # Development only: cookies are scoped to a host, not a port. No proxy/tunnel.
    if request.META.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"} or any(
        k.startswith("HTTP_X_FORWARDED_")
        or k in {"HTTP_FORWARDED", "HTTP_VIA", "HTTP_X_REAL_IP", "HTTP_CF_CONNECTING_IP"}
        for k in request.META
    ):
        return False
    return bool(
        re.fullmatch(r"localhost:[0-9]{1,5}", host)
        and re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", origin)
        and 1024 <= int(origin.rsplit(":", 1)[1]) <= 65535
    )


def desk_login(request):
    """Resolve a deployment-approved grant, never a user-supplied destination."""
    if not settings.STUDIO_PROSPECT_DESK_ENABLED or getattr(request, "is_platform_console", False):
        return None
    user = getattr(request, "user", None)
    workspace = getattr(request, "workspace", None)
    member = getattr(request, "workspace_membership", None)
    org_member = getattr(request, "org_membership", None)
    if not (user and user.is_authenticated and user.is_active and workspace and member and org_member):
        return None
    org = workspace.organization
    if (
        workspace.is_archived
        or org.deleted_at
        or org.is_deletion_pending
        or member.workspace_id != workspace.pk
        or member.user_id != user.pk
        or org_member.user_id != user.pk
        or org_member.organization_id != org.pk
        or member.custom_role_id is not None
    ):
        return None
    # One explicit grant per pair of current memberships. Reassignment, removal
    # and re-creation, and changes to either role all invalidate an old grant.
    scope = (
        f"{org.pk}:{workspace.pk}:{user.pk}:{org_member.pk}:{member.pk}:{org_member.org_role}:{member.workspace_role}"
    )
    grants = settings.STUDIO_PROSPECT_DESK_GRANTS
    if not isinstance(grants, (list, tuple)) or scope not in grants:
        return None
    origin = settings.STUDIO_PROSPECT_DESK_ORIGIN
    if not isinstance(origin, str) or not _separate_origin(request, origin):
        return None
    return origin + "/login"


@skip_last_workspace_tracking
@never_cache
@login_required
@require_GET
def open_desk(request, workspace_id):
    login = desk_login(request)
    if not login or workspace_id != request.workspace.pk or request.META.get("QUERY_STRING"):
        raise Http404
    response = HttpResponseRedirect(login)
    response["Referrer-Policy"] = "no-referrer"
    return response


urlpatterns = [
    path("prospect-desk/", open_desk, name="prospect_desk"),
]


def _nav_context(request):
    return {"sidebar_can_open_prospect_desk": bool(desk_login(request))}


def register_extensions() -> None:
    register_context("nav", _nav_context)
