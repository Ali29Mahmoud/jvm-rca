"""CLI for remediation proposals, human approval/rejection, audit inspection, API serving, and S13 demo."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path
from typing import Any

from benchmark.agent_j.models import DEFAULT_NAMESPACE
from benchmark.remediation.api import create_http_server
from benchmark.remediation.engine import RemediationEngine, RemediationError


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _build_engine(args: argparse.Namespace) -> RemediationEngine:
    return RemediationEngine(
        state_dir=args.state_dir,
        audit_log_path=args.audit_log,
    )


def _add_common_propose_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target", required=True, help="Deployment, service, or pod name")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    parser.add_argument("--reason", default="")
    parser.add_argument("--scenario", default=None, dest="scenario_id")
    parser.add_argument("--actor", default=getpass.getuser())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m benchmark.remediation",
        description="Human-in-the-loop remediation proposal, approval, verification, and audit CLI",
    )
    parser.add_argument("--state-dir", type=Path, default=None, help="Directory for proposals.json and audit.jsonl")
    parser.add_argument("--audit-log", type=Path, default=None, help="Override path to JSONL audit log")
    sub = parser.add_subparsers(dest="command", required=True)

    # list
    p_list = sub.add_parser("list", help="List remediation proposals")
    p_list.add_argument("--status", default=None)

    # show
    p_show = sub.add_parser("show", help="Show one proposal by ID")
    p_show.add_argument("proposal_id")

    # propose
    p_propose = sub.add_parser("propose", help="Create a remediation proposal (changes nothing)")
    propose_sub = p_propose.add_subparsers(dest="action_cmd", required=True)

    p_restart = propose_sub.add_parser("restart-pod", help="Propose restarting a single pod")
    _add_common_propose_flags(p_restart)

    p_rollback = propose_sub.add_parser("rollback", help="Propose rolling back a deployment")
    _add_common_propose_flags(p_rollback)
    p_rollback.add_argument("--to-revision", type=int, default=None)

    p_scale = propose_sub.add_parser("scale", help="Propose scaling a deployment")
    _add_common_propose_flags(p_scale)
    p_scale.add_argument("--replicas", type=int, required=True)

    p_pool = propose_sub.add_parser("set-pool-size", help="Propose updating HikariCP max pool size")
    _add_common_propose_flags(p_pool)
    p_pool.add_argument("--pool-size", type=int, required=True)
    p_pool.add_argument("--env-var", default="SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE")

    p_flag = propose_sub.add_parser("toggle-flag", help="Propose toggling a feature/config flag env var")
    _add_common_propose_flags(p_flag)
    p_flag.add_argument("--flag", required=True, dest="flag_name")
    flag_val = p_flag.add_mutually_exclusive_group(required=True)
    flag_val.add_argument("--enabled", action="store_true")
    flag_val.add_argument("--disabled", action="store_true")
    flag_val.add_argument("--value", default=None)

    p_raw = propose_sub.add_parser("raw", help="Submit an arbitrary action name (for guardrail testing)")
    _add_common_propose_flags(p_raw)
    p_raw.add_argument("--action", required=True)
    p_raw.add_argument("--params", default="{}", help="JSON object of parameters")

    # approve
    p_approve = sub.add_parser("approve", help="Approve (and execute/verify) a pending proposal")
    p_approve.add_argument("proposal_id")
    p_approve.add_argument("--approver", default=getpass.getuser())
    p_approve.add_argument("--note", default="")
    p_approve.add_argument("--scenario", default=None, dest="scenario_id")
    p_approve.add_argument("--no-execute", action="store_true")
    p_approve.add_argument("--no-verify", action="store_true")
    p_approve.add_argument("--no-auto-rollback", action="store_true")
    p_approve.add_argument("--rollback-on-failure", action="store_true")
    p_approve.add_argument("--rollout-timeout", type=int, default=90)
    p_approve.add_argument("--verify-timeout", type=float, default=None)
    p_approve.add_argument("--verify-interval", type=float, default=None)
    p_approve.add_argument("--initial-delay", type=float, default=None)

    # reject
    p_reject = sub.add_parser("reject", help="Reject a pending proposal (never executes)")
    p_reject.add_argument("proposal_id")
    p_reject.add_argument("--approver", default=getpass.getuser())
    p_reject.add_argument("--reason", default="Rejected by operator")

    # execute
    p_exec = sub.add_parser("execute", help="Execute an already-approved proposal")
    p_exec.add_argument("proposal_id")
    p_exec.add_argument("--actor", default=getpass.getuser())
    p_exec.add_argument("--scenario", default=None, dest="scenario_id")
    p_exec.add_argument("--no-verify", action="store_true")
    p_exec.add_argument("--no-auto-rollback", action="store_true")
    p_exec.add_argument("--rollback-on-failure", action="store_true")
    p_exec.add_argument("--rollout-timeout", type=int, default=90)
    p_exec.add_argument("--verify-timeout", type=float, default=None)
    p_exec.add_argument("--verify-interval", type=float, default=None)
    p_exec.add_argument("--initial-delay", type=float, default=None)

    # audit
    p_audit = sub.add_parser("audit", help="Read append-only JSONL audit events")
    p_audit.add_argument("--proposal-id", default=None)
    p_audit.add_argument("--limit", type=int, default=50)

    # serve
    p_serve = sub.add_parser("serve", help="Run HTTP human-approval API + /mcp endpoint")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    # demo-s13
    p_demo = sub.add_parser("demo-s13", help="Interactive S13 propose -> approve -> execute -> verify demo")
    decision_grp = p_demo.add_mutually_exclusive_group()
    decision_grp.add_argument("--auto-approve", action="store_true")
    decision_grp.add_argument("--reject", action="store_true")
    p_demo.add_argument("--approver", default=getpass.getuser())
    p_demo.add_argument("--verify-timeout", type=float, default=None)
    p_demo.add_argument("--verify-interval", type=float, default=None)
    p_demo.add_argument("--initial-delay", type=float, default=None)

    args = parser.parse_args(argv)
    engine = _build_engine(args)

    try:
        if args.command == "list":
            items = [p.model_dump(mode="json") for p in engine.list(status=args.status)]
            _print_json({"count": len(items), "proposals": items})
            return 0

        if args.command == "show":
            _print_json(engine.get(args.proposal_id).model_dump(mode="json"))
            return 0

        if args.command == "propose":
            if args.action_cmd == "restart-pod":
                action, params = "restart_pod", {}
            elif args.action_cmd == "rollback":
                action = "rollback"
                params = {"to_revision": args.to_revision} if args.to_revision is not None else {}
            elif args.action_cmd == "scale":
                action, params = "scale", {"replicas": args.replicas}
            elif args.action_cmd == "set-pool-size":
                action, params = "set_pool_size", {"pool_size": args.pool_size, "env_var": args.env_var}
            elif args.action_cmd == "toggle-flag":
                action = "toggle_flag"
                val = args.value if args.value is not None else ("true" if args.enabled else "false")
                params = {"flag_name": args.flag_name, "value": val}
            else:
                action = args.action
                params = json.loads(args.params)

            proposal = engine.propose(
                action=action,
                target=args.target,
                namespace=args.namespace,
                parameters=params,
                reason=args.reason,
                scenario_id=args.scenario_id,
                actor=args.actor,
            )
            _print_json(proposal.model_dump(mode="json"))
            return 2 if proposal.status == "refused" else 0

        if args.command == "approve":
            proposal = engine.approve(
                args.proposal_id,
                approver=args.approver,
                note=args.note,
                execute=not args.no_execute,
                verify=not args.no_verify,
                scenario_id=args.scenario_id,
                auto_rollback=not args.no_auto_rollback,
                rollback_on_failure=args.rollback_on_failure,
                rollout_timeout_seconds=args.rollout_timeout,
                verify_timeout_seconds=args.verify_timeout,
                verify_interval_seconds=args.verify_interval,
                initial_delay_seconds=args.initial_delay,
            )
            _print_json(proposal.model_dump(mode="json"))
            return 0 if proposal.status in {"approved", "executed_verified"} else 1

        if args.command == "reject":
            proposal = engine.reject(args.proposal_id, approver=args.approver, reason=args.reason)
            _print_json(proposal.model_dump(mode="json"))
            return 0

        if args.command == "execute":
            proposal = engine.execute(
                args.proposal_id,
                actor=args.actor,
                verify=not args.no_verify,
                scenario_id=args.scenario_id,
                auto_rollback=not args.no_auto_rollback,
                rollback_on_failure=args.rollback_on_failure,
                rollout_timeout_seconds=args.rollout_timeout,
                verify_timeout_seconds=args.verify_timeout,
                verify_interval_seconds=args.verify_interval,
                initial_delay_seconds=args.initial_delay,
            )
            _print_json(proposal.model_dump(mode="json"))
            return 0 if proposal.status == "executed_verified" else 1

        if args.command == "audit":
            events = [e.model_dump(mode="json") for e in engine.read_audit(proposal_id=args.proposal_id, limit=args.limit)]
            _print_json({"count": len(events), "events": events})
            return 0

        if args.command == "serve":
            from benchmark.mcp.server import MCPServer
            from benchmark.remediation.tools import AgentJRemediationTools

            toolset = AgentJRemediationTools(remediation_engine=engine)
            mcp = MCPServer(toolset.specs())
            httpd = create_http_server(engine, host=args.host, port=args.port, mcp_server=mcp)
            print(f"Remediation Approval API + MCP HTTP server listening on http://{args.host}:{args.port}", flush=True)
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                httpd.shutdown()
            return 0

        if args.command == "demo-s13":
            proposal = engine.propose(
                action="rollback",
                target="order-service",
                namespace=DEFAULT_NAMESPACE,
                reason="S13 bad revision causing CrashLoopBackOff and error logs",
                scenario_id="S13",
                actor="agent-j",
            )
            print("=== Step 1: Proposal Created (no cluster mutation yet) ===")
            _print_json(proposal.model_dump(mode="json"))
            if proposal.status == "refused":
                return 2

            if args.auto_approve:
                approved = True
            elif args.reject:
                approved = False
            else:
                answer = input(f"\nApprove proposal {proposal.proposal_id} ({' '.join(proposal.command)})? [y/N]: ").strip().lower()
                approved = answer in {"y", "yes"}

            if not approved:
                rejected = engine.reject(proposal.proposal_id, approver=args.approver, reason="Declined in S13 demo")
                print("\n=== Step 2: Proposal Rejected ===")
                _print_json(rejected.model_dump(mode="json"))
                return 0

            result = engine.approve(
                proposal.proposal_id,
                approver=args.approver,
                note="Approved in S13 demo",
                execute=True,
                verify=True,
                scenario_id="S13",
                verify_timeout_seconds=args.verify_timeout,
                verify_interval_seconds=args.verify_interval,
                initial_delay_seconds=args.initial_delay,
            )
            print("\n=== Step 2: Approved, Executed, and Verified ===")
            _print_json(result.model_dump(mode="json"))
            events = [e.model_dump(mode="json") for e in engine.read_audit(proposal_id=proposal.proposal_id)]
            print("\n=== Audit Trail ===")
            _print_json(events)
            return 0 if result.status == "executed_verified" else 1
    except RemediationError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
