"""X OAuth and user-initiated posts only."""

import base64
import http.client
import json
import re
import time
from contextlib import suppress
from urllib.parse import urlencode

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from .base import SocialProvider
from .types import AuthType, MediaType, PostType

SCOPES = "tweet.read users.read tweet.write media offline.access"


class XProvider(SocialProvider):
    """Channel metadata only. OAuth and posting require a separate verified grant."""

    platform_name = "X (Twitter)"
    auth_type = AuthType.OAUTH2
    uses_pkce = True
    max_caption_length = 280

    @property
    def supported_post_types(self):
        return [PostType.TEXT, PostType.IMAGE, PostType.VIDEO, PostType.LINK]

    @property
    def supported_media_types(self):
        return [MediaType.JPEG, MediaType.PNG, MediaType.MP4]

    @property
    def required_scopes(self):
        return SCOPES.split()

    def get_profile(self, access_token):
        raise ValueError("Use the verified X connection.")

    def publish_post(self, access_token, content):
        raise ValueError("Use the X composer.")


class XError(Exception):
    def __init__(self, reason, wait=0):
        self.reason = reason
        self.wait = wait
        super().__init__(reason)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise XError("invalid")
    return value


def wait_seconds(response):
    values = [60]
    with suppress(TypeError, ValueError, OverflowError):
        values.append(int(response.getheader("Retry-After")) + 1)
    with suppress(TypeError, ValueError, OverflowError):
        values.append(int(response.getheader("x-rate-limit-reset")) - int(time.time()) + 1)
    return max(values)


@sensitive_variables()
def request(path, *, token=None, data=None, token_form=None, append=False, media_outcome=False):
    # Fixed origin, no redirects or retries. Never pass response bodies to exceptions.
    headers = {"Accept": "application/json", "User-Agent": "StudioPost/1.0"}
    body = None
    if token_form is not None:
        if path != "/2/oauth2/token":
            raise XError("invalid")
        client = settings.STUDIO_X_CLIENT_ID + ":" + settings.STUDIO_X_CLIENT_SECRET
        headers["Authorization"] = "Basic " + base64.b64encode(client.encode()).decode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(token_form).encode()
    else:
        headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    conn = None
    try:
        # The workspace may have been admitted before another request paused X.
        # Recheck at the transport boundary, including every video chunk and OAuth step.
        from apps.social_accounts.x_control import record_outcome, reserve

        conn = http.client.HTTPSConnection("api.x.com", timeout=9)
        ticket = reserve()
        if ticket is None:
            raise XError("blocked")
        conn.request("POST" if body is not None else "GET", path, body=body, headers=headers)
        response = conn.getresponse()
        status = response.status
        # No response or an indeterminate upstream result leaves the committed ticket in place.
        if type(status) is not int or status not in (
            200,
            201,
            202,
            204,
            400,
            401,
            402,
            403,
            404,
            409,
            413,
            415,
            422,
            429,
        ):
            raise XError("unavailable")
        if not record_outcome(ticket, credits=status == 402):
            raise XError("credits" if status == 402 else "control_unknown")
        if status == 429:
            raise XError("limited", wait_seconds(response))
        if status in (401, 402, 403):
            raise XError({401: "revoked", 402: "credits", 403: "forbidden"}[status])
        if status in (400, 404, 409, 413, 415, 422):
            raise XError("rejected")
        if path == "/2/tweets" and status != 201:
            raise XError("invalid")
        if status == 204 and append:
            return {}
        if status not in (200, 201) and not (media_outcome and status == 202):
            raise XError("unavailable")
        raw = response.read(131073)
        if len(raw) > 131072:
            raise XError("invalid")
        if not raw and append:
            return {}
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("errors") or value.get("error"):
            raise XError("invalid")
        if media_outcome:
            return status, value["data"]
        return value
    except XError:
        raise
    except Exception:
        raise XError("unavailable") from None
    finally:
        if conn:
            with suppress(Exception):
                conn.close()


@sensitive_variables()
def tokens(form):
    result = request("/2/oauth2/token", token_form=form)
    scope = result.get("scope")
    if not isinstance(scope, str) or set(scope.split()) != set(SCOPES.split()):
        raise XError("scope")
    ttl = result.get("expires_in")
    if str(result.get("token_type")).lower() != "bearer" or type(ttl) is not int or not 60 < ttl <= 86400:
        raise XError("invalid")
    access = result.get("access_token")
    refresh = result.get("refresh_token")
    if not all(isinstance(v, str) and re.fullmatch(r"[!-~]{10,4096}", v) for v in [access, refresh]):
        raise XError("revoked")
    return access, refresh, ttl


@sensitive_variables()
def exchange(flow, code):
    credentials = tokens(
        dict(grant_type="authorization_code", code=code, redirect_uri=flow.callback, code_verifier=flow.verifier)
    )
    user = request("/2/users/me", token=credentials[0])["data"]
    key = identifier(user.get("id"))
    handle = user.get("username")
    if not isinstance(handle, str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,15}", handle):
        raise XError("invalid")
    return key, handle, credentials


def media_result(outcome, expected=None, *, image=False):
    status, data = outcome
    uid = identifier(data.get("id"))
    if expected and uid != expected:
        raise XError("media_failed")
    info = data.get("processing_info")
    # Accepted is never proof of readiness. Only synchronous single-image uploads
    # may omit processing_info. Video must reach a confirmed succeeded state.
    if info is None:
        if image and status in (200, 201) and "processing_info" not in data:
            return uid, 0
        return uid, 15
    if not isinstance(info, dict) or info.get("error"):
        raise XError("media_failed")
    state = info.get("state")
    if state == "succeeded" and status in (200, 201):
        return uid, 0
    delay = info.get("check_after_secs", 15)
    if state not in ("pending", "in_progress", "succeeded") or type(delay) is not int or not 0 <= delay <= 3600:
        raise XError("media_failed")
    return uid, max(delay, 15)


@sensitive_variables()
def prepare_media(job, token):
    path = "/2/media/upload"
    if job.media_id:
        mid = identifier(job.media_id)
        result = request(path + "?media_id=" + mid + "&command=STATUS", token=token, media_outcome=True)
        return media_result(result, mid)
    blob = bytes(job.attachment)
    if job.mime in {"image/png", "image/jpeg"}:
        result = request(
            path,
            token=token,
            media_outcome=True,
            data={"media_category": "tweet_image", "media": base64.b64encode(blob).decode()},
        )
        return media_result(result, image=True)
    if job.mime != "video/mp4":
        raise XError("media_failed")
    result = request(
        path + "/initialize",
        token=token,
        data={"media_category": "tweet_video", "media_type": "video/mp4", "total_bytes": len(blob)},
    )
    mid = identifier(result["data"]["id"])
    chunk = 3 * 1024 * 1024
    for index, offset in enumerate(range(0, len(blob), chunk)):
        request(
            f"{path}/{mid}/append",
            token=token,
            append=True,
            data={"segment_index": index, "media": base64.b64encode(blob[offset : offset + chunk]).decode()},
        )
    return media_result(request(f"{path}/{mid}/finalize", token=token, data={}, media_outcome=True), mid)


@sensitive_variables()
def create(job, token):
    payload: dict[str, object] = {}
    if job.caption.strip():
        payload["text"] = job.caption
    if job.media_id:
        payload["media"] = {"media_ids": [identifier(job.media_id)]}
    return identifier(request("/2/tweets", token=token, data=payload)["data"]["id"])


@sensitive_variables()
def metrics(token, job):
    post = identifier(job.post_id)
    value = request("/2/tweets/" + post + "?tweet.fields=author_id,public_metrics", token=token)["data"]
    if value.get("id") != post or value.get("author_id") != job.remote_id:
        raise XError("invalid")
    keys = ("impression_count", "like_count", "retweet_count", "reply_count", "quote_count")
    result = {k: value["public_metrics"][k] for k in keys}
    if not all(type(v) is int and 0 <= v < 2**63 for v in result.values()):
        raise XError("invalid")
    return result
