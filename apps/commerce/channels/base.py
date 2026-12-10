"""Channel adapter framework for the commerce inbox.

Every way a buyer conversation can reach a workspace is an adapter: manual
entry, a CSV export, an IMAP mailbox, or — once the platform grants access —
an official API. The core (models, ingest, triage UI) never learns a platform's
wire format; it only sees :class:`InboundConversation` objects and asks the
adapter to deliver replies.

Adding a platform later means writing one adapter and registering it:

    @register
    class TikTokShopAdapter(ChannelAdapter):
        channel = Shop.Channel.API

        def fetch(self, shop, since=None): ...
        def send_reply(self, shop, conversation, text): ...

Nothing in ``models.py``, ``ingest.py`` or the views changes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime


class ChannelError(Exception):
    """Base class for adapter failures that callers may show to an operator."""


class UnknownChannelError(ChannelError):
    """No adapter is registered for this channel value."""


class DeliveryNotSupportedError(ChannelError):
    """This channel can read but not write (CSV, read-only API scopes)."""


@dataclass(frozen=True)
class InboundMessage:
    """One message as the platform reported it."""

    body: str
    direction: str = "inbound"
    author_label: str = ""
    external_id: str = ""
    sent_at: datetime | None = None
    attachments: list = field(default_factory=list)


@dataclass(frozen=True)
class InboundConversation:
    """A conversation plus its messages, normalised away from any one platform."""

    subject: str
    messages: list[InboundMessage]
    external_id: str = ""
    buyer_label: str = ""
    order_reference: str = ""
    tags: list = field(default_factory=list)


@dataclass
class SyncResult:
    fetched: int = 0
    created: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class ChannelAdapter(ABC):
    """Read conversations in, write replies out.

    ``fetch`` is the pull path (CSV import, IMAP, API polling). ``parse_webhook``
    is the push path. Both return the same normalised shape, so ingest does not
    care which one produced it. Adapters that only read may leave ``send_reply``
    raising :class:`DeliveryNotSupportedError`.
    """

    #: Denormalised copy of ``Shop.Channel``; set on every subclass.
    channel: str = ""
    #: Human label for the settings screen.
    label: str = ""

    @abstractmethod
    def fetch(self, shop, *, since: datetime | None = None) -> Iterable[InboundConversation]:
        """Yield conversations the platform has that we have not ingested yet."""

    def parse_webhook(self, shop, *, raw_body: bytes, headers: dict) -> Iterable[InboundConversation]:
        """Turn a pushed payload into conversations, or raise on a bad signature."""
        raise DeliveryNotSupportedError(f"{self.channel} does not accept webhooks")

    def send_reply(self, shop, conversation, text: str):
        """Deliver a reply and return the stored :class:`ConversationMessage`."""
        raise DeliveryNotSupportedError(f"{self.channel} cannot send replies yet")

    def verify_signature(self, shop, *, raw_body: bytes, headers: dict) -> bool:
        """Checksum check for a pushed payload. Default: refuse."""
        return False


_REGISTRY: dict[str, ChannelAdapter] = {}


def register(cls):
    """Class decorator that makes an adapter discoverable by its channel."""
    if not getattr(cls, "channel", ""):
        raise ValueError(f"{cls.__name__} must set a channel")
    _REGISTRY[cls.channel] = cls()
    return cls


def get_adapter(channel: str) -> ChannelAdapter:
    try:
        return _REGISTRY[channel]
    except KeyError:
        raise UnknownChannelError(f"no adapter registered for channel {channel!r}") from None


def available_channels() -> dict[str, str]:
    """``{channel: label}`` for the settings screen."""
    return {key: adapter.label or key for key, adapter in _REGISTRY.items()}
