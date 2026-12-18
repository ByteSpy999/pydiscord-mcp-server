#!/usr/bin/env python3
"""Acceptance check for a deployed MCP endpoint.

Runs only non-destructive requests: authentication failures, one MCP
initialization, a tool listing, and the health endpoints. No tool that changes
Discord state is called.

    export MCP_AUTH_TOKEN=...           # or --env-file .env
    python scripts/verify_remote.py --url https://mcp.example.com/mcp

Exit code 0 means every check passed. The token is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL_VERSION = "2025-11-25"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "verify-remote", "version": "1"},
    },
}
ACCEPT = "application/json, text/event-stream"


def request(
    url: str,
    *,
    method: str = "POST",
    payload: dict | None = None,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 15.0,
    insecure: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": ACCEPT, "Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    context = ssl.create_default_context()
    if insecure:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def token_from_env_file(path: Path) -> str | None:
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("MCP_AUTH_TOKEN="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            return value or None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify a deployed MCP endpoint.")
    parser.add_argument("--url", required=True, help="Full MCP URL, e.g. https://host/mcp")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip TLS verification (local self-signed test certificates only).",
    )
    args = parser.parse_args()

    token = os.environ.get("MCP_AUTH_TOKEN") or token_from_env_file(args.env_file)
    if not token:
        print("No MCP_AUTH_TOKEN in the environment or .env file.", file=sys.stderr)
        return 2

    base = args.url.rsplit("/mcp", 1)[0]
    results: list[tuple[bool, str, str]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        results.append((ok, name, detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")

    status, headers, body = request(args.url, payload=INITIALIZE, insecure=args.insecure)
    check("reject without token", status == 401, f"HTTP {status}")
    check(
        "challenge header",
        "www-authenticate" in {key.lower() for key in headers},
        f"HTTP {status}",
    )
    check("no token in body", token.encode() not in body, "response body clean")

    status, _, _ = request(
        args.url, payload=INITIALIZE, token="x" * len(token), insecure=args.insecure
    )
    check("reject with a wrong token", status == 401, f"HTTP {status}")

    status, _, body = request(args.url, payload=INITIALIZE, token=token, insecure=args.insecure)
    server = ""
    if status == 200:
        try:
            server = json.loads(body)["result"]["serverInfo"]["name"]
        except (KeyError, ValueError):
            server = ""
    check("initialize with token", status == 200 and bool(server), f"HTTP {status} {server}")

    status, _, body = request(
        args.url,
        payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        token=token,
        extra_headers={"MCP-Protocol-Version": PROTOCOL_VERSION},
        insecure=args.insecure,
    )
    count = 0
    if status == 200:
        try:
            count = len(json.loads(body)["result"]["tools"])
        except (KeyError, ValueError):
            count = 0
    check("tools/list", status == 200 and count > 0, f"HTTP {status}, {count} tools")

    for path, expected in (("/health/live", {200}), ("/health/ready", {200, 503})):
        status, _, body = request(base + path, method="GET", timeout=10.0, insecure=args.insecure)
        check(path, status in expected, f"HTTP {status} {body[:40].decode(errors='replace')}")

    failed = [name for ok, name, _ in results if not ok]
    print()
    if failed:
        print(f"{len(failed)} check(s) failed: {', '.join(failed)}")
        return 1
    print(f"All {len(results)} checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
