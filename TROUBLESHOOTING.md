# Troubleshooting

Work from the inside out: the server, then the proxy, then the client. Every
command below is read-only unless it says otherwise.

## First three checks

```bash
docker compose ps                       # is the container healthy?
curl -s http://127.0.0.1:8085/health/live   # process alive?
curl -s http://127.0.0.1:8085/health/ready  # bot connected?
docker compose logs --tail=80 discord-mcp
```

`/health/ready` returning `503` means the process is fine but the Discord
connection is not. That is a bot token, intent, or network problem, not an MCP
problem.

## HTTP status codes

| Code | Meaning here | Fix |
| --- | --- | --- |
| `401` | Missing, malformed, or wrong bearer token | Send `Authorization: Bearer <token>`. Regenerate with `pydiscord-mcp-token` if the value was lost |
| `403` | Authenticated but lacking a required scope | Not produced by this server; check for another proxy in the path |
| `404` from Caddy | Path not `/mcp` or `/health/*` | Use the exact `/mcp` path in the connector |
| `406` | The client's `Accept` header excludes `application/json` | The transport runs in JSON mode; the client must accept JSON or both JSON and SSE |
| `421` | `Host` header not in `MCP_ALLOWED_HOSTS` | Add the public hostname (no scheme, no trailing slash) and restart |
| `429` | Rate limit or authentication lockout | Wait for `Retry-After`; check `security_event=` lines in the logs |
| `502`/`504` from Caddy | Caddy is up, the server is not | `docker compose ps`, then the server logs |

## Authentication problems

**"Authentication required" with a token configured in the client.** The header
is not reaching the server. Check in this order:

1. `curl -i -X POST https://<host>/mcp -H 'Authorization: Bearer <token>' -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'`
2. If that returns `200`, the server is fine and the client field is wrong: the
   connector may expect the raw token without the word `Bearer`, or the token may
   have trailing whitespace from a copy and paste.
3. If it returns `401`, the value differs from `.env`. Restart after any `.env`
   change: `docker compose up -d --force-recreate`.

**The server refuses to start with "MCP_AUTH_TOKEN is required when MCP_HOST is
not a loopback address".** That is the intended fail-closed behavior for a
container, which binds `0.0.0.0`. Generate a token and put it in `.env`.

**"MCP_AUTH_TOKEN must be at least 32 characters".** The value is too short or
is still the empty placeholder from `.env.example`. Generate a real one.

**Locked out with `429` while testing.** Ten failures in five minutes locks the
address for five minutes. Restart the container to clear the counters, or raise
`MCP_AUTH_MAX_FAILURES` while testing.

**All clients share one rate limit behind a proxy.** Set
`MCP_TRUSTED_PROXY_HOPS=1` for a single proxy. Do not set it when there is no
proxy: a client could then pick its own bucket.

## Discord-side problems

| Symptom | Cause | Fix |
| --- | --- | --- |
| `DISCORD_UNAVAILABLE: Discord bot is not connected` | Gateway down or token rejected | Check `docker compose logs`; re-copy the bot token; confirm the bot was not deleted |
| `ACCESS_DENIED: Guild is outside DISCORD_ALLOWED_GUILD_IDS` | Guild not allowlisted | Add its ID, restart |
| `ACCESS_DENIED: Bot requires Manage Messages` | Missing permission | Grant the permission to the bot's role in that channel |
| `ACCESS_DENIED` on role or moderation tools | Role hierarchy | Move the bot's role above the target role |
| Empty message content | Message Content Intent off | Enable it in the Developer Portal and set `DISCORD_INTENT_MESSAGE_CONTENT=true` |
| Member search finds nobody | Server Members Intent off | Enable it and set `DISCORD_INTENT_MEMBERS=true` |
| `TIMEOUT` on a write | Discord was slow | The write may have succeeded. Check Discord before retrying; nothing retries automatically |
| `429` inside a tool result | Discord rate limited the bot | Wait; discord.py backs off on its own for most routes |

## Tunnel and proxy problems

**The quick tunnel URL stopped working.** Quick tunnels get a new hostname on
every restart. Either restart the client configuration with the new URL, or move
to a named tunnel (`DEPLOYMENT.md`, path C).

**`421` right after starting a quick tunnel.** The tunnel forwards the public
hostname as `Host`. Add it to `MCP_ALLOWED_HOSTS`, or run cloudflared with
`--http-host-header 127.0.0.1:8085`.

**Caddy cannot get a certificate.** Ports 80 and 443 must reach the host, and the
domain must resolve to it. `docker compose logs caddy` shows the ACME error. If
another web server already holds 80/443, stop it or use path C instead.

**Container is `unhealthy` but the server answers.** The healthcheck calls
`/health/ready`, which returns `503` until the bot is connected. A Compose
restart does not trigger on `unhealthy` alone, so check `/health/live` to tell a
stuck bot apart from a dead process.

## Windows notes

* Run Docker commands from PowerShell in the repository folder.
* If `chmod 600` is unavailable, restrict the folder with NTFS permissions
  instead, and keep it out of OneDrive or any shared drive.
* `docker compose` requires Docker Desktop with WSL2 or Hyper-V enabled.
* A quick tunnel works the same way; install cloudflared with
  `winget install --id Cloudflare.cloudflared`, then run the same command.

## Reading the logs

```bash
docker compose logs --tail=200 discord-mcp | grep security_event
```

Useful events: `auth_accepted`, `auth_rejected_missing`,
`auth_rejected_invalid_token`, `auth_rejected_unsupported_scheme`,
`auth_rejected_malformed`, `auth_locked_out`, `request_rate_limited`. The
`client=` field is the address the limiter used, which is the proxy address when
`MCP_TRUSTED_PROXY_HOPS=0`.

No token, token fragment, or Authorization header value ever appears in these
lines. If you believe one did, treat it as a leak: rotate the token.

## Start over safely

```bash
docker compose down
cp .env .env.backup-$(date +%Y%m%d)
# edit .env
docker compose up -d --force-recreate
python3 scripts/verify_remote.py --url https://<host>/mcp
```
