"""Generate a strong ``MCP_AUTH_TOKEN`` and store it without echoing it.

The value is generated with ``secrets.token_urlsafe`` (384 bits of entropy).
It is written to a ``.env`` file with owner-only permissions, or printed only
when ``--show`` is passed explicitly so the operator can paste it into their MCP
client. Nothing else ever prints it.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

TOKEN_BYTES = 48
ENV_KEY = "MCP_AUTH_TOKEN"


def generate_token() -> str:
    """Return a fresh URL-safe token (64 characters)."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def upsert_env(path: Path, token: str) -> None:
    """Set ``MCP_AUTH_TOKEN`` in ``path``, replacing any existing value in place."""
    line = f"{ENV_KEY}={token}\n"
    if path.exists():
        entries = path.read_text(encoding="utf-8").splitlines(keepends=True)
        output: list[str] = []
        replaced = False
        for entry in entries:
            if entry.split("=", 1)[0].strip() == ENV_KEY:
                if not replaced:
                    output.append(line)
                    replaced = True
                continue
            output.append(entry)
        if not replaced:
            if output and not output[-1].endswith("\n"):
                output[-1] = output[-1] + "\n"
            output.append(line)
        path.write_text("".join(output), encoding="utf-8")
    else:
        path.write_text(line, encoding="utf-8")
    os.chmod(path, 0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pydiscord-mcp-token",
        description=(
            "Generate an MCP bearer token. Use --env-file to store it and --show "
            "to print it for the MCP client configuration."
        ),
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Write MCP_AUTH_TOKEN into this .env file (created if missing, mode 0600).",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Print the token to stdout so it can be pasted into the MCP client.",
    )
    args = parser.parse_args(argv)
    if args.env_file is None and not args.show:
        parser.error("pass --env-file and/or --show")

    token = generate_token()
    if args.env_file is not None:
        upsert_env(args.env_file, token)
        print(f"{ENV_KEY} written to {args.env_file} (value not displayed)", file=sys.stderr)
    if args.show:
        print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
