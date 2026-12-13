"""Choose the permitted funding source only AFTER the URL's organization RBAC check."""

from __future__ import annotations

import functools

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.debug import sensitive_variables

from apps.platform_ops.access import has_complimentary_access

from .services.client import IntelligenceAPIClient


def sponsored_api_key():
    # The dedicated key does not opt a deployment into Intelligence.
    if not settings.INTELLIGENCE_ENABLED:
        raise Http404
    return settings.INTELLIGENCE_OPERATOR_API_KEY.strip()


def sponsored_unavailable(request):
    return render(request, "intelligence/_sponsored_unavailable.html", status=503)


def subscription_billing_only(view_func):
    """After RBAC: these flows concern paid accounts, not the site sponsor."""

    @functools.wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if has_complimentary_access(request.user):
            if not settings.INTELLIGENCE_ENABLED:
                raise Http404
            if org_id := kwargs.get("org_id"):
                return redirect("intelligence:playground", org_id=org_id)
            # Do not resolve a Stripe session or pending activation for a sponsored user.
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return _wrapped


def intelligence_subscription_required(view_func):
    """Guards tool endpoints (six HTMX POSTs) with the live subscription
    status. Composes after ``@require_org_permission`` so ``request.org``
    is already populated.

    Status → response mapping:

    - Sponsored account: only the site key can fund the call; missing key → 503.
    - ``active``    : view runs.
    - ``finalizing``: ``_provisioning_in_progress.html`` partial (HTMX) or
                      redirect to the playground (full-page).
    - others / no sub: ``_subscribe_required.html`` partial or redirect.
    """

    @functools.wraps(view_func)
    @sensitive_variables()  # Keep bearer keys and provider headers out of Django exception reports.
    def _wrapped(request, *args, **kwargs):
        if has_complimentary_access(request.user):
            # Choose the funding source once, after the URL org membership check. A missing
            # sponsor key MUST NOT fall through to a live tenant subscription.
            key = sponsored_api_key()
            if not key:
                return sponsored_unavailable(request)
            request._sponsored_intelligence_client = IntelligenceAPIClient(api_key=key)
            return view_func(request, *args, **kwargs)

        org = getattr(request, "org", None)
        sub = getattr(org, "intelligence_subscription", None) if org else None

        if sub is not None and sub.status == "active":
            return view_func(request, *args, **kwargs)

        is_htmx = bool(request.headers.get("HX-Request"))
        if sub is not None and sub.status == "finalizing":
            if is_htmx:
                return render(
                    request,
                    "intelligence/_provisioning_in_progress.html",
                    {"organization": org},
                    status=409,
                )
            return redirect("intelligence:playground", org_id=org.id)

        # No sub / canceled / past_due / failed.
        if is_htmx:
            return render(
                request,
                "intelligence/_subscribe_required.html",
                {"organization": org, "subscription": sub},
                status=402,
            )
        return redirect("intelligence:playground", org_id=org.id)

    return _wrapped
