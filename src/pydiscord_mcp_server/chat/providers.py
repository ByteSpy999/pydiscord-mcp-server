"""Switchable chat providers behind one OpenAI-compatible request shape.

Every supported provider speaks the same `POST {base_url}/chat/completions`
protocol, so switching provider is a configuration change, never a code change.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Verified against each provider's public documentation on 2026-12-18.
PROVIDER_BASE_URLS: dict[str, str] = {
    "groq": "https://api.groq.com/openai/v1",
    "freemodel": "https://freemodel.in/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openrouter": "https://openrouter.ai/api/v1",
}

DEFAULT_MODELS: dict[str, str] = {
    "groq": "openai/gpt-oss-120b",
}

# Groq's free tier meters tokens per model, so a second Groq model with its own
# budget rescues a rate limit on the first without another account or key.
GROQ_BACKUP_MODEL = "llama-3.3-70b-versatile"

MAX_TOKENS = 1200
TEMPERATURE = 0.2


class ProviderError(Exception):
    """A provider failure safe to log and to show the user.

    It never carries the API key, request headers or the raw response body.
    """

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ProviderReply:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    raw_tool_calls: tuple[dict[str, Any], ...] = field(default=())
    model: str = ""


class ChatProvider:
    """One OpenAI-compatible chat-completions endpoint."""

    def __init__(
        self,
        *,
        name: str,
        model: str,
        api_key: str,
        base_url: str | None = None,
        timeout: float = 45.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved = base_url or PROVIDER_BASE_URLS.get(name)
        if not resolved:
            raise ProviderError(f"Unknown provider '{name}': set CHAT_BASE_URL for it.")
        if not model:
            raise ProviderError(f"No model configured for provider '{name}': set CHAT_MODEL.")
        if not api_key:
            raise ProviderError("No API key configured: set CHAT_API_KEY.")
        self.name = name
        self.model = model
        self.base_url = resolved.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._client = client

    @property
    def api_key(self) -> str:
        """Internal use only: never log, render or return this value."""
        return self._api_key

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ProviderReply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}/chat/completions"
        try:
            if self._client is not None:
                response = await self._client.post(url, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            raise ProviderError(f"{self.name} timed out.", status=None) from None
        except httpx.HTTPError:
            raise ProviderError(f"{self.name} is unreachable.", status=None) from None

        if response.status_code >= 400:
            # A short machine-readable reason helps; the body may echo request content,
            # so only the error code/message fields are kept, truncated.
            detail = ""
            try:
                body = response.json()
                error = body.get("error") if isinstance(body, dict) else None
                if isinstance(error, dict):
                    detail = str(error.get("message") or error.get("code") or "")
                elif isinstance(error, str):
                    detail = error
            except ValueError:
                detail = ""
            suffix = f" reason={detail[:160]}" if detail else ""
            logger.warning(
                "chat_event=provider_http_error provider=%s status=%s%s",
                self.name,
                response.status_code,
                suffix,
            )
            raise ProviderError(
                f"{self.name} rejected the request ({response.status_code}).",
                status=response.status_code,
                retryable=response.status_code in (408, 409, 425, 429)
                or response.status_code >= 500,
            )
        try:
            body = response.json()
            message = body["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError(f"{self.name} returned an unusable response.") from None

        calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []
        for entry in message.get("tool_calls") or ():
            function = entry.get("function") or {}
            name = function.get("name")
            if not isinstance(name, str) or not name:
                continue
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            calls.append(ToolCall(id=str(entry.get("id") or name), name=name, arguments=arguments))
            raw.append(entry)

        content = message.get("content") or ""
        if not isinstance(content, str):
            content = ""
        return ProviderReply(
            content=content,
            tool_calls=tuple(calls),
            raw_tool_calls=tuple(raw),
            model=str(body.get("model") or self.model),
        )


def build_provider(
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    timeout: float = 45.0,
) -> ChatProvider:
    return ChatProvider(
        name=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
    )


class ChatRouter:
    """Ordered providers with automatic failover.

    The first provider that answers wins; a rate limit, timeout or transport
    error moves the same request to the next one without the user noticing.
    """

    def __init__(self, providers: list[ChatProvider]) -> None:
        if not providers:
            raise ProviderError("No chat provider configured.")
        self.providers = providers

    @property
    def name(self) -> str:
        return self.providers[0].name

    @property
    def model(self) -> str:
        return self.providers[0].model

    def describe(self) -> str:
        return " -> ".join(f"{item.name}:{item.model}" for item in self.providers)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ProviderReply:
        failures: list[str] = []
        for index, provider in enumerate(self.providers):
            try:
                reply = await provider.complete(messages, tools)
            except ProviderError as error:
                failures.append(f"{provider.name}: {error}")
                logger.warning(
                    "chat_event=provider_failed provider=%s status=%s retryable=%s",
                    provider.name,
                    error.status,
                    error.retryable,
                )
                if not error.retryable or index == len(self.providers) - 1:
                    continue
                logger.info(
                    "chat_event=provider_fallback from=%s to=%s",
                    provider.name,
                    self.providers[index + 1].name,
                )
                continue
            if index > 0:
                logger.info("chat_event=provider_served provider=%s", provider.name)
            return reply
        raise ProviderError("all providers failed: " + "; ".join(failures))
