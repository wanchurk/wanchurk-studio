"""Threads conversation pages. Only accept replies under the authenticated user's own posts."""

import hashlib
import json
import re
from datetime import datetime

from .exceptions import MessagingError
from .types import InboxMessage

API = "https://graph.threads.com/v1.0"


def object_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,34}", value):
        raise MessagingError("Invalid Threads object ID.")
    return value


def link(value):
    if (
        isinstance(value, str)
        and len(value) <= 500
        and re.fullmatch(r"https://(?:www[.])?threads[.](?:com|net)/@[A-Za-z0-9_.]+/post/[A-Za-z0-9_-]+/?", value)
    ):
        return value
    return ""


def read(provider, token, path, fields, **params):
    response = provider._request(
        "GET", f"{API}/{path}", access_token=token, params={"fields": fields, **params}, timeout=8
    )
    data = response.json()
    if response.status_code != 200 or not isinstance(data, dict) or "error" in data:
        raise MessagingError("Threads could not confirm this request.")
    return data


def identity(provider, token):
    me = read(provider, token, "me", "id,username")
    owner = object_id(me.get("id"))
    if owner != provider.credentials.get("threads_user_id") or not me.get("username"):
        raise MessagingError("Check the connected Threads account.")
    return owner, me["username"].casefold()


def incoming(reply, root, owner, handle):
    key = object_id(reply.get("id"))
    parent = object_id((reply.get("replied_to") or {}).get("id"))
    if (
        (reply.get("root_post") or {}).get("id") != root["id"]
        or key in (root["id"], parent)
        or reply.get("is_reply") is not True
    ):
        raise MessagingError("Invalid Threads reply context.")
    name = reply.get("username") or ""
    if not isinstance(reply.get("is_reply_owned_by_me"), bool):
        raise MessagingError("Threads did not identify the reply owner.")
    if reply["is_reply_owned_by_me"] or not name or name.casefold() == handle:
        return None
    stamp = datetime.fromisoformat(reply["timestamp"])
    if stamp.tzinfo is None:
        raise MessagingError("Threads reply has no time zone.")
    extra = {
        "post_id": root["id"],
        "parent_id": parent,
        "threads_owner": owner,
        "comment_id": key,
        "sender_handle": name,
        "permalink_url": link(reply.get("permalink")),
        "root_url": link(root.get("permalink")),
        "hide_status": reply.get("hide_status"),
        "has_replies": reply.get("has_replies"),
    }
    return InboxMessage(
        platform_message_id=key,
        sender_id=name,
        sender_name=name,
        text=reply.get("text") or "",
        timestamp=stamp,
        extra=extra,
    )


PAGE_BUDGET = 8
REPLY_FIELDS = (
    "id,text,username,timestamp,is_reply,is_reply_owned_by_me,root_post,replied_to,permalink,has_replies,hide_status"
)


class ThreadsBatch(list[InboxMessage]):
    next_page_token = ""

    def __init__(self):
        super().__init__()
        self.answered: set[tuple[str, str]] = set()


def _cursor(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_+.=/~-]{1,2048}", value):
        raise MessagingError("Invalid Threads page cursor.")
    return value


class ThreadsCursorError(MessagingError):
    """Resume from the head next poll, without claiming a completed scan."""


def _position(path, after):
    # Never retain pagination links or access tokens for cycle detection.
    return hashlib.sha256(f"{path}:{after}".encode()).hexdigest()


def _next(data, after):
    paging = data.get("paging") or {}
    if not paging.get("next"):
        return ""
    try:
        result = _cursor((paging.get("cursors") or {}).get("after"))
    except MessagingError as exc:
        raise ThreadsCursorError("Threads returned an invalid continuation.") from exc
    if result == after:
        raise ThreadsCursorError("Threads pagination did not advance.")
    return result


def collect(provider, token, since=None, page_token=None):
    # Visit old posts too. A recent reply can belong to a years-old post.
    # The cursor stores only root IDs, validated links and opaque after values.
    owner, handle = identity(provider, token)
    state = json.loads(page_token) if page_token else {"owner": owner, "posts": "", "pending": [], "comments": ""}
    if state["owner"] != owner:
        raise MessagingError("Threads account changed during pagination.")
    pending = state["pending"]
    seen = set(state.pop("visited", []))
    messages: dict[str, InboxMessage] = {}
    batch = ThreadsBatch()
    if pending:
        batch.answered.update((pending[0]["id"], object_id(key)) for key in state.pop("answered", []))
    for _ in range(PAGE_BUDGET):
        stream = "comments" if pending else "posts"
        after = _cursor(state[stream]) if state[stream] else ""
        path = object_id(pending[0]["id"]) + "/conversation" if pending else "me/threads"
        position = _position(path, after)
        if position in seen:
            raise ThreadsCursorError("Repeated Threads page.")
        seen.add(position)
        params = {"limit": 50, "reverse": "false"} if pending else {"limit": 25}
        if after:
            params["after"] = after
        page = read(provider, token, path, REPLY_FIELDS if pending else "id,owner,has_replies,permalink", **params)
        if not isinstance(page.get("data"), list):
            raise MessagingError("Threads returned an incomplete page.")
        state[stream] = _next(page, after)
        if pending:
            for item in page["data"]:
                msg = incoming(item, pending[0], owner, handle)
                if item["is_reply_owned_by_me"]:
                    parent = item["replied_to"]["id"]
                    if parent != pending[0]["id"]:
                        batch.answered.add((pending[0]["id"], parent))
                if msg and (since is None or msg.timestamp >= since):
                    previous = messages.get(msg.platform_message_id)
                    if previous and any(previous.extra[k] != msg.extra[k] for k in ("post_id", "parent_id")):
                        raise MessagingError("Inconsistent Threads reply context.")
                    messages[msg.platform_message_id] = msg
            if not state[stream]:
                pending.pop(0)
        else:
            for post in page["data"]:
                if (post.get("owner") or {}).get("id") != owner:
                    raise MessagingError("Wrong Threads post owner.")
                if post.get("has_replies") is not False:
                    pending.append({"id": object_id(post.get("id")), "permalink": link(post.get("permalink"))})
        if not pending and not state["posts"]:
            break
    else:
        # If a newer, owned response came first, remember its direct parent
        # until the rest of that conversation is read, even across restarts.
        # At the exact budget boundary the following page may already have
        # been visited, including by a different worker in an earlier cycle.
        following = object_id(pending[0]["id"]) + "/conversation" if pending else "me/threads"
        cursor = state["comments"] if pending else state["posts"]
        if _position(following, cursor) in seen or len(seen) >= 4096:
            raise ThreadsCursorError("Threads scan did not converge.")
        state["visited"] = sorted(seen)
        if pending and state["comments"]:
            state["answered"] = sorted(key for root, key in batch.answered if root == pending[0]["id"])
        batch.next_page_token = json.dumps(state, separators=(",", ":"))
    batch.extend(messages.values())
    return batch


UNKNOWN = "Delivery unconfirmed. Check Threads before sending another reply."


class ThreadsUnknownError(MessagingError):
    """The publication may have succeeded. Never retry this operation blindly."""


def _submit(provider, token, path, data):
    response = provider._request("POST", f"{API}/{path}", access_token=token, data=data, timeout=10)
    obj = response.json()
    if response.status_code != 200 or "error" in obj:
        raise MessagingError("Threads rejected this request.")
    return object_id(obj.get("id"))


def deliver(provider, token, comment_id, text, extra):
    import time

    from .exceptions import APIError, RateLimitError
    from .types import ReplyResult

    key = object_id(comment_id)
    root = object_id(extra.get("post_id"))
    if not text.strip() or len(text) > provider.max_caption_length:
        raise MessagingError("A Threads reply must contain 1 to 500 characters.")
    owner, handle = identity(provider, token)
    if key != extra.get("comment_id") or owner != extra.get("threads_owner"):
        raise MessagingError("Check the original Threads reply and account.")
    post = read(provider, token, root, "id,owner")
    if post.get("id") != root or (post.get("owner") or {}).get("id") != owner:
        raise MessagingError("The original Threads post is not yours.")
    target = read(provider, token, key, REPLY_FIELDS)
    if (
        target.get("id") != key
        or target.get("hide_status") != "NOT_HUSHED"
        or not incoming(target, post, owner, handle)
        or target["replied_to"]["id"] != extra.get("parent_id")
    ):
        raise MessagingError("This Threads reply is no longer available.")
    container = _submit(
        provider,
        token,
        f"{owner}/threads",
        {"media_type": "TEXT", "text": text, "reply_to_id": key, "auto_publish_text": "false"},
    )
    if container in {owner, key, root}:
        raise MessagingError("Invalid Threads container.")
    for attempt in range(3):
        status = read(provider, token, container, "status").get("status")
        if status == "FINISHED":
            break
        if status == "PUBLISHED":
            raise ThreadsUnknownError(UNKNOWN)
        if status != "IN_PROGRESS" or attempt == 2:
            raise MessagingError("Threads could not prepare this reply.")
        time.sleep(1)
    try:
        published = _submit(provider, token, f"{owner}/threads_publish", {"creation_id": container})
    except RateLimitError:
        raise MessagingError("Threads rate limit reached. Try again later.") from None
    except APIError as exc:
        if exc.status_code in (400, 401, 403, 404, 422):
            raise MessagingError("Threads declined this reply. Check your connection and permissions.") from None
        raise ThreadsUnknownError(UNKNOWN) from None
    except Exception:
        raise ThreadsUnknownError(UNKNOWN) from None
    try:
        if published in {container, key, root, owner}:
            raise ThreadsUnknownError(UNKNOWN)
        item = read(provider, token, published, "id,text,is_reply,is_reply_owned_by_me,root_post,replied_to")
        if (
            item.get("id") != published
            or item.get("is_reply") is not True
            or item.get("is_reply_owned_by_me") is not True
            or item["replied_to"]["id"] != key
            or item["root_post"]["id"] != root
            or item.get("text") != text
        ):
            raise ThreadsUnknownError(UNKNOWN)
    except Exception:
        raise ThreadsUnknownError(UNKNOWN) from None
    return ReplyResult(platform_message_id=published)
