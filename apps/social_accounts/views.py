"""Social account connection views.

Handles OAuth flows, account listing, connect/reconnect/disconnect actions.
"""

import logging
import secrets
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

from csp.decorators import csp_update
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.decorators import ratelimit

from apps.common.encryption import decrypt_value, encrypt_value
from apps.common.validators import is_safe_url as _is_safe_url
from apps.composer.account_groups import (
    OAUTH_GROUP_SESSION_KEY,
    attach_pending_connect_group,
    store_pending_connect_group,
)
from apps.credentials.models import RETIRED_PLATFORMS, PlatformCredential, derive_is_configured
from apps.members.decorators import membership_permissions, require_permission
from providers import instagram_unified
from providers.exceptions import QuotaExceededError
from providers.youtube import YouTubePermissionError

from .error_messages import quota_connect_error
from .models import MastodonAppRegistration, PlatformVisibility, SocialAccount
from .oauth_aliases import from_url_slug, redirect_uri_from_request, to_url_slug
from .oauth_pkce import issue_pkce_verifier, pkce_kwargs
from .provider_factory import _get_provider_for_platform, apply_analytics_scope_flag
from .webhooks import (
    subscribe_account_webhooks,
    subscribe_account_webhooks_task,
    unsubscribe_account_webhooks,
)

logger = logging.getLogger(__name__)

OAUTH_STATE_MAX_AGE = 600  # 10 minutes
OAUTH_SESSION_KEY = "social_oauth"
_DIRECT_CONNECT_VIEWS = {
    PlatformCredential.Platform.BLUESKY: "social_accounts:connect_bluesky",
    PlatformCredential.Platform.MASTODON: "social_accounts:connect_mastodon",
    PlatformCredential.Platform.DEVTO: "social_accounts:connect_devto",
    PlatformCredential.Platform.WHATSAPP: "social_accounts:connect_whatsapp",
}


def _get_visible_platform_choices(organization_id=None):
    """Return PlatformCredential.Platform.choices filtered to visible platforms.

    Platforms without a PlatformVisibility row default to visible.
    """
    return PlatformVisibility.visible_choices(organization_id)


def _get_configured_platforms(org_id):
    """Return set of platform names that have credentials configured."""
    from providers import PROVIDER_REGISTRY
    from providers.types import AuthType

    configured = set(
        PlatformCredential.objects.for_org(org_id).filter(is_configured=True).values_list("platform", flat=True)
    )
    env_creds = getattr(settings, "PLATFORM_CREDENTIALS_FROM_ENV", {})
    for platform, creds in env_creds.items():
        # Same completeness rule the credential resolver applies, so the grid can
        # never offer a Connect button that resolution will reject. A truthiness
        # check here would let a half-filled pair (app id set, secret missing)
        # render as connectable, walk the user through the platform's consent
        # screen, and only fail at token exchange with a generic error.
        if derive_is_configured(platform, creds):
            configured.add(platform)

    # Session-auth platforms (e.g. Bluesky) don't need app-level credentials —
    # the user supplies their own handle + app password at connect time.
    # Instance-OAuth platforms (e.g. Mastodon) don't need them either —
    # we register a per-instance OAuth app on first connect and persist it in
    # MastodonAppRegistration.
    for platform, provider_cls in PROVIDER_REGISTRY.items():
        if provider_cls().auth_type in (AuthType.SESSION, AuthType.INSTANCE_OAUTH):
            configured.add(platform)

    from .discord import enabled
    from .wordpress import available as wp_available
    from .x_channel import available as x_available

    if not wp_available():
        configured.discard("wordpress")
    configured.discard("x")
    if x_available(org_id):
        configured.add("x")
    configured.discard("discord")
    if enabled():
        configured.add("discord")
    from .telegram import enabled as telegram_enabled

    configured.discard("telegram")
    if telegram_enabled():
        configured.add("telegram")
    return configured - RETIRED_PLATFORMS


def _build_connect_tiles(org_id):
    """Single source of truth for platform visibility, availability, and modal tiles."""
    configured = _get_configured_platforms(org_id)
    visible = _get_visible_platform_choices(org_id)
    unified = bool(instagram_unified.config_id()) and "instagram" in dict(visible)
    if unified and "instagram_login" not in configured:
        visible = [(v, lbl) for v, lbl in visible if v != "instagram_login"]
    tiles = []
    for value, label in visible:
        if value in RETIRED_PLATFORMS:
            continue
        available = value in configured
        if value == "instagram" and unified and available:
            tiles.append(
                {
                    "key": "instagram_unified",
                    "value": "instagram",
                    "label": "Instagram (Unified Login)",
                    "login_method": "unified",
                    "available": True,
                }
            )
        tiles.append({"key": value, "value": value, "label": label, "login_method": "", "available": available})
    return visible, configured, unified, tiles


def _build_redirect_uri(request, platform):
    """Build the OAuth callback URL.

    Platforms with an entry in ``PLATFORM_TO_URL_ALIAS`` (currently only
    TikTok → ``social1``) use the opaque slug in the URL path so the
    redirect URI doesn't contain the platform brand name. The signed
    OAuth state still carries the real platform identifier.
    """
    from django.urls import reverse

    url_slug = to_url_slug(platform)
    return request.build_absolute_uri(reverse("social_accounts:oauth_callback", kwargs={"platform": url_slug}))


def _sign_state(workspace_id, platform, user_id, nonce):
    """Create a signed OAuth state parameter."""
    return signing.dumps(
        {
            "workspace_id": str(workspace_id),
            "platform": platform,
            "user_id": str(user_id),
            "nonce": nonce,
        },
        salt="social-oauth-state",
    )


def _unsign_state(state_str):
    """Verify and decode the OAuth state parameter."""
    return signing.loads(
        state_str,
        salt="social-oauth-state",
        max_age=OAUTH_STATE_MAX_AGE,
    )


def _normalize_mastodon_instance_url(raw):
    """Normalize user-supplied Mastodon instance input to `scheme://host[:port]`.

    Accepts: bare hosts (`mastodon.social`), URLs with paths (`https://mastodon.social/@user`),
    fediverse handles (`@user@mastodon.social`, `user@mastodon.social`), and values with
    extra whitespace or trailing slashes. Defaults the scheme to https when missing.
    Returns an empty string when the input has no host.
    """
    value = (raw or "").strip()
    if not value:
        return ""

    # Fediverse handle form: `@user@host` or `user@host`. If there's exactly one '@'
    # and no scheme, treat it as a handle and extract the host. Two '@'s means a
    # leading '@' plus user@host.
    if "://" not in value and "@" in value:
        parts = value.lstrip("@").split("@")
        if len(parts) == 2 and parts[1]:
            value = parts[1]

    if "://" not in value:
        value = f"https://{value}"

    parts = urlsplit(value)
    if not parts.netloc:
        return ""
    scheme = parts.scheme or "https"
    return f"{scheme}://{parts.netloc}"


def _resolve_mastodon_extra_creds(session_data):
    """Resolve Mastodon instance-specific credentials from the OAuth session.

    Returns a dict suitable for `_get_provider_for_platform(**extra_creds)`
    containing `instance_url`, and `client_id`/`client_secret` when a matching
    `MastodonAppRegistration` exists. Empty dict when no instance_url is set.
    """
    extra_creds: dict = {}
    instance_url = (session_data or {}).get("instance_url", "")
    if not instance_url:
        return extra_creds

    extra_creds["instance_url"] = instance_url
    try:
        reg = MastodonAppRegistration.objects.get(instance_url=instance_url)
        extra_creds["client_id"] = reg.client_id
        extra_creds["client_secret"] = reg.client_secret
    except MastodonAppRegistration.DoesNotExist:
        pass
    return extra_creds


# ------------------------------------------------------------------
# Account List
# ------------------------------------------------------------------


def _expired_groups(accounts, source):
    # Instagram via Facebook uses Facebook Login. Direct Instagram is a
    # separate grant. Never infer a common grant owner from these groups.
    platform = PlatformCredential.Platform
    if source and source not in platform.values:
        raise Http404
    groups = {}
    for account in accounts:
        key = platform.FACEBOOK if account.platform == platform.INSTAGRAM else account.platform
        groups.setdefault(key, []).append(account)
    labels = dict(platform.choices)
    return [
        {"source": key, "label": labels.get(key, key), "accounts": rows, "shown": not source or key == source}
        for key, rows in groups.items()
    ]


@login_required
@require_permission("manage_social_accounts")
def account_list(request, workspace_id):
    """List workspace accounts, or just the authorizations that need attention."""
    from .discord import available
    from .x_channel import available as x_available

    request.x_form = (
        x_available(request.workspace.organization_id)
        and SocialAccount.objects.filter(workspace_id=workspace_id, platform="x").exists()
    )
    request.discord_form = (
        available() and SocialAccount.objects.filter(workspace_id=workspace_id, platform="discord").exists()
    )
    expired = SocialAccount.expired_connections(workspace_id)
    if request.GET.get("health") == "expired":
        source = request.GET.get("source", "")
        rows = expired.only("platform", "account_name", "account_handle", "account_platform_id").order_by(
            "platform", "account_name", "pk"
        )
        groups = _expired_groups(rows, source)
        return render(
            request,
            "social_accounts/list.html",
            {
                "workspace_id": workspace_id,
                "settings_active": "social_accounts",
                "expired_only": True,
                "expired_count": len(rows),
                "sources": groups,
                "selected_source": source,
                "visible_groups": [group for group in groups if group["shown"]],
            },
        )
    from apps.accounts.home import enrich_account_list_metrics

    ws_accounts = SocialAccount.objects.for_workspace(workspace_id)
    ws_counts = ws_accounts.aggregate(
        total=Count("pk"),
        connected=Count("pk", filter=Q(connection_status=SocialAccount.ConnectionStatus.CONNECTED)),
    )
    accounts = ws_accounts.order_by("platform", "account_name", "pk")
    groups = request.workspace_membership.account_groups.annotate(
        account_count=Count("accounts", filter=Q(accounts__workspace_id=workspace_id), distinct=True)
    )
    group = request.GET.get("group", "")
    if group:
        try:
            selected_group = get_object_or_404(groups, pk=UUID(group))
        except ValueError as exc:
            raise Http404 from exc
        accounts = accounts.filter(pk__in=selected_group.accounts.values("pk"))
    platform = request.GET.get("platform", "").strip()
    if platform in (set(PlatformCredential.Platform.values) - RETIRED_PLATFORMS):
        accounts = accounts.filter(platform=platform)
    else:
        platform = ""
    q = request.GET.get("q", "").strip()[:120]
    if q:
        # The UI prefixes handles with @; providers may store either form.
        # Do not turn an isolated @ into an empty (match-everything) filter.
        matches = Q(account_name__icontains=q) | Q(account_handle__icontains=q)
        if q.startswith("@") and len(q) > 1:
            matches |= Q(account_handle__istartswith=q[1:])
        accounts = accounts.filter(matches)
    health = request.GET.get("health", "")
    if health in SocialAccount.ConnectionStatus.values:
        accounts = accounts.filter(connection_status=health)
    accounts_list = list(accounts)
    enrich_account_list_metrics(request.workspace, accounts_list, membership_permissions(request))
    _, configured_platforms, unified_available, modal_platform_tiles = _build_connect_tiles(
        request.workspace.organization_id
    )

    return render(
        request,
        "social_accounts/list.html",
        {
            "accounts": accounts_list,
            "expired_count": expired.count(),
            "health": health,
            "groups": groups,
            "selected_group": group,
            "selected_platform": platform,
            "q": q,
            "workspace_id": workspace_id,
            "total_accounts_count": ws_counts["total"],
            "connected_accounts_count": ws_counts["connected"],
            "configured_platforms": configured_platforms,
            "platform_choices": PlatformCredential.connection_choices(),
            "modal_platform_tiles": modal_platform_tiles,
            "unified_available": unified_available,
            "settings_active": "social_accounts",
        },
    )


# ------------------------------------------------------------------
# Account Detail
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
@require_GET
def account_detail(request, workspace_id, account_id):
    """Show cached profile data and this workspace's publication history for the account."""
    from .profile import metrics_notice, profile_metrics, published_page

    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id)
    request.x_form = account.platform == "x" and account.can_reconnect
    request.discord_form = account.platform == "discord" and account.can_reconnect
    notice = metrics_notice(account, membership_permissions(request))
    return render(
        request,
        "social_accounts/account_detail.html",
        {
            "account": account,
            "metrics_notice": notice,
            "metrics": [] if notice else profile_metrics(account),
            "published": published_page(request, account),
            "workspace_id": workspace_id,
        },
    )


# ------------------------------------------------------------------
# Connect Platform (OAuth redirect)
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def connect_platform(request, workspace_id):
    """GET: show platform grid. POST: initiate OAuth flow."""
    visible_platform_choices, configured_platforms, unified_available, modal_platform_tiles = _build_connect_tiles(
        request.workspace.organization_id
    )
    visible_map = dict(visible_platform_choices)
    request.x_form = "x" in visible_map
    request.discord_form = "discord" in visible_map

    if request.method == "GET":
        return render(
            request,
            "social_accounts/connect.html",
            {
                "workspace_id": workspace_id,
                "platform_choices": visible_platform_choices,
                "unified_available": unified_available,
                "configured_platforms": configured_platforms,
                "modal_platform_tiles": modal_platform_tiles,
            },
        )

    # POST: initiate OAuth
    platform = request.POST.get("platform", "").strip()
    if platform in RETIRED_PLATFORMS:
        raise Http404
    if platform not in visible_map:
        messages.error(request, gettext("This platform is not available."))
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    if platform not in configured_platforms:
        messages.error(
            request,
            f"Platform credentials for {platform} are not configured. Please contact your administrator.",
        )
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    store_pending_connect_group(request, workspace_id, platform)
    if platform == "youtube" and request.POST.getlist("youtube_consent") != ["yes"]:
        return render(request, "social_accounts/youtube_consent.html", {"target": request.workspace.name})

    # Do not modify the credentials shared by the original Facebook / Page flows.
    unified = request.POST.get("login_method") == "unified"
    if unified and (platform != "instagram" or not unified_available):
        messages.error(request, gettext("This platform is not available."))
        return redirect("social_accounts:connect", workspace_id=workspace_id)
    return _start_oauth_or_channel(request, workspace_id, platform, unified=unified)


def _start_oauth_or_channel(request, workspace_id, platform, *, account=None, unified=False):
    """Shared special-channel and standard/unified OAuth initiation for connect and reconnect."""
    if platform == "wordpress":
        if account is not None:
            return redirect("social_accounts:wp_reconnect", workspace_id=workspace_id, account_id=account.id)
        return redirect("social_accounts:wp_connect", workspace_id=workspace_id)
    if platform == "telegram":
        from .telegram import begin as start_telegram

        return (
            start_telegram(request, workspace_id, account)
            if account is not None
            else start_telegram(request, workspace_id)
        )
    if platform == "x":
        from .x_channel import begin as start_x

        return start_x(request, workspace_id, account) if account is not None else start_x(request, workspace_id)
    if platform == "discord":
        from .discord import begin

        return begin(request, workspace_id, account) if account is not None else begin(request, workspace_id)
    if view_name := _DIRECT_CONNECT_VIEWS.get(platform):
        return redirect(view_name, workspace_id=workspace_id)

    provider = _get_provider_for_platform(platform, request.org.id)
    apply_analytics_scope_flag(provider, platform)
    nonce = secrets.token_urlsafe(32)
    state = _sign_state(workspace_id, platform, request.user.id, nonce)
    # PKCE verifier (e.g. TikTok); round-trips via the session alongside the nonce.
    code_verifier = issue_pkce_verifier(provider)
    request.session[OAUTH_SESSION_KEY] = {
        "nonce": nonce,
        "workspace_id": str(workspace_id),
        "platform": platform,
        "code_verifier": code_verifier,
    }
    if platform == "youtube":
        if account is not None:
            request.session[OAUTH_SESSION_KEY]["youtube_target"] = account.account_platform_id
        request.session[OAUTH_SESSION_KEY]["youtube_scopes"] = sorted(provider.required_scopes)
    redirect_uri = _build_redirect_uri(request, platform)
    if unified or (account is not None and platform == "instagram" and account.instagram_business_id):
        config = instagram_unified.config_id()
        if not config:
            messages.error(request, gettext("This platform is not available."))
            return redirect("social_accounts:connect", workspace_id=workspace_id)
        request.session.pop("oauth_page_select", None)
        request.session[OAUTH_SESSION_KEY]["instagram_config"] = config
        if account is not None:
            request.session[OAUTH_SESSION_KEY]["instagram_target"] = account.account_platform_id
        return redirect(instagram_unified.login_url(provider.credentials["client_id"], redirect_uri, state))
    return redirect(provider.get_auth_url(redirect_uri, state, **pkce_kwargs(code_verifier)))


# ------------------------------------------------------------------
# OAuth Callback
# ------------------------------------------------------------------


@login_required
@ratelimit(key="user", rate="20/m", block=True)
@require_GET
def oauth_callback(request, platform):
    """Handle OAuth callback from the platform.

    ``platform`` arrives as the URL slug, which may be an alias (e.g.
    ``social1`` for TikTok). Normalise it before any platform-keyed lookup
    or comparison against the signed state.
    """
    platform = from_url_slug(platform)
    if platform in ("wordpress", "telegram") or platform in RETIRED_PLATFORMS:
        raise Http404
    error = request.GET.get("error")
    if error:
        error_desc = (
            "YouTube connection was not authorized."
            if platform == "youtube"
            else request.GET.get("error_description", error)
        )
        messages.error(request, f"OAuth error: {error_desc}")
        session_data = request.session.pop(OAUTH_SESSION_KEY, {})
        request.session.pop(OAUTH_GROUP_SESSION_KEY, None)
        workspace_id = session_data.get("workspace_id")
        if workspace_id:
            return redirect("calendar:calendar", workspace_id=workspace_id)
        return redirect("dashboard")

    code = request.GET.get("code")
    state_str = request.GET.get("state")

    if not code or not state_str:
        messages.error(request, gettext("Missing authorization code or state parameter."))
        return redirect("dashboard")

    # Validate state
    try:
        state_data = _unsign_state(state_str)
    except signing.BadSignature:
        messages.error(request, gettext("Invalid or expired OAuth state. Please try again."))
        return redirect("dashboard")

    # Validate nonce from session
    session_data = request.session.pop(OAUTH_SESSION_KEY, {})
    if not session_data or session_data.get("nonce") != state_data.get("nonce"):
        messages.error(request, gettext("OAuth session mismatch. Please try again."))
        return redirect("dashboard")

    # Validate platform matches
    if state_data.get("platform") != platform:
        messages.error(request, gettext("Platform mismatch in OAuth callback."))
        return redirect("dashboard")

    # Validate user
    if str(request.user.id) != state_data.get("user_id"):
        raise PermissionDenied("OAuth state does not match current user.")

    workspace_id = state_data["workspace_id"]

    membership = _require_channel_manager(request.user, workspace_id)

    try:
        # For Mastodon, we need instance-specific credentials from session + registration
        extra_creds: dict = {}
        if platform == PlatformCredential.Platform.MASTODON:
            extra_creds = _resolve_mastodon_extra_creds(session_data)

        unified = session_data.get("instagram_config")
        if unified and (
            platform != "instagram"
            or unified != instagram_unified.config_id()
            or session_data.get("workspace_id") != workspace_id
        ):
            raise PermissionDenied("Instagram connection changed. Please start again.")
        if platform == "tiktok":
            # A global callback's default organization is not the signed grant workspace.
            from apps.workspaces.models import Workspace

            owner_id = Workspace.objects.values_list("organization_id", flat=True).get(pk=workspace_id)
            if not request.user.org_memberships.filter(organization_id=owner_id).exists():
                raise PermissionDenied
        else:
            owner_id = request.org.id
        provider = _get_provider_for_platform(platform, owner_id, **extra_creds)
        if platform == "youtube":
            apply_analytics_scope_flag(provider, platform)
            if session_data.get("youtube_scopes") != sorted(provider.required_scopes):
                raise YouTubePermissionError(
                    "YouTube permissions changed. Start the connection again.", platform=platform, retryable=False
                )
        redirect_uri = redirect_uri_from_request(request)
        tokens = provider.exchange_code(code, redirect_uri, **pkce_kwargs(session_data.get("code_verifier")))
        if platform == "tiktok":
            from apps.tiktok_inbox.consent import fence_exchange

            inbox_checkpoint = fence_exchange(workspace_id, owner_id, provider.credentials.get("client_key"), tokens)

        # Facebook/Instagram: connect Pages, not personal profiles
        if platform in (
            PlatformCredential.Platform.FACEBOOK,
            PlatformCredential.Platform.INSTAGRAM,
        ) and hasattr(provider, "get_user_pages"):
            if unified:
                # A system-user grant must not be exchanged for a Facebook user token.
                business, pages = instagram_unified.assigned_accounts(provider, tokens.access_token)
                if target := session_data.get("instagram_target"):
                    pages = [p for p in pages if p["id"] == target]
                if not pages:
                    messages.warning(
                        request,
                        gettext(
                            "No matching Instagram professional account was shared. Check the business portfolio and try again."
                        ),
                    )
                    return redirect("social_accounts:connect", workspace_id=workspace_id)
                promoted = False
            else:
                tokens, promoted = promote_meta_user_token(provider, platform, tokens)
                pages = provider.get_user_pages(tokens.access_token)
            if pages:
                # Filtered by workspace only: that set is bounded by what this
                # workspace has connected, while the page list is bounded only
                # by how many Pages the login administers — passing every page
                # id back as an IN clause scales with the wrong number.
                existing_ids = set(
                    SocialAccount.objects.filter(
                        workspace_id=workspace_id,
                        platform=platform,
                    ).values_list("account_platform_id", flat=True)
                )
                for page in pages:
                    page["already_connected"] = page["id"] in existing_ids
                # Store in session for account selection
                request.session["oauth_page_select"] = {
                    "workspace_id": workspace_id,
                    "platform": platform,
                    "user_tokens": {
                        "access_token": tokens.access_token,
                        "refresh_token": tokens.refresh_token,
                        # None once promoted: a Page token derived from a
                        # long-lived user token does not expire. On the fallback
                        # path it is the short-lived expiry, which the account
                        # must carry to be seen as expiring at all.
                        "expires_in": None if promoted else tokens.expires_in,
                        "user_expires_at": (
                            (timezone.now() + timedelta(seconds=tokens.expires_in)).isoformat()
                            if tokens.expires_in
                            else None
                        ),
                    },
                    "pages": pages,
                }
                if unified:
                    selection = request.session["oauth_page_select"]
                    selection.update(
                        {
                            "instagram_business_id": business,
                            "grant_nonce": secrets.token_urlsafe(32),
                            "user_id": str(request.user.pk),
                            "config": unified,
                            "valid_until": timezone.now().timestamp() + OAUTH_STATE_MAX_AGE,
                        }
                    )
                    selection["user_tokens"] = {
                        "sealed": encrypt_value(tokens.access_token),
                        "expires_at": timezone.now().timestamp() + int(tokens.expires_in)
                        if tokens.expires_in
                        else None,
                    }
                return redirect("social_accounts:select_account")
            else:
                if platform == PlatformCredential.Platform.INSTAGRAM:
                    warning = (
                        "No Instagram Business accounts were found for your account. "
                        "Only Instagram Business or Creator accounts linked to a Facebook Page "
                        "can be connected through this Instagram option. If you expected to "
                        "see an account, make sure it is linked to a Page you manage, then reconnect."
                    )
                else:
                    warning = (
                        "No Facebook Pages were found for your account. "
                        "Only Pages can be connected — personal profiles are not "
                        "supported by the Facebook API. "
                        "If you expected to see a Page, make sure you have admin "
                        "access and try removing the app in Facebook Settings \u2192 "
                        "Business Integrations, then reconnect."
                    )
                messages.warning(request, warning)
                return redirect("social_accounts:list", workspace_id=workspace_id)

        # Standard single-account flow (non-Facebook/Instagram platforms)
        target = session_data.get("youtube_target") if platform == "youtube" else None
        if target is not None:
            if (
                not target
                or not SocialAccount.objects.filter(
                    workspace_id=workspace_id, platform="youtube", account_platform_id=target
                ).exists()
            ):
                raise YouTubePermissionError(
                    "Check the selected YouTube channel and grant the requested permissions.", platform=platform
                )
            # Write requests use the token's implicit channel, not an arbitrary member of mine=true.
            profile = provider.get_profile(tokens.access_token)
            if profile.platform_id != target:
                raise YouTubePermissionError(
                    "Check the selected YouTube channel and grant the requested permissions.", platform=platform
                )
        else:
            profile = provider.get_profile(tokens.access_token)
        account = _create_or_update_account(
            **(
                {"tiktok_consent": (provider.credentials.get("client_key"), tokens, inbox_checkpoint)}
                if platform == "tiktok"
                else {}
            ),
            workspace_id=workspace_id,
            platform=platform,
            profile=profile,
            authorizing_user=request.user,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_in=tokens.expires_in,
            instance_url=extra_creds.get("instance_url", ""),
        )
        attach_pending_connect_group(request, workspace_id, account, membership=membership)
        messages.success(request, f"Connected {profile.name} successfully.")

    except (signing.BadSignature, PermissionDenied):
        raise
    except YouTubePermissionError as exc:
        messages.error(request, str(exc))
    except QuotaExceededError as exc:
        # Before the blanket clause below, whose "Please try again" is the one
        # piece of advice that cannot work here: the grant is fine, the
        # platform's daily budget is spent, and every retry until the window
        # rolls over fails identically. This is what a user connecting a
        # YouTube channel at 03:00 UTC was being told to keep doing.
        logger.warning("OAuth callback hit a spent %s quota: %s", platform, exc)
        messages.error(request, quota_connect_error(exc))
    except Exception:
        logger.exception("OAuth callback failed for %s", platform)
        messages.error(
            request,
            gettext("Failed to connect account. Please try again."),
        )

    return redirect("calendar:calendar", workspace_id=workspace_id)


# ------------------------------------------------------------------
# Account Selection (Facebook multi-page)
# ------------------------------------------------------------------


def _require_channel_manager(user, workspace_id):
    """Recheck the grant workspace, not the user's last active workspace."""
    from apps.members.models import WorkspaceMembership

    membership = (
        WorkspaceMembership.objects.filter(user=user, workspace_id=workspace_id, workspace__is_archived=False)
        .select_related("custom_role")
        .first()
    )
    if not membership:
        raise PermissionDenied("You no longer have access to this workspace.")
    if not membership.effective_permissions.get("manage_social_accounts"):
        raise PermissionDenied("You no longer have permission to manage social accounts.")
    return membership


@login_required
def select_account(request):
    """Show page/account selection after multi-page OAuth."""
    page_data = request.session.get("oauth_page_select")
    if not page_data:
        messages.error(request, gettext("No accounts to select. Please start over."))
        return redirect("dashboard")

    if page_data["platform"] in ("x", "discord", "wordpress", "telegram") or page_data["platform"] in RETIRED_PLATFORMS:
        raise Http404
    workspace_id = page_data["workspace_id"]
    membership = _require_channel_manager(request.user, workspace_id)
    business_id = page_data.get("instagram_business_id")
    grant_nonce = page_data.get("grant_nonce", "")
    # A second tab can replace the picker, even for the same IG ID in another workspace.
    if (
        request.method == "POST"
        and (business_id or grant_nonce or "grant_nonce" in request.POST)
        and (not grant_nonce or request.POST.getlist("grant_nonce") != [grant_nonce])
    ):
        raise PermissionDenied("Account selection changed. Use the latest authorization.")
    if business_id and (
        page_data["platform"] != "instagram"
        or page_data.get("user_id") != str(request.user.pk)
        or page_data.get("config") != instagram_unified.config_id()
        or page_data["valid_until"] <= timezone.now().timestamp()
    ):
        request.session.pop("oauth_page_select", None)
        messages.error(request, gettext("Invalid or expired OAuth state. Please try again."))
        return redirect("social_accounts:connect", workspace_id=workspace_id)

    def _render_picker():
        # Resolve publishability here rather than in the template: Django
        # resolves a missing key to string_if_invalid, so `can_publish is False`
        # in markup is a different predicate from the Python one and would drift
        # from it. The template gets a plain bool it can trust.
        rows = [{**page, "can_publish": page_is_publishable(page)} for page in page_data["pages"]]
        return render(
            request,
            "social_accounts/account_select.html",
            {
                "pages": rows,
                "platform": page_data["platform"],
                "workspace_id": workspace_id,
                "grant_nonce": grant_nonce,
            },
        )

    if request.method == "GET":
        return _render_picker()

    # POST: create accounts for selected pages
    selected_ids = request.POST.getlist("selected_pages")
    if not selected_ids:
        messages.error(request, gettext("Please select at least one account."))
        return _render_picker()

    from providers.types import AccountProfile

    platform = page_data["platform"]
    user_tokens = page_data["user_tokens"]
    if business_id:
        expires = user_tokens.get("expires_at")
        left = int(expires - timezone.now().timestamp()) if expires is not None else None
        if left is not None and left <= 0:
            request.session.pop("oauth_page_select", None)
            messages.error(request, gettext("Invalid or expired OAuth state. Please try again."))
            return redirect("social_accounts:connect", workspace_id=workspace_id)
        if not set(selected_ids).issubset({p["id"] for p in page_data["pages"]}):
            raise PermissionDenied("Account not included in this grant")
        user_tokens = {"access_token": decrypt_value(user_tokens["sealed"]), "expires_in": left}
    connected = []

    for page in page_data["pages"]:
        if page["id"] in selected_ids:
            if not page_is_publishable(page):
                # Meta reported the Page's task list and it lacks CREATE_CONTENT.
                # The template already disables these rows; this guard is what
                # stops a hand-built POST from connecting an account that would
                # fail every publish.
                messages.error(
                    request,
                    f"Could not connect {page['name']}: your Facebook access cannot create content for this Page.",
                )
                continue
            access_token = resolve_page_account_token(page, platform, user_tokens.get("access_token", ""))
            if not access_token:
                messages.error(
                    request,
                    f"Could not connect {page['name']}: the platform did not provide an account token.",
                )
                continue

            profile = AccountProfile(
                platform_id=page["id"],
                name=page["name"],
                handle=page.get("handle"),
                avatar_url=page.get("picture", ""),
                follower_count=page.get("followers_count", 0),
            )
            account = _create_or_update_account(
                workspace_id=workspace_id,
                platform=platform,
                profile=profile,
                access_token=access_token,
                refresh_token=user_tokens.get("refresh_token"),
                expires_in=user_tokens.get("expires_in"),
                instagram_business_id=business_id,
                facebook_user_access_token=user_tokens.get("access_token", "")
                if platform == "instagram" and not business_id
                else None,
                facebook_user_token_expires_at=user_tokens.get("user_expires_at"),
                # Instagram-via-Facebook receives its webhooks through the
                # linked Page, so remember which Page to subscribe.
                webhook_target_id=page.get("page_id", ""),
                messaging_access=False
                if platform == "instagram" and not business_id and not page.get("access_token")
                else page.get("can_message"),
            )
            attach_pending_connect_group(request, workspace_id, account, membership=membership, consume=False)
            connected.append(page["name"])

    request.session.pop("oauth_page_select", None)
    request.session.pop(OAUTH_GROUP_SESSION_KEY, None)

    if connected:
        names = ", ".join(connected)
        messages.success(request, f"Connected: {names}")

    return redirect("calendar:calendar", workspace_id=workspace_id)


# ------------------------------------------------------------------
# Bluesky Connect (session-based, no OAuth)
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
def connect_bluesky(request, workspace_id):
    """Connect a Bluesky account via handle + app password."""
    if request.method == "GET":
        return render(
            request,
            "social_accounts/bluesky_connect.html",
            {"workspace_id": workspace_id},
        )

    handle = request.POST.get("handle", "").strip().lstrip("@")
    app_password = request.POST.get("app_password", "").strip()

    if not handle or not app_password:
        messages.error(request, gettext("Handle and app password are required."))
        return render(
            request,
            "social_accounts/bluesky_connect.html",
            {"workspace_id": workspace_id},
        )

    try:
        provider = _get_provider_for_platform(PlatformCredential.Platform.BLUESKY, request.org.id)
        tokens = provider.create_session(handle, app_password)
        profile = provider.get_profile(tokens.access_token)

        account = _create_or_update_account(
            workspace_id=workspace_id,
            platform=PlatformCredential.Platform.BLUESKY,
            profile=profile,
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            expires_in=tokens.expires_in,
            instance_url=provider.pds_url,
        )
        attach_pending_connect_group(request, workspace_id, account)
        messages.success(request, f"Connected {profile.name} on Bluesky.")

    except Exception:
        logger.exception("Bluesky connection failed")
        messages.error(
            request,
            gettext("Failed to connect Bluesky account. Check your handle and app password."),
        )
        return render(
            request,
            "social_accounts/bluesky_connect.html",
            {"workspace_id": workspace_id},
        )

    return redirect("calendar:calendar", workspace_id=workspace_id)


# ------------------------------------------------------------------
# DEV.to Connect (API-key based, no OAuth)
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
def connect_devto(request, workspace_id):
    """Connect a DEV.to account via a personal API key."""
    if request.method == "GET":
        return render(
            request,
            "social_accounts/devto_connect.html",
            {"workspace_id": workspace_id},
        )

    api_key = request.POST.get("api_key", "").strip()
    if not api_key:
        messages.error(request, gettext("A DEV.to API key is required."))
        return render(
            request,
            "social_accounts/devto_connect.html",
            {"workspace_id": workspace_id},
        )

    try:
        provider = _get_provider_for_platform(PlatformCredential.Platform.DEVTO, request.org.id)
        profile = provider.get_profile(api_key)
        account = _create_or_update_account(
            workspace_id=workspace_id,
            platform=PlatformCredential.Platform.DEVTO,
            profile=profile,
            access_token=api_key,
        )
        attach_pending_connect_group(request, workspace_id, account)
        messages.success(request, f"Connected {profile.name} on DEV.to.")
    except Exception:
        logger.exception("DEV.to connection failed")
        messages.error(request, gettext("Failed to connect DEV.to account. Check your API key."))
        return render(request, "social_accounts/devto_connect.html", {"workspace_id": workspace_id})

    return redirect("calendar:calendar", workspace_id=workspace_id)


# ------------------------------------------------------------------
# WhatsApp Connect (Cloud API phone number, org-level system-user token)
# ------------------------------------------------------------------


@csp_update(FORM_ACTION="'self' https:")
@login_required
@require_permission("manage_social_accounts")
def connect_whatsapp(request, workspace_id):
    """Attach a WhatsApp Business phone number to the workspace.

    The system-user access token is org-level (PlatformCredential). The user
    supplies only the Phone Number ID; it is verified against Graph before saving.
    """
    if request.method == "GET":
        return render(request, "social_accounts/whatsapp_connect.html", {"workspace_id": workspace_id})

    phone_number_id = request.POST.get("phone_number_id", "").strip()
    if not phone_number_id or not phone_number_id.isdigit():
        messages.error(request, gettext("Enter the numeric Phone Number ID from Meta Business Manager."))
        return render(request, "social_accounts/whatsapp_connect.html", {"workspace_id": workspace_id})

    try:
        provider = _get_provider_for_platform(PlatformCredential.Platform.WHATSAPP, request.org.id)
        from apps.credentials.models import resolve_platform_credentials

        token = resolve_platform_credentials(PlatformCredential.Platform.WHATSAPP, request.org.id).get(
            "access_token", ""
        )
        if not token:
            raise ValueError("WhatsApp access_token is not configured")
        profile = provider.get_profile(token, phone_number_id=phone_number_id)
        account = _create_or_update_account(
            workspace_id=workspace_id,
            platform=PlatformCredential.Platform.WHATSAPP,
            profile=profile,
            access_token=token,
        )
        attach_pending_connect_group(request, workspace_id, account)
        messages.success(request, f"Connected {profile.name} on WhatsApp.")
    except Exception:
        logger.exception("WhatsApp connection failed")
        messages.error(
            request,
            gettext(
                "Failed to verify this WhatsApp number. Check the Phone Number ID and that the system-user token can access it."
            ),
        )
        return render(request, "social_accounts/whatsapp_connect.html", {"workspace_id": workspace_id})

    return redirect("calendar:calendar", workspace_id=workspace_id)


# ------------------------------------------------------------------
# Mastodon Connect (instance-based OAuth)
# ------------------------------------------------------------------


@csp_update(FORM_ACTION="'self' https:")
@login_required
@require_permission("manage_social_accounts")
def connect_mastodon(request, workspace_id):
    """Connect a Mastodon account via instance URL + OAuth."""
    if request.method == "GET":
        return render(
            request,
            "social_accounts/mastodon_connect.html",
            {"workspace_id": workspace_id},
        )

    instance_url = _normalize_mastodon_instance_url(request.POST.get("instance_url", ""))
    if not instance_url:
        messages.error(request, gettext("Instance URL is required."))
        return render(
            request,
            "social_accounts/mastodon_connect.html",
            {"workspace_id": workspace_id},
        )

    # Validate against SSRF - reject private/reserved IP ranges
    if not _is_safe_url(instance_url):
        messages.error(request, gettext("Invalid instance URL. Private or reserved addresses are not allowed."))
        return render(
            request,
            "social_accounts/mastodon_connect.html",
            {"workspace_id": workspace_id},
        )

    # Check for existing app registration or create one
    try:
        registration = MastodonAppRegistration.objects.get(instance_url=instance_url)
        client_id = registration.client_id
        client_secret = registration.client_secret
    except MastodonAppRegistration.DoesNotExist:
        # Register app on this instance
        try:
            provider = _get_provider_for_platform(
                PlatformCredential.Platform.MASTODON,
                request.org.id,
                instance_url=instance_url,
            )
            redirect_uri = _build_redirect_uri(request, PlatformCredential.Platform.MASTODON)
            app_data = provider.register_app(instance_url, redirect_uri)
            registration = MastodonAppRegistration.objects.create(
                instance_url=instance_url,
                client_id=app_data["client_id"],
                client_secret=app_data["client_secret"],
            )
            client_id = app_data["client_id"]
            client_secret = app_data["client_secret"]
        except Exception:
            logger.exception("Mastodon app registration failed for %s", instance_url)
            messages.error(
                request,
                f"Failed to register with {instance_url}. Check the URL.",
            )
            return render(
                request,
                "social_accounts/mastodon_connect.html",
                {"workspace_id": workspace_id},
            )

    # Initiate OAuth
    provider = _get_provider_for_platform(
        PlatformCredential.Platform.MASTODON,
        request.org.id,
        instance_url=instance_url,
        client_id=client_id,
        client_secret=client_secret,
    )

    nonce = secrets.token_urlsafe(32)
    state = _sign_state(
        workspace_id,
        PlatformCredential.Platform.MASTODON,
        request.user.id,
        nonce,
    )

    request.session[OAUTH_SESSION_KEY] = {
        "nonce": nonce,
        "workspace_id": str(workspace_id),
        "platform": PlatformCredential.Platform.MASTODON,
        "instance_url": instance_url,
    }

    redirect_uri = _build_redirect_uri(request, PlatformCredential.Platform.MASTODON)
    auth_url = provider.get_auth_url(redirect_uri, state)
    return redirect(auth_url)


# ------------------------------------------------------------------
# Reconnect
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
@require_POST
def reconnect(request, workspace_id, account_id):
    """Re-initiate OAuth for an existing account."""
    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id)
    if not account.can_reconnect:
        raise Http404
    platform = account.platform
    if platform == "youtube" and request.POST.getlist("youtube_consent") != ["yes"]:
        return render(
            request,
            "social_accounts/youtube_consent.html",
            {"target": request.workspace.name, "channel": account.account_name},
        )
    return _start_oauth_or_channel(request, workspace_id, platform, account=account)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def retry_webhooks(request, workspace_id, account_id):
    """Re-run a failed webhook subscription without a new OAuth grant.

    A subscription can fail for reasons that have nothing to do with the token —
    a transient Graph error, or a bug in what we asked for — and sending the
    user through the full OAuth dance to retry one API call is theatre. Runs
    inline rather than through ``subscribe_account_webhooks_task``: that task
    exists so connecting *several* Pages at once doesn't stack a round trip per
    Page inside the redirect the user is waiting on, which a single deliberate
    retry doesn't. Rate limited because each press is a live round trip to the
    platform on a request thread.
    """
    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id)
    if account.platform in ("x", "discord", "wordpress", "telegram") or not account.can_reconnect:
        raise Http404

    # A dead connection cannot carry a subscription: the call would spend a
    # round trip to be rejected, then overwrite the warning with one about
    # real-time delivery when the real problem is the connection itself. Gated
    # on the same ``needs_reconnect`` the card uses to hide the retry button, so
    # this can only be reached by a stale card or a direct POST — and answers
    # both with the reconnect state rather than an unchanged card.
    if account.needs_reconnect:
        if request.headers.get("HX-Request"):
            return _render_account_card(request, account, workspace_id)
        messages.error(request, f"Reconnect {account.display_label} first — its connection isn't healthy.")
        return redirect("social_accounts:list", workspace_id=workspace_id)

    # An explicit press is a fresh mandate: clear the automatic retry budget so
    # a user can always get one more attempt out of a capped-out account.
    SocialAccount.objects.filter(pk=account.pk).update(webhook_retry_count=0)
    account.webhook_retry_count = 0

    subscribed = subscribe_account_webhooks(account)
    account.refresh_from_db()

    if request.headers.get("HX-Request"):
        return _render_account_card(request, account, workspace_id)

    if subscribed:
        messages.success(request, f"Real-time updates are back on for {account.display_label}.")
    else:
        messages.error(request, account.webhook_error or "Couldn't set up real-time updates. Please try again.")
    return redirect("social_accounts:list", workspace_id=workspace_id)


def _render_account_card(request, account, workspace_id):
    """Render one account card for an htmx ``outerHTML`` swap of ``#account-<id>``."""
    return render(
        request,
        "social_accounts/partials/_account_card.html",
        {"account": account, "workspace_id": workspace_id},
    )


# ------------------------------------------------------------------
# Disconnect
# ------------------------------------------------------------------


@login_required
@require_permission("manage_social_accounts")
@require_POST
def disconnect(request, workspace_id, account_id):
    """Disconnect a social account."""
    account = get_object_or_404(SocialAccount.objects.for_workspace(workspace_id), id=account_id)
    if account.platform == "wordpress":
        from .wordpress import disconnect as wp_disconnect

        return wp_disconnect(request, account)
    if account.platform == "telegram":
        from .telegram import disconnect_channel as disconnect_telegram

        return disconnect_telegram(request, account, _disconnect_account)
    if account.platform == "x":
        from .x_channel import disconnect_x

        return disconnect_x(request, account)
    if account.platform == "discord":
        from .discord import disconnect_channel

        return disconnect_channel(request, account)
    return _disconnect_account(request, account, workspace_id)


def _disconnect_account(request, account, workspace_id):
    if account.platform in ("discord", "x", "wordpress"):
        account.connection_status = "disconnected"
        account.last_error = ""
        account.save(update_fields=["connection_status", "last_error", "updated_at"])
        response = redirect("social_accounts:list", workspace_id=workspace_id)
        if request.headers.get("HX-Request"):
            from django.http import HttpResponse

            return HttpResponse(status=204, headers={"HX-Redirect": response.url})
        return response
    if account.platform == "youtube":
        from .youtube_compliance import purge_connection

        name = account.account_name or account.account_handle
        purge_connection(account)
        messages.success(request, f"Disconnected {name}. YouTube data was deleted immediately.")
        if request.headers.get("HX-Request"):
            return render(request, "social_accounts/partials/_empty.html")
        return redirect("social_accounts:list", workspace_id=workspace_id)

    # Stop the platform pushing us this account's activity before we drop the
    # token that would let us unsubscribe.
    if account.oauth_access_token:
        unsubscribe_account_webhooks(account)

    # Try to revoke token. The account's own credentials, not just the org's:
    # a Mastodon grant lives on the account's instance, under that instance's
    # app registration, and revoking without them calls an empty base URL.
    try:
        from apps.publisher.engine import _resolve_publish_credentials
        from providers import get_provider

        credentials = _resolve_publish_credentials(account)
        provider = get_provider(account.platform, credentials)
        token = account.revocation_token
        inbox_key = None
        if account.platform == "tiktok" and token and credentials.get("client_key"):
            from apps.tiktok_inbox.consent import credential_key

            inbox_key = credential_key(account.workspace.organization_id, credentials["client_key"], token)
        if token and not inbox_key:
            provider.revoke_token(token)
    except Exception:
        logger.warning(
            "Failed to revoke token for %s, proceeding with disconnect",
            account,
        )
    else:
        if inbox_key:
            from django.db import DatabaseError
            from django.http import HttpResponse

            from apps.tiktok_inbox.consent import disconnect_upload
            from apps.tiktok_inbox.models import UploadGrant

            # The same app can reissue the same bearer to a new connection.
            binding = UploadGrant.objects.filter(account_id=account.pk, credential=inbox_key)
            try:
                generation = binding.values_list("generation", flat=True).first()
                if not disconnect_upload(inbox_key, account, provider, token, generation=generation):
                    return HttpResponse(status=409)
            except DatabaseError:
                # Do not delete the only local recovery path or repeat the POST.
                logger.warning("TikTok inbox revocation persistence failed")
                return HttpResponse(status=503)

            # Never cascade-delete a replacement connection that arrived while
            # the remote request was in flight. The old key was handled above.
            with transaction.atomic():
                current = (
                    SocialAccount.objects.select_for_update().filter(pk=account.pk, workspace_id=workspace_id).first()
                )
                if not current or current.revocation_token != token:
                    return HttpResponse(status=409)
                # Re-read under the account lock shared with the callback. Our
                # own invalidation clears the key, so it cannot match here.
                if binding.select_for_update().exclude(generation=generation).exists():
                    return HttpResponse(status=409)
                return _finish_disconnect(request, current, workspace_id)

    return _finish_disconnect(request, account, workspace_id)


def _finish_disconnect(request, account, workspace_id):
    # Delete posts that ONLY target this account (will be fully orphaned).
    # Multi-platform posts keep their other PlatformPost targets via cascade.
    from apps.composer.models import PlatformPost, Post

    orphan_post_ids = list(
        PlatformPost.objects.filter(social_account=account)
        .values("post_id")
        .annotate(total_platforms=Count("post__platform_posts"))
        .filter(total_platforms=1)
        .values_list("post_id", flat=True)
    )
    if orphan_post_ids:
        Post.objects.filter(id__in=orphan_post_ids).delete()

    account_name = account.account_name or account.account_handle
    account.delete()

    messages.success(request, f"Disconnected {account_name}.")

    # HTMX partial response
    if request.headers.get("HX-Request"):
        return render(request, "social_accounts/partials/_empty.html")

    return redirect("social_accounts:list", workspace_id=workspace_id)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def promote_meta_user_token(provider, platform, tokens) -> tuple[object, bool]:
    """Trade a Meta authorization-code token for a long-lived one, if we can.

    Returns ``(tokens, promoted)``. ``promoted`` is what callers must key the
    stored expiry off: a Page token derived from a *long-lived* user token does
    not expire and should be stored with no expiry at all, while one derived
    from the short-lived token we fell back to expires within the hour and has
    to carry that expiry or the health and publish checks will never look at it.

    Meta's code exchange returns a *short-lived* user token, and every Page
    token derived from it inherits that lifetime — which is how an agency
    onboarding fifty Pages ends up with fifty credentials that expire before
    the first scheduled post runs. Exchanging first yields durable Page tokens.

    Best-effort on purpose. The exchange can fail for reasons that say nothing
    about whether the grant is usable (a transient Graph 5xx, an app secret the
    deployment has rotated), and the callback's error handling turns any raise
    into "Failed to connect account". A short-lived token still connects and
    still publishes today, so a failure here degrades the connection's lifetime
    rather than blocking it.
    """
    if platform not in (
        PlatformCredential.Platform.FACEBOOK,
        PlatformCredential.Platform.INSTAGRAM,
    ):
        return tokens, False
    try:
        return provider.refresh_token(tokens.access_token), True
    except Exception:
        # Deliberately broad. SocialProvider._request only converts HTTP status
        # codes into ProviderError — httpx transport failures (connect, read
        # timeout) propagate unwrapped, and a timeout is the likeliest
        # transient of all. Catching only ProviderError would let exactly the
        # case this fallback exists for reach the callback's error handler and
        # fail a connect that the short-lived token would have completed.
        logger.warning(
            "Could not exchange the %s user token for a long-lived one; continuing with the short-lived token.",
            platform,
            exc_info=True,
        )
        return tokens, False


def page_is_publishable(page: dict) -> bool:
    """Whether a Page dict from ``get_user_pages`` may be connected.

    The providers compute ``can_publish`` from Meta's per-Page task list; this
    is the single reading of that flag every caller must share. Absent means a
    provider that does not report publishability at all (LinkedIn Company), not
    "no".

    Kept beside ``resolve_page_account_token`` for the same reason that one
    exists: the interactive picker and the connection-link flow had each written
    their own copy of a page-eligibility rule once already, and diverged.
    """
    return page.get("can_publish", True) is not False


def resolve_page_account_token(page: dict, platform: str, user_access_token: str) -> str:
    """Pick the token a Page-backed account must be driven by.

    A Facebook Page needs its *own* Page token: a user token publishes under
    the wrong identity, and — because the only revoke endpoint that accepts it
    revokes the app for the whole person — makes a per-account disconnect able
    to sever every other connection they have.

    Legacy Instagram publishing/comments can fall back to the user token when
    Meta omits the Page token. Such a connection must keep DMs disabled.

    Returns "" when no usable token exists, which callers must treat as "cannot
    connect this account" rather than substituting one.
    """
    token = page.get("access_token")
    if not token and platform == PlatformCredential.Platform.INSTAGRAM:
        token = user_access_token
    return token or ""


@transaction.atomic
def _create_or_update_account(
    *,
    workspace_id,
    platform,
    profile,
    access_token,
    refresh_token=None,
    expires_in=None,
    instance_url="",
    webhook_target_id="",
    facebook_user_access_token=None,
    instagram_business_id=None,
    facebook_user_token_expires_at=None,
    messaging_access=None,
    authorizing_user=None,
    tiktok_consent=None,
):
    """Create or update a SocialAccount from OAuth results."""
    if platform in RETIRED_PLATFORMS:
        raise Http404
    token_expires_at = None
    if expires_in:
        token_expires_at = timezone.now() + timedelta(seconds=expires_in)

    analytics_defaults = {}
    if platform == "youtube":
        from apps.organizations.models import Organization

        if not profile.platform_id or not profile.platform_id.strip():
            raise YouTubePermissionError("Select one YouTube channel and try again.", platform=platform)

        org = Organization.objects.select_for_update().get(workspaces__pk=workspace_id)
        if org.is_deletion_pending:
            raise PermissionDenied("Cancel organization deletion before reconnecting YouTube.")
        analytics_defaults = {
            "youtube_authorization_checked_at": timezone.now(),
            "youtube_profile_refreshed_at": timezone.now(),
        }
        if authorizing_user is not None:
            analytics_defaults["youtube_authorized_by"] = authorizing_user
    if platform == "instagram" and instagram_business_id:
        analytics_defaults = {
            "oauth_facebook_user_access_token": "",
            "facebook_user_token_expires_at": None,
            "analytics_status": SocialAccount.AnalyticsStatus.CHECKING,
            "instagram_dm_poll_state": {},
            "missing_scopes": [],
        }
    if platform == "instagram" and facebook_user_access_token is not None:
        from django.utils.dateparse import parse_datetime

        if isinstance(facebook_user_token_expires_at, str):
            facebook_user_token_expires_at = parse_datetime(facebook_user_token_expires_at)
        analytics_defaults = {
            "oauth_facebook_user_access_token": facebook_user_access_token,
            "facebook_user_token_expires_at": facebook_user_token_expires_at,
            "analytics_status": SocialAccount.AnalyticsStatus.CHECKING,
        }

    account, created = SocialAccount.objects.update_or_create(
        workspace_id=workspace_id,
        platform=platform,
        account_platform_id=profile.platform_id,
        defaults={
            **analytics_defaults,
            "account_name": profile.name,
            "account_handle": profile.handle or "",
            "avatar_url": profile.avatar_url or "",
            "follower_count": profile.follower_count,
            "oauth_access_token": access_token,
            "oauth_refresh_token": refresh_token or "",
            "token_expires_at": token_expires_at,
            "instance_url": instance_url,
            "instagram_business_id": instagram_business_id,
            "webhook_target_id": webhook_target_id or "",
            "messaging_access": messaging_access,
            "connection_status": SocialAccount.ConnectionStatus.CONNECTED,
            "last_error": "",
            # Fresh OAuth grant invalidates any prior analytics-scope failure.
            "analytics_needs_reconnect": False,
            # Likewise the webhook verdict: the subscription is about to be
            # retried below, and subscribe_account_webhooks returns early
            # without recording when the provider has no webhooks at all — so
            # without this reset a stale failure would outlive the reconnect
            # that was supposed to clear it.
            "webhooks_active": None,
            "webhook_error": "",
            "webhook_needs_reconnect": False,
            "webhook_error_detail": "",
            "webhook_retry_count": 0,
        },
    )

    if platform == "tiktok":
        from apps.tiktok_inbox.consent import record

        record(account, tiktok_consent)

    if created:
        from apps.calendar.services import create_default_queue_and_slots

        if platform not in ("discord", "x", "wordpress"):
            create_default_queue_and_slots(account)

    if platform == "youtube":
        from django.db.models import F

        SocialAccount.objects.filter(pk=account.pk).update(youtube_data_generation=F("youtube_data_generation") + 1)
        account.refresh_from_db()

    if platform not in ("discord", "x", "wordpress", "telegram"):
        subscribe_account_webhooks_task(str(account.id))

    return account
