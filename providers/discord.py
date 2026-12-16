"""Only Discord's incoming webhook capability. No arbitrary URLs or redirects."""

import http.client
import json
import math
import re
from contextlib import suppress
from urllib.parse import urlencode

from .base import SocialProvider
from .types import AuthType, MediaType, PostType


class DiscordProvider(SocialProvider):
    """Channel metadata only. OAuth and posting require a separate verified grant."""

    platform_name = "Discord"
    auth_type = AuthType.OAUTH2
    uses_pkce = True
    max_caption_length = 2000

    @property
    def supported_post_types(self):
        return [PostType.TEXT, PostType.IMAGE, PostType.VIDEO, PostType.LINK]

    @property
    def supported_media_types(self):
        return [
            MediaType.JPEG,
            MediaType.PNG,
            MediaType.GIF,
            MediaType.WEBP,
            MediaType.MP4,
            MediaType.MOV,
            MediaType.PDF,
        ]

    @property
    def required_scopes(self):
        return ["webhook.incoming"]

    def get_profile(self, access_token):
        raise ValueError("Discord channels do not use account access tokens.")

    def publish_post(self, access_token, content):
        raise ValueError("Use the Discord channel composer.")


class UnavailableError(Exception):
    """No usable reply. After a write the outcome is unknown."""


class RevokedError(Exception):
    pass


class RejectedError(Exception):
    pass


class LimitedError(Exception):
    def __init__(self, seconds, global_limit=False, *, deferred=False):
        self.deferred = deferred
        self.seconds = seconds
        self.global_limit = global_limit
        super().__init__()


def snowflake(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]{16,19}", value)) and int(value) < 2**64


def api(method, path, body=None, content_type="application/json"):
    # Neither HTTP client logging nor exception representations may expose the path.
    from django.utils import timezone

    from apps.social_accounts.discord import global_until

    # Also check between verify and send, during OAuth, and before reading a receipt.
    until = global_until()
    if until:
        raise LimitedError(max(1, math.ceil((until - timezone.now()).total_seconds())), True, deferred=True)
    conn = None
    try:
        conn = http.client.HTTPSConnection("discord.com", timeout=8)
        conn.request(
            method,
            path,
            body=body,
            headers={"Content-Type": content_type, "User-Agent": "StudioChannel/1.0", "Accept": "application/json"},
        )
        res = conn.getresponse()
        if res.status in (401, 403, 404):
            raise RevokedError
        if res.status in (400, 413, 415, 422):
            raise RejectedError
        if res.status == 429:
            wait = []
            glob = res.getheader("X-RateLimit-Global") == "true" or res.getheader("X-RateLimit-Scope") == "global"
            with suppress(Exception):
                wait.append(float(res.getheader("Retry-After")))
            with suppress(Exception):
                data = json.loads(res.read(8192))
                glob = glob or data.get("global") is True
                wait.append(float(data["retry_after"]))
            seconds = max((math.ceil(sec) for sec in wait if math.isfinite(sec) and sec > 0), default=60)
            raise LimitedError(seconds, glob)
        if res.status != 200:
            raise UnavailableError
        data = json.loads(res.read(512 * 1024))
        if not isinstance(data, dict):
            raise UnavailableError
        return data
    except (RevokedError, RejectedError, LimitedError, UnavailableError):
        raise
    except Exception:
        raise UnavailableError from None
    finally:
        if conn is not None:
            with suppress(Exception):
                conn.close()


def hook_path(hook_id, token):
    if not snowflake(hook_id) or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._-]{32,256}", token):
        raise RevokedError
    return f"/api/v10/webhooks/{hook_id}/{token}"


def check(data, client, guild, channel, hook):
    if not (
        isinstance(data, dict)
        and type(data.get("type")) is int
        and data["type"] == 1
        and all(snowflake(item) for item in (client, guild, channel, hook))
        and (data.get("application_id"), data.get("guild_id"), data.get("channel_id"), data.get("id"))
        == (client, guild, channel, hook)
    ):
        raise RevokedError


def verify(client, guild, channel, hook, token):
    data = api("GET", hook_path(hook, token))
    check(data, client, guild, channel, hook)
    if data.get("token", token) != token:
        raise RevokedError


def exchange(flow, code, guild):
    data = api(
        "POST",
        "/api/oauth2/token",
        urlencode(
            dict(
                client_id=flow.client_id,
                grant_type="authorization_code",
                code=code,
                code_verifier=flow.verifier,
                redirect_uri=flow.callback,
            )
        ).encode(),
        "application/x-www-form-urlencoded",
    )
    item = data.get("webhook")
    if data.get("scope") not in ("", "webhook.incoming") or not isinstance(item, dict):
        raise RejectedError
    channel, hook, token = item.get("channel_id"), item.get("id"), item.get("token")
    check(item, flow.client_id, guild, channel, hook)
    verify(flow.client_id, guild, channel, hook, token)
    return channel, hook, token


def send(grant, job):
    from uuid import uuid4

    payload = {"content": job.caption, "allowed_mentions": {"parse": []}, "tts": False}
    body = json.dumps(payload).encode()
    mime = "application/json"
    if job.size:
        boundary = uuid4().hex
        mime = "multipart/form-data; boundary=" + boundary
        meta = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json\r\n\r\n'
        ).encode()
        file_header = (
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{job.filename}"\r\nContent-Type: {job.mime}\r\n\r\n'
        ).encode()
        body = meta + body + file_header + bytes(job.attachment) + f"\r\n--{boundary}--\r\n".encode()
    result = api("POST", hook_path(grant.hook_id, grant.hook_token) + "?wait=true", body, mime)
    return receipt(grant, result)


def receipt(grant, data):
    if (
        not snowflake(data.get("id"))
        or data.get("channel_id") != grant.channel_id
        or data.get("webhook_id") != grant.hook_id
        or data.get("guild_id", grant.guild_id) != grant.guild_id
    ):
        raise UnavailableError
    return data["id"]


def confirm(grant, message_id):
    path = hook_path(grant.hook_id, grant.hook_token) + "/messages/" + message_id
    return receipt(grant, api("GET", path)) == message_id
