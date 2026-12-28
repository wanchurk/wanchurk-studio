"""Telegram Bot API. Never attach the deployment token to a provider or an account."""

import http.client
import json
import re
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from django.conf import settings

from .base import SocialProvider
from .exceptions import PublishError
from .types import AccountProfile, AuthType, MediaType, PostType, PublishResult


class UnavailableError(Exception):
    """No definitive API response. Do not retry a write."""


class RefusedError(Exception):
    """Definitive API rejection, or channel permissions do not match."""


class Bot:
    def call(self, method, params, *, files=None):
        from apps.social_accounts.telegram import enabled

        if not enabled() or method not in {"getChat", "getChatMember", "sendPhoto", "sendVideo", "sendMessage"}:
            raise RefusedError
        # Use httpx only as a multipart encoder. Neither its URL logger nor any
        # redirect/retry transport may see the token. Bound the response too.
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=35 if files else 4)
        try:
            if files:
                req = httpx.Request("POST", "https://api.telegram.org/", data=params, files=files)
                headers = {"Content-Type": req.headers["Content-Type"], "Content-Length": req.headers["Content-Length"]}
                body = req.stream
            else:
                headers = {"Content-Type": "application/json"}
                body = json.dumps(params).encode()
            conn.request("POST", f"/bot{settings.STUDIO_TELEGRAM_TOKEN}/{method}", body=body, headers=headers)
            response = conn.getresponse()
            result = json.loads(response.read(1024 * 1024))
            if isinstance(result, dict):
                if response.status == 200 and result.get("ok") is True and isinstance(result.get("result"), dict):
                    return result["result"]
                if (
                    response.status in (400, 401, 403, 404, 413, 429)
                    and result.get("ok") is False
                    and result.get("error_code") == response.status
                ):
                    # HTTP errors on reads (including a shared bot's 429) are not
                    # evidence that this particular administrator was removed.
                    if method.startswith("get"):
                        raise UnavailableError
                    raise RefusedError
        except RefusedError:
            raise
        except Exception:
            # In particular, discard exception chains containing token-bearing paths.
            pass
        finally:
            conn.close()
        raise UnavailableError

    def verify(self, channel, actor, bot):
        chat = self.call("getChat", {"chat_id": channel})
        if (
            chat.get("id") != channel
            or chat.get("type") != "channel"
            or not chat.get("title")
            or chat.get("is_direct_messages")
        ):
            raise RefusedError
        for uid in [bot, actor]:
            data = self.call("getChatMember", {"chat_id": channel, "user_id": uid})
            if not allowed(data, uid, bot):
                raise RefusedError
        handle = chat.get("username", "")
        if handle and not re.fullmatch("[A-Za-z0-9_]{1,64}", handle):
            raise RefusedError
        return AccountProfile(platform_id=str(channel), name=chat["title"][:94], handle=handle)


def allowed(data, uid, bot):
    user = data.get("user") or {}
    if user.get("id") != uid or user.get("is_bot") is not (uid == bot):
        return False
    if uid != bot and data.get("status") == "creator":
        return True
    if data.get("status") != "administrator" or data.get("can_post_messages") is not True:
        return False
    if uid != bot:
        return data.get("can_promote_members") is True
    return not any(
        v and k.startswith("can_") and k not in {"can_manage_chat", "can_post_messages", "can_be_edited"}
        for k, v in data.items()
    )


INVALID = "Telegram supports text and links or one JPEG, PNG or MP4. Check the file and caption length."
UNVERIFIED = "Telegram permissions could not be verified. Check the connection before trying again."
UNCERTAIN = (
    "Telegram delivery is unconfirmed. Check the channel. Automatic and manual retries for this post are blocked."
)
REJECTED = "Telegram declined this post. Check channel permissions and media before trying again."


class ChannelError(PublishError):
    def __init__(self, reason):
        super().__init__(reason, platform="Telegram", retryable=False)


def message_text(caption, link, media):
    text = caption or ""
    if link:
        if not isinstance(link, str) or any(ch.isspace() for ch in link):
            raise ChannelError(INVALID)
        try:
            parsed = urlsplit(link)
        except ValueError:
            raise ChannelError(INVALID) from None
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            raise ChannelError(INVALID)
        if link not in text.split():
            text = (text + "\n" if text else "") + link
    if (not media and not text.strip()) or len(text) > (1024 if media else 4096):
        raise ChannelError(INVALID)
    return text


def media_kind(filename, kind, size):
    suffix = Path(filename).suffix.lower()
    if kind == "image" and suffix in {".jpg", ".jpeg", ".png"} and size <= 10_000_000:
        return "sendPhoto", "photo", "image/png" if suffix == ".png" else "image/jpeg"
    if kind == "video" and suffix == ".mp4" and size <= 50_000_000:
        return "sendVideo", "video", "video/mp4"
    raise ChannelError(INVALID)


class TelegramProvider(SocialProvider):
    """A per-dispatch instance, bound only by the server's publish engine."""

    platform_name = "Telegram"
    auth_type = AuthType.MANAGED_BOT
    max_caption_length = 4096
    supported_post_types = [PostType.TEXT, PostType.LINK, PostType.IMAGE, PostType.VIDEO]
    supported_media_types = [MediaType.JPEG, MediaType.PNG, MediaType.MP4]
    required_scopes = ["can_post_messages"]
    delivery: object | None = None

    def get_profile(self, access_token):
        raise ChannelError(UNVERIFIED)

    def publish_post(self, access_token, content):
        from apps.social_accounts.telegram_delivery import dispatch

        if (
            self.delivery is None
            or access_token
            or len(content.media_files) != len(content.media_types)
            or len(content.media_files) > 1
        ):
            raise ChannelError(INVALID)
        text = message_text(content.text, content.link_url, bool(content.media_files))
        with ExitStack() as files:
            if not content.media_files:
                return dispatch(self.delivery, "sendMessage", {"text": text}, None, content.should_stop)
            path = Path(content.media_files[0])
            size = path.stat().st_size
            if not size:
                raise ChannelError(INVALID)
            method, field, mime = media_kind(path.name, content.media_types[0], size)
            stream = files.enter_context(path.open("rb"))
            return dispatch(
                self.delivery,
                method,
                {"caption": text},
                {field: ("post" + path.suffix.lower(), stream, mime)},
                content.should_stop,
            )


def check_result(channel, method, result):
    chat = result.get("chat") or {}
    mid = result.get("message_id")
    if chat.get("id") != channel or chat.get("type") != "channel" or type(mid) is not int or mid <= 0:
        raise UnavailableError
    if not result.get({"sendPhoto": "photo", "sendVideo": "video", "sendMessage": "text"}[method]):
        raise UnavailableError
    return PublishResult(platform_post_id=str(mid), extra={"telegram_message_id": mid})
