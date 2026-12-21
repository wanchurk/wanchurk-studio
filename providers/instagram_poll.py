"""Keep both Instagram read streams observable without logging request details."""

import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from .meta_messaging import InstagramMessageBatch

logger = logging.getLogger(__name__)


@dataclass
class InstagramRead:
    since: dict[str, datetime | None] = field(default_factory=dict)
    batches: dict[str, list] = field(default_factory=dict, repr=False)
    dm_cursor: dict | None = field(default=None, repr=False)
    historical: bool = False
    resume_dm: bool = False
    initialized: set[str] = field(default_factory=set)
    history_start: dict[str, datetime] = field(default_factory=dict)
    cursors: dict[str, dict] = field(default_factory=dict, repr=False)
    next_pages: dict[str, dict | None] = field(default_factory=dict, repr=False)
    only: set[str] | None = None
    results: dict[str, tuple[datetime, str]] = field(default_factory=dict)


# Providers have an established two-argument fetch interface. Keep progress
# bound to this synchronous read only; never put it on a shared provider.
active_read: ContextVar[InstagramRead | None] = ContextVar("instagram_read", default=None)


def read_messages(channels, access_token, since, poll: InstagramRead | None):
    messages = InstagramMessageBatch()
    failures = []
    for channel, fetch in channels:
        if poll is not None and poll.only is not None and channel not in poll.only:
            continue
        if poll is not None and poll.resume_dm and channel != "dm":
            continue
        started = datetime.now(UTC)
        # Backfills can still provide their own cutoff. Routine reads only
        # resume from a complete, imported read of this same stream.
        cutoff = since if poll is None else poll.since.get(channel)
        if poll is not None and not poll.historical:
            if channel not in poll.initialized:
                cutoff = None
            elif cutoff and channel == "dm":
                cutoff -= timedelta(hours=1)
        try:
            context = active_read.set(poll)
            try:
                batch = fetch(access_token, cutoff)
            finally:
                active_read.reset(context)
            if poll is not None:
                poll.batches[channel] = list(batch)
            messages.extend(batch)
            outcome = "success"
            if isinstance(batch, InstagramMessageBatch):
                if poll is not None:
                    poll.next_pages[channel] = batch.poll_state
                if channel == "dm":
                    messages.poll_state = batch.poll_state
                    if poll is not None:
                        poll.dm_cursor = batch.poll_state
                outcome = batch.outcome
        except Exception as exc:
            failures.append(exc)
            outcome = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else "error"
            logger.warning("Instagram %s poll failed: error_type=%s", channel, type(exc).__name__)
        if poll is not None:
            poll.results[channel] = (started, outcome)
    # Keep the existing public provider contract, including which exception is
    # raised when neither stream returned messages or a continuation.
    if failures and not messages and messages.poll_state is None:
        raise failures[0]
    return messages
