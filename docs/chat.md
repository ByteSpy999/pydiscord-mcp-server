# In-Discord chat

Mention the bot in a guild channel and it answers, using the same tools Claude
gets over MCP. It runs inside the MCP process on the same gateway connection, so
there is still one bot, one token and one tool registry.

## What a request goes through

1. The message must be in a guild, must mention the bot, and must come from a
   user id listed in `CHAT_ALLOWED_USER_IDS`. Anyone else is ignored with no
   reply at all.
2. Per-user budgets: `CHAT_RATE_LIMIT_PER_MINUTE` and `CHAT_RATE_LIMIT_PER_HOUR`.
3. Per conversation, one request at a time: a second mention in the same channel
   or thread waits for the first to finish instead of being rejected.
4. Across the bot, `CHAT_MAX_CONCURRENT` requests run at once (default 5) and up
   to `CHAT_MAX_QUEUE` more may wait. Past that the bot answers that it is busy,
   so the free instance cannot be pushed over.
5. The model loop may call tools up to `CHAT_MAX_TOOL_CALLS` times inside
   `CHAT_TIMEOUT_SECONDS`.

## Destructive tools

Tools annotated `destructive_hint=True` (delete channel, ban, kick, permission
rewrites, mass deletes) are not even offered to the model while
`CHAT_ALLOW_DESTRUCTIVE=false`, and the registry refuses them if a model asks
anyway. With the flag on, a destructive call is held and needs the same person to
type a confirmation word in the same channel inside `CHAT_CONFIRM_TTL_SECONDS`.

This exists because a chat request can read text other people wrote. Only
allow-listed people reach the model, the model never sees channel history (only
the mentioning message and, if present, the one message it replies to), and the
dangerous tools are absent from its schema.

## Providers

Any OpenAI-compatible endpoint works. Built-in base URLs:

| Name | Base URL | Free tier seen on 2026-12-18 |
| --- | --- | --- |
| `groq` | `https://api.groq.com/openai/v1` | 10 RPM, 100 req/day, 8K tokens/min, 200K tokens/day |
| `freemodel` | `https://freemodel.in/v1` | 1M tokens/month across 6 free models |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | Google AI Studio free tier |
| `openrouter` | `https://openrouter.ai/api/v1` | model-dependent `:free` variants |

Switching provider is three variables:

```
CHAT_PROVIDER=freemodel
CHAT_MODEL=claude-haiku-5.5
CHAT_API_KEY=<key>
```

`CHAT_FALLBACK_*` adds a second provider. A 429, a timeout or a transport error on
the first provider moves the same request to the fallback automatically; a
non-retryable answer (for example a 401 from a wrong key) is reported instead of
being retried blindly.

## Checking a provider before trusting it

An allow-listed user can mention the bot with `/probe` to test tool calling and
answer quality on every configured provider, or `/probe model-name` /
`/probe provider:model-name` to test a specific model with the same key:

```
@MCP Operator /probe
@MCP Operator /probe grok-4.7 deepseek-v4.1-flash-1017
```

The reply shows whether the model produced a real tool call, how long it took,
and a sample answer.
