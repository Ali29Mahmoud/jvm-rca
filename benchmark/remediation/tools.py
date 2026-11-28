"""Tool wrappers exposing proposal-only remediation tools alongside AgentJTools."""

from __future__ import annotations

from typing import Any

from benchmark.agent_g.tools import ToolResult, ToolSpec
from benchmark.agent_j.tools import AgentJTools
from benchmark.cluster import query_prometheus
from benchmark.remediation.engine import RemediationEngine
from benchmark.remediation.models import (
    AuditLogQueryArgs,
    ProposalGetArgs,
    ProposalQueryArgs,
    RemediationProposal,
    RestartPodArgs,
    RollbackArgs,
    ScaleArgs,
    SetPoolSizeArgs,
    ToggleFlagArgs,
)


def _proposal_payload(proposal: RemediationProposal) -> dict[str, Any]:
    return {
        "proposal_id": proposal.proposal_id,
        "status": proposal.status,
        "allowed": proposal.status != "refused",
        "action": proposal.action,
        "target": proposal.target,
        "resolved_target": proposal.resolved_target,
        "namespace": proposal.namespace,
        "parameters": proposal.parameters,
        "command": proposal.command,
        "dry_run_passed": proposal.dry_run_passed,
        "dry_run_output": proposal.dry_run_output,
        "refusal_reason": proposal.refusal_reason,
        "guardrail_checks": proposal.guardrail_checks,
        "scenario_id": proposal.scenario_id,
        "requires_human_approval": proposal.status == "pending",
    }


class RemediationToolset:
    """Proposal-only remediation tools plus read-only proposal/audit inspection."""

    def __init__(self, engine: RemediationEngine | None = None, *, actor: str = "agent"):
        self.engine = engine or RemediationEngine()
        self.actor = actor
        self._evidence_number = 0

    def _next_id(self) -> str:
        self._evidence_number += 1
        return f"R{self._evidence_number}"

    def _propose_action(
        self,
        *,
        tool_name: str,
        action: str,
        target: str,
        namespace: str,
        parameters: dict[str, Any],
        reason: str,
        scenario_id: str | None,
    ) -> ToolResult:
        proposal = self.engine.propose(
            action=action,
            target=target,
            namespace=namespace,
            parameters=parameters,
            reason=reason,
            scenario_id=scenario_id,
            actor=self.actor,
        )
        payload = _proposal_payload(proposal)
        import json

        return ToolResult(
            evidence_id=self._next_id(),
            tool=tool_name,
            summary=json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
            items=[payload],
            truncated=False,
            original_chars=0,
        )

    def propose_restart_pod(self, args: RestartPodArgs | dict[str, Any]) -> ToolResult:
        parsed = RestartPodArgs.model_validate(args)
        return self._propose_action(
            tool_name="propose_restart_pod",
            action="restart_pod",
            target=parsed.target,
            namespace=parsed.namespace,
            parameters={},
            reason=parsed.reason,
            scenario_id=parsed.scenario_id,
        )

    def propose_rollback(self, args: RollbackArgs | dict[str, Any]) -> ToolResult:
        parsed = RollbackArgs.model_validate(args)
        params = {"to_revision": parsed.to_revision} if parsed.to_revision is not None else {}
        return self._propose_action(
            tool_name="propose_rollback",
            action="rollback",
            target=parsed.target,
            namespace=parsed.namespace,
            parameters=params,
            reason=parsed.reason,
            scenario_id=parsed.scenario_id,
        )

    def propose_scale(self, args: ScaleArgs | dict[str, Any]) -> ToolResult:
        parsed = ScaleArgs.model_validate(args)
        return self._propose_action(
            tool_name="propose_scale",
            action="scale",
            target=parsed.target,
            namespace=parsed.namespace,
            parameters={"replicas": parsed.replicas},
            reason=parsed.reason,
            scenario_id=parsed.scenario_id,
        )

    def propose_set_pool_size(self, args: SetPoolSizeArgs | dict[str, Any]) -> ToolResult:
        parsed = SetPoolSizeArgs.model_validate(args)
        return self._propose_action(
            tool_name="propose_set_pool_size",
            action="set_pool_size",
            target=parsed.target,
            namespace=parsed.namespace,
            parameters={"pool_size": parsed.pool_size, "env_var": parsed.env_var},
            reason=parsed.reason,
            scenario_id=parsed.scenario_id,
        )

    def propose_toggle_flag(self, args: ToggleFlagArgs | dict[str, Any]) -> ToolResult:
        parsed = ToggleFlagArgs.model_validate(args)
        return self._propose_action(
            tool_name="propose_toggle_flag",
            action="toggle_flag",
            target=parsed.target,
            namespace=parsed.namespace,
            parameters={"flag_name": parsed.flag_name, "value": parsed.value},
            reason=parsed.reason,
            scenario_id=parsed.scenario_id,
        )

    def list_proposals(self, args: ProposalQueryArgs | dict[str, Any]) -> ToolResult:
        import json

        parsed = ProposalQueryArgs.model_validate(args)
        proposals = [_proposal_payload(p) for p in self.engine.list(status=parsed.status)]
        return ToolResult(
            evidence_id=self._next_id(),
            tool="list_proposals",
            summary=json.dumps({"count": len(proposals), "proposals": proposals}, ensure_ascii=False, sort_keys=True, default=str),
            items=proposals[:10],
            truncated=len(proposals) > 10,
            original_chars=0,
        )

    def get_proposal(self, args: ProposalGetArgs | dict[str, Any]) -> ToolResult:
        import json

        parsed = ProposalGetArgs.model_validate(args)
        proposal = self.engine.get(parsed.proposal_id)
        data = proposal.model_dump(mode="json")
        return ToolResult(
            evidence_id=self._next_id(),
            tool="get_proposal",
            summary=json.dumps(data, ensure_ascii=False, sort_keys=True, default=str),
            items=[data],
            truncated=False,
            original_chars=0,
        )

    def get_audit_log(self, args: AuditLogQueryArgs | dict[str, Any]) -> ToolResult:
        import json

        parsed = AuditLogQueryArgs.model_validate(args)
        events = [e.model_dump(mode="json") for e in self.engine.read_audit(proposal_id=parsed.proposal_id, limit=parsed.limit)]
        return ToolResult(
            evidence_id=self._next_id(),
            tool="get_audit_log",
            summary=json.dumps({"count": len(events), "events": events}, ensure_ascii=False, sort_keys=True, default=str),
            items=events[:10],
            truncated=len(events) > 10,
            original_chars=0,
        )

    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                "propose_restart_pod",
                "Propose restarting a single application pod (requires human approval; executes nothing).",
                RestartPodArgs,
                self.propose_restart_pod,
            ),
            ToolSpec(
                "propose_rollback",
                "Propose rolling back a Deployment to a prior revision (requires human approval; executes nothing).",
                RollbackArgs,
                self.propose_rollback,
            ),
            ToolSpec(
                "propose_scale",
                "Propose scaling a Deployment's replica count within blast-radius bounds (requires human approval).",
                ScaleArgs,
                self.propose_scale,
            ),
            ToolSpec(
                "propose_set_pool_size",
                "Propose changing a Deployment's HikariCP maximum pool size (requires human approval).",
                SetPoolSizeArgs,
                self.propose_set_pool_size,
            ),
            ToolSpec(
                "propose_toggle_flag",
                "Propose toggling an application feature/config flag env var (requires human approval).",
                ToggleFlagArgs,
                self.propose_toggle_flag,
            ),
            ToolSpec(
                "list_proposals",
                "List remediation proposals and their current approval/verification status (read-only).",
                ProposalQueryArgs,
                self.list_proposals,
            ),
            ToolSpec(
                "get_proposal",
                "Fetch full details, dry-run output, and verification status for one proposal (read-only).",
                ProposalGetArgs,
                self.get_proposal,
            ),
            ToolSpec(
                "get_audit_log",
                "Read recent entries from the append-only remediation JSONL audit log (read-only).",
                AuditLogQueryArgs,
                self.get_audit_log,
            ),
        ]


class AgentJRemediationTools(AgentJTools):
    """AgentJTools combined with proposal-only remediation tools for MCP and agent execution."""

    def __init__(
        self,
        *args: Any,
        remediation_engine: RemediationEngine | None = None,
        actor: str = "agent",
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        prom_url = self.prometheus_url
        self.remediation_engine = remediation_engine or RemediationEngine(
            command_runner=self.command_runner,
            query_fn=lambda q: query_prometheus(q, prometheus_url=prom_url),
        )
        self.remediation = RemediationToolset(self.remediation_engine, actor=actor)

    def specs(self) -> list[ToolSpec]:
        return [*super().specs(), *self.remediation.specs()]
