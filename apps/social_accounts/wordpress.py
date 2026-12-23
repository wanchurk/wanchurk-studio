"""WordPress application passwords stay separate from generic social tokens."""

import uuid
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit

from apps.analytics.signals import suppress_analytics_backfills
from apps.members.decorators import require_permission
from apps.ui_zh.language import is_chinese
from providers import wordpress as api
from providers.types import AccountProfile

from .discord import access, current_login, digest, protected
from .models import PlatformVisibility, SocialAccount, WordPressArticle, WordPressGrant

SALT = "wp-connect-v1"


def enabled():
    return bool(
        settings.STUDIO_WORDPRESS_ENABLED
        and not settings.DEBUG
        and not settings.SENTRY_DSN
        and settings.SESSION_ENGINE == "django.contrib.sessions.backends.db"
        and settings.ENCRYPTION_KEY_SALT
        and settings.APP_URL.startswith("https://")
    )


def available():
    return enabled() and not PlatformVisibility.objects.filter(platform="wordpress", is_visible=False).exists()


def guard(request):
    if (
        not available()
        or not request.is_secure()
        or request.build_absolute_uri("/").rstrip("/") != settings.APP_URL.rstrip("/")
    ):
        raise Http404


def page(response):
    response = protected(response)
    response["Referrer-Policy"] = "same-origin"
    return response


def locked(request, *permissions):
    guard(request)
    ws = access(request.workspace.pk, request.workspace.organization_id, request.user.pk, *permissions)
    if not current_login(request, SimpleNamespace(actor_id=request.user.pk)):
        raise PermissionDenied
    return ws


def identity(request, ws, *scope):
    return [
        str(k) for k in (request.user.pk, digest(request.session.session_key or ""), ws.organization_id, ws.pk, *scope)
    ]


def target(site, author):
    return digest(site) + "-" + str(author)


def cancel_pending(account):
    WordPressArticle.objects.filter(account=account, status="scheduled").update(
        status="cancelled", changed=timezone.now()
    )


def lookup(ws, account_id):
    account = get_object_or_404(
        SocialAccount.objects.select_for_update(), pk=account_id, workspace=ws, platform="wordpress"
    )
    grant = get_object_or_404(
        WordPressGrant.objects.select_for_update(),
        account=account,
        workspace_id=ws.pk,
        organization_id=ws.organization_id,
    )
    if account.instance_url != grant.site or account.account_platform_id != target(grant.site, grant.author_id):
        raise PermissionDenied
    return account, grant


@transaction.atomic
def disconnect(request, account):
    from .views import _disconnect_account

    ws = access(account.workspace_id, request.workspace.organization_id, request.user.pk, "manage_social_accounts")
    account, grant = lookup(ws, account.pk)
    if account.connection_status == "disconnected":
        return redirect("social_accounts:list", workspace_id=ws.pk)
    grant.generation = uuid.uuid4()
    grant.authorization = ""
    grant.save(update_fields=["generation", "authorization"])
    cancel_pending(account)
    return _disconnect_account(request, account, ws.pk)


def context(request, account_id):
    ws = locked(request, "manage_social_accounts")
    previous = lookup(ws, account_id)[1] if account_id else None
    scope = identity(request, ws, account_id, previous.generation if previous else None)
    return ws, previous, scope


@transaction.atomic
@sensitive_variables()
def bind(request, account_id, scope, site, authorization, author, credential):
    from .views import _create_or_update_account

    ws, previous, current = context(request, account_id)
    if current != scope:
        raise PermissionDenied
    if previous:
        if (previous.site, previous.author_id) != (site, author):
            raise api.WordPressError("mismatch")
    elif WordPressGrant.objects.filter(workspace_id=ws.pk, site=site).exists():
        raise api.WordPressError("mismatch")
    uid = target(site, author)
    if (
        not previous
        and SocialAccount.objects.filter(workspace=ws, platform="wordpress", account_platform_id=uid).exists()
    ):
        raise api.WordPressError("mismatch")
    with suppress_analytics_backfills():
        account = _create_or_update_account(
            workspace_id=ws.pk,
            platform="wordpress",
            profile=AccountProfile(platform_id=uid, name=site[8:], handle=str(author)),
            access_token="",
            instance_url=site,
        )
    if previous and account.pk != previous.account_id:
        raise PermissionDenied
    cancel_pending(account)
    WordPressGrant.objects.update_or_create(
        account=account,
        defaults=dict(
            workspace_id=ws.pk,
            organization_id=ws.organization_id,
            site=site,
            author_id=author,
            credential_id=credential,
            authorization=authorization,
            generation=uuid.uuid4(),
            connected_by=request.user,
        ),
    )
    return page(redirect("social_accounts:list", workspace_id=ws.pk))


ERRORS = {
    "address": (
        "请填写可公开访问的 HTTPS 站址，使用默认端口，不含后台路径或参数。",
        "Use a public HTTPS site address with the default port, without admin paths or parameters.",
    ),
    "password": (
        "仅接受单独生成的应用密码。请检查站点是否已启用此功能。",
        "Use a dedicated application password. Check that your site has enabled this feature.",
    ),
    "auth": (
        "应用密码验证失败。请检查用户名和密码，确认服务器转发授权头。",
        "Application password rejected. Check the username, application password and server authorization headers.",
    ),
    "permission": (
        "账号需要编辑文章、发布文章和上传文件权限。",
        "Your account needs permission to edit and publish posts and upload files.",
    ),
    "mismatch": (
        "该站已绑定，或与原站点及作者不匹配。请从原渠道重连。",
        "Site already connected or identity mismatch. Reconnect the original site and author.",
    ),
    "limited": ("站点限流，请稍后再试。", "The site is rate limiting requests. Try later."),
    "site": (
        "无法验证站点。请核对 HTTPS、固定链接、REST API 和站点地址。",
        "Could not verify this site. Check HTTPS, permalinks, REST access and the site address.",
    ),
}


@login_required
@require_permission("manage_social_accounts")
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="12/m", method="POST", block=True)
@sensitive_post_parameters()
@sensitive_variables()
def connect(request, workspace_id, account_id=None):
    with transaction.atomic():
        ws, previous, scope = context(request, account_id)
    error = ""
    if request.method == "POST":
        try:
            data = request.POST
            if (
                request.FILES
                or data.get("confirm") != "app"
                or any(len(vals) != 1 for _, vals in data.lists())
                or set(data) - {"csrfmiddlewaretoken", "site", "username", "application_password", "ticket", "confirm"}
            ):
                raise api.WordPressError("password")
            if signing.loads(data.get("ticket", ""), salt=SALT, max_age=900) != scope:
                raise PermissionDenied
            site = api.canonical(data.get("site", ""))
            if previous and previous.site != site:
                raise api.WordPressError("mismatch")
            auth = api.credentials(data.get("username", ""), data.get("application_password", ""))
            author, credential = api.identify(site, auth)
            return bind(request, account_id, scope, site, auth, author, credential)
        except signing.BadSignature:
            raise PermissionDenied from None
        except api.WordPressError as exc:
            error = ERRORS.get(exc.code, ERRORS["site"])[0 if is_chinese(request) else 1]
    return page(
        render(
            request,
            "social_accounts/wp_connect.html",
            dict(
                workspace_id=ws.pk,
                ticket=signing.dumps(scope, salt=SALT),
                site=previous.site if previous else "",
                error=error,
            ),
            status=400 if error else 200,
        )
    )
