from django.urls import path

from . import google_login, views
from .views_signup import InviteClaimSocialSignupView, InvitePrefillSignupView, SignupLinkLoginView

app_name = "accounts"

urlpatterns = [
    path("google/login/", google_login.start, name="google_start"),
    path("google/login/callback/", google_login.callback, name="google_callback"),
    path("google/login/token/", google_login.unsupported_token, name="unsupported_google_token"),
    path("login/", SignupLinkLoginView.as_view(), name="account_login"),
    path("signup/", InvitePrefillSignupView.as_view(), name="account_signup"),
    path("3rdparty/signup/", InviteClaimSocialSignupView.as_view(), name="socialaccount_signup"),
    path("accept-terms/", views.accept_terms, name="accept_terms"),
    path("settings/", views.account_settings, name="settings"),
    path("logout/", views.logout_view, name="logout"),
    path("review-banner/dismiss/", views.dismiss_review_banner, name="dismiss_review_banner"),
]
