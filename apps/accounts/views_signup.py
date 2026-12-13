from urllib.parse import urlsplit

from allauth.account.views import LoginView, SignupView
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.views import SignupView as SocialSignupView
from django.conf import settings
from django.urls import Resolver404, resolve

from .signup_links import custom_signup_url, pending_invite_email, signup_allowed


class InvitePrefillSignupView(SignupView):
    """Signup view that pre-fills and locks the email when a pending
    invite token is in the session."""

    def get_initial(self):
        initial = super().get_initial()
        email = pending_invite_email(self.request)
        if email:
            initial["email"] = email
        return initial

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["invited_email_locked"] = bool(pending_invite_email(self.request))
        return ctx

    def form_valid(self, form):
        # allauth only catches ImmediateHttpResponse around completing the
        # signup, not around saving the user, where an invite-mode signup
        # that lost its invitation to a concurrent one is refused.
        try:
            return super().form_valid(form)
        except ImmediateHttpResponse as e:
            return e.response


class InviteClaimSocialSignupView(SocialSignupView):
    """allauth's third-party signup form, refusing cleanly when the invite was used meanwhile.

    Reached when a social auto-signup cannot complete on its own (e.g. the
    provider gave no usable email); see ``InvitePrefillSignupView.form_valid``.
    """

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except ImmediateHttpResponse as e:
            return e.response


class SignupLinkLoginView(LoginView):
    """Login view whose "Sign up" link honors ``CUSTOM_SIGNUP_URL`` and ``SIGNUP_MODE``.

    allauth's ``signup_url`` (with its ``?next=`` passthrough) is kept when the
    setting is empty or an invite is pending. Operations bookmarks do not
    advertise signup; their authentication and redirects still belong to allauth.
    """

    def _is_operations_login(self):
        # Use allauth's validated next (POST or GET), not the Referer or a query substring.
        target = self.get_next_url()
        if not target:
            return False
        url = urlsplit(target)
        if url.netloc and url.netloc.lower() != self.request.get_host().lower():
            return False
        try:
            return resolve(url.path).namespace == "member_ops"
        except Resolver404:
            return False

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["operations_login"] = self._is_operations_login()
        ctx["signup_url"] = custom_signup_url(self.request) or ctx.get("signup_url")
        ctx["show_signup_link"] = not ctx["operations_login"] and (
            bool(settings.CUSTOM_SIGNUP_URL) or signup_allowed(self.request)
        )
        return ctx
