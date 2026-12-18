"""In-Discord chat interface: mention the bot, it answers and may call MCP tools."""

from .agent import ChatAgent
from .providers import ChatProvider, ProviderError, ProviderReply, ToolCall
from .registry import ToolRegistry
from .safety import RateLimiter

__all__ = [
    "ChatAgent",
    "ChatProvider",
    "ProviderError",
    "ProviderReply",
    "RateLimiter",
    "ToolCall",
    "ToolRegistry",
]
