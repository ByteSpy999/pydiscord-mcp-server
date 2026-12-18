# Deployment

Three paths, from smallest to most permanent. Every path ends with the same
result: an HTTPS URL ending in `/mcp` that a bearer token protects.

| Path | Public HTTPS | Stable URL | Needs |
| --- | --- | --- | --- |
| A. Local only | no | n/a | Docker (or Python 3.12) |
| B. Cloudflare Tunnel, quick | yes | no, changes on restart | cloudflared, no account |
| C. Cloudflare Tunnel, named | yes | yes | Cloudflare account, a domain on it |
| D. VPS with Caddy | yes | yes | VPS, domain, ports 80/443 |

The server itself is identical in all four. Only the front door changes.

## 0. Prerequisites

* Docker with Compose v2 (`docker compose version`), or Python 3.12 with `uv`.
* A Discord application and bot token (section 1).
* For paths C and D, a domain you control.

## 1. Create the Discord bot

1. Open <https://discord.com/developers/applications> and choose **New
   Application**. Name it something recognizable, for example `MCP Operator`.
2. Open **Bot**, then **Add Bot** (or **Reset Token**), and copy the token once.
   Never use a user token; that is against Discord's terms and gets accounts
   banned.
3. On the same **Bot** page, enable **Message Content Intent** and **Server
   Members Intent** under Privileged Gateway Intents.
4. Note the **Application ID** under **General Information**.
5. Build the invite URL: **OAuth2**, then **URL Generator**. Scope: `bot`.
   Permissions, chosen for the tools you intend to use:
   * Read: View Channels, Read Message History, View Audit Log.
   * Messages: Send Messages, Send Messages in Threads, Create Public Threads,
     Create Private Threads, Manage Threads, Add Reactions, Embed Links, Attach
     Files, Send Polls, Manage Messages.
   * Members: Manage Nicknames, Kick Members, Ban Members, Moderate Members,
     Move Members, Mute Members, Deafen Members.
   * Server: Manage Channels, Manage Roles, Manage Webhooks, Manage Emojis and
     Stickers, Manage Events, Create Invite.
   Do not tick Administrator. Grant what the tools need, keep the bot's role
   below yours in the role list, and remember that role hierarchy still blocks
   actions on members above the bot.
6. Open the generated URL, pick the guild, and authorize.
7. Enable **Settings, Advanced, Developer Mode** in your Discord client so you
   can right-click and copy guild, channel, member, and message IDs.

## 2. Configure `.env`

```bash
git clone <this repository> pydiscord-mcp-server
cd pydiscord-mcp-server
cp .env.example .env
```

Set these values in `.env`:

```dotenv
DISCORD_TOKEN=<bot token>
DISCORD_ALLOWED_GUILD_IDS='["<your guild id>"]'
DISCORD_INTENT_MESSAGE_CONTENT=true
DISCORD_INTENT_MEMBERS=true
```

Generate the MCP token. If Python or `uv` is available on the host, from the
repository root:

```bash
uv run pydiscord-mcp-token --env-file .env --show
```

The token is written into `.env` with mode `0600`, and `--show` prints it once
for the MCP client. If you only have Docker and no Python on the host, generate
the value directly and paste it into `.env` as `MCP_AUTH_TOKEN=<value>`:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

PowerShell equivalent:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Either way the value must be at least 32 characters; the server refuses to
start with a shorter one. Store it in a password manager: it cannot be read back
out of the server, only replaced.

Lock the file down:

```bash
chmod 600 .env
```

## 3. Run it

Docker:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=50 discord-mcp
```

From source:

```bash
uv sync --locked
uv run pydiscord-mcp-server
```

The server listens on `127.0.0.1:8085` by default and refuses to start without
`MCP_AUTH_TOKEN` if `MCP_HOST` is anything but a loopback address.

## 4. Verify before exposing anything

```bash
curl -s http://127.0.0.1:8085/health/ready
export MCP_AUTH_TOKEN=<the token you generated>
python3 scripts/verify_remote.py --url http://127.0.0.1:8085/mcp
```

`scripts/verify_remote.py` needs only the standard library. It reads
`MCP_AUTH_TOKEN` from the environment or from `.env`.

`scripts/verify_remote.py` checks the unauthenticated rejection, a wrong token,
initialization, the 88-tool listing, and both health endpoints. It calls no
destructive tool.

## 5A. Path A: local only

Nothing else to do. Point a local MCP client at `http://127.0.0.1:8085/mcp`.
Claude's hosted connectors cannot reach a loopback address, so use this path
only for testing with a local client.

## 5B. Path B: Cloudflare quick tunnel

Free, no account, no domain. The public URL is random and changes every time
cloudflared restarts, so the Claude connector must be edited after each restart.

Install cloudflared (<https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/>),
then:

```bash
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8085
```

Windows PowerShell, same command after installing the `cloudflared` binary or
with `winget install --id Cloudflare.cloudflared`.

cloudflared prints a URL such as `https://random-words-1234.trycloudflare.com`.
Two things then have to line up:

1. `MCP_ALLOWED_HOSTS` must contain that hostname, or the server answers `421`.
   Either add it to `.env` and restart the server, or start cloudflared with
   `--http-host-header 127.0.0.1:8085` so the upstream sees a host that is
   already allowed.
2. The MCP URL for the client is `<that URL>/mcp`.

Verify through the tunnel:

```bash
python3 scripts/verify_remote.py --url https://random-words-1234.trycloudflare.com/mcp
```

Quick tunnels are meant for testing: Cloudflare may rate limit them, and the
hostname is not yours. For daily use, use path C or D.

## 5C. Path C: Cloudflare named tunnel

Stable hostname on a domain in your Cloudflare account, no inbound ports, no
certificate handling.

1. In the Cloudflare dashboard, add your domain and let Cloudflare manage its
   nameservers.
2. **Zero Trust, Networks, Tunnels, Create a tunnel**, type **Cloudflared**.
   Name it `discord-mcp`.
3. Copy the connector token from the install page. Put it in `.env`:
   `CLOUDFLARE_TUNNEL_TOKEN=<token>`.
4. In the tunnel's **Public Hostname** tab, add a hostname such as
   `mcp.example.com`, service type `HTTP`, URL `127.0.0.1:8085`.
5. Add the hostname to `.env`: `MCP_ALLOWED_HOSTS='["localhost:*","127.0.0.1:*","[::1]:*","mcp.example.com"]'`.
6. Start the stack with the tunnel overlay:

```bash
docker compose -f compose.yaml -f deploy/compose.tunnel.yaml up -d --build
```

cloudflared shares the server's network namespace, so the MCP port stays on
loopback inside the container and nothing is published on the host or the LAN.

Verify:

```bash
python3 scripts/verify_remote.py --url https://mcp.example.com/mcp
```

## 5D. Path D: VPS with Caddy

A small VPS with ports 80 and 443 reachable. Caddy obtains and renews the
certificate automatically.

1. Point an `A` (and `AAAA`) record for `mcp.example.com` at the VPS.
2. On the VPS, install Docker and clone this repository.
3. In `.env`:

```dotenv
MCP_DOMAIN=mcp.example.com
ACME_EMAIL=you@example.com
MCP_AUTH_TOKEN=<generated token>
MCP_TRUSTED_PROXY_HOPS=1
MCP_ALLOWED_HOSTS='["localhost:*","127.0.0.1:*","[::1]:*","mcp.example.com"]'
```

4. Start:

```bash
docker compose -f compose.yaml -f deploy/compose.caddy.yaml up -d --build
docker compose -f compose.yaml -f deploy/compose.caddy.yaml logs -f caddy
```

Caddy proxies only `/mcp` and `/health/*` and answers `404` for every other
path. The MCP port stays published on loopback only. `MCP_TRUSTED_PROXY_HOPS=1`
is correct here because exactly one proxy sits in front; remove it if you put a
CDN in front of Caddy.

## 6. Connect the MCP client

For Claude, if your plan shows custom connectors:

1. **Settings, Connectors, Add custom connector** (the menu label varies:
   some accounts show **Customize** first).
2. Name: `Discord MCP`.
3. URL: `https://<your host>/mcp`, including the `/mcp` path.
4. Authentication: the connector asks for a token or an API key field. Paste the
   value from `pydiscord-mcp-token --show`. Scheme: bearer. Claude sends
   `Authorization: Bearer <token>` on every request.
5. Save, then run a connection test if the UI offers one.
6. In a conversation, enable the connector, then ask for something read-only
   first, for example "list the guilds you can see" or "show the channels in my
   server". The tool names appear as `list_guilds`, `get_channel_info`,
   `read_messages`, and so on.

Never put the Discord bot token in the client. The client needs only the MCP
token; the bot token stays on the server.

## 7. Operating it

```bash
# Logs, rotated by Compose (10 MB x 5)
docker compose logs --tail=100 -f discord-mcp

# Apply a code update
git pull
docker compose up -d --build

# Apply .env changes (new token, new guild, new host)
docker compose up -d --force-recreate

# Stop
docker compose down
```

Backups: `.env` (the two tokens) and, for path D, the `caddy_data` volume that
holds the certificate. Nothing else is stateful. Discord data lives in Discord.

Rotating the MCP token: `pydiscord-mcp-token --env-file .env --show`, then
`docker compose up -d --force-recreate`, then update the connector in the MCP
client. Old tokens stop working immediately because there is exactly one.

Running two copies against one bot token opens two Gateway connections. Run one
instance with one worker.

## 8. Checklist before you call it done

- [ ] `.env` is `0600` and not committed (`git status` shows nothing).
- [ ] `MCP_AUTH_TOKEN` is at least 32 characters and was generated by the tool.
- [ ] `DISCORD_ALLOWED_GUILD_IDS` lists only guilds you administer.
- [ ] `DISCORD_ENABLE_DMS` is still `false` unless you decided otherwise.
- [ ] The bot's role sits below yours and holds no Administrator permission.
- [ ] `scripts/verify_remote.py` passes against the public URL.
- [ ] `curl -i https://<host>/mcp` without a token returns `401`.
- [ ] Logs contain no `Authorization` value and no token.
- [ ] The public hostname is in `MCP_ALLOWED_HOSTS`.
