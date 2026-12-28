"""TikTok video uploads for inbox handoff. Not a Direct Post transport."""

import contextlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import parse_qsl, urlsplit

from django.views.decorators.debug import sensitive_variables

from .tiktok import MAX_SINGLE_CHUNK_SIZE

API = "open.tiktokapis.com"
UPLOAD_HOSTS = frozenset({"open-upload.tiktokapis.com", "open-upload.tiktokapis.us"})
INIT = "/v2/post/publish/inbox/video/init/"
FETCH = "/v2/post/publish/status/fetch/"
STATES = {
    "SEND_TO_USER_INBOX": "inbox",
    "PUBLISH_COMPLETE": "completed",
    "FAILED": "failed",
    "PROCESSING_UPLOAD": "processing",
}


class InboxError(Exception):
    """Only fixed classifications cross the transport boundary."""

    def __init__(self, reason="unknown"):
        self.reason = reason
        super().__init__(reason)


class CredentialDeniedError(InboxError):
    """Explicit bearer/scope denial, not lack of access to one publish ID."""

    def __init__(self):
        super().__init__("authorization")


def _public(address):
    ip = ipaddress.ip_address(address)
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or getattr(ip, "ipv4_mapped", None)
        or getattr(ip, "sixtofour", None)
        or getattr(ip, "teredo", None)
        or getattr(ip, "scope_id", None)
    )


def _connect(host, timeout):
    # Pin the validated numeric address; preserve the hostname for SNI and certificate verification.
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers or not all(
        af in (socket.AF_INET, socket.AF_INET6) and addr[1] == 443 and _public(addr[0]) for af, _, _, _, addr in answers
    ):
        raise InboxError("destination")
    af, kind, protocol, _, address = answers[0]
    ctx = ssl.create_default_context()
    with socket.socket(af, kind, protocol) as sock:
        sock.settimeout(timeout)
        sock.connect(address)
        peer = sock.getpeername()
        if peer[:2] != address[:2]:
            raise InboxError("destination")
        return ctx.wrap_socket(sock, server_hostname=host)


@sensitive_variables()
def _exchange(host, method, path, headers, body):
    # One explicit request. No proxies, ambient cookies, redirects, URL logging or automatic retries.
    if not (
        (method == "POST" and host == API and path in (INIT, FETCH))
        or (method == "PUT" and host in UPLOAD_HOSTS and "Authorization" not in headers)
    ):
        raise InboxError("destination")
    try:
        with contextlib.closing(http.client.HTTPSConnection(host, timeout=30)) as conn:
            conn.set_debuglevel(0)
            conn.auto_open = False
            conn.sock = _connect(host, 30 if method == "PUT" else 9)
            conn.request(method, path, body=body, headers=headers)
            with conn.getresponse() as response:
                if method == "PUT":
                    return response.status, b""
                data = response.read(65537)
                if len(data) <= 65536:
                    return response.status, data
    except InboxError:
        raise
    except Exception:
        pass
    raise InboxError()


@sensitive_variables()
def _post(token, path, data):
    if not token:
        raise InboxError("authorization")
    try:
        status_code, raw = _exchange(
            API,
            "POST",
            path,
            {"Content-Type": "application/json; charset=UTF-8", "Authorization": "Bearer " + token},
            json.dumps(data).encode(),
        )
        if status_code == 429:
            raise InboxError("limited")
        if status_code >= 500 or 300 <= status_code < 400:
            raise InboxError()
        try:
            result = json.loads(raw)
            code = result["error"]["code"]
        except (ValueError, KeyError, TypeError):
            if status_code == 401:
                raise InboxError("authorization") from None
            raise
        if code in (
            "scope_not_authorized",
            "access_token_invalid",
            "scope_permission_missed",
            "access_token_expired",
        ):
            raise CredentialDeniedError()
        if status_code == 401 or code == "token_not_authorized_for_specified_publish_id":
            raise InboxError("authorization")
        if code in ("rate_limit_exceeded", "spam_risk_too_many_pending_share", "spam_risk_too_many_posts"):
            raise InboxError("limited")
        if code in ("invalid_param", "spam_risk_user_banned_from_posting", "url_ownership_unverified"):
            raise InboxError("rejected")
        if status_code == 200 and code == "ok" and isinstance(result.get("data"), dict):
            return result["data"]
    except InboxError:
        raise
    except Exception:
        pass
    raise InboxError()


def valid_id(key):
    return isinstance(key, str) and bool(re.fullmatch(r"v_inbox_file~[A-Za-z0-9._~-]{1,51}", key))


@sensitive_variables()
def initialize(token, size):
    if type(size) is not int or not 0 < size <= MAX_SINGLE_CHUNK_SIZE:
        raise InboxError("material")
    data = _post(
        token,
        INIT,
        {"source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}},
    )
    handle = data.get("publish_id")
    if not valid_id(handle):
        raise InboxError()
    # Persist the handle before inspecting or using the ephemeral destination.
    return handle, data.get("upload_url")


@sensitive_variables()
def _destination(url):
    try:
        if (
            isinstance(url, str)
            and len(url) <= 256
            and re.fullmatch(r"https://[a-z0-9.-]+/video/\?[!-~]+", url)
            and not any(c in url for c in ("#", "\\"))
        ):
            parts = urlsplit(url)
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
            if (
                parts.netloc in UPLOAD_HOSTS
                and parts.path == "/video/"
                and len(pairs) == len(dict(pairs))
                and all(dict(pairs).get(key) for key in ("upload_id", "upload_token"))
            ):
                return parts.netloc, parts.path + "?" + parts.query
    except ValueError:
        pass
    raise InboxError("destination")


@sensitive_variables()
def upload(url, body, mime):
    host, target = _destination(url)
    size = len(body)
    if mime not in ("video/mp4", "video/quicktime") or not 0 < size <= MAX_SINGLE_CHUNK_SIZE:
        raise InboxError("material")
    headers = {"Content-Type": mime, "Content-Length": str(size), "Content-Range": f"bytes 0-{size - 1}/{size}"}
    code, _ = _exchange(host, "PUT", target, headers, body)
    if code != 201:
        raise InboxError("limited" if code == 429 else "unknown")


@sensitive_variables()
def status(token, key):
    if not valid_id(key):
        raise InboxError()
    data = _post(token, FETCH, {"publish_id": key})
    if data.get("publish_id", key) != key:
        raise InboxError()
    state = data.get("status")
    if state == "FAILED":
        reason = data.get("fail_reason")
        if reason == "auth_removed":
            return "authorization"
        if reason in ("spam_risk_too_many_posts", "spam_risk_too_many_pending_share"):
            return "limited"
    if isinstance(state, str) and state in STATES:
        return STATES[state]
    raise InboxError()
