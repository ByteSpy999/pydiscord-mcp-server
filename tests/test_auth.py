"""Authentication, rate-limit, lockout, and secret-hygiene tests for the HTTP transport."""

import hmac
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from conftest import make_guild
from pydantic import SecretStr, ValidationError
from test_lifecycle import connected_runtime

from pydiscord_mcp_server import auth as auth_module
from pydiscord_mcp_server.auth import AuthPolicy, MCPAuthMiddleware, is_loopback_host
from pydiscord_mcp_server.config import Settings
from pydiscord_mcp_server.server import create_application
from pydiscord_mcp_server.token import main as token_main

TOKEN = "unit-test-bearer-token-" + "0" * 40
ACCEPT = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
}


def secured_settings(**overrides):
    values = {"discord_token": "fake-test-token", "mcp_auth_token": TOKEN, "_env_file": None}
    values.update(overrides)
    return Settings(**values)


def build(settings):
    runtime = connected_runtime(settings)
    runtime.client.guilds = [make_guild()]
    return create_application(settings, runtime)


@asynccontextmanager
async def http(application, client=("127.0.0.1", 1234)):
    transport = httpx.ASGITransport(app=application.app, client=client)
    async with (
        application.app.router.lifespan_context(application.app),
        httpx.AsyncClient(transport=transport, base_url="http://localhost:8085") as session,
    ):
        yield session


def bearer(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


async def test_health_endpoints_are_public():
    async with http(build(secured_settings())) as client:
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health/ready")).status_code == 200


async def test_initialize_and_tool_calls_need_the_token():
    application = build(secured_settings())
    async with http(application) as client:
        denied = await client.post("/mcp", headers=ACCEPT, json=INITIALIZE)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"].startswith("Bearer ")
        assert denied.headers["cache-control"] == "no-store"
        assert denied.json()["error"] == "invalid_token"
        assert TOKEN not in denied.text

        wrong = await client.post(
            "/mcp", headers={**ACCEPT, **bearer("x" * len(TOKEN))}, json=INITIALIZE
        )
        assert wrong.status_code == 401

        allowed = await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["result"]["serverInfo"]["name"] == "pydiscord-mcp-server"

        headers = {**ACCEPT, **bearer(), "MCP-Protocol-Version": "2025-11-25"}
        listing = await client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert listing.status_code == 200
        assert len(listing.json()["result"]["tools"]) == 88
        call = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_guilds", "arguments": {}},
            },
        )
        assert call.status_code == 200
        assert call.json()["result"]["structuredContent"]["items"][0]["id"] == "100"


async def test_auth_runs_before_transport_negotiation():
    async with http(build(secured_settings())) as client:
        unauthenticated = await client.post(
            "/mcp", headers={"Accept": "text/event-stream"}, json={**INITIALIZE, "id": 9}
        )
        assert unauthenticated.status_code == 401
        # With the token the request reaches the transport, which answers on its own
        # terms (json_response=True refuses an SSE-only Accept).
        authenticated = await client.post(
            "/mcp",
            headers={**bearer(), "Accept": "text/event-stream"},
            json={**INITIALIZE, "id": 9},
        )
        assert authenticated.status_code == 406
        assert authenticated.json()["error"]["code"] == -32600
        both = await client.post(
            "/mcp", headers={**bearer(), **ACCEPT}, json={**INITIALIZE, "id": 10}
        )
        assert both.status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"])
async def test_every_http_method_is_protected(method):
    async with http(build(secured_settings())) as client:
        response = await client.request(method, "/mcp", headers=ACCEPT)
        assert response.status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/mcp/",
        "//mcp",
        "/MCP",
        "/%6dcp",
        "/sse",
        "/messages",
        "/.well-known/oauth-protected-resource",
        "/health/live/",
        "/health",
    ],
)
async def test_no_alternate_path_bypasses_auth(path):
    async with http(build(secured_settings())) as client:
        assert (await client.post(path, headers=ACCEPT, json=INITIALIZE)).status_code == 401
        # The same path with the token is served (or rejected by routing, never by auth).
        assert (
            await client.post(path, headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        ).status_code != 401


@pytest.mark.parametrize(
    "header",
    [
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": ""},
        {"Authorization": TOKEN},
    ],
)
async def test_malformed_credentials_are_rejected(header):
    async with http(build(secured_settings())) as client:
        response = await client.post("/mcp", headers={**ACCEPT, **header}, json=INITIALIZE)
        assert response.status_code == 401
        assert TOKEN not in response.text


async def test_token_never_reaches_the_logs(caplog):
    caplog.set_level(logging.DEBUG)
    wrong = "wrong-token-" + "9" * 40
    async with http(build(secured_settings())) as client:
        await client.post("/mcp", headers=ACCEPT, json=INITIALIZE)
        await client.post("/mcp", headers={**ACCEPT, **bearer(wrong)}, json=INITIALIZE)
        await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
    assert "security_event=auth_accepted" in caplog.text
    assert "security_event=auth_rejected_missing" in caplog.text
    assert "security_event=auth_rejected_invalid_token" in caplog.text
    assert TOKEN not in caplog.text
    assert wrong not in caplog.text
    assert "Authorization" not in caplog.text


async def test_comparison_is_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(first, second):
        calls.append((first, second))
        return real(first, second)

    monkeypatch.setattr(auth_module.hmac, "compare_digest", spy)
    async with http(build(secured_settings())) as client:
        assert (
            await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        ).status_code == 200
    assert calls
    assert all(isinstance(first, bytes) and len(first) == 32 for first, _ in calls)


async def test_repeated_failures_lock_the_client_out(caplog):
    caplog.set_level(logging.DEBUG)
    settings = secured_settings(mcp_auth_max_failures=3, mcp_auth_failure_window_seconds=60)
    async with http(build(settings)) as client:
        for _ in range(3):
            assert (
                await client.post("/mcp", headers={**ACCEPT, **bearer("nope")}, json=INITIALIZE)
            ).status_code == 401
        locked = await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        assert locked.status_code == 429
        assert int(locked.headers["retry-after"]) > 0
        assert locked.json()["error"] == "rate_limited"
    assert "security_event=auth_locked_out" in caplog.text

    async with http(build(settings), client=("10.0.0.9", 4321)) as other:
        assert (
            await other.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        ).status_code == 200


async def test_request_rate_limit_applies_to_authenticated_clients():
    settings = secured_settings(mcp_auth_rate_limit_per_minute=2)
    async with http(build(settings)) as client:
        assert (
            await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        ).status_code == 200
        assert (
            await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        ).status_code == 200
        throttled = await client.post("/mcp", headers={**ACCEPT, **bearer()}, json=INITIALIZE)
        assert throttled.status_code == 429
        assert throttled.headers["retry-after"] == "1"


async def test_forwarded_for_is_only_trusted_when_configured():
    untrusted = secured_settings(mcp_auth_rate_limit_per_minute=1)
    async with http(build(untrusted)) as client:
        first = await client.post(
            "/mcp", headers={**ACCEPT, **bearer(), "X-Forwarded-For": "1.1.1.1"}, json=INITIALIZE
        )
        second = await client.post(
            "/mcp", headers={**ACCEPT, **bearer(), "X-Forwarded-For": "2.2.2.2"}, json=INITIALIZE
        )
        assert first.status_code == 200
        assert second.status_code == 429

    trusted = secured_settings(mcp_auth_rate_limit_per_minute=1, mcp_trusted_proxy_hops=1)
    async with http(build(trusted)) as client:
        first = await client.post(
            "/mcp", headers={**ACCEPT, **bearer(), "X-Forwarded-For": "1.1.1.1"}, json=INITIALIZE
        )
        second = await client.post(
            "/mcp", headers={**ACCEPT, **bearer(), "X-Forwarded-For": "2.2.2.2"}, json=INITIALIZE
        )
        assert first.status_code == 200
        assert second.status_code == 200


async def test_host_validation_still_applies_with_a_valid_token():
    async with http(build(secured_settings())) as client:
        refused = await client.post(
            "/mcp", headers={**ACCEPT, **bearer(), "Host": "attacker.example"}, json=INITIALIZE
        )
        assert refused.status_code == 421


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "mcp.example.com"])
def test_unauthenticated_server_refuses_a_network_bind(host):
    settings = Settings(discord_token="fake-test-token", mcp_host=host, _env_file=None)
    with pytest.raises(RuntimeError, match="MCP_AUTH_TOKEN is required"):
        create_application(settings, connected_runtime(settings))


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
def test_loopback_bind_without_token_stays_available_for_development(host, caplog):
    caplog.set_level(logging.WARNING)
    settings = Settings(discord_token="fake-test-token", mcp_host=host, _env_file=None)
    application = create_application(settings, connected_runtime(settings))
    assert application.app is not None
    assert "MCP authentication is disabled" in caplog.text


async def test_loopback_without_token_serves_unauthenticated():
    settings = Settings(discord_token="fake-test-token", _env_file=None)
    async with http(build(settings)) as client:
        assert (await client.post("/mcp", headers=ACCEPT, json=INITIALIZE)).status_code == 200


def test_short_tokens_are_rejected_without_echoing_the_value():
    with pytest.raises(ValidationError) as error:
        Settings(discord_token="fake-test-token", mcp_auth_token="short-secret", _env_file=None)
    assert "short-secret" not in str(error.value)
    assert "MCP_AUTH_TOKEN must be at least 32 characters" in str(error.value)


def test_blank_token_means_unset():
    settings = Settings(discord_token="fake-test-token", mcp_auth_token="   ", _env_file=None)
    assert settings.mcp_auth_token is None


def test_token_is_hidden_from_repr_and_str():
    settings = secured_settings()
    assert TOKEN not in repr(settings)
    assert str(settings.mcp_auth_token) == "**********"
    assert isinstance(settings.mcp_auth_token, SecretStr)


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "localhost", "::1", "10.0.0.1", "0.0.0.0", "", "mcp.example.com"]
)
def test_loopback_detection(host):
    assert is_loopback_host(host) is (host in {"127.0.0.1", "localhost", "::1"})


def test_policy_reports_whether_auth_is_enabled():
    assert AuthPolicy(token=None).enabled is False
    assert AuthPolicy(token=b"x").enabled is True


def test_middleware_is_installed():
    application = build(secured_settings())
    installed = [middleware.cls for middleware in application.app.user_middleware]
    assert MCPAuthMiddleware in installed


def test_token_cli_writes_env_file_without_printing(tmp_path, capsys):
    env_file = tmp_path / ".env"
    assert token_main(["--env-file", str(env_file)]) == 0
    captured = capsys.readouterr()
    stored = _stored_token(env_file)
    assert len(stored) >= 32
    assert stored not in captured.out
    assert stored not in captured.err
    assert env_file.stat().st_mode & 0o777 == 0o600
    Settings(discord_token="fake-test-token", mcp_auth_token=stored, _env_file=None)

    assert token_main(["--env-file", str(env_file)]) == 0
    assert (
        len(
            [
                line
                for line in env_file.read_text().splitlines()
                if line.startswith("MCP_AUTH_TOKEN=")
            ]
        )
        == 1
    )

    assert token_main(["--env-file", str(env_file), "--show"]) == 0
    assert capsys.readouterr().out.strip() == _stored_token(env_file)


def test_token_cli_requires_an_output_choice(capsys):
    with pytest.raises(SystemExit):
        token_main([])


def _stored_token(path):
    for line in path.read_text().splitlines():
        if line.startswith("MCP_AUTH_TOKEN="):
            return line.split("=", 1)[1]
    raise AssertionError("token not written")
