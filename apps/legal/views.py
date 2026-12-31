"""Public legal pages.

These pages stay English even when the UI language is Chinese: binding contract
text must not be rewritten by the UI translator, so ``apps.ui_zh`` skips every
path under ``/legal/``. Entity details come from settings so a single deployment
can be re-branded without editing the templates.
"""

from __future__ import annotations

import json

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.safestring import SafeString, mark_safe

from apps.common.branding import resolve_brand_name

#: Tabs across the top of every page, and the footer links.
LEGAL_PAGES: tuple[tuple[str, str], ...] = (
    ("legal:terms", "Terms of Service"),
    ("legal:privacy", "Privacy Policy"),
    ("legal:acceptable_use", "Acceptable Use Policy"),
    ("legal:cookies", "Cookie Policy"),
)

#: Public site links surfaced in the legal header and footer for crawlable internal navigation.
PUBLIC_SITE_LINKS: tuple[tuple[str, str], ...] = (
    ("/", "Home"),
    ("/product/", "Product"),
    ("/guide/", "Guide"),
    ("/support/", "Support"),
    ("/policies/", "Policies"),
)

_PAGE_LABELS: dict[str, str] = dict(LEGAL_PAGES)

_META_DESCRIPTION_TEMPLATES: dict[str, str] = {
    "legal:terms": (
        "Read the {brand_name} Terms of Service covering workspace permissions, "
        "connected platform integrations, content ownership, and account duties."
    ),
    "legal:privacy": (
        "Read the {brand_name} Privacy Policy explaining data collection, "
        "encrypted OAuth token storage, platform API retention periods, and deletion rights."
    ),
    "legal:acceptable_use": (
        "Review the {brand_name} Acceptable Use Policy outlining compliant publishing, "
        "anti-spam rules, messaging limits, and third-party platform API standards."
    ),
    "legal:cookies": (
        "Read the {brand_name} Cookie Policy detailing strictly necessary session "
        "authentication, CSRF protection, and language or interface preference cookies."
    ),
}

_CANONICAL_HOST_ALIASES: dict[str, str] = {
    "www.wanchurk-studio.com": "wanchurk-studio.com",
}

_OFFICIAL_HOST = "wanchurk-studio.com"
_OFFICIAL_OG_IMAGE_URL = "https://wanchurk-studio.com/studio-ui/og-cover.png"

_DEFAULT_HOST_NAME = "Hosting and database provider"
_DEFAULT_HOST_PURPOSE = "Runs the application and stores its data"
_DEFAULT_EMAIL_NAME = "Transactional email (e.g. Resend)"


def _setting_str(name: str, default: str = "") -> str:
    return str(getattr(settings, name, "") or "").strip() or default


def _unconfigured() -> bool:
    """True while the entity details are still the shipped placeholders."""
    return any(
        not value or value.startswith("[")
        for value in (settings.LEGAL_ENTITY_NAME, settings.LEGAL_CONTACT_EMAIL, settings.LEGAL_EFFECTIVE_DATE)
    )


def _normalized_host(request: HttpRequest) -> str:
    host = request.get_host()
    return _CANONICAL_HOST_ALIASES.get(host.lower(), host)


def _canonical_origin(request: HttpRequest) -> str:
    return f"{request.scheme}://{_normalized_host(request)}"


def _serialize_json_ld(payload: dict[str, object]) -> SafeString:
    """Serialize JSON-LD safely for embedding inside a <script> block."""
    raw = json.dumps(payload, ensure_ascii=False)
    safe_json = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return mark_safe(safe_json)


def _context(request: HttpRequest, current_page: str) -> dict[str, object]:
    brand_name = resolve_brand_name()
    page_label = _PAGE_LABELS[current_page]
    page_title = f"{page_label} · {brand_name}"
    meta_description = _META_DESCRIPTION_TEMPLATES[current_page].format(brand_name=brand_name)
    origin = _canonical_origin(request)
    is_official_host = _normalized_host(request).lower() == _OFFICIAL_HOST
    og_image_url = _OFFICIAL_OG_IMAGE_URL if is_official_host else ""
    twitter_card = "summary_large_image" if og_image_url else "summary"
    home_url = f"{origin}/"
    canonical_url = f"{origin}{reverse(current_page)}"
    json_ld = _serialize_json_ld(
        {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "WebPage",
                    "@id": canonical_url,
                    "url": canonical_url,
                    "name": page_title,
                    "description": meta_description,
                    "inLanguage": "en",
                    "isPartOf": {
                        "@type": "WebSite",
                        "name": brand_name,
                        "url": home_url,
                    },
                },
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": 1,
                            "name": "Home",
                            "item": home_url,
                        },
                        {
                            "@type": "ListItem",
                            "position": 2,
                            "name": page_label,
                            "item": canonical_url,
                        },
                    ],
                },
            ],
        }
    )
    return {
        "current_page": current_page,
        "page_label": page_label,
        "page_title": page_title,
        "meta_description": meta_description,
        "canonical_url": canonical_url,
        "og_image_url": og_image_url,
        "twitter_card": twitter_card,
        "legal_json_ld": json_ld,
        "public_site_links": PUBLIC_SITE_LINKS,
        "legal_unconfigured": _unconfigured(),
        "brand_name": brand_name,
        "legal_entity": settings.LEGAL_ENTITY_NAME,
        "legal_contact_email": settings.LEGAL_CONTACT_EMAIL,
        "legal_entity_type": getattr(settings, "LEGAL_ENTITY_TYPE", ""),
        "legal_registration_number": getattr(settings, "LEGAL_REGISTRATION_NUMBER", ""),
        "legal_jurisdiction": settings.LEGAL_JURISDICTION,
        "legal_address": settings.LEGAL_ADDRESS,
        "legal_effective_date": settings.LEGAL_EFFECTIVE_DATE,
        "legal_hosting_subprocessor_name": _setting_str("LEGAL_HOSTING_SUBPROCESSOR_NAME", _DEFAULT_HOST_NAME),
        "legal_hosting_subprocessor_purpose": _setting_str("LEGAL_HOSTING_SUBPROCESSOR_PURPOSE", _DEFAULT_HOST_PURPOSE),
        "legal_email_subprocessor_name": _setting_str("LEGAL_EMAIL_SUBPROCESSOR_NAME", _DEFAULT_EMAIL_NAME),
        "legal_error_monitoring_enabled": bool(_setting_str("SENTRY_DSN")),
        "legal_pages": LEGAL_PAGES,
    }


def index(request: HttpRequest) -> HttpResponse:
    return terms(request)


def terms(request: HttpRequest) -> HttpResponse:
    return render(request, "legal/terms.html", _context(request, "legal:terms"))


def privacy(request: HttpRequest) -> HttpResponse:
    return render(request, "legal/privacy.html", _context(request, "legal:privacy"))


def acceptable_use(request: HttpRequest) -> HttpResponse:
    return render(request, "legal/acceptable_use.html", _context(request, "legal:acceptable_use"))


def cookies(request: HttpRequest) -> HttpResponse:
    return render(request, "legal/cookies.html", _context(request, "legal:cookies"))
