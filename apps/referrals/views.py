from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .attribution import SESSION_KEY, capture_first_touch
from .models import Referral, ReferralCode


def _effective_rate():
    from apps.member_finance.models import ReferralRate

    # Only the currently effective public percentage, never the actor or history.
    return (
        ReferralRate.objects.filter(effective_at__lte=timezone.now())
        .order_by("-effective_at")
        .values("percent", "effective_at")
        .first()
    )


def current_rate_percent():
    rate = _effective_rate()
    return rate["percent"] if rate else None


@never_cache
@login_required
@require_GET
def home(request):
    from apps.member_finance.services import finance_summary

    personal_code, _ = ReferralCode.objects.get_or_create(user=request.user)
    visit_path = reverse("referrals:visit", kwargs={"code": personal_code.code})
    balances = finance_summary(referrer=request.user)
    rate = _effective_rate()
    return render(
        request,
        "referrals/home.html",
        {
            "referral_url": request.build_absolute_uri(visit_path),
            "registrations": Referral.objects.filter(referrer=request.user).count(),
            "conversions": sum(row["first_payments"] for row in balances),
            "current_rate": rate["percent"] if rate else None,
            "rate_start": rate["effective_at"] if rate else None,
            "rate_label": format(rate["percent"], ".2f").rstrip("0").rstrip(".") if rate else "",
            "balances": balances,
        },
    )


@never_cache
@require_GET
def visit(request, code):
    if request.user.is_authenticated or settings.SIGNUP_MODE == "closed":
        request.session.pop(SESSION_KEY, None)
    else:
        capture_first_touch(request.session, code)
    # Leave signup policy and any existing invitation to the normal signup view.
    return redirect("dashboard" if request.user.is_authenticated else "account_signup")
