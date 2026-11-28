"""MCP stdio/HTTP clients and AgentG ToolSpec adapter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field, create_model

from benchmark.agent_g.models import StrictModel
from benchmark.agent_g.tools import ToolResult, ToolSpec


class MCPClientError(RuntimeError):
    """Raised when an MCP request fails or returns a JSON-RPC error."""


class _BaseMCPClient:
    def __init__(self) -> None:
        self._next_id = 0
        self._initialized = False

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        raise NotImplementedError

    def initialize(self) -> dict[str, Any]:
        result = self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "jvm-rca-mcp-client", "version": "0.1.0"},
            },
        )
        self._notify("notifications/initialized")
        self._initialized = True
        return result

    def ping(self) -> dict[str, Any]:
        return self._request("ping")

    def list_tools(self) -> list[dict[str, Any]]:
        if not self._initialized:
            self.initialize()
        res = self._request("tools/list")
        return list(res.get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._initialized:
            self.initialize()
        return self._request("tools/call", {"name": name, "arguments": arguments or {}})


class MCPStdioClient(_BaseMCPClient):
    """Line-delimited JSON-RPC 2.0 MCP client over a subprocess stdio pipe."""

    def __init__(
        self,
        command: list[str] | None = None,
        *,
        env: dict[str, str] | None = None,
        cwd: Path | str | None = None,
    ):
        super().__init__()
        self.command = command or [sys.executable, "-m", "benchmark.mcp", "--transport", "stdio"]
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=merged_env,
            cwd=str(cwd) if cwd is not None else None,
        )

    def __enter__(self) -> "MCPStdioClient":
        self.initialize()
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=3)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=3)

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self._proc.stdin is not None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        req_id = self._alloc_id()
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise MCPClientError(f"MCP server closed stdout unexpectedly while handling {method}: {stderr.strip()}")
        resp = json.loads(line)
        if "error" in resp:
            err = resp["error"]
            raise MCPClientError(f"MCP error {err.get('code')}: {err.get('message')}")
        return resp.get("result")


class MCPHttpClient(_BaseMCPClient):
    """JSON-RPC 2.0 MCP client over HTTP POST /mcp."""

    def __init__(self, url: str = "http://127.0.0.1:8765/mcp", *, timeout: float = 30.0):
        super().__init__()
        self.url = url
        self.timeout = timeout

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        req = urllib.request.Request(
            self.url,
            data=json.dumps(msg).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout):
            pass

    def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._alloc_id()
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        req = urllib.request.Request(
            self.url,
            data=json.dumps(msg).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if "error" in body:
            err = body["error"]
            raise MCPClientError(f"MCP error {err.get('code')}: {err.get('message')}")
        return body.get("result")


class _PermissiveArgs(StrictModel):
    model_config = ConfigDict(extra="allow")


class MCPToolAdapter:
    """Expose an MCP client's remote tools as AgentG/AgentJ-compatible ToolSpecs."""

    def __init__(self, client: _BaseMCPClient):
        self.client = client
        self._evidence_number = 0

    @staticmethod
    def _build_args_model(name: str, input_schema: dict[str, Any]) -> type[StrictModel]:
        props = input_schema.get("properties", {})
        required = set(input_schema.get("required", []))
        fields: dict[str, tuple[Any, Any]] = {}
        for key, prop_schema in props.items():
            default = ... if key in required else prop_schema.get("default")
            fields[key] = (Any, Field(default=default))
        return create_model(f"MCP_{name}_Args", __base__=_PermissiveArgs, **fields)  # type: ignore[call-overload]

    def specs(self) -> list[ToolSpec]:
        tools = self.client.list_tools()
        specs: list[ToolSpec] = []
        for tool in tools:
            name = tool["name"]
            desc = tool.get("description", "")
            schema = tool.get("inputSchema", {"type": "object", "properties": {}})
            args_model = self._build_args_model(name, schema)

            def _make_fn(tool_name: str):
                def _call(args: Any) -> ToolResult:
                    payload = args.model_dump() if hasattr(args, "model_dump") else dict(args)
                    res = self.client.call_tool(tool_name, payload)
                    structured = res.get("structuredContent")
                    if isinstance(structured, dict) and "evidence_id" in structured:
                        return ToolResult.model_validate(structured)
                    text = ""
                    content = res.get("content", [])
                    if content and isinstance(content[0], dict):
                        text = str(content[0].get("text", ""))
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict) and "evidence_id" in parsed:
                            return ToolResult.model_validate(parsed)
                    except json.JSONDecodeError:
                        pass
                    self._evidence_number += 1
                    return ToolResult(
                        evidence_id=f"E{self._evidence_number}",
                        tool=tool_name,
                        summary=text,
                        items=[],
                        truncated=False,
                        original_chars=len(text),
                    )

                return _call

            specs.append(ToolSpec(name=name, description=desc, args_model=args_model, function=_make_fn(name)))
        return specs
