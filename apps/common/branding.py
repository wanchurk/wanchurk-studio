"""Single source of truth for the product's display name.

The brand name comes from ``settings.BRAND_NAME`` (set per deployment; it
defaults to the shipped name). Email bodies and other no-request rendering
paths need it in their context, and it must never be hard-coded in a template
or string, so every such path calls ``resolve_brand_name()`` instead of the
literal.
"""

from contextvars import ContextVar

from django.conf import settings

_request_brand: ContextVar[str | None] = ContextVar("request_brand", default=None)


class InstallationBrand:
    """One read per self-host request, even when the UI rewrites many text nodes."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        mark = _request_brand.set(resolve_brand_name())
        try:
            return self.get_response(request)
        finally:
            _request_brand.reset(mark)


def startup_brand_name() -> str:
    """Module-level constants are evaluated before the first database migration."""
    return getattr(settings, "BRAND_NAME", "") or settings.SHIPPED_BRAND_NAME


def resolve_brand_name() -> str:
    """The product's display name for the current deployment.

    ``BRAND_NAME`` is normally the shipped name unless a deployment overrides
    it. An empty override means "not white-labelled", so fall back to the
    shipped name rather than rendering an empty brand.
    """
    if getattr(settings, "STUDIO_SELF_HOSTED", False):
        from apps.common.models import FirstRun

        name = _request_brand.get()
        if name is None:
            name = FirstRun.objects.filter(pk=1, completed_at__isnull=False).values_list("site_name", flat=True).first()
        if name:
            return name
    return startup_brand_name()
