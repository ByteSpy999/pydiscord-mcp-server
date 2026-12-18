"""Tests for the in-Discord chat interface."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from pydiscord_mcp_server.chat.agent import ChatAgent
from pydiscord_mcp_server.chat.providers import (
    ChatProvider,
    ChatRouter,
    ProviderError,
    ProviderReply,
    ToolCall,
)
from pydiscord_mcp_server.chat.registry import ToolRegistry, ToolRegistryError
from pydiscord_mcp_server.chat.safety import RateLimiter, is_confirmation
from pydiscord_mcp_server.config import Settings

BOT_ID = 999
ALLOWED_USER = 111
OTHER_USER = 222


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeTool:
    def __init__(
        self,
        name: str,
        *,
        destructive: bool = False,
        result: str = "ok",
    ) -> None:
        self.name = name
        self.description = f"{name} tool"
        self.inputSchema = {"type": "object", "properties": {}}
        self.annotations = SimpleNamespace(destructive_hint=destructive)
        self.calls: list[dict[str, Any]] = []
        self.result = result

    async def run(
        self, arguments: dict[str, Any], context: Any, convert_result: bool = False
    ) -> Any:
        self.calls.append(arguments)
        return [SimpleNamespace(text=self.result)]


class FakeManager:
    def __init__(self, tools: list[FakeTool]) -> None:
        self._tools = {tool.name: tool for tool in tools}

    def list_tools(self) -> list[FakeTool]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> FakeTool | None:
        return self._tools.get(name)


def make_mcp(tools: list[FakeTool]) -> Any:
    return SimpleNamespace(_tool_manager=FakeManager(tools))


class FakeProvider:
    name = "fake"
    model = "fake-model"

    def __init__(self, replies: list[ProviderReply]) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict[str, Any]]] = []

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> ProviderReply:
        self.calls.append(list(messages))
        return self.replies.pop(0)


class FakeMessage:
    def __init__(
        self,
        content: str,
        *,
        author_id: int = ALLOWED_USER,
        bot: bool = False,
        guild_id: int | None = 500,
        channel_id: int = 700,
        mentions: tuple[int, ...] = (BOT_ID,),
        reference: Any = None,
    ) -> None:
        self.id = 1234
        self.content = content
        self.author = SimpleNamespace(id=author_id, bot=bot, display_name="tester")
        self.guild = None if guild_id is None else SimpleNamespace(id=guild_id)
        self.channel = SimpleNamespace(id=channel_id, fetch_message=self._fetch)
        self.mentions = [SimpleNamespace(id=value) for value in mentions]
        self.reference = reference
        self.replies: list[str] = []

    async def _fetch(self, _message_id: int) -> Any:
        return None

    async def reply(self, content: str, **kwargs: Any) -> None:
        self.replies.append(content)


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "discord_token": "x" * 40,
        "chat_enabled": True,
        "chat_allowed_user_ids": [str(ALLOWED_USER)],
        "chat_api_key": "test-key",
        "chat_rate_limit_per_minute": 5,
        "chat_rate_limit_per_hour": 40,
        "chat_max_tool_calls": 3,
        "chat_timeout_seconds": 10,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def make_agent(
    *,
    provider: FakeProvider,
    tools: list[FakeTool] | None = None,
    settings: Settings | None = None,
    allow_destructive: bool = False,
) -> ChatAgent:
    resolved = settings or make_settings()
    registry = ToolRegistry(
        make_mcp(tools or [FakeTool("list_guilds")]), allow_destructive=allow_destructive
    )
    router = ChatRouter([provider])  # type: ignore[list-item]
    return ChatAgent(
        settings=resolved,
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=router,
        registry=registry,
    )


# --------------------------------------------------------------------------- #
# Provider
# --------------------------------------------------------------------------- #
def _transport(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_provider_parses_content_and_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        assert request.headers["authorization"] == "Bearer secret-key"
        return httpx.Response(
            200,
            json={
                "model": "m1",
                "choices": [
                    {
                        "message": {
                            "content": "hello",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "list_guilds", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ],
            },
        )

    client = _transport(handler)
    provider = ChatProvider(name="groq", model="m1", api_key="secret-key", client=client)
    reply = await provider.complete([{"role": "user", "content": "hi"}], [{"type": "function"}])
    assert reply.content == "hello"
    assert reply.tool_calls[0].name == "list_guilds"
    assert reply.tool_calls[0].arguments == {}
    assert reply.model == "m1"
    await client.aclose()


@pytest.mark.asyncio
async def test_provider_error_hides_key_and_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid key secret-key"})

    client = _transport(handler)
    provider = ChatProvider(name="groq", model="m1", api_key="secret-key", client=client)
    with pytest.raises(ProviderError) as caught:
        await provider.complete([{"role": "user", "content": "hi"}])
    assert "secret-key" not in str(caught.value)
    assert "401" in str(caught.value)
    await client.aclose()


def test_provider_requires_key_and_model() -> None:
    with pytest.raises(ProviderError):
        ChatProvider(name="groq", model="m1", api_key="")
    with pytest.raises(ProviderError):
        ChatProvider(name="groq", model="", api_key="key")
    with pytest.raises(ProviderError):
        ChatProvider(name="nope", model="m1", api_key="key")


def test_provider_switch_uses_configured_base_url() -> None:
    provider = ChatProvider(name="freemodel", model="some-model", api_key="key")
    assert provider.base_url == "https://freemodel.in/v1"
    custom = ChatProvider(name="custom", model="m", api_key="k", base_url="https://example.test/v1")
    assert custom.base_url == "https://example.test/v1"


# --------------------------------------------------------------------------- #
# Safety
# --------------------------------------------------------------------------- #
def test_rate_limiter_enforces_minute_and_hour() -> None:
    limiter = RateLimiter(per_minute=2, per_hour=3)
    assert limiter.allow("u", now=0.0)
    assert limiter.allow("u", now=1.0)
    assert not limiter.allow("u", now=2.0)
    assert limiter.allow("u", now=61.0)
    assert not limiter.allow("u", now=62.0)


def test_rate_limiter_zero_budgets_mean_unlimited() -> None:
    limiter = RateLimiter(per_minute=0, per_hour=0)
    assert all(limiter.allow("u", now=float(index)) for index in range(50))


def test_confirmation_words() -> None:
    assert is_confirmation("أكد")
    assert is_confirmation("اكد")
    assert is_confirmation("confirm please")
    assert not is_confirmation("اعمل حاجة تانية")


# --------------------------------------------------------------------------- #
# Tool registry
# --------------------------------------------------------------------------- #
def test_registry_hides_destructive_tools_by_default() -> None:
    registry = ToolRegistry(
        make_mcp([FakeTool("list_guilds"), FakeTool("delete_channel", destructive=True)])
    )
    names = [schema["function"]["name"] for schema in registry.schemas()]
    assert names == ["list_guilds"]
    assert registry.is_destructive("delete_channel")


def test_registry_exposes_destructive_tools_when_allowed() -> None:
    registry = ToolRegistry(
        make_mcp([FakeTool("list_guilds"), FakeTool("delete_channel", destructive=True)]),
        allow_destructive=True,
    )
    names = [schema["function"]["name"] for schema in registry.schemas()]
    assert "delete_channel" in names


@pytest.mark.asyncio
async def test_destructive_runs_without_confirmation_when_enabled() -> None:
    tool = FakeTool("delete_channel", destructive=True, result="deleted")
    provider = FakeProvider(
        [
            ProviderReply(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="delete_channel", arguments={"channel_id": "1"}),
                ),
                raw_tool_calls=(
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "delete_channel", "arguments": "{}"},
                    },
                ),
            ),
            ProviderReply(content="اتحذفت"),
        ]
    )
    settings = make_settings(chat_allow_destructive=True, chat_confirm_destructive=False)
    agent = ChatAgent(
        settings=settings,
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=ChatRouter([provider]),  # type: ignore[list-item]
        registry=ToolRegistry(make_mcp([tool]), allow_destructive=True),
    )
    message = FakeMessage(f"<@{BOT_ID}> احذف القناة")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(10):
        await asyncio.sleep(0)
    assert tool.calls == [{"channel_id": "1"}]
    assert message.replies == ["اتحذفت"]


@pytest.mark.asyncio
async def test_registry_refuses_destructive_call() -> None:
    tool = FakeTool("delete_channel", destructive=True)
    registry = ToolRegistry(make_mcp([tool]))
    result = await registry.call("delete_channel", {"channel_id": "1"})
    assert result.startswith("BLOCKED_DESTRUCTIVE")
    assert tool.calls == []


@pytest.mark.asyncio
async def test_registry_calls_safe_tool() -> None:
    tool = FakeTool("list_guilds", result="Vexa Test")
    registry = ToolRegistry(make_mcp([tool]))
    assert await registry.call("list_guilds", {}) == "Vexa Test"
    assert tool.calls == [{}]


def test_registry_requires_tool_manager() -> None:
    with pytest.raises(ToolRegistryError):
        ToolRegistry(SimpleNamespace())


# --------------------------------------------------------------------------- #
# Agent guards
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_agent_ignores_unlisted_user() -> None:
    provider = FakeProvider([ProviderReply(content="should not happen")])
    agent = make_agent(provider=provider)
    message = FakeMessage(f"<@{BOT_ID}> hello", author_id=OTHER_USER)
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert message.replies == []
    assert provider.calls == []


@pytest.mark.asyncio
async def test_agent_ignores_message_without_mention() -> None:
    provider = FakeProvider([ProviderReply(content="nope")])
    agent = make_agent(provider=provider)
    message = FakeMessage("hello there", mentions=())
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert message.replies == []
    assert provider.calls == []


@pytest.mark.asyncio
async def test_agent_ignores_dm_and_bots() -> None:
    provider = FakeProvider([])
    agent = make_agent(provider=provider)
    dm = FakeMessage(f"<@{BOT_ID}> hi", guild_id=None)
    from_bot = FakeMessage(f"<@{BOT_ID}> hi", bot=True)
    await agent.on_discord_message(dm)  # type: ignore[arg-type]
    await agent.on_discord_message(from_bot)  # type: ignore[arg-type]
    assert dm.replies == [] and from_bot.replies == []


@pytest.mark.asyncio
async def test_agent_answers_allowed_user() -> None:
    provider = FakeProvider([ProviderReply(content="السيرفر اسمه Vexa Test")])
    agent = make_agent(provider=provider, tools=[FakeTool("list_guilds", result="Vexa Test")])
    message = FakeMessage(f"<@{BOT_ID}> ايه اسم السيرفر؟")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(5):
        await asyncio.sleep(0)
    assert message.replies == ["السيرفر اسمه Vexa Test"]


@pytest.mark.asyncio
async def test_agent_rate_limits_second_request() -> None:
    provider = FakeProvider([ProviderReply(content="ok")])
    agent = make_agent(provider=provider, settings=make_settings(chat_rate_limit_per_minute=1))
    first = FakeMessage(f"<@{BOT_ID}> hi")
    await agent.on_discord_message(first)  # type: ignore[arg-type]
    for _ in range(5):
        await asyncio.sleep(0)
    second = FakeMessage(f"<@{BOT_ID}> hi again", channel_id=701)
    await agent.on_discord_message(second)  # type: ignore[arg-type]
    assert second.replies and "طلبات كتير" in second.replies[0]


@pytest.mark.asyncio
async def test_agent_blocks_destructive_tool_and_says_so() -> None:
    tools = [FakeTool("list_guilds"), FakeTool("delete_channel", destructive=True)]
    provider = FakeProvider(
        [
            ProviderReply(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="delete_channel", arguments={"channel_id": "1"}),
                ),
                raw_tool_calls=(
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "delete_channel", "arguments": '{"channel_id": "1"}'},
                    },
                ),
            ),
            ProviderReply(content="مش هحذف قناة من هنا."),
        ]
    )
    agent = make_agent(provider=provider, tools=tools)
    message = FakeMessage(f"<@{BOT_ID}> احذف القناة")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(8):
        await asyncio.sleep(0)
    assert tools[1].calls == []  # never executed
    assert message.replies == ["مش هحذف قناة من هنا."]
    tool_messages = [m for m in provider.calls[1] if m.get("role") == "tool"]
    assert tool_messages and tool_messages[0]["content"].startswith("BLOCKED_DESTRUCTIVE")


@pytest.mark.asyncio
async def test_agent_executes_safe_tool() -> None:
    tool = FakeTool("list_guilds", result="Vexa Test")
    provider = FakeProvider(
        [
            ProviderReply(
                content="",
                tool_calls=(ToolCall(id="c1", name="list_guilds", arguments={}),),
                raw_tool_calls=(
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "list_guilds", "arguments": "{}"},
                    },
                ),
            ),
            ProviderReply(content="عندك سيرفر واحد: Vexa Test"),
        ]
    )
    agent = make_agent(provider=provider, tools=[tool])
    message = FakeMessage(f"<@{BOT_ID}> ايه السيرفرات؟")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(8):
        await asyncio.sleep(0)
    assert tool.calls == [{}]
    assert message.replies == ["عندك سيرفر واحد: Vexa Test"]


@pytest.mark.asyncio
async def test_agent_reports_provider_failure_without_details() -> None:
    class BrokenProvider:
        name = "groq"
        model = "m"

        async def complete(self, messages: Any, tools: Any = None) -> ProviderReply:
            raise ProviderError("groq rejected the request (401)")

    agent = make_agent(provider=BrokenProvider())  # type: ignore[arg-type]
    message = FakeMessage(f"<@{BOT_ID}> hi")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(8):
        await asyncio.sleep(0)
    assert message.replies
    assert "401" not in message.replies[0]
    assert "مش رادة" in message.replies[0]


def test_strip_mention_and_chunking() -> None:
    agent = make_agent(provider=FakeProvider([]))
    assert agent.strip_mention(f"<@{BOT_ID}>  hello   world ") == "hello world"
    long_text = "x" * 5000
    chunks = agent._chunks(long_text)
    assert len(chunks) == 2
    assert all(len(chunk) <= 1900 for chunk in chunks)


# --------------------------------------------------------------------------- #
# Construction from settings
# --------------------------------------------------------------------------- #
def test_from_settings_returns_none_without_allowlist() -> None:
    settings = make_settings(chat_allowed_user_ids=[])
    assert ChatAgent.from_settings(settings, make_mcp([]), SimpleNamespace()) is None


def test_from_settings_returns_none_without_key() -> None:
    settings = make_settings(chat_api_key=None)
    assert ChatAgent.from_settings(settings, make_mcp([]), SimpleNamespace()) is None


def test_from_settings_returns_none_when_disabled() -> None:
    settings = make_settings(chat_enabled=False)
    assert ChatAgent.from_settings(settings, make_mcp([]), SimpleNamespace()) is None


def test_from_settings_builds_agent() -> None:
    settings = make_settings()
    agent = ChatAgent.from_settings(
        settings, make_mcp([FakeTool("list_guilds")]), SimpleNamespace()
    )
    assert agent is not None
    assert agent.router.name == "groq"
    assert agent.router.model == "openai/gpt-oss-120b"
    assert "list_guilds" in agent._system_prompt()


def test_settings_chat_defaults_are_off() -> None:
    settings = Settings(_env_file=None, discord_token="x" * 40)
    assert settings.chat_enabled is False
    assert settings.chat_allow_destructive is False
    assert settings.chat_allowed_user_ids == []
    assert settings.chat_max_tool_calls == 200
    assert settings.chat_confirm_destructive is False
    assert settings.chat_rate_limit_per_minute == 0
    assert settings.chat_timeout_seconds == 600.0


def test_settings_parse_allowed_ids_from_json() -> None:
    settings = Settings(
        _env_file=None,
        discord_token="x" * 40,
        chat_allowed_user_ids=json.dumps(["123", "456"]),
    )
    assert settings.chat_allowed_user_ids == ["123", "456"]


# --------------------------------------------------------------------------- #
# Automatic fallback between providers
# --------------------------------------------------------------------------- #
class FailingProvider:
    name = "groq"
    model = "primary"

    def __init__(self, status: int | None = 429) -> None:
        self.status = status
        self.calls = 0

    async def complete(self, messages: Any, tools: Any = None) -> ProviderReply:
        self.calls += 1
        raise ProviderError("groq rejected the request (429).", status=self.status)


class WorkingProvider:
    name = "freemodel"
    model = "backup"

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages: Any, tools: Any = None) -> ProviderReply:
        self.calls += 1
        return ProviderReply(content="answered by backup", model=self.model)


@pytest.mark.asyncio
async def test_router_falls_back_on_rate_limit() -> None:
    primary = FailingProvider(status=429)
    backup = WorkingProvider()
    router = ChatRouter([primary, backup])  # type: ignore[list-item]
    reply = await router.complete([{"role": "user", "content": "hi"}])
    assert reply.content == "answered by backup"
    assert primary.calls == 1 and backup.calls == 1


@pytest.mark.asyncio
async def test_router_keeps_primary_when_it_works() -> None:
    backup = WorkingProvider()
    router = ChatRouter([WorkingProvider(), backup])  # type: ignore[list-item]
    reply = await router.complete([{"role": "user", "content": "hi"}])
    assert reply.content == "answered by backup"
    assert backup.calls == 0


@pytest.mark.asyncio
async def test_router_raises_when_every_provider_fails() -> None:
    router = ChatRouter([FailingProvider(), FailingProvider(500)])  # type: ignore[list-item]
    with pytest.raises(ProviderError) as caught:
        await router.complete([{"role": "user", "content": "hi"}])
    assert "all providers failed" in str(caught.value)


@pytest.mark.asyncio
async def test_agent_answers_through_fallback() -> None:
    primary = FailingProvider(status=429)
    backup = WorkingProvider()
    agent = ChatAgent(
        settings=make_settings(),
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=ChatRouter([primary, backup]),  # type: ignore[list-item]
        registry=ToolRegistry(make_mcp([FakeTool("list_guilds")])),
    )
    message = FakeMessage(f"<@{BOT_ID}> hi")
    await agent.on_discord_message(message)  # type: ignore[arg-type]
    for _ in range(8):
        await asyncio.sleep(0)
    assert message.replies == ["answered by backup"]


def test_from_settings_builds_fallback_chain() -> None:
    settings = make_settings(
        chat_fallback_provider="freemodel",
        chat_fallback_model="some-free-model",
        chat_fallback_api_key="backup-key",
    )
    agent = ChatAgent.from_settings(
        settings, make_mcp([FakeTool("list_guilds")]), SimpleNamespace()
    )
    assert agent is not None
    assert [p.name for p in agent.router.providers] == ["groq", "freemodel"]


# --------------------------------------------------------------------------- #
# Parallel conversations
# --------------------------------------------------------------------------- #
class SlowProvider:
    name = "slow"
    model = "m"

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.answered: list[str] = []

    async def complete(self, messages: Any, tools: Any = None) -> ProviderReply:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            text = messages[-1]["content"]
            self.answered.append(text)
            return ProviderReply(content=f"re:{text}")
        finally:
            self.active -= 1


@pytest.mark.asyncio
async def test_different_channels_run_in_parallel() -> None:
    provider = SlowProvider(delay=0.05)
    agent = ChatAgent(
        settings=make_settings(chat_max_concurrent=5),
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=ChatRouter([provider]),  # type: ignore[list-item]
        registry=ToolRegistry(make_mcp([FakeTool("list_guilds")])),
    )
    first = FakeMessage(f"<@{BOT_ID}> one", channel_id=801)
    second = FakeMessage(f"<@{BOT_ID}> two", channel_id=802)
    await agent.on_discord_message(first)  # type: ignore[arg-type]
    await agent.on_discord_message(second)  # type: ignore[arg-type]
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert provider.peak == 2
    assert first.replies and second.replies


@pytest.mark.asyncio
async def test_same_channel_is_serialized_not_rejected() -> None:
    provider = SlowProvider(delay=0.02)
    agent = ChatAgent(
        settings=make_settings(chat_max_concurrent=5),
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=ChatRouter([provider]),  # type: ignore[list-item]
        registry=ToolRegistry(make_mcp([FakeTool("list_guilds")])),
    )
    first = FakeMessage(f"<@{BOT_ID}> a", channel_id=810)
    second = FakeMessage(f"<@{BOT_ID}> b", channel_id=810)
    await agent.on_discord_message(first)  # type: ignore[arg-type]
    await agent.on_discord_message(second)  # type: ignore[arg-type]
    for _ in range(40):
        await asyncio.sleep(0.01)
    assert provider.peak == 1
    assert first.replies[0].startswith("re:a") and second.replies[0].startswith("re:b")


@pytest.mark.asyncio
async def test_global_cap_replies_busy_instead_of_hanging() -> None:
    provider = SlowProvider(delay=0.2)
    agent = ChatAgent(
        settings=make_settings(chat_max_concurrent=1, chat_max_queue=0),
        client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),  # type: ignore[arg-type]
        router=ChatRouter([provider]),  # type: ignore[list-item]
        registry=ToolRegistry(make_mcp([FakeTool("list_guilds")])),
    )
    first = FakeMessage(f"<@{BOT_ID}> a", channel_id=820)
    second = FakeMessage(f"<@{BOT_ID}> b", channel_id=821)
    await agent.on_discord_message(first)  # type: ignore[arg-type]
    await agent.on_discord_message(second)  # type: ignore[arg-type]
    for _ in range(40):
        await asyncio.sleep(0.01)
    assert second.replies and "طلبات كتير" in second.replies[0]
    assert first.replies[0].startswith("re:a")
