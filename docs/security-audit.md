# Security audit — December 18, 2026

Scope: the `elmokulc/pydiscord-mcp-server` tree at commit `9111f13` (version
0.2.0) plus the authentication layer added in 0.3.0. Read as a code review plus
an executed test suite, not as a penetration test against a live deployment.

## Findings and disposition

| # | Finding | Severity | Disposition |
| --- | --- | --- | --- |
| 1 | No MCP client authentication: any process reaching `/mcp` could drive the bot within the allowlisted guilds | Critical for remote use | Added a bearer-token middleware covering every path and method, default deny, constant-time comparison (`src/pydiscord_mcp_server/auth.py`) |
| 2 | Nothing limited failed authentication attempts, so a token could be brute forced once exposed | High | Sliding-window failure counter with `429` lockout and `Retry-After`, plus a per-address request rate limit |
| 3 | A weak or blank `MCP_AUTH_TOKEN` would silently disable protection | High | Minimum 32 characters enforced at settings load; blank means unset; a non-loopback bind without a token aborts startup |
| 4 | The health endpoints would have been the only public surface, which is fine, but nothing documented that | Low | Kept public, documented, and covered by tests asserting they expose only `live`/`ready` |
| 5 | Request logging could have written Authorization headers if access logging were enabled | Medium | Access log stays off; `discord.http`/`gateway`/`webhook` and `mcp.server` loggers capped at `WARNING`; security events log only event, client, method, and path; tests assert the token never appears in captured logs at `DEBUG` |
| 6 | `Dockerfile` used a named `USER app`, which hadolint flags because the host may not resolve the UID | Low | Changed to `USER 10001:10001`; hadolint is now clean |
| 7 | Container logs had no rotation, so a chatty deployment could fill the disk | Medium | `json-file` driver with 10 MB and 5 files on the server, Caddy, and cloudflared |
| 8 | Nothing pinned the proxy's Host forwarding, which would silently break requests with `421` | Medium | Documented in `DEPLOYMENT.md`, `TROUBLESHOOTING.md`, and exercised by a real Caddy TLS test |
| 9 | Guild allowlist could be bypassed with a channel or thread ID | Not present | Verified: `services/access.py` resolves the channel and checks the resolved guild before any operation; tests cover it |
| 10 | Private-message tools could reach a non-member | Not present | Verified: DMs are off by default and the recipient's membership is re-checked through REST |
| 11 | Mentions could ping `@everyone` by default | Not present | Verified: `AllowedMentions.none()` at client construction and per-send; reply mentions follow the same flag |
| 12 | Discord error bodies could leak into tool results | Not present | Verified: `errors.py` maps exceptions to stable codes without upstream text |
| 13 | Unbounded request bodies | Not present | The transport caps bodies at 4 MiB by default |
| 14 | Dependency vulnerabilities | None found | 56 locked packages scanned against the OSV database: 0 advisories |

## What the new layer does not fix

* The token is static and shared. Rotation is manual, and there is no per-client
  identity, so revoking one client means changing the token for all.
* Rate-limit and lockout state is in memory, per process. It resets on restart
  and assumes the documented single-worker configuration.
* The server does not audit individual tool calls. Discord's audit log and the
  MCP client's own transcript are the record of what happened.
* TLS, public DNS, and the tunnel or reverse proxy are deployment responsibilities
  and were validated only locally (Caddy with an internal CA on `localhost`).

## Verification evidence

Commands and results are recorded in [verification.md](verification.md). The
short version: 297 tests pass (55 of them security tests), `ruff` and strict
`mypy` are clean, hadolint and the compose-spec schema accept every deployment
file, `caddy validate` accepts the Caddyfile, and a real Uvicorn server behind a
real Caddy TLS listener answered `401` without a token, `200` with one, and
served all 88 tools.
