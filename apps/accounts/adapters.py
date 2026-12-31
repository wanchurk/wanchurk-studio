import logging

from allauth.account import app_settings as account_settings
from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.internal.flows.signup import prevent_enumeration
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialApp
from allauth.utils import build_absolute_uri
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import MultipleObjectsReturned
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponseNotFound
from django.shortcuts import redirect, render
from django.utils.translation import gettext

from apps.accounts.models import OAuthConnection
from apps.accounts.signup_links import custom_signup_url, mark_invite_lapsed, signup_allowed
from apps.common.extensions import has_social_pre_login, run_social_auth_error, run_social_pre_login
from apps.common.mail import transactional


def _signup_refused_response(request):
    """What someone who may not sign up gets: ``CUSTOM_SIGNUP_URL``, else the closed notice."""
    custom = custom_signup_url(request)
    if custom:
        return redirect(custom)
    return render(request, "account/signup_closed.html")


def create_account_under_invitation(request, save):
    """Run ``save()``, which creates the account, as the single use of the visitor's invite.

    In invite mode the gate (``is_open_for_signup``) only *reads* the invitation,
    so two overlapping signups carrying the same token would both pass it before
    either accepted the invite — one link, two accounts. Here the invitation row
    is locked for the transaction that creates the account and accepted inside
    it: a second request waits on the lock, then finds the invite used, and its
    account is rolled back. ``apps.accounts.signals`` then only moves the new
    user out of their auto-provisioned org.

    Re-entrant, because a social signup through the form saves via both adapters.
    """
    if settings.SIGNUP_MODE != "invite" or getattr(request, "_creating_invited_account", False):
        return save()

    from apps.members.models import Invitation
    from apps.members.services import accept_invitation

    token = request.session.get("pending_invite_token")
    with transaction.atomic():
        invitation = (
            Invitation.objects.select_for_update().filter(token=token, accepted_at__isnull=True).first()
            if token
            else None
        )
        if invitation is None or invitation.is_expired:
            mark_invite_lapsed(request)
            raise ImmediateHttpResponse(_signup_refused_response(request))
        request._creating_invited_account = True
        try:
            user = save()
        finally:
            request._creating_invited_account = False
        # Skip the email-match check: the session token is proof of delivery,
        # and social logins return a provider-controlled email that often
        # differs from the invited address.
        accept_invitation(invitation, user, require_email_match=False)
    return user


class AccountAdapter(DefaultAccountAdapter):
    """Marks allauth's own mail as transactional and applies ``SIGNUP_MODE``.

    Password resets, email confirmations and login codes are mail a person is
    sitting in front of waiting for. Without this they would carry the default
    ``notification`` class and be subject to the per-recipient cap in
    ``apps.common.mail`` — so a user who had already received their allowance of
    publish-failure notices that hour could not reset their own password. The
    global daily cap still applies; nothing bypasses that.

    ``render_mail`` is the single seam every allauth email passes through, so
    overriding it here covers all of them without touching a template. It also
    points any ``signup_url`` in the context (the unknown-account email sent on
    a password reset for an address with no account) at ``CUSTOM_SIGNUP_URL``.

    ``is_open_for_signup`` gates both doors: the email form, and social signups,
    because ``DefaultSocialAccountAdapter.is_open_for_signup`` delegates here.
    That matters since ``SOCIALACCOUNT_AUTO_SIGNUP`` creates the account during
    the provider callback, without the signup page ever rendering. Someone who
    may not sign up is redirected to ``CUSTOM_SIGNUP_URL`` when it is set, and
    otherwise shown ``account/signup_closed.html``; allauth handles the
    ``ImmediateHttpResponse`` on the signup page and the provider callback.
    ``save_user`` makes the invite that allowed an invite-mode signup single-use
    (``create_account_under_invitation``).
    """

    def is_open_for_signup(self, request):
        if signup_allowed(request):
            return True
        custom = custom_signup_url(request)
        if custom:
            raise ImmediateHttpResponse(redirect(custom))
        return False

    def save_user(self, request, user, form, commit=True):
        if not commit:
            return super().save_user(request, user, form, commit=False)
        # Another request may acquire the unique email after allauth validates the form.
        # The savepoint also covers the user post_save signal's private org and workspace.
        try:
            with transaction.atomic():
                return create_account_under_invitation(
                    request, lambda: super(AccountAdapter, self).save_user(request, user, form)
                )
        except IntegrityError as exc:
            if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != "accounts_user_email_key":
                raise
        # Never return or authenticate the winning account. Under mandatory verification use
        # allauth's normal account-already-exists flow, without disclosing the existing address.
        if account_settings.PREVENT_ENUMERATION and account_settings.EMAIL_VERIFICATION == "mandatory":
            response = prevent_enumeration(request, email=user.email)
        else:
            self.add_message(
                request, messages.ERROR, message=gettext("Unable to complete signup. Try again or sign in.")
            )
            response = redirect("account_signup")
        raise ImmediateHttpResponse(response)

    def send_mail(self, template_prefix, email, context):
        # Allauth uses different templates for known and unknown addresses. A
        # transport failure must not turn one branch into a public error oracle.
        try:
            super().send_mail(template_prefix, email, context)
        except OSError as exc:
            # Includes SMTPException, DNS, TLS and socket failures. Never log a
            # provider reply, recipient, template, reset link or failure context.
            logging.getLogger(__name__).error("Account email delivery failed (%s)", type(exc).__name__)

    def render_mail(self, template_prefix, email, context, headers=None):
        from apps.common.branding import resolve_brand_name

        context = {**context, "brand_name": resolve_brand_name()}
        if "signup_url" in context:
            request = context.get("request")
            custom = custom_signup_url(request)
            if custom:
                context = {**context, "signup_url": build_absolute_uri(request, custom)}
        return super().render_mail(
            template_prefix,
            email,
            context,
            headers={**(headers or {}), **transactional()},
        )


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Custom adapter that syncs Google social logins to OAuthConnection."""

    def list_apps(self, request, provider=None, client_id=None):
        # allauth combines database rows and settings. Only the explicitly
        # configured, unsaved website app may resolve as the Google provider,
        # and only when the Google pre-login guard hook is registered.
        apps = super().list_apps(request, provider=provider, client_id=client_id)
        google_ready = has_social_pre_login("google")
        web = settings.SOCIALACCOUNT_PROVIDERS.get("google", {}).get("APP", {})
        result = []
        for app in apps:
            if "google" not in (app.provider, app.provider_id) or (
                google_ready
                and app.pk is None
                and app.provider == "google"
                and (app.client_id or "").strip()
                and (app.secret or "").strip()
                and app.client_id == web.get("client_id")
                and app.secret == web.get("secret")
            ):
                result.append(app)
        return result

    def can_authenticate_by_email(self, login, email):
        if login.account.provider == "google":
            return False
        return super().can_authenticate_by_email(login, email)

    def get_provider(self, request, provider, client_id=None):
        try:
            return super().get_provider(request, provider, client_id=client_id)
        except (SocialApp.DoesNotExist, MultipleObjectsReturned) as exc:
            if provider == "google":
                raise Http404 from exc
            raise

    def on_authentication_error(self, request, provider, error=None, exception=None, extra_context=None):
        handled = run_social_auth_error(
            provider.id,
            request,
            error=error,
            exception=exception,
            extra_context=extra_context,
        )
        if handled is not None:
            raise ImmediateHttpResponse(handled)
        return super().on_authentication_error(request, provider, error, exception, extra_context)

    def populate_user(self, request, sociallogin, data):
        """Set user.name from Google profile (custom User model has 'name', not first/last)."""
        user = super().populate_user(request, sociallogin, data)
        first_name = data.get("first_name", "")
        last_name = data.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip()
        if full_name and not user.name:
            user.name = full_name
        return user

    @transaction.atomic
    def save_user(self, request, sociallogin, form=None):
        """Create OAuthConnection after saving a new social signup."""
        user = create_account_under_invitation(
            request, lambda: super(SocialAccountAdapter, self).save_user(request, sociallogin, form)
        )
        self._sync_oauth_connection(user, sociallogin)
        return user

    def pre_social_login(self, request, sociallogin):
        """Check provider identity hooks before allowing a login or syncing any link."""
        super().pre_social_login(request, sociallogin)
        provider = sociallogin.account.provider
        if provider == "google" and not has_social_pre_login("google"):
            raise ImmediateHttpResponse(HttpResponseNotFound())
        run_social_pre_login(provider, request, sociallogin)
        if sociallogin.is_existing:
            self._sync_oauth_connection(sociallogin.user, sociallogin)

    def _sync_oauth_connection(self, user, sociallogin):
        account = sociallogin.account
        if account.provider != "google":
            return
        provider_email = ""
        for ea in sociallogin.email_addresses:
            provider_email = ea.email
            break
        OAuthConnection.objects.update_or_create(
            provider=OAuthConnection.Provider.GOOGLE,
            provider_user_id=account.uid,
            defaults={"user": user, "provider_email": provider_email},
        )
