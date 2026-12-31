"""Context processors for sidebar and global template data."""

from collections import Counter

from django.db.models import Count, Q

# The four columns apps/composer creates for a new workspace. Their names are
# UI copy, so they translate; a user-created column is data and stays verbatim.
SEEDED_IDEA_COLUMNS = frozenset({"Unassigned", "To Do", "In Progress", "Done"})


def brand(request):
    """Expose the operator's brand name to every request-rendered template.

    Templates must never hard-code the name: a deployment re-brands by setting
    BRAND_NAME, and a literal would survive that change. An empty BRAND_NAME
    means "no override", so fall back to the shipped name rather than rendering
    an empty title.

    Email bodies render without a request object and therefore cannot use this;
    they receive the brand through their own context.
    """
    from apps.common.branding import resolve_brand_name

    return {"brand_name": resolve_brand_name()}


def _workspace_display_key(name):
    # HTML collapses runs of whitespace in the picker, list and home links.
    # Use the displayed form for matching only; keep the author's label intact.
    return " ".join(name.split()).casefold()


def sidebar_context(request):
    """Inject sidebar data into every template context.

    Provides:
        sidebar_workspaces: list of workspace objects the user belongs to
        sidebar_channel_groups: accounts grouped by social network
        sidebar_connectable_platforms: platforms available to connect
    """
    if (
        getattr(request, "is_platform_console", False)
        or not hasattr(request, "user")
        or not request.user.is_authenticated
    ):
        return {}

    from apps.common.extensions import get_context
    from apps.members.decorators import membership_permissions
    from apps.members.models import WorkspaceMembership
    from apps.shopify_blog.desk import show_in_navigation
    from apps.social_accounts.models import AnalyticsPlatformConfig, PlatformVisibility, SocialAccount

    permissions = membership_permissions(request)
    can_manage_channels = bool(permissions.get("manage_social_accounts"))
    analytics_enabled_platforms = AnalyticsPlatformConfig.enabled_platforms()

    # User's workspaces (non-archived)
    workspace_memberships = (
        WorkspaceMembership.objects.filter(
            user=request.user,
            workspace__is_archived=False,
        )
        .select_related("workspace__organization")
        .order_by("workspace__name", "pk")
    )
    sidebar_workspaces = [wm.workspace for wm in workspace_memberships]
    names = Counter(_workspace_display_key(ws.name) for ws in sidebar_workspaces)
    prefixes = Counter(str(ws.pk)[:8] for ws in sidebar_workspaces)
    current_hint = ""
    for ws in sidebar_workspaces:
        if names[_workspace_display_key(ws.name)] > 1:
            # The visible short ID distinguishes even two identically named organizations.
            short = str(ws.pk)[:8]
            label = short if prefixes[short] == 1 else str(ws.pk)
            hint = f"{label} · {ws.organization.name}"
            ws.picker_hint = hint
            if ws.pk == getattr(getattr(request, "workspace", None), "pk", None):
                current_hint = hint

    sidebar_channel_groups = []
    sidebar_active_channel_id = None
    sidebar_connectable_platforms = []
    workspace = getattr(request, "workspace", None)

    if workspace:
        from apps.composer.models import PlatformPost

        match = getattr(request, "resolver_match", None)
        if match and match.view_name == "social_accounts:detail":
            sidebar_active_channel_id = match.kwargs.get("account_id")

        channels = list(
            SocialAccount.objects.for_workspace(workspace.id)
            .annotate(
                queued_post_count=Count(
                    "platform_posts",
                    filter=Q(platform_posts__status=PlatformPost.Status.SCHEDULED),
                )
            )
            .order_by("account_name", "id")
        )
        sidebar_channel_groups = _group_channels(channels, sidebar_active_channel_id)

        if can_manage_channels:
            # The sidebar can submit a reconnect form even on another workspace page.
            if any(ch.platform == "discord" and ch.needs_reconnect and ch.can_reconnect for ch in channels):
                request.discord_form = True
            if any(ch.platform == "x" and ch.needs_reconnect and ch.can_reconnect for ch in channels):
                request.x_form = True
            # Suggestions are per integration, even when displayed channels
            # use the same network under different authorization modes.
            connected_platforms = {
                ch.platform for ch in channels if ch.connection_status == SocialAccount.ConnectionStatus.CONNECTED
            }
            sidebar_connectable_platforms = sorted(
                (
                    (p, label)
                    for p, label in PlatformVisibility.visible_choices(workspace.organization_id)
                    if p not in connected_platforms
                ),
                key=_connect_suggestion_rank,
            )

    # Unread inbox count for sidebar badge
    sidebar_unread_inbox_count = 0
    if workspace:
        from apps.inbox.models import InboxMessage

        sidebar_unread_inbox_count = (
            InboxMessage.objects.for_workspace(workspace.id).filter(status=InboxMessage.Status.UNREAD).count()
        )

    # Pending approval count for badge
    sidebar_pending_approvals = 0
    if workspace:
        from apps.composer.models import PlatformPost

        sidebar_pending_approvals = (
            PlatformPost.objects.filter(
                post__workspace_id=workspace.id,
                status__in=["pending_review", "pending_client"],
            )
            .values("post_id")
            .distinct()
            .count()
        )

    # Idea columns and tags for the quick-create modal in the sidebar
    sidebar_idea_columns = []
    sidebar_idea_tags = []
    if workspace:
        from apps.composer.models import IdeaGroup, Tag
        from apps.ui_zh.middleware import lookup

        groups = IdeaGroup.objects.for_workspace(workspace.id).order_by("position", "created_at")
        # Only the four seeded columns are UI copy; anything else is a column the
        # user named, so a name that happens to match a dictionary key ("Title")
        # must stay verbatim.
        sidebar_idea_columns = (
            [{"id": str(g.id), "label": lookup(g.name) if g.name in SEEDED_IDEA_COLUMNS else g.name} for g in groups]
            if groups.exists()
            else []
        )
        sidebar_idea_tags = list(Tag.objects.for_workspace(workspace.id).values_list("name", flat=True))

    # Workspace creation permission (org owners and admins only)
    can_create_workspace = False
    org_membership = getattr(request, "org_membership", None)
    if org_membership and org_membership.org_role in ("owner", "admin"):
        can_create_workspace = True

    # Trustpilot review ask removed: it pointed at an external review page.
    show_review_banner = False

    return {
        "sidebar_workspaces": sidebar_workspaces,
        "sidebar_current_hint": current_hint,
        "sidebar_can_open_prospect_desk": False,
        **get_context("nav", request),
        "sidebar_shopify_blog_desk": show_in_navigation(request, workspace),
        "can_create_workspace": can_create_workspace,
        "sidebar_channel_groups": sidebar_channel_groups,
        "sidebar_active_channel_id": sidebar_active_channel_id,
        "sidebar_can_manage_channels": can_manage_channels,
        "sidebar_can_use_inbox": bool(permissions.get("use_inbox")),
        "sidebar_can_create_posts": bool(permissions.get("create_posts")),
        "sidebar_connectable_platforms": sidebar_connectable_platforms,
        "sidebar_unread_inbox_count": sidebar_unread_inbox_count,
        "sidebar_pending_approvals": sidebar_pending_approvals,
        "sidebar_idea_columns": sidebar_idea_columns,
        "sidebar_idea_tags": sidebar_idea_tags,
        "analytics_enabled_platforms": analytics_enabled_platforms,
        # The analytics views require view_analytics; hide the link from a role
        # (built-in contributor, or a custom role) that would only get a 403.
        "sidebar_can_view_analytics": bool(permissions.get("view_analytics")),
        "show_review_banner": show_review_banner,
    }


_SIDEBAR_NETWORKS = {
    "instagram_login": ("instagram", "Instagram"),
    "linkedin_company": ("linkedin", "LinkedIn"),
    "linkedin_personal": ("linkedin", "LinkedIn"),
}


def _group_channels(channels, active_channel_id):
    """Group visually by social network without changing account/provider identifiers."""
    groups = {}
    for channel in channels:
        platform, label = _SIDEBAR_NETWORKS.get(channel.platform, (channel.platform, channel.get_platform_display()))
        group = groups.setdefault(platform, {"platform": platform, "label": label, "accounts": [], "active": False})
        group["accounts"].append(channel)
        if channel.id == active_channel_id:
            group["active"] = True
    return [groups[platform] for platform in sorted(groups)]


# Display order for the sidebar's connect shortcuts, most-asked-for first.
# The template shows only the first three, and ``Platform.choices`` is ordered
# for the publish pipeline — leaving it to decide would put Facebook, Instagram
# and Instagram (Direct) in all three slots and push TikTok/YouTube
# out of sight.
#
# Unlike the hand-maintained list this replaced, this is a *ranking*, not the
# set: a platform missing from here still appears (ranked last), so a new
# platform can never be silently hidden from the sidebar again.
_CONNECT_SUGGESTION_ORDER: tuple[str, ...] = (
    "instagram",
    "tiktok",
    "youtube",
    "facebook",
    "threads",
    "pinterest",
    "instagram_login",
    "google_business",
    "bluesky",
    "mastodon",
    "devto",
)


def _connect_suggestion_rank(choice):
    platform, _label = choice
    try:
        return (0, _CONNECT_SUGGESTION_ORDER.index(platform))
    except ValueError:
        return (1, 0)
