"""Bridge the chat agent to the same MCP tool registry Claude uses.

One tool surface, one set of annotations: a tool that is destructive for an MCP
client is destructive for a Discord message too.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp.server import MCPServer

logger = logging.getLogger(__name__)

MAX_TOOL_OUTPUT = 1200
MAX_DESCRIPTION = 45


class ToolRegistryError(RuntimeError):
    """The MCP tool manager is not reachable, so chat tools cannot be offered."""


def _stringify(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts: list[str] = []
        for item in result:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                parts.append(text)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(str(item))
        return "\n".join(parts) if parts else "OK"
    dump = getattr(result, "model_dump_json", None)
    if callable(dump):
        dumped = dump()
        if isinstance(dumped, str):
            return dumped
    try:
        return json.dumps(result, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(result)


class ToolRegistry:
    """Read-only view of the MCP tools plus a guarded caller."""

    def __init__(self, mcp: MCPServer, *, allow_destructive: bool = False) -> None:
        manager = getattr(mcp, "_tool_manager", None)
        if manager is None or not hasattr(manager, "list_tools"):
            raise ToolRegistryError("MCP tool manager is unavailable; chat tools are disabled.")
        self._manager = manager
        self.allow_destructive = allow_destructive

    def _tools(self) -> list[Any]:
        return list(self._manager.list_tools())

    def names(self) -> list[str]:
        return [tool.name for tool in self._tools()]

    def is_destructive(self, name: str) -> bool:
        tool = self._manager.get_tool(name)
        if tool is None:
            return False
        annotations = getattr(tool, "annotations", None)
        return bool(getattr(annotations, "destructive_hint", False))

    @staticmethod
    def _compact_parameters(schema: Any) -> dict[str, Any]:
        """Keep types, names and required flags; drop prose.

        A free provider counts the whole tool payload against its tokens-per-minute
        budget, so descriptions here cost tool calls.
        """
        if not isinstance(schema, dict):
            return {"type": "object", "properties": {}}
        properties: dict[str, Any] = {}
        for name, spec in (schema.get("properties") or {}).items():
            if not isinstance(spec, dict):
                properties[name] = {"type": "string"}
                continue
            compact: dict[str, Any] = {"type": spec.get("type", "string")}
            if "enum" in spec:
                compact["enum"] = spec["enum"]
            if "anyOf" in spec:
                compact["type"] = "string"
            properties[name] = compact
        compact_schema: dict[str, Any] = {"type": "object", "properties": properties}
        if schema.get("required"):
            compact_schema["required"] = schema["required"]
        return compact_schema

    def _select(self, query: str) -> list[Any]:
        """Offer every tool.

        Keyword filtering hid tools the user could plainly see existed, so the
        bot answered "I don't have that tool". The whole surface is sent instead;
        one-line descriptions and compact schemas keep the payload affordable.
        """
        del query
        return [
            tool
            for tool in self._tools()
            if self.allow_destructive or not self.is_destructive(tool.name)
        ]

    def schemas(self, query: str = "") -> list[dict[str, Any]]:
        """OpenAI-style tool schemas, with destructive tools withheld by default."""
        schemas: list[dict[str, Any]] = []
        for tool in self._select(query):
            if not self.allow_destructive and self.is_destructive(tool.name):
                continue
            description = (getattr(tool, "description", "") or "")[:MAX_DESCRIPTION]
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": description,
                        "parameters": self._compact_parameters(getattr(tool, "inputSchema", None)),
                    },
                }
            )
        return schemas

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self._manager.get_tool(name)
        if tool is None:
            return f"UNKNOWN_TOOL: no tool named {name}."
        if self.is_destructive(name) and not self.allow_destructive:
            return "BLOCKED_DESTRUCTIVE: this tool is disabled in chat mode."
        try:
            result = await tool.run(arguments, None, convert_result=True)
        except Exception as error:  # noqa: BLE001 - tool failures are reported, never raised
            message = str(error) or type(error).__name__
            logger.warning("chat_tool_error tool=%s error=%s", name, message[:200])
            return f"TOOL_ERROR: {message[:500]}"
        return _stringify(result)[:MAX_TOOL_OUTPUT]

    def stats(self) -> tuple[int, int]:
        """Tool count and serialized schema size, for the startup log."""
        schemas = self.schemas()
        return len(schemas), len(json.dumps(schemas, ensure_ascii=False))
