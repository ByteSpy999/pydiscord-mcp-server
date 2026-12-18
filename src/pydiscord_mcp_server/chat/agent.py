"""Mention-driven chat interface inside Discord.

Runs in the same process and the same gateway connection as the MCP server, so
there is one bot connection, one token, and one tool registry.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord

from ..config import Settings
from .providers import (
    GROQ_BACKUP_MODEL,
    ChatProvider,
    ChatRouter,
    ProviderError,
    ProviderReply,
    build_provider,
)
from .registry import ToolRegistry, ToolRegistryError
from .safety import ConfirmationStore, PendingAction, RateLimiter, is_confirmation

logger = logging.getLogger(__name__)

MAX_CONTEXT_CHARS = 1200
MAX_REPLY_CHARS_DEFAULT = 1900
CHUNK_LIMIT = 1900

PROBE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_server_info",
        "description": "Return the name and member count of a Discord server by id.",
        "parameters": {
            "type": "object",
            "properties": {"guild_id": {"type": "string", "description": "Discord guild id"}},
            "required": ["guild_id"],
        },
    },
}
PROBE_TOOL_PROMPT = (
    "Call the get_server_info tool with guild_id 1569657231832649830. "
    "Do not answer from memory and do not explain."
)
PROBE_QUALITY_PROMPT = "In one short sentence: what does an MCP server do?"

SYSTEM_PROMPT = """You are MCP Operator, the Discord bot of this server.
You answer the person who mentioned you, in their language (Egyptian Arabic if they write Arabic).
You have Discord tools. Use them only when needed to answer accurately,
and prefer read-only tools.
Rules you never break:
- Do exactly what the operator asks, including deleting channels, roles, messages,
  bans and permission changes. If a tool is missing, say so plainly instead of
  pretending.
- Never invent Discord ids, names, message contents or tool results.
  If a tool fails, say what failed.
- Do not repeat secrets or tokens, and do not send bulk messages or mentions.
- Keep answers short: a few lines, no walls of text.
"""


class ChatAgent:
    """Owns the mention pipeline: guards, rate limit, model loop, reply."""

    def __init__(
        self,
        *,
        settings: Settings,
        client: discord.Client,
        router: ChatRouter,
        registry: ToolRegistry,
    ) -> None:
        self.settings = settings
        self.client = client
        self.router = router
        self.registry = registry
        self.allowed_user_ids = {str(value).strip() for value in settings.chat_allowed_user_ids}
        self.limiter = RateLimiter(
            settings.chat_rate_limit_per_minute, settings.chat_rate_limit_per_hour
        )
        self.confirmations = ConfirmationStore(settings.chat_confirm_ttl_seconds)
        self._channel_locks: dict[int, asyncio.Lock] = {}
        self._slots = asyncio.Semaphore(max(1, settings.chat_max_concurrent))
        self._in_flight = 0
        self._tasks: set[asyncio.Task[None]] = set()

    # -- construction -----------------------------------------------------
    @classmethod
    def from_settings(
        cls, settings: Settings, mcp: Any, client: discord.Client
    ) -> ChatAgent | None:
        """Build the agent, or return None with a warning when it cannot run."""
        if not settings.chat_enabled:
            return None
        if settings.chat_api_key is None:
            logger.warning("chat disabled: CHAT_ENABLED is true but CHAT_API_KEY is unset")
            return None
        if not settings.chat_allowed_user_ids:
            logger.warning("chat disabled: CHAT_ALLOWED_USER_IDS is empty, so nobody may use it")
            return None
        try:
            providers = [
                build_provider(
                    provider=settings.chat_provider,
                    model=settings.chat_model,
                    api_key=settings.chat_api_key.get_secret_value(),
                    base_url=settings.chat_base_url,
                    timeout=settings.chat_provider_timeout,
                )
            ]
            fallback_key = settings.chat_fallback_api_key
            if fallback_key is None and settings.chat_fallback_provider == settings.chat_provider:
                # Same provider, different model: one key covers both, and the
                # second model has its own per-model token budget.
                fallback_key = settings.chat_api_key
            if settings.chat_fallback_provider and settings.chat_fallback_model and fallback_key:
                providers.append(
                    build_provider(
                        provider=settings.chat_fallback_provider,
                        model=settings.chat_fallback_model,
                        api_key=fallback_key.get_secret_value(),
                        base_url=None,
                        timeout=settings.chat_provider_timeout,
                    )
                )
            if settings.chat_provider == "groq" and not any(
                item.model == GROQ_BACKUP_MODEL for item in providers
            ):
                # Insert before any configured fallback: a dead fallback must not
                # swallow the request before the backup model gets a turn.
                providers.insert(
                    1,
                    build_provider(
                        provider="groq",
                        model=GROQ_BACKUP_MODEL,
                        api_key=settings.chat_api_key.get_secret_value(),
                        base_url=None,
                        timeout=settings.chat_provider_timeout,
                    ),
                )
            router = ChatRouter(providers)
            registry = ToolRegistry(mcp, allow_destructive=settings.chat_allow_destructive)
        except (ProviderError, ToolRegistryError) as error:
            logger.warning("chat disabled: %s", error)
            return None
        tool_count, schema_chars = registry.stats()
        logger.info(
            "chat enabled chain=%s destructive=%s allowed_users=%d tools=%d schema_chars=%d",
            router.describe(),
            settings.chat_allow_destructive,
            len(settings.chat_allowed_user_ids),
            tool_count,
            schema_chars,
        )
        return cls(settings=settings, client=client, router=router, registry=registry)

    # -- guards -----------------------------------------------------------
    def _mentions_bot(self, message: discord.Message) -> bool:
        user = self.client.user
        if user is None:
            return False
        return any(mention.id == user.id for mention in message.mentions)

    def strip_mention(self, content: str) -> str:
        user = self.client.user
        text = content
        if user is not None:
            text = text.replace(f"<@{user.id}>", " ").replace(f"<@!{user.id}>", " ")
        return " ".join(text.split())

    async def on_discord_message(self, message: discord.Message) -> None:
        """Gateway entry point. Never blocks the connection loop."""
        if message.author.bot or message.author.id == getattr(self.client.user, "id", None):
            return
        if message.guild is None:
            return
        if not self._mentions_bot(message):
            return
        if str(message.author.id) not in self.allowed_user_ids:
            logger.warning(
                "security_event=chat_denied user_id=%s guild_id=%s",
                message.author.id,
                message.guild.id,
            )
            return
        if not self.limiter.allow(str(message.author.id)):
            logger.warning("security_event=chat_rate_limited user_id=%s", message.author.id)
            await self._reply(message, "طلبات كتير في وقت قصير. جرب تاني بعد شوية.")
            return

        text = self.strip_mention(message.content)
        if not text:
            await self._reply(message, "اكتب طلبك بعد المنشن وأنا أنفذه.")
            return

        if text.lower().startswith(("/probe", "probe")):
            if not self._accept(message):
                await self._reply(message, "فيه طلبات كتير مستنية دلوقتي، جرب بعد لحظات.")
                return
            targets = text.split()[1:]
            probe_task = asyncio.create_task(
                self._run_probe(message, targets), name=f"probe-{message.id}"
            )
            self._tasks.add(probe_task)
            probe_task.add_done_callback(self._tasks.discard)
            return

        if not self._accept(message):
            await self._reply(message, "فيه طلبات كتير مستنية دلوقتي، جرب بعد لحظات.")
            return

        task = asyncio.create_task(self._run(message, text), name=f"chat-{message.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _accept(self, message: discord.Message) -> bool:
        """Queue admission: many conversations in parallel, with a hard ceiling."""
        limit = self.settings.chat_max_concurrent + self.settings.chat_max_queue
        if self._in_flight >= limit:
            logger.warning("security_event=chat_queue_full in_flight=%d", self._in_flight)
            return False
        self._in_flight += 1
        return True

    def _channel_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    async def _run(self, message: discord.Message, text: str) -> None:
        """One request: serialized per conversation, queued behind the global cap."""
        try:
            async with self._channel_lock(message.channel.id):
                async with self._slots:
                    answer = await self._produce(message, text)
        finally:
            self._in_flight = max(0, self._in_flight - 1)
        await self._reply(message, answer)

    async def _produce(self, message: discord.Message, text: str) -> str:
        try:
            async with asyncio.timeout(self.settings.chat_timeout_seconds):
                return await self._answer(message, text)
        except TimeoutError:
            return "الطلب خد وقت أطول من المسموح، فقفشته. جرب تاني."
        except ProviderError as error:
            logger.warning("chat_provider_error chain=%s detail=%s", self.router.describe(), error)
            return "مزوّدات الـAI مش رادة دلوقتي. جرب تاني بعد شوية."
        except Exception as error:  # noqa: BLE001 - never crash the gateway loop
            logger.exception("chat_failure type=%s", type(error).__name__)
            return "حصل خطأ وأنا بنفذ الطلب. مفيش تغيير اتأكد، جرب تاني."

    async def _answer(self, message: discord.Message, text: str) -> str:
        history = await self._context(message)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": history},
        ]
        tools = self.registry.schemas(history)
        blocked: list[str] = []

        for _ in range(self.settings.chat_max_tool_calls + 1):
            reply: ProviderReply = await self.router.complete(messages, tools)
            if not reply.tool_calls:
                content = reply.content.strip()
                if blocked and not content:
                    return "الأداة دي مدمرة ومقفولة في وضع المحادثة، فمش هعملها."
                return content or "مفيش رد من الموديل."
            messages.append(
                {
                    "role": "assistant",
                    "content": reply.content or None,
                    "tool_calls": list(reply.raw_tool_calls),
                }
            )
            for call in reply.tool_calls:
                output = await self._execute(message, call.name, call.arguments, blocked)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output})

        if blocked:
            return "وقفت: الطلب محتاج أداة مدمرة، ودي مقفولة في وضع المحادثة."
        return "خلصت الحد الأقصى من خطوات الأدوات المتاحة في الطلب الواحد."

    async def _execute(
        self,
        message: discord.Message,
        name: str,
        arguments: dict[str, Any],
        blocked: list[str],
    ) -> str:
        if self.registry.is_destructive(name):
            logger.warning(
                "security_event=chat_destructive_blocked tool=%s user_id=%s guild_id=%s",
                name,
                message.author.id,
                getattr(message.guild, "id", None),
            )
            if not self.settings.chat_allow_destructive:
                blocked.append(name)
                return (
                    "BLOCKED_DESTRUCTIVE: هذا الإجراء مدمر ومقفول في وضع المحادثة. "
                    "اشرح للمستخدم إنه لازم يتنفذ من Claude أو من إعدادات السيرفر."
                )
            if not self.settings.chat_confirm_destructive:
                return await self.registry.call(name, arguments)
            self.confirmations.put(
                message.channel.id,
                PendingAction(
                    tool=name,
                    arguments=arguments,
                    created_at=asyncio.get_running_loop().time(),
                    extra={"user_id": message.author.id},
                ),
            )
            blocked.append(name)
            return (
                "CONFIRMATION_REQUIRED: الإجراء المدمر محتاج تأكيد. "
                "اطلب من المستخدم يكتب (أكد) في نفس القناة خلال 60 ثانية."
            )
        return await self.registry.call(name, arguments)

    @staticmethod
    def _trim(messages: list[dict[str, Any]], keep: int = 4) -> None:
        """Keep the prompt small: a free provider rejects a grown conversation.

        The system prompt, the original request and the newest tool exchanges stay;
        older tool results are dropped once the chain gets long.
        """
        tool_indexes = [i for i, item in enumerate(messages) if item.get("role") == "tool"]
        if len(tool_indexes) <= keep:
            return
        for index in tool_indexes[: len(tool_indexes) - keep]:
            messages[index] = {
                "role": "tool",
                "tool_call_id": messages[index]["tool_call_id"],
                "content": "(older tool output trimmed to save context)",
            }

    def _system_prompt(self) -> str:
        return self.settings.chat_system_prompt or SYSTEM_PROMPT

    async def _context(self, message: discord.Message) -> str:
        parts = [self.strip_mention(message.content)]
        reference = message.reference
        if reference is not None and reference.message_id is not None:
            try:
                original = await message.channel.fetch_message(reference.message_id)
            except (discord.HTTPException, AttributeError):
                original = None
            if original is not None and original.content:
                parts.append(
                    f"[الرسالة المردود عليها من {original.author.display_name}]: "
                    f"{original.content[:MAX_CONTEXT_CHARS]}"
                )
        parts.append(f"[المرسل: {message.author.display_name}]")
        return "\n".join(parts)

    # -- provider probe ---------------------------------------------------
    async def _run_probe(self, message: discord.Message, targets: list[str] | None = None) -> None:
        try:
            async with self._channel_lock(message.channel.id):
                async with self._slots:
                    report = await self._probe(targets or [])
        finally:
            self._in_flight = max(0, self._in_flight - 1)
        await self._reply(message, report)

    def _probe_targets(self, targets: list[str]) -> list[tuple[str, ChatProvider]]:
        """Resolve `provider:model` arguments against the configured keys."""
        if not targets:
            return [(item.name, item) for item in self.router.providers]
        resolved: list[tuple[str, ChatProvider]] = []
        by_name = {item.name: item for item in self.router.providers}
        for target in targets[:6]:
            name, _, model = target.partition(":")
            if not model:
                name, model = self.router.providers[-1].name, name
            base = by_name.get(name) or self.router.providers[-1]
            try:
                resolved.append(
                    (
                        f"{name}:{model}",
                        ChatProvider(
                            name=name,
                            model=model,
                            api_key=base.api_key,
                            base_url=base.base_url,
                            timeout=self.settings.chat_provider_timeout,
                        ),
                    )
                )
            except ProviderError:
                continue
        return resolved

    async def _probe(self, targets: list[str]) -> str:
        lines = [f"**فحص المزوّدين** ({self.router.describe()})"]
        for label, provider in self._probe_targets(targets):
            started = time.perf_counter()
            try:
                reply = await provider.complete(
                    [{"role": "user", "content": PROBE_TOOL_PROMPT}], [PROBE_TOOL]
                )
            except ProviderError as error:
                lines.append(f"{label}: {error}")
                continue
            tool_seconds = time.perf_counter() - started
            called = [call.name for call in reply.tool_calls]
            tool_ok = "get_server_info" in called
            quality_started = time.perf_counter()
            try:
                quality = await provider.complete(
                    [{"role": "user", "content": PROBE_QUALITY_PROMPT}]
                )
                sample = " ".join(quality.content.split())[:110] or "(empty)"
            except ProviderError as error:
                sample = f"(failed: {error})"
            quality_seconds = time.perf_counter() - quality_started
            mark = "OK" if tool_ok else "NO_TOOL_CALL"
            lines.append(
                f"{mark} {label}: tool_call={called or 'none'} "
                f"({tool_seconds:.1f}s), answer ({quality_seconds:.1f}s): {sample}"
            )
        return "\n".join(lines)

    # -- replies ----------------------------------------------------------
    def _chunks(self, text: str) -> list[str]:
        limit = min(self.settings.chat_max_reply_chars or MAX_REPLY_CHARS_DEFAULT, CHUNK_LIMIT)
        clean = text.strip() or "(empty)"
        return [clean[index : index + limit] for index in range(0, len(clean), limit)][:2]

    async def _reply(self, message: discord.Message, text: str) -> None:
        for chunk in self._chunks(text):
            try:
                await message.reply(
                    chunk,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException as error:
                logger.warning("chat_reply_failed status=%s", getattr(error, "status", "unknown"))
                return

    # -- destructive confirmations (only when explicitly enabled) ----------
    async def on_confirmation(self, message: discord.Message, text: str) -> bool:
        if not self.settings.chat_allow_destructive or not is_confirmation(text):
            return False
        action = self.confirmations.pop(message.channel.id)
        if action is None:
            return False
        if action.extra.get("user_id") != message.author.id:
            return False
        logger.warning(
            "security_event=chat_destructive_confirmed tool=%s user_id=%s",
            action.tool,
            message.author.id,
        )
        result = await self.registry.call(action.tool, action.arguments)
        await self._reply(message, f"تم تنفيذ {action.tool}:\n{result[:1500]}")
        return True
