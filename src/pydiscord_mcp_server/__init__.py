"""Version is read from the installed package metadata so it cannot drift from pyproject.toml."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pydiscord-mcp-server")
except PackageNotFoundError:  # pragma: no cover - running from an uninstalled source tree
    __version__ = "0.3.0"
