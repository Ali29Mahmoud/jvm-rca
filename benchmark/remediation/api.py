"""Stdlib HTTP server exposing the human-approval REST API and optional /mcp endpoint."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from pydantic import ValidationError

from benchmark.remediation.engine import (
    GuardrailRefusalError,
    ProposalNotFoundError,
    ProposalStateError,
    RemediationEngine,
)
from benchmark.remediation.models import GenericProposalArgs, ProposalStatus


def create_http_server(
    engine: RemediationEngine,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    mcp_server: Any | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the approval API (and optional Streamable HTTP MCP)."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "jvm-rca-remediation/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Keep stdout clean when embedded or tested.
            return

        def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if headers:
                for key, val in headers.items():
                    self.send_header(key, val)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length == 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON request body must be an object")
            return data

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if path == "/health":
                self._send_json(HTTPStatus.OK, {"status": "ok"})
                return

            if path == "/tools":
                if mcp_server is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "MCP server not attached"})
                    return
                self._send_json(HTTPStatus.OK, {"tools": mcp_server.list_tools()})
                return

            if path == "/proposals":
                raw_status = query.get("status", [None])[0]
                status_filter: ProposalStatus | None = raw_status  # type: ignore[assignment]
                try:
                    items = [p.model_dump(mode="json") for p in engine.list(status=status_filter)]
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, {"count": len(items), "proposals": items})
                return

            if path.startswith("/proposals/"):
                proposal_id = path[len("/proposals/"):]
                if "/" in proposal_id or not proposal_id:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                    return
                try:
                    proposal = engine.get(proposal_id)
                except ProposalNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, proposal.model_dump(mode="json"))
                return

            if path == "/audit":
                proposal_id = query.get("proposal_id", [None])[0]
                limit_raw = query.get("limit", [None])[0]
                limit = int(limit_raw) if limit_raw and limit_raw.isdigit() else None
                events = [e.model_dump(mode="json") for e in engine.read_audit(proposal_id=proposal_id, limit=limit)]
                self._send_json(HTTPStatus.OK, {"count": len(events), "events": events})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path {path}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            if path == "/mcp":
                if mcp_server is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "MCP server not attached"})
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                try:
                    req = json.loads(raw)
                except json.JSONDecodeError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    )
                    return
                response = mcp_server.handle_message(req)
                if response is None:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(HTTPStatus.OK, response)
                return

            try:
                body = self._read_json()
            except (json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/proposals":
                try:
                    req_args = GenericProposalArgs.model_validate(body)
                except ValidationError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                proposal = engine.propose(
                    action=req_args.action,
                    target=req_args.target,
                    namespace=req_args.namespace,
                    parameters=req_args.parameters,
                    reason=req_args.reason,
                    scenario_id=req_args.scenario_id,
                    actor=str(body.get("actor", "api")),
                )
                code = HTTPStatus.FORBIDDEN if proposal.status == "refused" else HTTPStatus.CREATED
                self._send_json(code, proposal.model_dump(mode="json"))
                return

            parts = [seg for seg in path.split("/") if seg]
            if len(parts) == 3 and parts[0] == "proposals":
                proposal_id, verb = parts[1], parts[2]
                try:
                    if verb == "approve":
                        proposal = engine.approve(
                            proposal_id,
                            approver=str(body.get("approver", "api-user")),
                            note=str(body.get("note", "")),
                            execute=bool(body.get("execute", True)),
                            verify=bool(body.get("verify", True)),
                            scenario_id=body.get("scenario_id"),
                            auto_rollback=bool(body.get("auto_rollback", True)),
                            rollback_on_failure=bool(body.get("rollback_on_failure", False)),
                            rollout_timeout_seconds=int(body.get("rollout_timeout_seconds", 90)),
                            verify_timeout_seconds=body.get("verify_timeout_seconds"),
                            verify_interval_seconds=body.get("verify_interval_seconds"),
                            initial_delay_seconds=body.get("initial_delay_seconds"),
                        )
                        self._send_json(HTTPStatus.OK, proposal.model_dump(mode="json"))
                        return
                    if verb == "reject":
                        proposal = engine.reject(
                            proposal_id,
                            approver=str(body.get("approver", "api-user")),
                            reason=str(body.get("reason", "")),
                        )
                        self._send_json(HTTPStatus.OK, proposal.model_dump(mode="json"))
                        return
                    if verb == "execute":
                        proposal = engine.execute(
                            proposal_id,
                            actor=str(body.get("actor", "api-user")),
                            verify=bool(body.get("verify", True)),
                            scenario_id=body.get("scenario_id"),
                            auto_rollback=bool(body.get("auto_rollback", True)),
                            rollback_on_failure=bool(body.get("rollback_on_failure", False)),
                            rollout_timeout_seconds=int(body.get("rollout_timeout_seconds", 90)),
                            verify_timeout_seconds=body.get("verify_timeout_seconds"),
                            verify_interval_seconds=body.get("verify_interval_seconds"),
                            initial_delay_seconds=body.get("initial_delay_seconds"),
                        )
                        self._send_json(HTTPStatus.OK, proposal.model_dump(mode="json"))
                        return
                except ProposalNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except ProposalStateError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except GuardrailRefusalError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path {path}"})

    return ThreadingHTTPServer((host, port), Handler)
