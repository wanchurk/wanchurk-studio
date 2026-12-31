"""RBAC middleware that resolves org role + workspace role on every request."""

from django.core.exceptions import PermissionDenied

from .models import OrgMembership, WorkspaceMembership

# Prefixes served straight off disk by a URLconf route rather than by a view.
# Nothing downstream of them reads request.org / request.workspace, so
# resolving that context would only cost a session read, a user query and two
# membership queries — once per file, and a media-heavy page requests dozens.
CONTEXT_FREE_PATH_PREFIXES = ("/static/", "/media/")


class RBACMiddleware:
    """Attach org and workspace context to the request.

    Sets:
        request.org - the user's Organization (or None)
        request.org_membership - the user's OrgMembership (or None)
        request.workspace - the current Workspace (or None, set by views)
        request.workspace_membership - the WorkspaceMembership (or None)

    Global pages inherit the remembered active workspace. A workspace URL
    overrides that selection after URL resolution; neither path can borrow
    a role from a different organization.
    """

    @staticmethod
    def _set_context(request, membership):
        request.workspace_membership = membership
        request.workspace = membership.workspace if membership else None
        organizations = OrgMembership.objects.filter(user=request.user).select_related("organization")
        if membership:
            role = organizations.filter(organization_id=membership.workspace.organization_id).first()
        else:
            # Keep single-org onboarding usable without selecting an arbitrary
            # tenant when a multi-org user's last workspace is no longer valid.
            choices = list(organizations[:2])
            role = choices[0] if len(choices) == 1 else None
            if role:
                # Keep the single-organization home fallback on all global
                # pages. It is a display choice, not a saved preference.
                available = (
                    request.user.workspace_memberships.filter(
                        workspace__organization_id=role.organization_id, workspace__is_archived=False
                    )
                    .select_related("workspace__organization", "custom_role")
                    .order_by("workspace__name", "pk")
                    .first()
                )
                request.workspace_membership = available
                request.workspace = available.workspace if available else None
        request.org_membership = role
        request.org = role.organization if role else None

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Initialize attributes; actual resolution happens in process_view
        request.org = None
        request.org_membership = None
        request.workspace = None
        request.workspace_membership = None

        # The platform console checks platform grants in its own views. It must
        # neither enter a tenant workspace nor load that tenant's sidebar data.
        request.is_platform_console = getattr(request, "path_info", request.path).startswith("/operations/")
        if request.is_platform_console or request.path.startswith(CONTEXT_FREE_PATH_PREFIXES):
            return self.get_response(request)

        if hasattr(request, "user") and request.user.is_authenticated:
            ws_membership = None
            if getattr(request.user, "last_workspace_id", None):
                ws_membership = (
                    WorkspaceMembership.objects.filter(
                        user=request.user,
                        workspace_id=request.user.last_workspace_id,
                        workspace__is_archived=False,
                    )
                    .select_related("workspace__organization", "custom_role")
                    .first()
                )
            self._set_context(request, ws_membership)

        response = self.get_response(request)
        selected = getattr(request, "_workspace_navigation", None)
        if (
            selected is not None
            and response.status_code == 200
            and response.get("Content-Type", "").split(";", 1)[0] == "text/html"
            and not response.has_header("Content-Disposition")
            and request.user.is_authenticated
            and request.user.last_workspace_id != selected
        ):
            request.user.last_workspace_id = selected
            request.user.save(update_fields=["last_workspace_id"])
        return response

    @staticmethod
    def _document_navigation(request):
        # A workspace URL scopes every request. Only navigation changes the
        # preference: editor timers, HTMX fragments and previews must not.
        headers = request.headers
        if request.method != "GET" or any(
            name in headers for name in ("HX-Request", "X-Requested-With", "Purpose", "Sec-Purpose")
        ):
            return False
        if "Sec-Fetch-Mode" in headers or "Sec-Fetch-Dest" in headers:
            return headers.get("Sec-Fetch-Mode") == "navigate" and headers.get("Sec-Fetch-Dest") == "document"
        # Older browsers lack Fetch Metadata. Do not treat a generic */* fetch
        # as a page load. The workspace switcher links to the full calendar.
        accept = headers.get("Accept", "")
        return "text/html" in accept or (
            not accept
            and request.resolver_match.view_name in {"calendar:calendar", "inbox:feed", "workspaces:settings"}
        )

    def process_view(self, request, view_func, view_args, view_kwargs):
        """Resolve workspace context from URL kwargs.

        This runs after URL resolution, so resolver_match and view_kwargs
        are available.
        """
        # workspace_id first: it is a dict lookup, while ``request.user`` is
        # lazy and forces a session read plus a user query on every URL that
        # has no workspace in it at all.
        workspace_id = view_kwargs.get("workspace_id")
        if not workspace_id:
            return None

        if not hasattr(request, "user") or not request.user.is_authenticated:
            return None

        # Do not expose any stale tenant context on a rejected URL.
        request.org = request.org_membership = None
        request.workspace = None
        request.workspace_membership = None

        ws_membership = (
            WorkspaceMembership.objects.filter(
                user=request.user,
                workspace_id=workspace_id,
            )
            .select_related("workspace__organization", "custom_role")
            .first()
        )
        if not ws_membership:
            raise PermissionDenied("You do not have access to this workspace.")

        self._set_context(request, ws_membership)

        if (
            not ws_membership.workspace.is_archived
            and not getattr(view_func, "skip_last_workspace_tracking", False)
            and self._document_navigation(request)
        ):
            request._workspace_navigation = ws_membership.workspace_id

        return None
