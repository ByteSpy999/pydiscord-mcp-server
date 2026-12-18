# Release 0.3.0 verification — December 18, 2026

Added MCP client authentication (bearer token, rate limits, lockout, security
logging), the token generator, deployment overlays for Caddy and Cloudflare
Tunnel, and the deployment/security/troubleshooting documents. The checks below
were run for this change; the 0.2.0 record follows and still describes that
release only.

## Passed

| Check | Result |
| --- | --- |
| `uv sync --locked` (Python 3.12.16) | Resolved and installed from the lockfile |
| `uv lock --check` | Lockfile consistent with `pyproject.toml` |
| `ruff check .` | Clean |
| `ruff format --check .` | 71 files already formatted |
| `mypy` (strict, `src` only) | 45 source files, no errors |
| `pytest -q` | 297 passed (242 upstream + 55 new security tests) |
| Authentication matrix | No token, wrong token, `Basic` scheme, bare `Bearer`, empty header, raw token without a scheme: all `401` with `WWW-Authenticate` and no credential echo |
| Method coverage | `GET`, `POST`, `DELETE`, `PUT`, `PATCH`, `OPTIONS`, `HEAD` on `/mcp` all `401` without a token |
| Path bypass attempts | `/`, `/mcp/`, `//mcp`, `/MCP`, `/%6dcp`, `/sse`, `/messages`, `/.well-known/oauth-protected-resource`, `/health/live/`, `/health` all `401`; the same paths with a valid token are never rejected by auth |
| MCP behavior with auth | `initialize`, `tools/list` (88 tools), and `tools/call list_guilds` succeed over HTTP with the token; SSE-only `Accept` reaches the transport and is refused by it (`406`), not by auth |
| Constant-time comparison | `hmac.compare_digest` is called with 32-byte SHA-256 digests on every credential check |
| Brute-force lockout | Three failures lock the address: the correct token then returns `429` with `Retry-After`; a different address is unaffected |
| Request rate limit | The third request at a limit of two returns `429` with `Retry-After: 1` |
| Forwarded-for handling | Ignored at `MCP_TRUSTED_PROXY_HOPS=0`; honored at `1` |
| Log hygiene | The configured token and the wrong token are absent from all captured log records at `DEBUG`; `security_event=` lines present |
| Startup guard | `MCP_HOST` of `0.0.0.0`, `::`, `192.168.1.10`, `10.0.0.5`, or a hostname without a token raises at startup; loopback binds still run with a warning |
| Token validation | Values under 32 characters are rejected without echoing the value; blank means unset; `repr`/`str` of the setting hide it |
| Token CLI | Writes `.env` at mode `0600`, replaces instead of appending, prints nothing except with `--show`; the generated 64-character value loads as a valid setting |
| Real HTTP over TCP | Uvicorn on `127.0.0.1:8085` with the real ASGI app and a stubbed Discord connection: all 8 `scripts/verify_remote.py` checks passed |
| Real TLS reverse proxy | Caddy 2.11.9 with an internal CA in front of that server: all 8 checks passed over `https://localhost:8443/mcp`; unauthenticated `/mcp` returned `401`, an authenticated `initialize` returned `200`, an unrouted path returned `404`, and the token appeared in neither Caddy's log nor the server's log |
| Caddyfile | `caddy validate --config deploy/Caddyfile` reports "Valid configuration"; `caddy fmt` clean |
| Dockerfile | `hadolint 2.17.0` clean (no findings) after switching to a numeric `USER 10001:10001` |
| Compose files | `compose.yaml`, `deploy/compose.caddy.yaml`, `deploy/compose.tunnel.yaml` validate against the official compose-spec JSON schema |
| Image dependency set | `uv sync --locked --no-dev --no-editable` into a clean environment: both console scripts installed, `pydiscord_mcp_server.server` imports, no dev tools present |
| Base images | `python:3.12-slim`, `caddy:2.11-alpine`, and `cloudflare/cloudflared:2026.12.2` confirmed to exist in their registries |

## Not performed

- **No Docker build or container run.** The execution environment has no Docker
  daemon. The Dockerfile was linted and its build steps were reproduced on the
  host (production dependency set, entry points, import), but `docker build`,
  `docker compose up`, in-container health checks, and the SIGTERM path were not
  executed for this release.
- **No real Discord connection.** No real bot token was used; every Discord call
  in tests is a double. Bot authentication, intents, permissions, role
  hierarchy, and message content against a live guild remain unverified.
- **No public deployment.** No domain, tunnel, or VPS was available, so no
  public HTTPS URL was created or tested. The TLS check used a local Caddy with
  an internal CA on `localhost`.
- **No live write operations.** No message, role, channel, permission, or
  moderation change was sent to Discord.
- No MCP client other than the SDK test client and `scripts/verify_remote.py`
  was connected, so the Claude connector flow itself is unverified.

# Release 0.2.0 verification — October 30, 2026

This is a historical record of checks performed for the October 30 release.
It does not describe the results of subsequent changes or reruns.

## Passed

| Check | Result |
| --- | --- |
| Resolution: `uv lock --check --offline` | Lockfile consistent with `pyproject.toml` |
| Installation: `uv sync --locked --offline` | Passed with Python 3.12.3 on the host |
| `uv run --locked ruff check .` | Passed |
| `uv run --locked ruff format --check .` | Passed |
| `uv run --locked mypy` | Strict mode; 43 source files; no errors |
| `uv run --locked pytest -q` | 220 tests passed; network connections blocked in tests |
| Reference catalogue | 81 names pinned to commit `e134c03714cfadf786b686e3045b92537042a240`, all covered among 88 tools |
| Catalogue MCP calls | All 88 tools called with the official client and Discord doubles; structured results checked |
| Polls | `discord.Poll` payload, bounds and mentions, REST freshness, ending restricted to the bot's own polls, unknown counts, and paginated voters |
| Administration | Excluded guilds and foreign categories rejected, permission merging, opt-in DMs with REST membership checks, message ownership, and event/image validation |
| `docker build -t pydiscord-mcp-server:local .` | Passed using `uv sync --locked --no-dev --no-editable` |
| Compose validation | `docker compose --env-file .env.example config --no-env-resolution --quiet` passed without creating `.env` |
| Non-root execution | UID 10001 confirmed in the container; `.env` absent from the image |
| HTTP in Docker | Two simultaneous official SDK clients, discovery of all 88 tools, `list_guilds` call, poll schema validation, and rejection of an invalid poll |
| HTTP health | `/health/live` and `/health/ready` returned 200 in the isolated container |
| Image healthcheck | `healthy` status confirmed at runtime |
| SIGTERM in Docker | Fake client closure observed, clean ASGI shutdown, exit code 0 |
| Missing token | Required-token validation tested; CLI rejection without a secret had already been checked for the initial release |

The uv commands used a temporary uv 0.13.6 installation and the dependency cache,
outside the project source. The image used Python 3.12.16 and uv 0.13.6; its
measured local size was approximately 254 MiB (265,848,098 bytes).

The Docker HTTP and SIGTERM checks replaced **only the Discord connection** with
a double and used `--network none`, a read-only filesystem, and temporary `/tmp`.
HTTP requests used the container's loopback interface. Temporary containers were
stopped and removed. These checks verified packaging, Uvicorn, the MCP SDK,
routing, and shutdown; they did not validate Discord authentication.

Automated tests also covered a fatal bot-task failure after startup: supervision
requested HTTP shutdown and returned a failure code. Two in-memory SDK clients
shared a single Discord task. Streamable HTTP requests were exercised through
in-memory ASGI, including initialization, structured calls, absence of an HTTP
session, rejected Host headers, and degraded health.

One upstream warning remained: discord.py imports `audioop`, deprecated in
Python 3.12. It did not fail any check; the project manages voice channels and
states without establishing an audio connection.

## Not performed

- Authentication and reconnection with a **real Discord bot**: no real token was
  used. Follow the [manual validation procedure](../CONTRIBUTING.md#manual-discord-validation).
- Verification of actual portal permissions and intents, real channel content,
  access to real private/archived threads, and searches for real members.
- Live writes: no message, poll, edit, deletion, role change, permission change,
  reaction, or other resource change was performed. Explicit authorization and a
  test guild/channel are required.
- Remote deployment with authentication/HTTPS: outside the scope of that local
  release; requirements are documented in the [README](../README.md#connection-and-access).
- Git commits: none were requested or created for that extension. The local
  repository had been initialized between releases; the initial release's note
  about an unusable `.git` directory no longer described its state.

## Blocked checks

No lint, type-checking, test, or Docker build check remained blocked at the time
of this record. A real connection still needed validation with the user's bot.
The older `discord-mcp` project was not modified.
