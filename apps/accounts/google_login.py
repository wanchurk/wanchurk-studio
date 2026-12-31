"""Google website sign-in, independent of social publishing credentials."""

from allauth.account.internal.flows.login import get_authentication_records
from allauth.account.internal.flows.reauthentication import is_reauthentication_required
from allauth.account.models import EmailAddress
from allauth.account.utils import get_next_redirect_url
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.models import SocialAccount, SocialApp
from allauth.socialaccount.providers.base import AuthProcess
from allauth.socialaccount.providers.base.utils import respond_to_login_on_get
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.views import OAuth2CallbackView
from django.contrib import messages
from django.core.exceptions import MultipleObjectsReturned
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.urls import path, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.accounts.models import User
from apps.common.extensions import register_context, register_social_login_hook
from apps.ui_zh.language import is_chinese


def verified_primary(user):
    return EmailAddress.objects.filter(user=user, primary=True, verified=True, email__iexact=user.email).exists()


def password_session(request):
    return request.user.has_usable_password() and any(
        record.get("method") == "password" for record in get_authentication_records(request, request.user)
    )


def link_status(request):
    user = request.user
    if not user.is_authenticated or not user.is_active or not user.tos_accepted_at:
        return None
    if SocialAccount.objects.filter(user=user, provider="google").exists():
        return "linked"
    if not verified_primary(user):
        return "verify"
    return "ready" if password_session(request) else "password"


def profile_status(request):
    try:
        get_adapter().get_app(request, provider="google")
    except (SocialApp.DoesNotExist, MultipleObjectsReturned):
        return None
    return link_status(request)


def notice(request, en, zh):
    messages.error(request, zh if is_chinese(request) else en)
    return redirect("accounts:settings" if request.user.is_authenticated else "account_login")


def link_notice(request):
    return notice(
        request,
        "Sign in with your password, verify your primary email, then select Link Google in Settings → Profile. Use the same email for both accounts.",
        "请先用密码登录并验证主邮箱，再到「设置 → 个人资料」关联相同邮箱的 Google 账号。",
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def start(request):
    # Use only server-defined scopes, callback and client. Never forward arbitrary auth_params.
    provider = get_adapter().get_provider(request, "google")
    if request.method != "POST":
        return respond_to_login_on_get(request, provider) or redirect("account_login")
    if request.GET.get("process") == AuthProcess.CONNECT:
        if link_status(request) != "ready":
            return link_notice(request)
        return provider.redirect(
            request,
            process=AuthProcess.CONNECT,
            next_url=reverse("accounts:settings"),
            data={"owner": str(request.user.pk)},
        )
    if request.user.is_authenticated:
        return redirect("accounts:settings")
    return provider.redirect(request, process=AuthProcess.LOGIN, next_url=get_next_redirect_url(request))


def unsupported_token(request):
    # The site only uses the server-side authorization-code flow.
    raise Http404


class WebsiteCallback(OAuth2CallbackView):
    def _get_state(self, request, provider):
        # Let allauth consume and validate the single-use state first. Do not
        # take the operating mode or user ID from the callback query string.
        state, response = super()._get_state(request, provider)
        if state and not response:
            self.adapter.website_state = state
            if request.user.is_authenticated and state.get("process") != AuthProcess.CONNECT:
                return None, link_notice(request)
        return state, response


class WebsiteAdapter(GoogleOAuth2Adapter):
    def complete_login(self, request, app, token, **kwargs):
        login = super().complete_login(request, app, token, **kwargs)
        if self.website_state.get("process") == AuthProcess.CONNECT:
            # allauth's login.lookup() writes last_login and extra_data *before*
            # pre_social_login. An explicit link must never run that lookup.
            login.state.update(self.website_state)
            raise ImmediateHttpResponse(_link(request, login, _verified_address(login)))
        return login


callback = never_cache(WebsiteCallback.adapter_view(WebsiteAdapter))


def _verified_address(login):
    return next((a.email.lower() for a in login.email_addresses if a.primary and a.verified), "")


def _link(request, login, email):
    # No binding by email alone. Re-read the local identity after the round trip.
    data = login.state.get("data") or {}
    if (
        not email
        or not request.user.is_authenticated
        or data.get("owner") != str(request.user.pk)
        or login.is_existing
        or SocialAccount.objects.filter(provider="google", uid=login.account.uid).exists()
        or is_reauthentication_required(request, app="allauth.socialaccount")
    ):
        return link_notice(request)
    try:
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            if (
                user.password != request.user.password
                or not user.is_active
                or not user.tos_accepted_at
                or user.email.lower() != email
                or user.email != request.user.email
                or link_status(request) != "ready"
                or not EmailAddress.objects.select_for_update()
                .filter(user=user, email__iexact=email, primary=True, verified=True)
                .exists()
            ):
                return link_notice(request)
            login.connect(request, user)
            get_adapter()._sync_oauth_connection(user, login)
    except (IntegrityError, User.DoesNotExist):
        return link_notice(request)
    messages.success(request, "已关联 Google 账号。" if is_chinese(request) else "Google account linked.")
    return redirect("accounts:settings")


def check_login(request, login):
    """A saved Google subject can return; an unlinked email is never a login credential."""
    email = _verified_address(login)
    if login.state.get("process") == AuthProcess.CONNECT:
        raise ImmediateHttpResponse(link_notice(request))
    if request.user.is_authenticated and login.user != request.user:
        raise ImmediateHttpResponse(link_notice(request))
    if login.is_existing:
        return
    # For third-party mailboxes Google may not control the address today.
    if not email or not (email.endswith("@gmail.com") or login.account.extra_data.get("hd")):
        raise ImmediateHttpResponse(
            notice(
                request,
                "Use a verified Gmail or Google Workspace address, or sign up by email and link Google in Settings.",
                "请使用已验证的 Gmail 或 Google Workspace 邮箱，或先用邮箱注册，再到设置中关联 Google。",
            )
        )
    if User.objects.filter(email__iexact=email).exists() or EmailAddress.objects.filter(email__iexact=email).exists():
        raise ImmediateHttpResponse(link_notice(request))


urlpatterns = [
    path("google/login/", start, name="google_start"),
    path("google/login/callback/", callback, name="google_callback"),
    path("google/login/token/", unsupported_token, name="unsupported_google_token"),
]


def _account_settings_context(request):
    return {"google_link": profile_status(request)}


def _handle_auth_error(request, *, error=None, exception=None, extra_context=None):
    if error == "cancelled":
        return notice(request, "Google sign-in cancelled.", "已取消 Google 登录。")
    return notice(
        request,
        "Google sign-in failed. Try again or use your email.",
        "Google 登录失败，请重试或使用邮箱登录。",
    )


def register_extensions() -> None:
    register_context("account_settings", _account_settings_context)
    register_social_login_hook("google", pre_login=check_login, on_auth_error=_handle_auth_error)
