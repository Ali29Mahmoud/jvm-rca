"""Post-fix verification and automatic rollback evaluation against scenario checks."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from benchmark.cluster import PrometheusQueryError, _matches, find_scenario, query_prometheus
from benchmark.models import Scenario
from benchmark.remediation.models import PreExecutionSnapshot, VerificationResult

CommandRunner = Callable[[list[str]], str]
PromQueryFn = Callable[[str], float | None]
SleepFn = Callable[[float], None]


def is_symptom_worsened(
    pre_value: float | None,
    post_value: float | None,
    operator: str,
    threshold: float,
) -> bool:
    """Return True if post_value is strictly worse than pre_value along the fault direction."""
    if post_value is None:
        return False
    fault_active = _matches(post_value, operator, threshold)
    if not fault_active:
        return False
    if pre_value is None:
        # Fault newly appeared after remediation.
        return True
    if operator in (">", ">="):
        return post_value > pre_value
    if operator in ("<", "<="):
        return post_value < pre_value
    # For == or !=, worsened when pre_value was not faulty and post_value became faulty.
    return not _matches(pre_value, operator, threshold)


def _is_baseline_worsened(
    pre_baseline: float | None,
    post_baseline: float | None,
    operator: str,
    threshold: float,
) -> bool:
    """Return True if a baseline health metric degraded compared to pre-fix baseline."""
    if post_baseline is None:
        return False
    if _matches(post_baseline, operator, threshold):
        return False
    if pre_baseline is None:
        return False
    if operator in (">", ">="):
        return post_baseline < pre_baseline
    if operator in ("<", "<="):
        return post_baseline > pre_baseline
    return _matches(pre_baseline, operator, threshold)


def _load_scenario(scenario_id: str | None) -> Scenario | None:
    if not scenario_id:
        return None
    return Scenario.from_yaml(find_scenario(scenario_id))


def _check_rollout_and_pods(
    action: str,
    target: str,
    namespace: str,
    command_runner: CommandRunner,
    rollout_timeout_seconds: int = 90,
) -> tuple[bool | None, str | None]:
    """Verify deployment rollout status and pod readiness; returns (ready, error_detail)."""
    if action in {"rollback", "scale", "set_pool_size", "toggle_flag"}:
        try:
            command_runner(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{target}",
                    "--namespace",
                    namespace,
                    f"--timeout={int(rollout_timeout_seconds)}s",
                ]
            )
        except Exception as exc:
            return False, f"Rollout status failed for deployment/{target}: {exc}"

    try:
        raw_pods = command_runner(["kubectl", "get", "pods", "--namespace", namespace, "--output", "json"])
        items = json.loads(raw_pods).get("items")
    except Exception:
        # Mocked runners that do not stub `kubectl get pods` JSON still pass rollout status above.
        return True if action != "restart_pod" else None, None

    if not isinstance(items, list):
        return True if action != "restart_pod" else None, None

    matching = []
    for item in items:
        meta = item.get("metadata", {})
        labels = meta.get("labels", {})
        pod_name = meta.get("name", "")
        if (
            pod_name == target
            or labels.get("svc") == target
            or labels.get("app") == target
            or pod_name.startswith(f"{target}-")
        ):
            matching.append(item)

    if not matching:
        return None, None

    unhealthy: list[str] = []
    ready_count = 0
    for item in matching:
        pod_name = item.get("metadata", {}).get("name", "")
        statuses = item.get("status", {}).get("containerStatuses", [])
        if statuses and all(cs.get("ready", False) for cs in statuses):
            ready_count += 1
        for cs in statuses:
            waiting = cs.get("state", {}).get("waiting", {})
            reason = waiting.get("reason")
            if reason in {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"}:
                unhealthy.append(f"{pod_name} ({reason})")

    if unhealthy and ready_count == 0:
        return False, f"Target pods unhealthy: {', '.join(unhealthy)}"
    if ready_count > 0:
        return True, None
    return False, f"No Ready pod for {target!r} in namespace {namespace!r}"


def capture_pre_snapshot(
    *,
    action: str,
    target: str,
    resolved_target: str,
    namespace: str,
    parameters: dict[str, Any],
    scenario_id: str | None,
    command_runner: CommandRunner,
    query_fn: PromQueryFn = query_prometheus,
) -> PreExecutionSnapshot:
    """Capture pre-execution k8s state, deterministic rollback command, and pre-fix metric baseline."""
    previous_revision: int | None = None
    previous_replicas: int | None = None
    previous_env_value: str | None = None
    env_was_present = False
    rollback_command: list[str] | None = None

    if action != "restart_pod":
        try:
            raw_dep = command_runner(
                ["kubectl", "get", "deployment", target, "--namespace", namespace, "--output", "json"]
            )
            dep = json.loads(raw_dep)
            rev_str = dep.get("metadata", {}).get("annotations", {}).get("deployment.kubernetes.io/revision")
            if rev_str is not None and str(rev_str).isdigit():
                previous_revision = int(rev_str)
            rep_val = dep.get("spec", {}).get("replicas")
            if rep_val is not None:
                previous_replicas = int(rep_val)
            containers = dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
            if containers:
                env_list = containers[0].get("env", [])
                env_key = (
                    parameters.get("env_var")
                    if action == "set_pool_size"
                    else parameters.get("flag_name")
                    if action == "toggle_flag"
                    else None
                )
                if env_key:
                    for entry in env_list:
                        if entry.get("name") == env_key:
                            env_was_present = True
                            if "value" in entry:
                                previous_env_value = str(entry["value"])
                            break
        except Exception:
            pass

    if action == "rollback":
        rollback_command = ["kubectl", "rollout", "undo", f"deployment/{target}", "--namespace", namespace]
        if previous_revision is not None:
            rollback_command.append(f"--to-revision={previous_revision}")
    elif action == "scale" and previous_replicas is not None:
        rollback_command = [
            "kubectl",
            "scale",
            f"deployment/{target}",
            "--namespace",
            namespace,
            f"--replicas={previous_replicas}",
        ]
    elif action == "set_pool_size":
        env_key = str(parameters.get("env_var", "SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE"))
        if env_was_present and previous_env_value is not None:
            rollback_command = [
                "kubectl",
                "set",
                "env",
                f"deployment/{target}",
                "--namespace",
                namespace,
                f"{env_key}={previous_env_value}",
            ]
        else:
            rollback_command = [
                "kubectl",
                "set",
                "env",
                f"deployment/{target}",
                "--namespace",
                namespace,
                f"{env_key}-",
            ]
    elif action == "toggle_flag":
        flag_name = str(parameters["flag_name"])
        if env_was_present and previous_env_value is not None:
            rollback_command = [
                "kubectl",
                "set",
                "env",
                f"deployment/{target}",
                "--namespace",
                namespace,
                f"{flag_name}={previous_env_value}",
            ]
        else:
            rollback_command = [
                "kubectl",
                "set",
                "env",
                f"deployment/{target}",
                "--namespace",
                namespace,
                f"{flag_name}-",
            ]

    pre_symptom_value: float | None = None
    pre_baseline_value: float | None = None
    scenario = _load_scenario(scenario_id)
    if scenario is not None:
        sym_promql = str(scenario.symptom_check.get("promql", "")).strip()
        if sym_promql:
            try:
                pre_symptom_value = query_fn(sym_promql)
            except Exception:
                pre_symptom_value = None
        bv = scenario.cleanup.get("baseline_verification", {})
        bv_promql = str(bv.get("promql", "")).strip()
        if bv_promql:
            try:
                pre_baseline_value = query_fn(bv_promql)
            except Exception:
                pre_baseline_value = None

    return PreExecutionSnapshot(
        target=target,
        namespace=namespace,
        previous_revision=previous_revision,
        previous_replicas=previous_replicas,
        previous_env_value=previous_env_value,
        env_was_present=env_was_present,
        rollback_command=rollback_command,
        pre_symptom_value=pre_symptom_value,
        pre_baseline_value=pre_baseline_value,
    )


def verify_post_fix(
    *,
    action: str,
    target: str,
    namespace: str,
    snapshot: PreExecutionSnapshot | None,
    scenario_id: str | None,
    command_runner: CommandRunner,
    query_fn: PromQueryFn = query_prometheus,
    sleep_fn: SleepFn = time.sleep,
    rollout_timeout_seconds: int = 90,
    verify_timeout_seconds: float | None = None,
    verify_interval_seconds: float | None = None,
    initial_delay_seconds: float | None = None,
    worse_patience: int = 2,
) -> VerificationResult:
    """Verify rollout readiness and scenario symptom/baseline recovery; detect worsening."""
    rollout_ready, k8s_err = _check_rollout_and_pods(
        action,
        target,
        namespace,
        command_runner,
        rollout_timeout_seconds=rollout_timeout_seconds,
    )
    scenario = _load_scenario(scenario_id)
    if rollout_ready is False:
        return VerificationResult(
            status="worsened",
            summary=k8s_err or f"Workload {target!r} unhealthy after remediation",
            scenario_id=scenario.id if scenario else scenario_id,
            pre_value=snapshot.pre_symptom_value if snapshot else None,
            rollout_ready=False,
        )

    if scenario is None:
        return VerificationResult(
            status="passed",
            summary=f"Kubernetes readiness check passed for {target!r} (no scenario symptom query specified)",
            rollout_ready=rollout_ready,
        )

    symptom = scenario.symptom_check
    sym_promql = str(symptom.get("promql", "")).strip()
    sym_op = str(symptom.get("operator", ">="))
    sym_threshold = float(symptom.get("threshold", 0.0))
    wait = symptom.get("wait", {})

    bv = scenario.cleanup.get("baseline_verification") or {}
    bv_promql = str(bv.get("promql", "")).strip()
    bv_op = str(bv.get("operator", "=="))
    bv_threshold = float(bv.get("threshold", 0.0))

    if not sym_promql and not bv_promql:
        return VerificationResult(
            status="passed",
            summary=f"Rollout ready for {target!r}; scenario {scenario.id} defines no PromQL checks",
            scenario_id=scenario.id,
            rollout_ready=rollout_ready,
        )

    delay = (
        max(0.0, float(initial_delay_seconds))
        if initial_delay_seconds is not None
        else max(0.0, float(wait.get("initial_delay_seconds", 0.0)))
    )
    interval = (
        float(verify_interval_seconds)
        if verify_interval_seconds is not None
        else float(bv.get("interval_seconds", wait.get("interval_seconds", 5.0)))
    )
    timeout = (
        float(verify_timeout_seconds)
        if verify_timeout_seconds is not None
        else float(bv.get("timeout_seconds", wait.get("timeout_seconds", 120.0)))
    )

    if delay > 0:
        sleep_fn(min(delay, timeout))

    pre_sym = snapshot.pre_symptom_value if snapshot else None
    pre_bv = snapshot.pre_baseline_value if snapshot else None

    start = time.monotonic()
    deadline = start + timeout
    samples: list[float | None] = []
    last_sym: float | None = None
    last_bv: float | None = None
    last_error: str | None = None
    saw_valid_response = False
    consecutive_worse = 0

    while True:
        sym_error: str | None = None
        bv_error: str | None = None

        if sym_promql:
            try:
                last_sym = query_fn(sym_promql)
                samples.append(last_sym)
                saw_valid_response = True
            except PrometheusQueryError as exc:
                sym_error = str(exc)
                last_error = sym_error

        if bv_promql:
            try:
                last_bv = query_fn(bv_promql)
                saw_valid_response = True
            except PrometheusQueryError as exc:
                bv_error = str(exc)
                last_error = bv_error

        if bv_promql and bv_error is None:
            bv_ok = last_bv is not None and _matches(last_bv, bv_op, bv_threshold)
            sym_worse = bool(
                sym_promql
                and sym_error is None
                and is_symptom_worsened(pre_sym, last_sym, sym_op, sym_threshold)
            )
            if bv_ok and not sym_worse:
                return VerificationResult(
                    status="passed",
                    summary=(
                        f"Post-fix verification passed for {scenario.id}: "
                        f"baseline value={last_bv:g} ({bv_op} {bv_threshold:g})"
                    ),
                    scenario_id=scenario.id,
                    promql=sym_promql or None,
                    operator=sym_op if sym_promql else None,
                    threshold=sym_threshold if sym_promql else None,
                    pre_value=pre_sym,
                    post_value=last_sym,
                    baseline_promql=bv_promql,
                    baseline_value=last_bv,
                    rollout_ready=rollout_ready,
                    samples=samples,
                )
        elif sym_promql and sym_error is None:
            sym_active = last_sym is not None and _matches(last_sym, sym_op, sym_threshold)
            if not sym_active:
                return VerificationResult(
                    status="passed",
                    summary=(
                        f"Post-fix verification passed for {scenario.id}: "
                        f"symptom cleared (value={last_sym!r}, fault condition was {sym_op} {sym_threshold:g})"
                    ),
                    scenario_id=scenario.id,
                    promql=sym_promql,
                    operator=sym_op,
                    threshold=sym_threshold,
                    pre_value=pre_sym,
                    post_value=last_sym,
                    rollout_ready=rollout_ready,
                    samples=samples,
                )

        worsened_now = False
        if sym_promql and sym_error is None and is_symptom_worsened(pre_sym, last_sym, sym_op, sym_threshold):
            worsened_now = True
        if bv_promql and bv_error is None and _is_baseline_worsened(pre_bv, last_bv, bv_op, bv_threshold):
            worsened_now = True

        if worsened_now:
            consecutive_worse += 1
            if consecutive_worse >= max(1, worse_patience):
                return VerificationResult(
                    status="worsened",
                    summary=(
                        f"Post-fix verification detected worsening for {scenario.id}: "
                        f"pre={pre_sym!r} -> post={last_sym!r} (fault {sym_op} {sym_threshold:g})"
                    ),
                    scenario_id=scenario.id,
                    promql=sym_promql or None,
                    operator=sym_op if sym_promql else None,
                    threshold=sym_threshold if sym_promql else None,
                    pre_value=pre_sym,
                    post_value=last_sym,
                    baseline_promql=bv_promql or None,
                    baseline_value=last_bv,
                    rollout_ready=rollout_ready,
                    samples=samples,
                )
        else:
            consecutive_worse = 0

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_fn(min(interval, remaining))

    if not saw_valid_response and last_error:
        return VerificationResult(
            status="error",
            summary=f"Post-fix verification could not query Prometheus for {scenario.id}: {last_error}",
            scenario_id=scenario.id,
            promql=sym_promql or None,
            operator=sym_op if sym_promql else None,
            threshold=sym_threshold if sym_promql else None,
            pre_value=pre_sym,
            post_value=last_sym,
            baseline_promql=bv_promql or None,
            baseline_value=last_bv,
            rollout_ready=rollout_ready,
            samples=samples,
        )

    final_worsened = (
        (sym_promql and is_symptom_worsened(pre_sym, last_sym, sym_op, sym_threshold))
        or (bv_promql and _is_baseline_worsened(pre_bv, last_bv, bv_op, bv_threshold))
    )
    if final_worsened:
        return VerificationResult(
            status="worsened",
            summary=(
                f"Post-fix verification worsened for {scenario.id}: "
                f"pre={pre_sym!r} -> post={last_sym!r}"
            ),
            scenario_id=scenario.id,
            promql=sym_promql or None,
            operator=sym_op if sym_promql else None,
            threshold=sym_threshold if sym_promql else None,
            pre_value=pre_sym,
            post_value=last_sym,
            baseline_promql=bv_promql or None,
            baseline_value=last_bv,
            rollout_ready=rollout_ready,
            samples=samples,
        )

    return VerificationResult(
        status="failed",
        summary=(
            f"Post-fix verification timed out for {scenario.id}: "
            f"last_sym={last_sym!r}, last_bv={last_bv!r}"
        ),
        scenario_id=scenario.id,
        promql=sym_promql or None,
        operator=sym_op if sym_promql else None,
        threshold=sym_threshold if sym_promql else None,
        pre_value=pre_sym,
        post_value=last_sym,
        baseline_promql=bv_promql or None,
        baseline_value=last_bv,
        rollout_ready=rollout_ready,
        samples=samples,
    )
