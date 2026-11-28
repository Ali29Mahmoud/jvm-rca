"""CLI entrypoint for running the MCP server (stdio/HTTP) or invoking it as an MCP client."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from benchmark.agent_j import AgentJTools
from benchmark.mcp.client import MCPHttpClient, MCPStdioClient
from benchmark.mcp.server import MCPServer
from benchmark.remediation.api import create_http_server
from benchmark.remediation.engine import RemediationEngine
from benchmark.remediation.tools import AgentJRemediationTools


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m benchmark.mcp",
        description="JVM-RCA MCP server (stdio/HTTP) and diagnostic/remediation MCP client",
    )
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--read-only", action="store_true", help="Expose only diagnostic tools (omit remediation proposals)")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--audit-log", type=Path, default=None)

    sub = parser.add_subparsers(dest="subcommand")
    p_client = sub.add_parser("client", help="Act as an MCP client to inspect/call the server")
    client_sub = p_client.add_subparsers(dest="client_cmd", required=True)

    p_list = client_sub.add_parser("list-tools", help="Connect over MCP, initialize, and list tools")
    p_list.add_argument("--url", default=None, help="HTTP MCP endpoint URL (uses stdio if omitted)")

    p_call = client_sub.add_parser("call-tool", help="Connect over MCP, initialize, and call a tool")
    p_call.add_argument("tool_name")
    p_call.add_argument("--args", default="{}", help="JSON object of tool arguments")
    p_call.add_argument("--url", default=None, help="HTTP MCP endpoint URL (uses stdio if omitted)")

    args = parser.parse_args(argv)

    if args.subcommand == "client":
        if args.url:
            client = MCPHttpClient(args.url)
            init = client.initialize()
            if args.client_cmd == "list-tools":
                print(json.dumps({"server": init, "tools": client.list_tools()}, indent=2))
            else:
                result = client.call_tool(args.tool_name, json.loads(args.args))
                print(json.dumps(result, indent=2))
            return 0

        cmd = [sys.executable, "-m", "benchmark.mcp", "--transport", "stdio"]
        if args.read_only:
            cmd.append("--read-only")
        if args.state_dir is not None:
            cmd.extend(["--state-dir", str(args.state_dir)])
        if args.audit_log is not None:
            cmd.extend(["--audit-log", str(args.audit_log)])

        with MCPStdioClient(command=cmd) as client:
            if args.client_cmd == "list-tools":
                print(json.dumps({"tools": client.list_tools()}, indent=2))
            else:
                result = client.call_tool(args.tool_name, json.loads(args.args))
                print(json.dumps(result, indent=2))
        return 0

    engine = RemediationEngine(state_dir=args.state_dir, audit_log_path=args.audit_log)
    if args.read_only:
        toolset = AgentJTools()
    else:
        toolset = AgentJRemediationTools(remediation_engine=engine)
    mcp_server = MCPServer(toolset.specs())

    if args.transport == "stdio":
        mcp_server.serve_stdio()
        return 0

    httpd = create_http_server(engine, host=args.host, port=args.port, mcp_server=mcp_server)
    print(
        f"MCP HTTP + Approval API server listening on http://{args.host}:{args.port} "
        f"(MCP: POST /mcp, Approval API: /proposals, /audit)",
        file=sys.stderr,
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
