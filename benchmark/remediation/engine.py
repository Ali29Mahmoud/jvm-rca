"""Core remediation lifecycle engine: propose, approve/reject, execute, verify, and auto-rollback."""

from __future__ import annotations

import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchmark.agent_j.models import DEFAULT_NAMESPACE
from benchmark.cluster import query_prometheus
from benchmark.remediation.audit import AuditLogger
from benchmark.remediation.guardrails import CommandRunner, evaluate_guardrails
from benchmark.remediation.models import (
    AuditEvent,
    GuardrailConfig,
    ProposalStatus,
    RemediationProposal,
    default_audit_log_path,
    default_state_dir,
    utc_now,
)
from benchmark.remediation.store import ProposalStore
from benchmark.remediation.verifier import PromQueryFn, SleepFn, capture_pre_snapshot, verify_post_fix


class RemediationError(RuntimeError):
    """Base error for remediation workflow failures."""


class ProposalNotFoundError(RemediationError):
    """Raised when a proposal ID does not exist."""


class ProposalStateError(RemediationError):
    """Raised when an operation is invalid for the proposal's current status."""


class GuardrailRefusalError(RemediationError):
    """Raised when guardrails refuse execution."""


def _default_command_runner(command: list[str]) -> str:
    return subprocess.run(command, check=True, text=True, capture_output=True, timeout=120).stdout


class RemediationEngine:
    """Coordinates safe proposal creation, human approval, execution, verification, and rollback."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        audit_log_path: Path | str | None = None,
        config: GuardrailConfig | None = None,
        command_runner: CommandRunner | None = None,
        query_fn: PromQueryFn | None = None,
        sleep_fn: SleepFn | None = None,
    ):
        resolved_state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        resolved_audit_path = (
            Path(audit_log_path)
            if audit_log_path is not None
            else default_audit_log_path(resolved_state_dir)
        )
        self.state_dir = resolved_state_dir
        self.store = ProposalStore(resolved_state_dir / "proposals.json")
        self.audit = AuditLogger(resolved_audit_path)
        self.config = config or GuardrailConfig()
        self.command_runner: CommandRunner = command_runner or _default_command_runner
        self.query_fn: PromQueryFn = query_fn or query_prometheus
        self.sleep_fn: SleepFn = sleep_fn or time.sleep

    def propose(
        self,
        *,
        action: str,
        target: str,
        namespace: str = DEFAULT_NAMESPACE,
        parameters: dict[str, Any] | None = None,
        reason: str = "",
        scenario_id: str | None = None,
        actor: str = "agent",
    ) -> RemediationProposal:
        """Create a remediation proposal without mutating cluster state."""
        params = dict(parameters or {})
        proposal_id = f"prop-{uuid.uuid4().hex[:8]}"
        decision = evaluate_guardrails(
            action=action,
            target=target,
            namespace=namespace,
            parameters=params,
            config=self.config,
            command_runner=self.command_runner,
            run_dry_run=True,
        )

        if not decision.allowed:
            proposal = RemediationProposal(
                proposal_id=proposal_id,
                action=action,
                target=target,
                resolved_target=decision.resolved_target,
                namespace=namespace,
                parameters=params,
                reason=reason,
                scenario_id=scenario_id,
                actor=actor,
                status="refused",
                command=decision.command,
                dry_run_command=decision.dry_run_command,
                dry_run_passed=decision.dry_run_passed,
                refusal_reason=decision.reason,
                guardrail_checks=decision.checks,
            )
            self.store.save(proposal)
            self.audit.append(
                event_type="proposal_refused",
                proposal_id=proposal.proposal_id,
                action=action,
                target=target,
                namespace=namespace,
                actor=actor,
                status="refused",
                reason=decision.reason,
                details={
                    "parameters": params,
                    "reason": reason,
                    "scenario_id": scenario_id,
                    "checks": decision.checks,
                    "dry_run_command": decision.dry_run_command,
                },
            )
            return proposal

        proposal = RemediationProposal(
            proposal_id=proposal_id,
            action=action,
            target=target,
            resolved_target=decision.resolved_target or target,
            namespace=namespace,
            parameters=params,
            reason=reason,
            scenario_id=scenario_id,
            actor=actor,
            status="pending",
            command=decision.command,
            dry_run_command=decision.dry_run_command,
            dry_run_passed=decision.dry_run_passed,
            dry_run_output=decision.dry_run_output,
            guardrail_checks=decision.checks,
        )
        self.store.save(proposal)
        self.audit.append(
            event_type="proposal_created",
            proposal_id=proposal.proposal_id,
            action=action,
            target=proposal.resolved_target or target,
            namespace=namespace,
            actor=actor,
            status="pending",
            reason=reason or None,
            details={
                "parameters": params,
                "scenario_id": scenario_id,
                "command": proposal.command,
                "dry_run_command": proposal.dry_run_command,
                "dry_run_passed": proposal.dry_run_passed,
                "dry_run_output": proposal.dry_run_output,
                "checks": proposal.guardrail_checks,
            },
        )
        return proposal

    def get(self, proposal_id: str) -> RemediationProposal:
        proposal = self.store.get(proposal_id)
        if proposal is None:
            raise ProposalNotFoundError(f"Unknown proposal ID {proposal_id!r}")
        return proposal

    def list(self, *, status: ProposalStatus | None = None) -> list[RemediationProposal]:
        return self.store.list(status=status)

    def read_audit(self, *, proposal_id: str | None = None, limit: int | None = None) -> list[AuditEvent]:
        return self.audit.read_events(proposal_id=proposal_id, limit=limit)

    def approve(
        self,
        proposal_id: str,
        *,
        approver: str = "human",
        note: str = "",
        execute: bool = True,
        verify: bool = True,
        scenario_id: str | None = None,
        auto_rollback: bool = True,
        rollback_on_failure: bool = False,
        rollout_timeout_seconds: int = 90,
        verify_timeout_seconds: float | None = None,
        verify_interval_seconds: float | None = None,
        initial_delay_seconds: float | None = None,
    ) -> RemediationProposal:
        """Record human approval for a pending proposal, optionally executing and verifying immediately."""
        proposal = self.get(proposal_id)
        if proposal.status != "pending":
            self.audit.append(
                event_type="decision_refused",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=approver,
                status=proposal.status,
                reason=f"Cannot approve proposal in status {proposal.status!r}",
            )
            raise ProposalStateError(
                f"Proposal {proposal_id!r} cannot be approved from status {proposal.status!r}"
            )

        proposal.status = "approved"
        proposal.decided_at = utc_now()
        proposal.decided_by = approver
        proposal.decision_note = note or None
        self.store.save(proposal)
        self.audit.append(
            event_type="decision_approved",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=proposal.resolved_target or proposal.target,
            namespace=proposal.namespace,
            actor=approver,
            status="approved",
            reason=note or None,
            details={"execute": execute, "scenario_id": scenario_id or proposal.scenario_id},
        )
        if not execute:
            return proposal
        return self.execute(
            proposal_id,
            actor=approver,
            verify=verify,
            scenario_id=scenario_id,
            auto_rollback=auto_rollback,
            rollback_on_failure=rollback_on_failure,
            rollout_timeout_seconds=rollout_timeout_seconds,
            verify_timeout_seconds=verify_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
        )

    def reject(
        self,
        proposal_id: str,
        *,
        approver: str = "human",
        reason: str = "",
    ) -> RemediationProposal:
        """Reject a pending proposal; rejected proposals never execute."""
        proposal = self.get(proposal_id)
        if proposal.status != "pending":
            self.audit.append(
                event_type="decision_refused",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=approver,
                status=proposal.status,
                reason=f"Cannot reject proposal in status {proposal.status!r}",
            )
            raise ProposalStateError(
                f"Proposal {proposal_id!r} cannot be rejected from status {proposal.status!r}"
            )

        proposal.status = "rejected"
        proposal.decided_at = utc_now()
        proposal.decided_by = approver
        proposal.decision_note = reason or "Rejected by human operator"
        self.store.save(proposal)
        self.audit.append(
            event_type="decision_rejected",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=proposal.resolved_target or proposal.target,
            namespace=proposal.namespace,
            actor=approver,
            status="rejected",
            reason=proposal.decision_note,
        )
        return proposal

    def _perform_rollback(self, proposal: RemediationProposal, *, reason: str, actor: str) -> RemediationProposal:
        proposal.rollback_triggered = True
        rollback_cmd = proposal.snapshot.rollback_command if proposal.snapshot else None
        self.audit.append(
            event_type="rollback_triggered",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=proposal.target,
            namespace=proposal.namespace,
            actor=actor,
            status="rolling_back",
            reason=reason,
            details={"rollback_command": rollback_cmd},
        )
        if not rollback_cmd:
            proposal.rollback_succeeded = False
            proposal.rollback_error = "No deterministic rollback command applies to this action"
            proposal.status = "rollback_failed"
            self.store.save(proposal)
            self.audit.append(
                event_type="rollback_failed",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status="rollback_failed",
                reason=proposal.rollback_error,
            )
            return proposal

        try:
            out = self.command_runner(rollback_cmd).strip()
            proposal.rollback_succeeded = True
            proposal.rollback_output = out
            proposal.status = "rolled_back"
            self.store.save(proposal)
            self.audit.append(
                event_type="rollback_succeeded",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status="rolled_back",
                reason=reason,
                details={"rollback_command": rollback_cmd, "output": out},
            )
        except Exception as exc:
            proposal.rollback_succeeded = False
            proposal.rollback_error = f"{type(exc).__name__}: {exc}"
            proposal.status = "rollback_failed"
            self.store.save(proposal)
            self.audit.append(
                event_type="rollback_failed",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status="rollback_failed",
                reason=proposal.rollback_error,
                details={"rollback_command": rollback_cmd},
            )
        return proposal

    def execute(
        self,
        proposal_id: str,
        *,
        actor: str = "system",
        verify: bool = True,
        scenario_id: str | None = None,
        auto_rollback: bool = True,
        rollback_on_failure: bool = False,
        rollout_timeout_seconds: int = 90,
        verify_timeout_seconds: float | None = None,
        verify_interval_seconds: float | None = None,
        initial_delay_seconds: float | None = None,
    ) -> RemediationProposal:
        """Execute an approved proposal, verify post-fix health, and auto-rollback if worsened."""
        proposal = self.get(proposal_id)
        if proposal.status != "approved":
            self.audit.append(
                event_type="execution_refused",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status=proposal.status,
                reason=f"Proposal must be 'approved' before execution (current status={proposal.status!r})",
            )
            raise ProposalStateError(
                f"Proposal {proposal_id!r} cannot execute in status {proposal.status!r}; must be 'approved'"
            )

        decision = evaluate_guardrails(
            action=proposal.action,
            target=proposal.resolved_target or proposal.target,
            namespace=proposal.namespace,
            parameters=proposal.parameters,
            config=self.config,
            command_runner=self.command_runner,
            run_dry_run=True,
        )
        if not decision.allowed:
            proposal.status = "refused"
            proposal.refusal_reason = decision.reason
            self.store.save(proposal)
            self.audit.append(
                event_type="execution_refused",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status="refused",
                reason=decision.reason,
            )
            raise GuardrailRefusalError(decision.reason)

        effective_scenario = scenario_id or proposal.scenario_id
        snapshot = capture_pre_snapshot(
            action=proposal.action,
            target=proposal.target,
            resolved_target=decision.resolved_target or proposal.target,
            namespace=proposal.namespace,
            parameters=proposal.parameters,
            scenario_id=effective_scenario,
            command_runner=self.command_runner,
            query_fn=self.query_fn,
        )
        proposal.snapshot = snapshot
        proposal.command = decision.command
        self.store.save(proposal)

        self.audit.append(
            event_type="execution_started",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=decision.resolved_target or proposal.target,
            namespace=proposal.namespace,
            actor=actor,
            status="executing",
            details={"command": decision.command, "snapshot": snapshot.model_dump()},
        )

        try:
            output = self.command_runner(decision.command).strip()
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            proposal.executed_at = utc_now()
            proposal.execution_error = err
            proposal.status = "execution_failed"
            self.store.save(proposal)
            self.audit.append(
                event_type="execution_failed",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=decision.resolved_target or proposal.target,
                namespace=proposal.namespace,
                actor=actor,
                status="execution_failed",
                reason=err,
            )
            if auto_rollback and snapshot.rollback_command:
                return self._perform_rollback(proposal, reason=f"Execution failed: {err}", actor="auto-rollback")
            return proposal

        proposal.executed_at = utc_now()
        proposal.execution_output = output
        self.store.save(proposal)
        self.audit.append(
            event_type="execution_succeeded",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=decision.resolved_target or proposal.target,
            namespace=proposal.namespace,
            actor=actor,
            status="executed",
            details={"command": decision.command, "output": output},
        )

        if not verify:
            proposal.status = "executed_verified"
            self.store.save(proposal)
            return proposal

        verification = verify_post_fix(
            action=proposal.action,
            target=proposal.target,
            namespace=proposal.namespace,
            snapshot=snapshot,
            scenario_id=effective_scenario,
            command_runner=self.command_runner,
            query_fn=self.query_fn,
            sleep_fn=self.sleep_fn,
            rollout_timeout_seconds=rollout_timeout_seconds,
            verify_timeout_seconds=verify_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
        )
        proposal.verification = verification

        if verification.status == "passed":
            proposal.status = "executed_verified"
            self.store.save(proposal)
            self.audit.append(
                event_type="verification_passed",
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor="verifier",
                status="executed_verified",
                reason=verification.summary,
                details=verification.model_dump(mode="json"),
            )
            return proposal

        if verification.status == "worsened" or (verification.status == "failed" and rollback_on_failure):
            event_type = "verification_worsened" if verification.status == "worsened" else "verification_failed"
            self.store.save(proposal)
            self.audit.append(
                event_type=event_type,
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                namespace=proposal.namespace,
                actor="verifier",
                status=verification.status,
                reason=verification.summary,
                details=verification.model_dump(mode="json"),
            )
            if auto_rollback:
                return self._perform_rollback(proposal, reason=verification.summary, actor="auto-rollback")
            proposal.status = "executed_unverified"
            self.store.save(proposal)
            return proposal

        proposal.status = "executed_unverified"
        self.store.save(proposal)
        self.audit.append(
            event_type="verification_failed" if verification.status == "failed" else "verification_error",
            proposal_id=proposal.proposal_id,
            action=proposal.action,
            target=proposal.target,
            namespace=proposal.namespace,
            actor="verifier",
            status="executed_unverified",
            reason=verification.summary,
            details=verification.model_dump(mode="json"),
        )
        return proposal
