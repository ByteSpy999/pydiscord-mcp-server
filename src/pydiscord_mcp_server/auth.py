"""Static bearer-token authentication, rate limiting, and security logging.

The upstream transport validates Host/Origin headers but authenticates nothing:
any client that can reach the port can drive the bot. This module adds the
missing identity layer as pure ASGI middleware wrapped around the *whole*
application, so every path and every HTTP method is covered, including paths
that do not exist yet.

Design notes:

* Default deny. Only ``PUBLIC_PATHS`` bypass the token check; everything else,
  including unknown paths and other HTTP verbs, requires a valid token.
* The presented credential is compared against the configured token with
  ``hmac.compare_digest`` over SHA-256 digests, so the comparison is constant
  time and does not leak the configured token's length.
* Failures are counted per client address in a sliding window. Reaching the
  limit locks that address out for the rest of the window and answers 429.
* Every request is rate limited per client address (fixed one-minute window).
* Log records name the event, client, method, and path. The Authorization
  header value, the configured token, and any credential fragment are never
  logged, echoed in an error body, or written to a metric label.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import cast

from starlette.types import ASGIApp, Receive, Scope, Send

security_logger = logging.getLogger("pydiscord_mcp_server.security")

PUBLIC_PATHS: frozenset[str] = frozenset({"/health/live", "/health/ready"})
REALM = "pydiscord-mcp-server"
RATE_WINDOW_SECONDS = 60.0
MAX_TRACKED_CLIENTS = 4096


@dataclass(frozen=True)
class AuthPolicy:
    """Resolved authentication and throttling policy.

    ``token`` is the expected credential as raw bytes, or ``None`` to disable
    authentication (only allowed on a loopback bind; the application factory
    enforces that).
    """

    token: bytes | None
    requests_per_minute: int = 120
    max_failures: int = 10
    failure_window_seconds: int = 300
    trusted_proxy_hops: int = 0

    @property
    def enabled(self) -> bool:
        return self.token is not None


def is_loopback_host(host: str) -> bool:
    """True when binding ``host`` only accepts traffic from this machine."""
    candidate = host.strip().strip("[]")
    if candidate in {"localhost", ""}:
        return candidate == "localhost"
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def _header(scope: Scope, name: bytes) -> str | None:
    headers = cast("Iterable[tuple[bytes, bytes]]", scope.get("headers") or ())
    for key, value in headers:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _client_address(scope: Scope, trusted_proxy_hops: int) -> str:
    """Resolve the client address, trusting ``X-Forwarded-For`` only when configured.

    ``trusted_proxy_hops`` is the number of trusted reverse proxies in front of
    the server. With 1, the last ``X-Forwarded-For`` entry is the address the
    proxy appended. Any other value ignores the header so a client cannot pick
    its own bucket by sending the header itself.
    """
    if trusted_proxy_hops == 1:
        forwarded = _header(scope, b"x-forwarded-for")
        if forwarded:
            entries = [part.strip() for part in forwarded.split(",") if part.strip()]
            if entries:
                return entries[-1]
    client = scope.get("client")
    if client:
        return str(client[0])
    return "unknown"


class MCPAuthMiddleware:
    """ASGI middleware enforcing the bearer token, rate limits, and lockout."""

    def __init__(
        self,
        app: ASGIApp,
        policy: AuthPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.policy = policy
        self._clock = clock
        self._requests: dict[str, deque[float]] = {}
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "")
        if path in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        client = _client_address(scope, self.policy.trusted_proxy_hops)
        now = self._clock()

        retry_after = self._lockout_remaining(client, now)
        if retry_after is not None:
            self._log("auth_locked_out", client, method, path, retry_after=retry_after)
            await self._reject(
                send,
                status=429,
                error="rate_limited",
                description="Too many failed authentication attempts. Retry later.",
                retry_after=retry_after,
            )
            return

        if not self._policy_enabled():
            await self.app(scope, receive, send)
            return

        if not self._within_rate_limit(client, now):
            self._log("request_rate_limited", client, method, path)
            await self._reject(
                send,
                status=429,
                error="rate_limited",
                description="Request rate limit exceeded. Retry later.",
                retry_after=1,
            )
            return

        header = _header(scope, b"authorization")
        presented, reason = _parse_credentials(header)
        if presented is None:
            self._record_failure(client, now)
            self._log(f"auth_rejected_{reason}", client, method, path)
            await self._reject(
                send,
                status=401,
                error="invalid_token",
                description="Authentication required.",
                authenticate=True,
                challenge_error=None if reason == "missing" else "invalid_token",
            )
            return

        if not self._matches(presented):
            self._record_failure(client, now)
            self._log("auth_rejected_invalid_token", client, method, path)
            await self._reject(
                send,
                status=401,
                error="invalid_token",
                description="Authentication required.",
                authenticate=True,
                challenge_error="invalid_token",
            )
            return

        self._failures.pop(client, None)
        self._log("auth_accepted", client, method, path)
        await self.app(scope, receive, send)

    # -- policy helpers -------------------------------------------------

    def _policy_enabled(self) -> bool:
        return self.policy.token is not None

    def _matches(self, presented: str) -> bool:
        expected = self.policy.token
        if expected is None:
            return True
        return hmac.compare_digest(_digest(presented.encode("utf-8")), _digest(expected))

    def _within_rate_limit(self, client: str, now: float) -> bool:
        limit = self.policy.requests_per_minute
        if limit <= 0:
            return True
        window = self._requests.setdefault(client, deque())
        cutoff = now - RATE_WINDOW_SECONDS
        while window and window[0] < cutoff:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        self._prune(self._requests)
        return True

    def _record_failure(self, client: str, now: float) -> None:
        failures = self._failures.setdefault(client, deque())
        cutoff = now - self.policy.failure_window_seconds
        while failures and failures[0] < cutoff:
            failures.popleft()
        failures.append(now)
        if len(failures) >= self.policy.max_failures:
            self._locked_until[client] = now + self.policy.failure_window_seconds
        self._prune(self._failures)

    def _lockout_remaining(self, client: str, now: float) -> int | None:
        until = self._locked_until.get(client)
        if until is None:
            return None
        if until <= now:
            self._locked_until.pop(client, None)
            self._failures.pop(client, None)
            return None
        return max(1, int(until - now + 0.999))

    @staticmethod
    def _prune(store: dict[str, deque[float]]) -> None:
        if len(store) <= MAX_TRACKED_CLIENTS:
            return
        for key in [key for key, value in store.items() if not value]:
            store.pop(key, None)

    # -- responses and logging -----------------------------------------

    def _log(
        self,
        event: str,
        client: str,
        method: str,
        path: str,
        *,
        retry_after: int | None = None,
    ) -> None:
        if event == "auth_accepted":
            security_logger.info(
                "security_event=%s client=%s method=%s path=%s", event, client, method, path
            )
            return
        security_logger.warning(
            "security_event=%s client=%s method=%s path=%s retry_after=%s",
            event,
            client,
            method,
            path,
            retry_after,
        )

    async def _reject(
        self,
        send: Send,
        *,
        status: int,
        error: str,
        description: str,
        retry_after: int | None = None,
        authenticate: bool = False,
        challenge_error: str | None = "invalid_token",
    ) -> None:
        body = json.dumps({"error": error, "error_description": description}).encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]
        if authenticate:
            challenge = f'Bearer realm="{REALM}"'
            if challenge_error:
                challenge = f'{challenge}, error="{challenge_error}"'
            headers.append((b"www-authenticate", challenge.encode("ascii")))
        if retry_after is not None:
            headers.append((b"retry-after", str(retry_after).encode("ascii")))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def _parse_credentials(header: str | None) -> tuple[str | None, str]:
    """Return (token, rejection reason). The token itself is never logged."""
    if header is None or not header.strip():
        return None, "missing"
    parts = header.split(None, 1)
    if len(parts) != 2:
        return None, "malformed"
    scheme, credentials = parts
    if scheme.lower() != "bearer":
        return None, "unsupported_scheme"
    token = credentials.strip()
    if not token:
        return None, "malformed"
    return token, "bearer"
