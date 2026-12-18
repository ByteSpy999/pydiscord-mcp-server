import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from . import __version__
from .auth import AuthPolicy, MCPAuthMiddleware, is_loopback_host
from .chat.agent import ChatAgent
from .config import Settings
from .discord_client import DiscordRuntime
from .services.access import DiscordAccess
from .tools import register_tools

logger = logging.getLogger(__name__)


@dataclass
class Application:
    app: Starlette
    mcp: MCPServer
    runtime: DiscordRuntime


def auth_policy(settings: Settings) -> AuthPolicy:
    """Resolve the bearer-token policy from settings."""
    token = settings.mcp_auth_token
    return AuthPolicy(
        token=token.get_secret_value().encode("utf-8") if token is not None else None,
        requests_per_minute=settings.mcp_auth_rate_limit_per_minute,
        max_failures=settings.mcp_auth_max_failures,
        failure_window_seconds=settings.mcp_auth_failure_window_seconds,
        trusted_proxy_hops=settings.mcp_trusted_proxy_hops,
    )


def create_application(settings: Settings, runtime: DiscordRuntime | None = None) -> Application:
    policy = auth_policy(settings)
    if not policy.enabled:
        if not is_loopback_host(settings.mcp_host):
            raise RuntimeError(
                "MCP_AUTH_TOKEN is required when MCP_HOST is not a loopback address. "
                "An unauthenticated server must not listen on a network interface. "
                "Generate a token with `pydiscord-mcp-token --show`."
            )
        logger.warning(
            "MCP authentication is disabled (MCP_AUTH_TOKEN unset) and the server is "
            "bound to loopback %s; every local client can drive the bot.",
            settings.mcp_host,
        )

    runtime = runtime if runtime is not None else DiscordRuntime(settings)
    mcp = MCPServer(
        "pydiscord-mcp-server",
        version=__version__,
        instructions="Guild bot operations. Writes affect Discord. Mentions disabled by default.",
        log_level=settings.log_level,
    )
    register_tools(mcp, DiscordAccess(runtime))
    # The mention-driven chat interface reuses this process, this gateway
    # connection and this tool registry. It stays off unless configured.
    chat_agent = ChatAgent.from_settings(settings, mcp, runtime.client)
    if hasattr(runtime.client, "chat"):
        runtime.client.chat = chat_agent
    http_app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=settings.mcp_allowed_origins,
        ),
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            await runtime.start()
            async with mcp.session_manager.run():
                yield
        finally:
            await runtime.close()

    async def live(request: Request) -> JSONResponse:
        return JSONResponse({"status": "live"})

    async def ready(request: Request) -> JSONResponse:
        healthy = runtime.ready
        return JSONResponse(
            {"status": "ready" if healthy else "not_ready"}, status_code=200 if healthy else 503
        )

    app = Starlette(
        routes=[Route("/health/live", live), Route("/health/ready", ready), Mount("/", http_app)],
        lifespan=lifespan,
    )
    # Outermost layer: covers every path and HTTP method, including ones the
    # routes below do not define. Health endpoints are the only public paths.
    app.add_middleware(MCPAuthMiddleware, policy=policy)
    return Application(app=app, mcp=mcp, runtime=runtime)
