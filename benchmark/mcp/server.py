"""MCP JSON-RPC 2.0 server wrapping AgentJTools and proposal-only RemediationToolset."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from pydantic import ValidationError

from benchmark.agent_g.tools import ToolResult, ToolSpec

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class MCPServer:
    """Minimal spec-compliant MCP server exposing ToolSpec collections over stdio or HTTP."""

    def __init__(
        self,
        tool_specs: list[ToolSpec],
        *,
        name: str = "jvm-rca-mcp",
        version: str = "0.1.0",
    ):
        self._specs: dict[str, ToolSpec] = {spec.name: spec for spec in tool_specs}
        self.name = name
        self.version = version

    def list_tools(self) -> list[dict[str, Any]]:
        """Return MCP Tool definitions for all wrapped tools."""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.json_schema,
            }
            for spec in self._specs.values()
        ]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a wrapped tool function and return an MCP CallToolResult."""
        spec = self._specs.get(name)
        if spec is None:
            raise KeyError(name)
        try:
            result = spec.function(arguments or {})
        except (ValidationError, ValueError, Exception) as exc:
            err_payload = {"error": f"{type(exc).__name__}: {exc}", "tool": name}
            return {
                "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                "isError": True,
            }

        if isinstance(result, ToolResult):
            payload = result.model_dump(mode="json")
            is_refused = bool(
                result.items
                and isinstance(result.items[0], dict)
                and result.items[0].get("status") == "refused"
            )
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
                "structuredContent": payload,
                "isError": is_refused,
            }

        text = json.dumps(result, ensure_ascii=False, default=str) if not isinstance(result, str) else result
        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }

    def handle_single(self, request: Any) -> dict[str, Any] | None:
        """Handle one JSON-RPC 2.0 request or notification."""
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or "method" not in request:
            req_id = request.get("id") if isinstance(request, dict) else None
            return _jsonrpc_error(req_id, -32600, "Invalid Request")

        method = request["method"]
        req_id = request.get("id")
        is_notification = "id" not in request or req_id is None

        if is_notification or str(method).startswith("notifications/"):
            return None

        params = request.get("params") or {}
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: must be an object")

        if method == "initialize":
            client_version = str(params.get("protocolVersion", ""))
            negotiated = (
                client_version
                if client_version in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[-1]
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": self.version},
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self.list_tools()})

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(req_id, -32602, "Invalid params: 'name' must be a non-empty string")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")
            try:
                tool_result = self.call_tool(tool_name, arguments)
            except KeyError:
                return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
            return _jsonrpc_result(req_id, tool_result)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def handle_message(self, payload: Any) -> Any:
        """Handle either a single JSON-RPC object or a JSON-RPC batch array."""
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, -32600, "Invalid Request: empty batch")
            responses = [resp for item in payload if (resp := self.handle_single(item)) is not None]
            return responses or None
        return self.handle_single(payload)

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Serve newline-delimited JSON-RPC 2.0 messages over stdio."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                err = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
                out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            response = self.handle_message(payload)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False, default=str) + "\n")
                out_stream.flush()
