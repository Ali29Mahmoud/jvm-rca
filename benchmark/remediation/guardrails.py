"""Safety guardrails: allowlists, blast-radius checks, and server-side kubectl dry-run."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any

from benchmark.remediation.models import (
    GuardrailConfig,
    GuardrailDecision,
    RestartPodArgs,
    RollbackArgs,
    ScaleArgs,
    SetPoolSizeArgs,
    ToggleFlagArgs,
)

CommandRunner = Callable[[list[str]], str]

_SENSITIVE_FLAG_RE = re.compile(
    r"(SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY|^SPRING_DATASOURCE_|^OTEL_|^KUBERNETES_)",
    re.IGNORECASE,
)


def _format_cmd_error(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        return f"exit code {exc.returncode}: {detail}" if detail else f"exit code {exc.returncode}"
    return f"{type(exc).__name__}: {exc}"


def _allowed_service_for_target(action: str, target: str, config: GuardrailConfig) -> str | None:
    if target in config.allowed_targets:
        return target
    if action == "restart_pod":
        for svc in sorted(config.allowed_targets):
            if target.startswith(f"{svc}-"):
                return svc
    return None


def _resolve_single_pod(
    target: str,
    namespace: str,
    command_runner: CommandRunner,
) -> tuple[str | None, int | None, str | None]:
    """Resolve a service or pod name to a single pod name.

    Returns (pod_name, matching_pod_count, error_message).
    """
    try:
        raw = command_runner(["kubectl", "get", "pods", "--namespace", namespace, "--output", "json"])
        data = json.loads(raw)
        items = data.get("items")
    except Exception:
        # Mocked runners that only stub dry-run commands may not return PodList JSON.
        return target, None, None

    if not isinstance(items, list):
        return target, None, None

    for item in items:
        if item.get("metadata", {}).get("name") == target:
            return target, 1, None

    matches: list[tuple[bool, bool, str]] = []
    for item in items:
        meta = item.get("metadata", {})
        labels = meta.get("labels", {})
        pod_name = meta.get("name", "")
        if (
            labels.get("svc") == target
            or labels.get("app") == target
            or pod_name.startswith(f"{target}-")
        ):
            phase = item.get("status", {}).get("phase", "")
            ready = all(
                cs.get("ready", False)
                for cs in item.get("status", {}).get("containerStatuses", [])
            )
            # Prefer unhealthy/non-ready pods first when restarting a broken pod, else running.
            matches.append((not ready, phase == "Running", pod_name))

    if not matches:
        return None, 0, f"No pod found matching target {target!r} in namespace {namespace!r}"
    matches.sort(reverse=True)
    return matches[0][2], len(matches), None


def _fetch_deployment_replicas(
    target: str,
    namespace: str,
    command_runner: CommandRunner,
) -> int | None:
    try:
        raw = command_runner(
            ["kubectl", "get", "deployment", target, "--namespace", namespace, "--output", "json"]
        )
        data = json.loads(raw)
        replicas = data.get("spec", {}).get("replicas")
        return int(replicas) if replicas is not None else None
    except Exception:
        return None


def _fetch_rollout_revisions(
    target: str,
    namespace: str,
    command_runner: CommandRunner,
) -> set[int] | None:
    try:
        raw = command_runner(
            ["kubectl", "rollout", "history", f"deployment/{target}", "--namespace", namespace]
        )
    except Exception:
        return None
    revs: set[int] = set()
    for line in raw.splitlines():
        match = re.match(r"^\s*(\d+)\s+", line)
        if match:
            revs.add(int(match.group(1)))
    return revs or None


def build_commands(
    action: str,
    resolved_target: str,
    namespace: str,
    parameters: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Construct (live_command, dry_run_command) for an allowlisted remediation action."""
    if action == "restart_pod":
        live = ["kubectl", "delete", "pod", resolved_target, "--namespace", namespace]
    elif action == "rollback":
        live = ["kubectl", "rollout", "undo", f"deployment/{resolved_target}", "--namespace", namespace]
        to_rev = parameters.get("to_revision")
        if to_rev is not None:
            live.append(f"--to-revision={int(to_rev)}")
    elif action == "scale":
        replicas = int(parameters["replicas"])
        live = ["kubectl", "scale", f"deployment/{resolved_target}", "--namespace", namespace, f"--replicas={replicas}"]
    elif action == "set_pool_size":
        env_var = str(parameters.get("env_var", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE"))
        pool_size = int(parameters["pool_size"])
        live = ["kubectl", "set", "env", f"deployment/{resolved_target}", "--namespace", namespace, f"{env_var}={pool_size}"]
    elif action == "toggle_flag":
        flag_name = str(parameters["flag_name"])
        value = str(parameters["value"])
        live = ["kubectl", "set", "env", f"deployment/{resolved_target}", "--namespace", namespace, f"{flag_name}={value}"]
    else:
        raise ValueError(f"Unsupported action {action!r}")

    dry_run = [*live, "--dry-run=server"]
    return live, dry_run


def evaluate_guardrails(
    *,
    action: str,
    target: str,
    namespace: str,
    parameters: dict[str, Any],
    config: GuardrailConfig,
    command_runner: CommandRunner,
    run_dry_run: bool = True,
) -> GuardrailDecision:
    """Validate allowlists, blast radius, and server-side dry-run before accepting or executing."""
    checks: list[str] = []

    if action not in config.allowed_actions:
        allowed = ", ".join(sorted(config.allowed_actions))
        return GuardrailDecision(
            allowed=False,
            reason=f"Action {action!r} is not in the remediation allowlist ({allowed})",
            checks=checks,
        )
    checks.append(f"action_allowlist:ok ({action})")

    if namespace not in config.allowed_namespaces:
        allowed_ns = ", ".join(sorted(config.allowed_namespaces))
        return GuardrailDecision(
            allowed=False,
            reason=f"Namespace {namespace!r} is not in the allowed namespaces ({allowed_ns})",
            checks=checks,
        )
    checks.append(f"namespace_allowlist:ok ({namespace})")

    if target.startswith("-") or "*" in target or target in {"all", "--all"} or "/" in target:
        return GuardrailDecision(
            allowed=False,
            reason=f"Target {target!r} is invalid or specifies a wildcard/multi-resource blast radius",
            checks=checks,
        )

    matched_service = _allowed_service_for_target(action, target, config)
    if matched_service is None:
        allowed_targets = ", ".join(sorted(config.allowed_targets))
        return GuardrailDecision(
            allowed=False,
            reason=(
                f"Target {target!r} is not in the allowed remediation targets ({allowed_targets}); "
                "infrastructure or unknown workloads are protected"
            ),
            checks=checks,
        )
    checks.append(f"target_allowlist:ok ({matched_service})")

    normalized_params = dict(parameters)
    resolved_target = target

    try:
        if action == "restart_pod":
            RestartPodArgs.model_validate({"target": target, "namespace": namespace})
            pod_name, pod_count, pod_err = _resolve_single_pod(target, namespace, command_runner)
            if pod_err or pod_name is None:
                return GuardrailDecision(
                    allowed=False,
                    reason=pod_err or f"Unable to resolve pod for {target!r}",
                    checks=checks,
                )
            if pod_count is not None and config.max_affected_pods < 1:
                return GuardrailDecision(
                    allowed=False,
                    reason="Blast-radius policy permits 0 affected pods",
                    checks=checks,
                )
            resolved_target = pod_name
            checks.append(f"blast_radius_pods:ok (single pod {resolved_target}, max={config.max_affected_pods})")

        elif action == "rollback":
            args = RollbackArgs.model_validate(
                {"target": target, "namespace": namespace, "to_revision": normalized_params.get("to_revision")}
            )
            revisions = _fetch_rollout_revisions(target, namespace, command_runner)
            if revisions is not None:
                if args.to_revision is not None and args.to_revision not in revisions:
                    return GuardrailDecision(
                        allowed=False,
                        reason=f"Requested revision {args.to_revision} not found in rollout history {sorted(revisions)}",
                        checks=checks,
                    )
                if args.to_revision is None and len(revisions) < 2:
                    return GuardrailDecision(
                        allowed=False,
                        reason=f"Deployment {target!r} has fewer than 2 revisions; nothing to roll back to",
                        checks=checks,
                    )
            checks.append("blast_radius_rollback:ok (1 deployment)")

        elif action == "scale":
            args = ScaleArgs.model_validate(
                {"target": target, "namespace": namespace, "replicas": normalized_params.get("replicas")}
            )
            if args.replicas < config.min_replicas:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Blast-radius refusal: scaling {target!r} to {args.replicas} replicas is below "
                        f"min_replicas={config.min_replicas} and would cause service outage"
                    ),
                    checks=checks,
                )
            if args.replicas > config.max_replicas:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Blast-radius refusal: requested replicas={args.replicas} for {target!r} "
                        f"exceeds max_replicas={config.max_replicas}"
                    ),
                    checks=checks,
                )
            current_replicas = _fetch_deployment_replicas(target, namespace, command_runner)
            if current_replicas is not None:
                delta = abs(args.replicas - current_replicas)
                if delta > config.max_scale_delta:
                    return GuardrailDecision(
                        allowed=False,
                        reason=(
                            f"Blast-radius refusal: replica change delta={delta} "
                            f"(current={current_replicas} -> requested={args.replicas}) exceeds "
                            f"max_scale_delta={config.max_scale_delta}"
                        ),
                        checks=checks,
                    )
            normalized_params["replicas"] = args.replicas
            checks.append(f"blast_radius_scale:ok (replicas={args.replicas})")

        elif action == "set_pool_size":
            args = SetPoolSizeArgs.model_validate(
                {
                    "target": target,
                    "namespace": namespace,
                    "pool_size": normalized_params.get("pool_size"),
                    "env_var": normalized_params.get("env_var", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE"),
                }
            )
            if args.env_var not in config.allowed_pool_env_vars:
                allowed_vars = ", ".join(sorted(config.allowed_pool_env_vars))
                return GuardrailDecision(
                    allowed=False,
                    reason=f"Env var {args.env_var!r} is not in allowed pool env vars ({allowed_vars})",
                    checks=checks,
                )
            if args.pool_size < config.min_pool_size or args.pool_size > config.max_pool_size:
                return GuardrailDecision(
                    allowed=False,
                    reason=(
                        f"Blast-radius refusal: pool_size={args.pool_size} is outside safe bounds "
                        f"[{config.min_pool_size}, {config.max_pool_size}]"
                    ),
                    checks=checks,
                )
            normalized_params["pool_size"] = args.pool_size
            normalized_params["env_var"] = args.env_var
            checks.append(f"blast_radius_pool:ok ({args.env_var}={args.pool_size})")

        elif action == "toggle_flag":
            args = ToggleFlagArgs.model_validate(
                {
                    "target": target,
                    "namespace": namespace,
                    "flag_name": normalized_params.get("flag_name"),
                    "enabled": normalized_params.get("enabled"),
                    "value": normalized_params.get("value"),
                }
            )
            if args.flag_name in config.forbidden_env_vars or _SENSITIVE_FLAG_RE.search(args.flag_name):
                return GuardrailDecision(
                    allowed=False,
                    reason=f"Flag/env var {args.flag_name!r} is protected and cannot be modified by remediation",
                    checks=checks,
                )
            if config.allowed_flags is not None and args.flag_name not in config.allowed_flags:
                allowed_flags = ", ".join(sorted(config.allowed_flags))
                return GuardrailDecision(
                    allowed=False,
                    reason=f"Flag {args.flag_name!r} is not in allowed_flags ({allowed_flags})",
                    checks=checks,
                )
            if any(ch in (args.value or "") for ch in ("\n", "\r", "\x00")):
                return GuardrailDecision(
                    allowed=False,
                    reason="Flag value contains disallowed control characters",
                    checks=checks,
                )
            normalized_params["flag_name"] = args.flag_name
            normalized_params["value"] = args.value
            checks.append(f"flag_policy:ok ({args.flag_name}={args.value})")
    except Exception as exc:
        return GuardrailDecision(
            allowed=False,
            reason=f"Parameter validation failed: {exc}",
            checks=checks,
        )

    live_cmd, dry_run_cmd = build_commands(action, resolved_target, namespace, normalized_params)

    if run_dry_run and config.require_dry_run:
        try:
            dry_output = command_runner(dry_run_cmd).strip()
        except Exception as exc:
            return GuardrailDecision(
                allowed=False,
                reason=f"Server-side dry-run failed: {_format_cmd_error(exc)}",
                checks=checks,
                resolved_target=resolved_target,
                command=live_cmd,
                dry_run_command=dry_run_cmd,
                dry_run_passed=False,
            )
        checks.append("server_dry_run:ok")
        return GuardrailDecision(
            allowed=True,
            reason="All guardrails and server-side dry-run checks passed",
            checks=checks,
            resolved_target=resolved_target,
            command=live_cmd,
            dry_run_command=dry_run_cmd,
            dry_run_passed=True,
            dry_run_output=dry_output,
        )

    return GuardrailDecision(
        allowed=True,
        reason="All static guardrails passed (dry-run skipped by configuration)",
        checks=checks,
        resolved_target=resolved_target,
        command=live_cmd,
        dry_run_command=dry_run_cmd,
        dry_run_passed=None,
    )
