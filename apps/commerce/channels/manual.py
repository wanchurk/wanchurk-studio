"""Adapters that ship with the core build.

``manual`` keeps the original hand-keyed flow working through the same ingest
path as everything else. Platform adapters (TikTok Shop, Amazon, ...) are added
once the corresponding API permission is granted; they only need to implement
``fetch`` / ``send_reply`` / ``parse_webhook``.
"""

from __future__ import annotations

from datetime import datetime

from .base import ChannelAdapter, InboundConversation, register


@register
class ManualAdapter(ChannelAdapter):
    """Conversations typed in by an operator; nothing to fetch, nothing to send."""

    channel = "manual"
    label = "Manual entry"

    def fetch(self, shop, *, since: datetime | None = None):
        return []


@register
class CsvAdapter(ChannelAdapter):
    """Order/conversation rows imported from a marketplace export.

    The parser is intentionally not implemented here: the column sets differ per
    platform and per export screen, so it lands with the first real file to map.
    """

    channel = "csv"
    label = "CSV import"

    def fetch(self, shop, *, since: datetime | None = None):
        return []


@register
class EmailAdapter(ChannelAdapter):
    """Buyer mail pulled over IMAP and answered over SMTP.

    Registered now so a shop can be pointed at a mailbox and the settings screen
    can list it; the IMAP client is wired in the follow-up step.
    """

    channel = "email"
    label = "Email (IMAP)"

    def fetch(self, shop, *, since: datetime | None = None):
        return []
