"""Bounded Instagram list traversal. Persist only the unfinished edges and their parent IDs."""

from __future__ import annotations

import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from .instagram_poll import active_read

PER_EDGE = 4
MAX_FOLLOWUPS = 75
MAX_PENDING = 1024
CHILD = {"media": "comments", "comments": "replies", "conversations": "messages"}


class InstagramPages:
    """Complete short edges inline. Carry the first unread page of each long edge.

    A nested cursor must not depend on its parent still appearing on a later
    first page. No raw link, bearer parameter, post text or sender is saved.
    The caller commits this checkpoint only after importing the returned rows.
    """

    def __init__(self, request, host, access_token, batch, *, channel, owner):
        self.request = request
        self.host = urlsplit(host).netloc
        self.access_token = access_token
        self.batch = batch
        self.root = "media" if channel == "comment" else "conversations"
        self.edges = {self.root, CHILD[self.root]}
        if channel == "comment":
            self.edges.add("replies")
        self.scope = [self.host, self.root, owner]
        current = active_read.get()
        state = current.cursors.get(channel, {}) if current else {}
        self.saved = state.get("edges", []) if state.get("scope") == self.scope else []
        self.queue: list[dict] = []
        self.remaining = MAX_FOLLOWUPS
        self.deadline = time.monotonic() + 20
        self.restart = False
        self.missing_replies = bool(self.saved and channel == "comment" and state.get("missing_replies"))

    def incomplete(self, reason, *, restart=False):
        self.restart |= restart
        if (
            self.batch.outcome == "success"
            or reason == "timeout"
            or (reason == "error" and self.batch.outcome == "partial")
        ):
            self.batch.outcome = reason

    def _link(self, url, edge):
        # A response's paging link can contain unrelated credentials. Never
        # forward, log or checkpoint its query string wholesale.
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != self.host
            or parsed.username is not None
            or parsed.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_.:-]+(?:/[A-Za-z0-9_.:-]+)*/?", parsed.path)
            or any(x in {".", ".."} for x in parsed.path.split("/"))
        ):
            raise ValueError("Invalid Instagram continuation")
        # Unparameterized comment pagination may be an opaque, same-origin
        # resource. All other continuations must match the expected edge.
        opaque = edge == "comments" and not parsed.query and "/" not in parsed.path.strip("/")
        if not opaque and not parsed.path.rstrip("/").endswith("/" + edge):
            raise ValueError("Wrong Instagram pagination edge")
        params: dict[str, str] = {}
        for name, value in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=32):
            if name not in {"after", "limit", "since", "until", "fields"}:
                continue
            if name in params or not value or len(value) > 4096 or "://" in value:
                raise ValueError("Invalid page parameter")
            if name in {"limit", "since", "until"} and not value.isdecimal():
                raise ValueError("Invalid page boundary")
            if name == "fields" and not re.fullmatch(r"[a-zA-Z0-9_,.(){}]+", value):
                raise ValueError("Invalid field selection")
            params[name] = value
        if parsed.query and "after" not in params:
            raise ValueError("Missing page cursor")
        return {"path": parsed.path, "params": params}

    def _url(self, link, edge):
        path = link["path"]
        query = urlencode(link["params"])
        url = "https://" + self.host + path + ("?" + query if query else "")
        if self._link(url, edge) != link:
            raise ValueError("Invalid page checkpoint")
        return url

    def _keep(self, edge, link, container, parent, reason):
        self.incomplete(reason)
        if len(self.queue) >= MAX_PENDING:
            # An oversized checkpoint is never silently truncated to success.
            self.restart = True
            return
        self.queue.append({"edge": edge, "link": link, "container": str(container.get("id") or ""), "parent": parent})

    def _items(self, first, edge, container, parent, link):
        page = first
        seen: set[str] = set()
        count = 0
        while True:
            if link is not None:
                url = self._url(link, edge)
                if url in seen:
                    self.incomplete("partial", restart=True)
                    return
                left = self.deadline - time.monotonic()
                if not self.remaining or count >= PER_EDGE or left <= 0:
                    self._keep(edge, link, container, parent, "timeout" if left <= 0 else "partial")
                    return
                seen.add(url)
                self.remaining -= 1
                try:
                    page = self.request("GET", url, access_token=self.access_token, timeout=min(10, left)).json()
                except (TimeoutError, httpx.TimeoutException):
                    self._keep(edge, link, container, parent, "timeout")
                    return
                except Exception:
                    self.incomplete("error", restart=True)
                    return
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                self.incomplete("error", restart=True)
                return
            count += 1
            yield from page["data"]
            paging = page.get("paging") or {}
            next_url = paging.get("next")
            if not next_url:
                return
            if not isinstance(next_url, str):
                self.incomplete("partial", restart=True)
                return
            try:
                link = self._link(next_url, edge)
            except ValueError:
                self.incomplete("partial", restart=True)
                return

    def _walk(self, first, edge, container, parent="", link=None):
        if edge not in self.edges:
            raise ValueError("Unexpected Instagram edge")
        for record in self._items(first, edge, container, parent, link):
            if not isinstance(record, dict):
                self.incomplete("error", restart=True)
                continue
            if edge in ("comments", "replies", "messages"):
                yield record, container, parent
            child = CHILD.get(edge)
            if child:
                # Even an excluded parent (for example our own comment) may
                # carry an inbound reply, so walk the child independently.
                thread = container if edge == "comments" else record
                parent_id = str(record.get("id") or "") if edge == "comments" else ""
                nested = record.get(child, {"data": []})
                yield from self._walk(nested, child, thread, parent_id)

    def records(self, first):
        if self.saved:
            for task in self.saved:
                yield from self._walk(None, task["edge"], {"id": task["container"]}, task["parent"], task["link"])
        else:
            yield from self._walk(first, self.root, {})
        # A field downgrade is a coverage gap, not a bad pagination link.
        # Carry it through every valid continuation, including a timed-out
        # fetch. Exhaustion permits a fresh root read, never a false success.
        if self.missing_replies:
            self.incomplete("partial")
        if self.queue and not self.restart:
            self.batch.poll_state = {"scope": self.scope, "edges": self.queue}
            if self.missing_replies:
                self.batch.poll_state["missing_replies"] = True
        elif self.saved or self.restart:
            self.batch.poll_state = {}
