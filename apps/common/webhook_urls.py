from django.urls import path

from apps.social_accounts.telegram import webhook as telegram_webhook

from .webhooks import resend_webhook

urlpatterns = [
    path("telegram/", telegram_webhook, name="telegram_webhook"),
    path("resend/", resend_webhook, name="resend_webhook"),
]
