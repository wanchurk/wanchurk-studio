from allauth.account.signals import user_signed_up
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.db import transaction
from django.dispatch import receiver

from .attribution import SESSION_KEY, referrer_from_touch
from .models import Referral


@receiver(user_signed_up, dispatch_uid="referrals.bind_signup")
def bind_signup(sender, request, user, **kwargs):
    touch = request.session.pop(SESSION_KEY, None)
    if not touch or settings.SIGNUP_MODE == "closed" or not user.is_active or user.is_staff or user.is_superuser:
        return
    with transaction.atomic():
        referrer_id = referrer_from_touch(touch, lock=True)
        if referrer_id and referrer_id != user.pk:
            Referral.objects.get_or_create(member=user, defaults={"referrer_id": referrer_id})


@receiver(user_logged_in, dispatch_uid="referrals.clear_on_login")
def clear_on_login(sender, request, **kwargs):
    # Django logins also cover existing-account social and admin logins. A real
    # signup has already consumed its touch before allauth logs that user in.
    session = getattr(request, "session", None)
    if session is not None:
        session.pop(SESSION_KEY, None)
