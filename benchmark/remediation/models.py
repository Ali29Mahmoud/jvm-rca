"""Strict Pydantic models for remediation proposals, guardrails, verification, and audit logging."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from benchmark.agent_g.models import StrictModel
from benchmark.agent_j.models import DEFAULT_NAMESPACE, _K8S_NAME_RE, _K8S_NS_RE, _reject_option_like

RemediationAction = Literal[
    "restart_pod",
    "rollback",
    "scale",
    "set_pool_size",
    "toggle_flag",
]

ProposalStatus = Literal[
    "pending",
    "refused",
    "approved",
    "rejected",
    "executed_verified",
    "executed_unverified",
    "rolled_back",
    "rollback_failed",
    "execution_failed",
]

ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {"restart_pod", "rollback", "scale", "set_pool_size", "toggle_flag"}
)

DEFAULT_ALLOWED_NAMESPACES: frozenset[str] = frozenset({DEFAULT_NAMESPACE})

DEFAULT_ALLOWED_TARGETS: frozenset[str] = frozenset(
    {
        "order-service",
        "customer-service",
        "order-history-service",
        "api-gateway-service",
        "cdc-service",
    }
)

DEFAULT_ALLOWED_POOL_ENV_VARS: frozenset[str] = frozenset(
    {
        "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE",
        "SPRING_DATASOURCE_MAX_POOL_SIZE",
    }
)

DEFAULT_FORBIDDEN_ENV_VARS: frozenset[str] = frozenset(
    {
        "JAVA_TOOL_OPTIONS",
        "JAVA_OPTS",
        "SPRING_DATASOURCE_URL",
        "SPRING_DATASOURCE_USERNAME",
        "SPRING_DATASOURCE_PASSWORD",
        "SPRING_DATASOURCE_DRIVER_CLASS_NAME",
        "EVENTUATELOCAL_KAFKA_BOOTSTRAP_SERVERS",
        "EVENTUATELOCAL_ZOOKEEPER_CONNECTION_STRING",
        "SPRING_MONGODB_URI",
        "SPRING_DATA_MONGODB_URI",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
    }
)


def default_state_dir() -> Path:
    """Return the runtime directory where proposal state and audit logs are stored."""
    env_dir = os.getenv("REMEDIATION_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "results" / "remediation"


def default_audit_log_path(state_dir: Path | None = None) -> Path:
    """Return the append-only JSONL audit log path."""
    env_path = os.getenv("REMEDIATION_AUDIT_LOG")
    if env_path:
        return Path(env_path)
    base = state_dir if state_dir is not None else default_state_dir()
    return base / "audit.jsonl"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _TargetArgsBase(StrictModel):
    target: str = Field(min_length=1, max_length=253, pattern=_K8S_NAME_RE)
    namespace: str = Field(default=DEFAULT_NAMESPACE, min_length=1, max_length=253, pattern=_K8S_NS_RE)
    reason: str = Field(default="", max_length=1000)
    scenario_id: str | None = Field(default=None, max_length=128)

    @field_validator("target", "namespace")
    @classmethod
    def reject_option_like(cls, value: str) -> str:
        return _reject_option_like(value, "target and namespace")  # type: ignore[return-value]


class RestartPodArgs(_TargetArgsBase):
    """Propose restarting a single application pod."""


class RollbackArgs(_TargetArgsBase):
    """Propose rolling back a Deployment to a previous revision."""

    to_revision: int | None = Field(default=None, ge=1, le=100000)


class ScaleArgs(_TargetArgsBase):
    """Propose scaling a Deployment's replica count."""

    replicas: int = Field(ge=0, le=50)


class SetPoolSizeArgs(_TargetArgsBase):
    """Propose changing the HikariCP maximum connection pool size on a Deployment."""

    pool_size: int = Field(ge=0, le=1000)
    env_var: str = Field(
        default="SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
    )


class ToggleFlagArgs(_TargetArgsBase):
    """Propose toggling a feature/configuration flag env var on a Deployment."""

    flag_name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_.-]*$")
    enabled: bool | None = None
    value: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def ensure_value(self) -> "ToggleFlagArgs":
        if self.value is None and self.enabled is None:
            raise ValueError("Provide either 'enabled' (bool) or 'value' (str)")
        if self.value is None:
            self.value = "true" if self.enabled else "false"
        return self


class GenericProposalArgs(StrictModel):
    """Generic proposal input supporting arbitrary action names so guardrails can refuse unknowns cleanly."""

    action: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=253)
    namespace: str = Field(default=DEFAULT_NAMESPACE, min_length=1, max_length=253)
    parameters: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=1000)
    scenario_id: str | None = Field(default=None, max_length=128)


class ProposalQueryArgs(StrictModel):
    """Query remediation proposals by optional status."""

    status: ProposalStatus | None = None


class ProposalGetArgs(StrictModel):
    """Fetch a single remediation proposal by ID."""

    proposal_id: str = Field(min_length=1, max_length=128)


class AuditLogQueryArgs(StrictModel):
    """Query recent events from the append-only JSONL audit log."""

    proposal_id: str | None = Field(default=None, max_length=128)
    limit: int = Field(default=50, ge=1, le=500)


class GuardrailConfig(StrictModel):
    """Configurable safety policy for remediation proposals and executions."""

    allowed_actions: frozenset[str] = ALLOWED_ACTIONS
    allowed_namespaces: frozenset[str] = DEFAULT_ALLOWED_NAMESPACES
    allowed_targets: frozenset[str] = DEFAULT_ALLOWED_TARGETS
    allowed_pool_env_vars: frozenset[str] = DEFAULT_ALLOWED_POOL_ENV_VARS
    forbidden_env_vars: frozenset[str] = DEFAULT_FORBIDDEN_ENV_VARS
    allowed_flags: frozenset[str] | None = None
    min_replicas: int = Field(default=1, ge=0)
    max_replicas: int = Field(default=5, ge=1)
    max_scale_delta: int = Field(default=3, ge=1)
    max_affected_pods: int = Field(default=1, ge=1)
    min_pool_size: int = Field(default=2, ge=1)
    max_pool_size: int = Field(default=50, ge=1)
    require_dry_run: bool = True


class GuardrailDecision(StrictModel):
    """Outcome of allowlist, blast-radius, and server-side dry-run evaluation."""

    allowed: bool
    reason: str
    checks: list[str] = Field(default_factory=list)
    resolved_target: str | None = None
    command: list[str] = Field(default_factory=list)
    dry_run_command: list[str] = Field(default_factory=list)
    dry_run_passed: bool | None = None
    dry_run_output: str = ""


class PreExecutionSnapshot(StrictModel):
    """Pre-change deployment/telemetry state captured so rollback is deterministic."""

    target: str
    namespace: str
    previous_revision: int | None = None
    previous_replicas: int | None = None
    previous_env_value: str | None = None
    env_was_present: bool = False
    rollback_command: list[str] | None = None
    pre_symptom_value: float | None = None
    pre_baseline_value: float | None = None


class VerificationResult(StrictModel):
    """Result of post-fix symptom/readiness verification."""

    status: Literal["passed", "worsened", "failed", "skipped", "error"]
    summary: str
    scenario_id: str | None = None
    promql: str | None = None
    operator: str | None = None
    threshold: float | None = None
    pre_value: float | None = None
    post_value: float | None = None
    baseline_promql: str | None = None
    baseline_value: float | None = None
    rollout_ready: bool | None = None
    samples: list[float | None] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=utc_now)


class RemediationProposal(StrictModel):
    """Full lifecycle record for a remediation proposal."""

    proposal_id: str
    action: str
    target: str
    resolved_target: str | None = None
    namespace: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    scenario_id: str | None = None
    actor: str = "agent"
    status: ProposalStatus
    command: list[str] = Field(default_factory=list)
    dry_run_command: list[str] = Field(default_factory=list)
    dry_run_passed: bool | None = None
    dry_run_output: str = ""
    refusal_reason: str | None = None
    guardrail_checks: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision_note: str | None = None
    executed_at: datetime | None = None
    execution_output: str | None = None
    execution_error: str | None = None
    snapshot: PreExecutionSnapshot | None = None
    verification: VerificationResult | None = None
    rollback_triggered: bool = False
    rollback_succeeded: bool | None = None
    rollback_output: str | None = None
    rollback_error: str | None = None


class AuditEvent(StrictModel):
    """Single immutable record written to the append-only JSONL audit log."""

    event_id: str
    ts: datetime = Field(default_factory=utc_now)
    event_type: str
    proposal_id: str
    action: str
    target: str
    namespace: str
    actor: str
    status: str
    reason: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
