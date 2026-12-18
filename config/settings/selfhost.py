"""Opt in only on fresh installations from the signed distribution."""

import re
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from .production import *  # noqa: F403
from .production import ALLOWED_HOSTS, APP_URL, EMAIL_BACKEND_TYPE, MIDDLEWARE, SIGNUP_MODE

STUDIO_SELF_HOSTED = True
# Multipart uploads are staged on a private disk, away from /tmp and served media.
FILE_UPLOAD_TEMP_DIR = "/var/tmp/studio-uploads"
MIDDLEWARE = list(MIDDLEWARE)
MIDDLEWARE.insert(MIDDLEWARE.index("apps.ui_zh.middleware.UiZhMiddleware"), "apps.common.branding.InstallationBrand")

# Never weaken production.py. The HTTP profile is an exact loopback origin only.
_origin = urlsplit(APP_URL)
if [_origin.hostname] != ALLOWED_HOSTS or SIGNUP_MODE != "closed":
    raise ImproperlyConfigured("Set one canonical host and close public registration before first run.")
if APP_URL == "http://127.0.0.1:8765":
    SECURE_SSL_REDIRECT = False
    SECURE_HSTS_SECONDS = 0
    SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_PRELOAD = False
    globals().pop("SECURE_PROXY_SSL_HEADER")  # Direct HTTP has no trusted proxy.
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = False
    SESSION_COOKIE_NAME, CSRF_COOKIE_NAME = "studio8765session", "studio8765csrf"
elif not re.fullmatch(r"https://[a-z0-9.-]+", APP_URL):
    raise ImproperlyConfigured("A public installation requires an HTTPS origin.")
if EMAIL_BACKEND_TYPE != "smtp":
    # Never print password-reset links to container logs.
    EMAIL_INNER_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
