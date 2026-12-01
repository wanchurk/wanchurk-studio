"""Optional settings for the local desktop shop inbox. Not a deployment preset."""

from .development import *  # noqa: F401, F403
from .development import MIDDLEWARE as _DEV_MIDDLEWARE

MIDDLEWARE = ["config.local_commerce.local_commerce_routes", *_DEV_MIDDLEWARE]
