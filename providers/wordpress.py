"""Self-hosted WordPress. Only the verified article workflow may make requests."""

import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import uuid
from contextlib import closing
from urllib.parse import urlsplit

from django.views.decorators.debug import sensitive_variables

from .base import SocialProvider
from .types import AuthType, MediaType, PostType


class WordPressProvider(SocialProvider):
    platform_name = "WordPress"
    auth_type = AuthType.SESSION
    max_caption_length = 50000

    @property
    def supported_post_types(self):
        return [PostType.TEXT, PostType.IMAGE]

    @property
    def supported_media_types(self):
        return [MediaType.JPEG, MediaType.PNG]

    @property
    def required_scopes(self):
        return []

    def get_profile(self, access_token):
        raise ValueError("Use the WordPress connection form.")

    def publish_post(self, access_token, content):
        raise ValueError("Use the WordPress article editor.")


class WordPressError(Exception):
    def __init__(self, code="invalid"):
        self.code = code
        super().__init__(code)


def canonical(site):
    if (
        not isinstance(site, str)
        or len(site) > 240
        or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9_-]+)*/?", site)
    ):
        raise WordPressError("address")
    parts = urlsplit(site)
    host = parts.hostname or ""
    labels = host.split(".")
    if (
        len(labels) < 2
        or not re.fullmatch(r"[a-z]{2,63}", labels[-1])
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        or labels[-1] in {"localhost", "local", "internal", "arpa", "lan", "home", "onion", "invalid", "test"}
        or host == "wordpress.com"
        or host.endswith(".wordpress.com")
        or set(parts.path.lower().split("/")) & {"wp-admin", "wp-json", "wp-content", "wp-includes"}
    ):
        raise WordPressError("address")
    return "https://" + host + parts.path.removesuffix("/")


ME = "users/me?context=edit&_fields=id,capabilities"
INTRO = "users/me/application-passwords/introspect?_fields=uuid"
CHECK = "?context=edit&_fields=id,author,status,modified_gmt,featured_media,type,title,content,excerpt"


def resolve(host):
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers:
        raise WordPressError("address")
    for family, _, _, _, addr in answers:
        ip = ipaddress.ip_address(addr[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or str(ip) == "168.63.129.16"
            or "%" in addr[0]
            or addr[1] != 443
            or (
                ip.version == 6
                and (
                    ip not in ipaddress.ip_network("2000::/3")
                    or ip.sixtofour
                    or ip.teredo
                    or ip.is_site_local
                    or ip.ipv4_mapped
                )
            )
            or family != (socket.AF_INET if ip.version == 4 else socket.AF_INET6)
        ):
            raise WordPressError("address")
    return answers[0][0], str(ipaddress.ip_address(answers[0][4][0]))


def dial(family, address):
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(5)
        sock.connect((address, 443))
        return sock
    except OSError:
        sock.close()
        raise


@sensitive_variables()
def call(site, route, authorization=None, *, post=None, image=None):
    site = canonical(site)
    upload = image is not None
    write = post is not None or upload
    numeric = r"posts/[1-9][0-9]{0,17}"
    if (
        not route
        and (write or authorization)
        or route
        and not authorization
        or upload
        and (route != "media" or post is not None)
        or post is not None
        and not (route == "posts" or re.fullmatch(numeric, route))
        or not write
        and route not in ("", ME, INTRO)
        and not re.fullmatch(numeric + re.escape(CHECK), route)
    ):
        raise WordPressError()
    parts = urlsplit(site)
    host = parts.hostname
    target = parts.path + "/wp-json/" + ("wp/v2/" + route if route else "")
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "Connection": "close"}
    if authorization:
        headers["Authorization"] = authorization
    data = None
    if upload:
        data, mime = image
        ext = {"image/jpeg": "jpg", "image/png": "png"}[mime]
        headers.update(
            {"Content-Type": mime, "Content-Disposition": f'attachment; filename="article-{uuid.uuid4().hex}.{ext}"'}
        )
    elif post is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(post, ensure_ascii=False).encode()
    sent = False
    try:
        start = time.monotonic()
        ctx = ssl.create_default_context()
        family, address = resolve(host)
        with (
            closing(dial(family, address)) as raw,
            ctx.wrap_socket(raw, server_hostname=host) as secured,
            closing(http.client.HTTPSConnection(host, 443, timeout=6, context=ctx)) as conn,
        ):
            conn.auto_open = False
            conn.sock = secured
            sent = write
            conn.request("POST" if write else "GET", target, body=data, headers=headers)
            with conn.getresponse() as response:
                status = response.status
                if status in (401, 403):
                    raise WordPressError("permission" if status == 403 else "auth")
                if status == 429:
                    raise WordPressError("limited")
                expected = 201 if write and route in ("media", "posts") else 200
                if (
                    status != expected
                    or response.headers.get_content_type() != "application/json"
                    or response.getheader("Content-Encoding", "identity") != "identity"
                ):
                    raise WordPressError("unknown" if sent else "site")
                payload = bytearray()
                while chunk := response.read1(32768):
                    payload.extend(chunk)
                    if len(payload) > 2_000_000 or time.monotonic() - start > 14:
                        raise WordPressError("unknown" if sent else "site")
                result = json.loads(payload.decode("utf8"))
                if not isinstance(result, dict):
                    raise WordPressError("unknown" if sent else "site")
                return result
    except WordPressError:
        raise
    except Exception:
        raise WordPressError("unknown" if sent else "site") from None


def identifier(value):
    if type(value) is not int or not 0 < value < 10**18:
        raise WordPressError()
    return value


@sensitive_variables()
def credentials(user, password):
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,60}", user) or not re.fullmatch(
        r"(?:[A-Za-z0-9]{4} ?){5}[A-Za-z0-9]{4}", password
    ):
        raise WordPressError("password")
    return "Basic " + base64.b64encode((user + ":" + password.replace(" ", "")).encode()).decode("ascii")


@sensitive_variables()
def identify(site, authorization):
    try:
        info = call(site, "")
        if (
            canonical(info["home"]) != site
            or canonical(info["url"]) != site
            or "wp/v2" not in info["namespaces"]
            or not all("POST" in info["routes"][k]["methods"] for k in ("/wp/v2/posts", "/wp/v2/media"))
        ):
            raise WordPressError("site")
        if not info.get("authentication", {}).get("application-passwords"):
            raise WordPressError("password")
        user = call(site, ME, authorization)
        author = identifier(user["id"])
        if not all(
            user.get("capabilities", {}).get(k) is True for k in ("edit_posts", "publish_posts", "upload_files")
        ):
            raise WordPressError("permission")
        proof = call(site, INTRO, authorization)
        if not uuid.UUID(proof["uuid"]).int:
            raise WordPressError("auth")
        return author, str(uuid.UUID(proof["uuid"]))
    except (ValueError, TypeError, AttributeError, KeyError):
        raise WordPressError("site") from None


def media_url(site, value):
    # Never fetch a URL from a response or put a foreign resource in an article.
    prefix = canonical(site) + "/"
    if (
        not isinstance(value, str)
        or not value.startswith(prefix)
        or len(value) > 1500
        or not re.fullmatch(r"[A-Za-z0-9_./-]+", value[len(prefix) :])
        or any(k in ("", ".", "..") for k in value[len(prefix) :].split("/"))
    ):
        raise WordPressError("unknown")
    return value
