"""Human-approved, guardrail-enforced remediation subsystem for Agent-J / MCP."""

from benchmark.remediation.audit import AuditLogger
from benchmark.remediation.engine import (
    GuardrailRefusalError,
    ProposalNotFoundError,
    ProposalStateError,
    RemediationEngine,
    RemediationError,
)
from benchmark.remediation.guardrails import build_commands, evaluate_guardrails
from benchmark.remediation.models import (
    ALLOWED_ACTIONS,
    AuditEvent,
    GuardrailConfig,
    GuardrailDecision,
    PreExecutionSnapshot,
    RemediationProposal,
    RestartPodArgs,
    RollbackArgs,
    ScaleArgs,
    SetPoolSizeArgs,
    ToggleFlagArgs,
    VerificationResult,
)
from benchmark.remediation.store import ProposalStore
from benchmark.remediation.tools import AgentJRemediationTools, RemediationToolset
from benchmark.remediation.verifier import capture_pre_snapshot, is_symptom_worsened, verify_post_fix

__all__ = [
    "ALLOWED_ACTIONS",
    "AgentJRemediationTools",
    "AuditEvent",
    "AuditLogger",
    "GuardrailConfig",
    "GuardrailDecision",
    "GuardrailRefusalError",
    "PreExecutionSnapshot",
    "ProposalNotFoundError",
    "ProposalStateError",
    "ProposalStore",
    "RemediationEngine",
    "RemediationError",
    "RemediationProposal",
    "RemediationToolset",
    "RestartPodArgs",
    "RollbackArgs",
    "ScaleArgs",
    "SetPoolSizeArgs",
    "ToggleFlagArgs",
    "VerificationResult",
    "build_commands",
    "capture_pre_snapshot",
    "evaluate_guardrails",
    "is_symptom_worsened",
    "verify_post_fix",
]
