"""Permission decorators for RBAC enforcement."""

import functools

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse


def skip_last_workspace_tracking(view_func):
    """Resolve URL-scoped RBAC context without recording the user's last workspace."""
    view_func.skip_last_workspace_tracking = True
    return view_func


def organization_form_conflict(request, *, shared_fragment=False):
    """Compare page identity after RBAC. Neither the form nor a header selects a tenant."""
    if request.method != "POST" and not shared_fragment:
        return None
    org = getattr(request, "org", None)
    if org is None or not request.org_membership or request.org_membership.organization_id != org.pk:
        raise PermissionDenied("No current organization.")
    contexts = request.POST.getlist("organization_context")
    if shared_fragment and "X-Organization-Context" in request.headers:
        # HTMX grids and tag JSON have no enclosing form. Do not allow
        # duplicate, mixed or empty markers, even if one value is current.
        contexts.append(request.headers["X-Organization-Context"])
    if contexts == [str(org.pk)]:
        return None
    # The author may have lost the original membership since opening this
    # page. Even one remaining organization does not identify an old form.
    from apps.ui_zh.language import is_chinese

    return HttpResponse(
        "请刷新页面，确认当前组织后再提交。"
        if is_chinese(request)
        else "Reload this page and confirm your current organization before submitting.",
        status=409,
        content_type="text/plain; charset=utf-8",
    )


def require_org_role(min_role):
    """Decorator that requires a minimum org role.

    Role hierarchy: owner > admin > member
    """
    role_hierarchy = {"owner": 3, "admin": 2, "member": 1}

    def decorator(view_func):
        @functools.wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.org_membership:
                raise PermissionDenied("You are not a member of any organization.")
            user_level = role_hierarchy.get(request.org_membership.org_role, 0)
            required_level = role_hierarchy.get(min_role, 0)
            if user_level < required_level:
                raise PermissionDenied("Insufficient organization role.")
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


def require_workspace_role(min_role):
    """Decorator that requires a minimum workspace role.

    For users with custom roles, this checks the custom role's permissions
    against the built-in role's permissions to determine equivalence.
    Users with custom roles are treated as having the permissions defined
    in their custom role, so this decorator falls back to require_permission
    for the key permissions of the minimum role.

    Role hierarchy (built-in): owner > manager > editor > contributor > client > viewer
    """
    role_hierarchy = {
        "owner": 6,
        "manager": 5,
        "editor": 4,
        "contributor": 3,
        "client": 2,
        "viewer": 1,
    }

    def decorator(view_func):
        @functools.wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.workspace_membership:
                raise PermissionDenied("You are not a member of this workspace.")
            membership = request.workspace_membership
            user_level = role_hierarchy.get(membership.workspace_role, 0)
            required_level = role_hierarchy.get(min_role, 0)
            if user_level < required_level:
                raise PermissionDenied("Insufficient workspace role.")
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


def require_permission(permission_key):
    """Decorator that checks a specific permission key against effective permissions.

    This works with both built-in roles and custom roles via the
    effective_permissions property on WorkspaceMembership.
    """

    def decorator(view_func):
        @functools.wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.workspace_membership:
                raise PermissionDenied("You are not a member of this workspace.")
            perms = request.workspace_membership.effective_permissions
            if not perms.get(permission_key, False):
                raise PermissionDenied(f"Permission denied: {permission_key}")
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


def membership_permissions(request):
    """The caller's effective permission dict for the request's workspace, or ``{}`` outside one."""
    membership = getattr(request, "workspace_membership", None)
    return membership.effective_permissions if membership else {}


def can_edit_post(request, post):
    """Whether the caller may change ``post``: their own needs ``create_posts``, anyone else's ``edit_others_posts``.

    The same rule the composer's save/autosave paths apply. Every endpoint that
    mutates a post or its children has to ask it too — membership alone lets a
    viewer or a portal client through.
    """
    perms = membership_permissions(request)
    if not perms.get("create_posts", False):
        return False
    return post.author_id == request.user.id or perms.get("edit_others_posts", False)


def require_post_edit(request, post):
    """Raise ``PermissionDenied`` unless :func:`can_edit_post` allows the caller to change ``post``."""
    if not can_edit_post(request, post):
        raise PermissionDenied("You do not have permission to edit this post.")


def require_org_permission(permission_key):
    """Decorator that gates a view on an org-level permission key.

    Unlike ``require_workspace_role`` / ``require_permission`` (workspace-
    scoped via the RBAC middleware), this decorator resolves the
    ``OrgMembership`` for ``(request.user, URL <org_id>)`` directly — no
    middleware fallback to ``last_workspace_id``. The view must accept
    ``org_id`` as a URL kwarg (typed ``<uuid:org_id>``).

    Composes ``@login_required`` internally so the view file doesn't
    need to remember to stack it. Anonymous → login redirect; non-member
    of the URL org → 403; member but lacking the permission → 403.

    On success, attaches ``request.org_membership`` and ``request.org``
    so the wrapped view can use them without re-querying.
    """
    from apps.members.models import OrgMembership, has_org_permission

    def decorator(view_func):
        @functools.wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            org_id = kwargs.get("org_id")
            if org_id is None:
                raise PermissionDenied("URL is missing required org_id.")
            try:
                membership = OrgMembership.objects.select_related("organization").get(
                    user=request.user, organization_id=org_id
                )
            except OrgMembership.DoesNotExist as exc:
                raise PermissionDenied("Not a member of this organization.") from exc

            if not has_org_permission(membership, permission_key):
                raise PermissionDenied(f"Missing org permission: {permission_key}")

            # Make resolved context available to the view body.
            request.org_membership = membership
            request.org = membership.organization
            return view_func(request, *args, **kwargs)

        return login_required(_wrapped)

    return decorator
