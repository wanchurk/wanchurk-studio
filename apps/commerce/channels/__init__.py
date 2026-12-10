"""Channel adapters. Importing this package registers the built-in ones."""

from . import manual  # noqa: F401  (registers the shipped adapters)
from .base import (  # noqa: F401
    ChannelAdapter,
    ChannelError,
    DeliveryNotSupportedError,
    InboundConversation,
    InboundMessage,
    SyncResult,
    UnknownChannelError,
    available_channels,
    get_adapter,
    register,
)
