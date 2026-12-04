"""Small, local-friendly benchmark harness for incident scenarios.

Refactored modular orchestrator delegating to specialized benchmark submodules.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
import duckdb

from benchmark.adapters import (
    AgentGAdapter,
    ControlAgent,
    ControlAgentError,
    DummyAgent,
    HolmesGPTAdapter,
    OpenSREAdapter,
    _post_chat_completion,
)
from benchmark.cluster import (
    PrometheusQueryError,
    ResetError,
    SymptomTimeoutError,
    find_scenario,
    inject_fault,
    query_prometheus,
    reset,
    wait_for_baseline,
    wait_for_symptom,
    _matches,
)
from benchmark.models import (
    Diagnosis,
    RunResult,
    Scenario,
    StrictModel,
)
from benchmark.scoring import append_spot_check, score_diagnosis
from benchmark.storage import store_result

ROOT = Path(__file__).resolve().parent
DEFAULT_RESULTS = ROOT / "results"


def run(
    scenario_id: str,
    agent_name: str,
    results_dir: Path = DEFAULT_RESULTS,
    *,
    real_reset: bool = False,
    check_symptom: bool = False,
    control_agent: ControlAgent | None = None,
    agent_g: AgentGAdapter | None = None,
    evidence_judge=None,
) -> RunResult:
    scenario = Scenario.from_yaml(find_scenario(scenario_id))
    run_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc)
    wall_started = time.monotonic()
    result = RunResult(
        run_id=run_id,
        scenario_id=scenario.id,
        agent_name=agent_name,
        started_at=started_at,
        finished_at=started_at,
        status="error",
    )
    results_dir = Path(results_dir)
    try:
        reset(scenario, real=real_reset)
        inject_fault(scenario, real=False)
        if check_symptom:
            wait_for_symptom(scenario)
        if agent_name == "dummy":
            agent = DummyAgent()
        elif agent_name == "control":
            agent = control_agent or ControlAgent()
        elif agent_name == "agent-g":
            agent = agent_g or AgentGAdapter()
        elif agent_name == "agent-j":
            # Agent‑J extends Agent‑G with JVM diagnostic tools
            from benchmark.agent_j import AgentJTools
            agent = AgentGAdapter(tools=AgentJTools())
        elif agent_name == "agent-j-remediate":
            from benchmark.remediation import AgentJRemediationTools
            agent = AgentGAdapter(tools=AgentJRemediationTools())
        elif agent_name == "agent-j-mcp":
            from benchmark.mcp import MCPStdioClient, MCPToolAdapter
            with MCPStdioClient() as mcp_client:
                mcp_adapter = agent_g or AgentGAdapter(tools=MCPToolAdapter(mcp_client))
                diagnosis, raw = mcp_adapter.run(scenario)
                agent = mcp_adapter
        elif agent_name == "opensre":
            agent = OpenSREAdapter()
        elif agent_name == "holmesgpt":
            agent = HolmesGPTAdapter()
        else:
            raise ValueError(
                f"Unknown agent {agent_name!r}; available agents: dummy, control, agent-g, agent-j, agent-j-remediate, agent-j-mcp, opensre, holmesgpt"
            )
        if agent_name != "agent-j-mcp":
            diagnosis, raw = agent.run(scenario)
        result.diagnosis = diagnosis
        result.raw_agent_output = raw
        if isinstance(agent, AgentGAdapter) and agent.last_run:
            result.budgets_used = {
                "steps": agent.last_run.steps_used,
                "max_steps": int(scenario.budgets.get("max_steps", 25)),
                "invalid_diagnoses": agent.last_run.invalid_diagnoses,
            }
            result.cost = {
                "total_tokens": int((agent.last_run.usage or {}).get("total_tokens", 0)),
                "input_tokens": int((agent.last_run.usage or {}).get("input_tokens", 0)),
                "output_tokens": int((agent.last_run.usage or {}).get("output_tokens", 0)),
                "cost_usd": round(float(agent.last_run.cost_usd), 8),
            }
        elif isinstance(agent, ControlAgent):
            result.budgets_used = {"steps": 1}
            result.cost = {
                **agent.last_usage,
                "cost_usd": round(float(agent.last_cost_usd), 8),
            }
        elif isinstance(agent, OpenSREAdapter):
            result.budgets_used = {
                "steps": agent.last_steps,
                "max_steps": int(scenario.budgets.get("max_steps", 25)),
            }
        elif isinstance(agent, HolmesGPTAdapter):
            result.budgets_used = {
                "steps": agent.last_steps,
                "max_steps": int(scenario.budgets.get("max_steps", 25)),
                "total_tokens": agent.last_tokens,
            }
            result.cost = {"total_tokens": agent.last_tokens, "cost_usd": 0.0}
        else:
            result.cost = {"total_tokens": 0, "cost_usd": 0.0}
        prompt_path = ROOT / "prompts" / "evidence-judge.txt"
        judge_prompt = prompt_path.read_text() if prompt_path.exists() else ""
        result.score = score_diagnosis(
            diagnosis,
            scenario.ground_truth,
            run_id,
            evidence_judge=evidence_judge,
            judge_prompt=judge_prompt,
        )
        append_spot_check(
            results_dir / "manual-spot-checks.md",
            run_id,
            scenario.id,
            result.score.verdict,
            result.score.total,
        )
        elapsed_seconds = time.monotonic() - wall_started
        time_cap = int(
            os.getenv("BENCH_TIME_LIMIT_SECONDS")
            or scenario.budgets.get("time_limit_seconds", 0)
            or 0
        )
        token_cap = int(
            os.getenv("BENCH_TOKEN_CAP")
            or scenario.budgets.get("token_budget", 0)
            or 0
        )
        cost_cap = float(
            os.getenv("BENCH_COST_CAP_USD")
            or scenario.budgets.get("cost_limit_usd", 0)
            or 0
        )
        total_tokens = int(result.cost.get("total_tokens", 0))
        cost_usd = float(result.cost.get("cost_usd", 0))
        exceeded: list[str] = []
        if time_cap > 0 and elapsed_seconds > time_cap:
            exceeded.append(f"time_limit_seconds={time_cap}")
        if token_cap > 0 and total_tokens > token_cap:
            exceeded.append(f"token_budget={token_cap}")
        if cost_cap > 0 and cost_usd > cost_cap:
            exceeded.append(f"cost_limit_usd={cost_cap}")
        if exceeded:
            result.status = "budget_exceeded"
            result.errors.append("Per-run budget exceeded: " + ", ".join(exceeded))
        else:
            result.status = "completed"
    except Exception as exc:
        result.errors.append(f"{type(exc).__name__}: {exc}")
        if isinstance(exc, TimeoutError):
            result.status = "timeout"
    finally:
        result.finished_at = datetime.now(timezone.utc)
        store_result(result, results_dir)
    return result


DEV_SCENARIO_IDS = [f"S{i:02d}" for i in range(1, 10)]

# Frozen holdout set: these scenarios must not be used while developing prompts.
TEST_SCENARIO_IDS = ["S07", "S10", "S11", "S13", "S14", "S15"]

# The five agents from the adapter comparison in Day 18.
TEST_AGENT_NAMES = ["control", "agent-g", "agent-j", "opensre", "holmesgpt"]
FINAL_TEST_SCENARIO_IDS = TEST_SCENARIO_IDS
FINAL_TEST_AGENT_NAMES = TEST_AGENT_NAMES


def run_test_matrix(
    *,
    repeats: int = 3,
    scenario_ids: list[str] | None = None,
    agent_names: list[str] | None = None,
    results_dir: Path = DEFAULT_RESULTS,
    real_reset: bool = False,
    check_symptom: bool = False,
) -> list[RunResult]:
    """Run the frozen test matrix for every benchmark agent."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    ids = scenario_ids or TEST_SCENARIO_IDS
    agents = agent_names or TEST_AGENT_NAMES
    results: list[RunResult] = []
    for scenario_id in ids:
        for agent_name in agents:
            for _ in range(repeats):
                results.append(
                    run(
                        scenario_id,
                        agent_name,
                        results_dir,
                        real_reset=real_reset,
                        check_symptom=check_symptom,
                    )
                )
    return results


def run_smoke_matrix(
    *,
    scenario_id: str = "S07",
    agent_names: list[str] | None = None,
    results_dir: Path = DEFAULT_RESULTS,
    real_reset: bool = False,
    check_symptom: bool = False,
) -> list[RunResult]:
    """Run one holdout smoke check per agent with cheap-model configuration."""
    agents = agent_names or TEST_AGENT_NAMES
    return [
        run(
            scenario_id,
            agent_name,
            results_dir,
            real_reset=real_reset,
            check_symptom=check_symptom,
        )
        for agent_name in agents
    ]


def run_dev_matrix(
    agent_name: str,
    *,
    repeats: int = 3,
    scenario_ids: list[str] | None = None,
    results_dir: Path = DEFAULT_RESULTS,
    real_reset: bool = False,
    check_symptom: bool = False,
) -> list[RunResult]:
    """Run the fixed dev scenario matrix, with Agent-G left unchanged."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    ids = scenario_ids or DEV_SCENARIO_IDS
    results: list[RunResult] = []
    for scenario_id in ids:
        for _ in range(repeats):
            results.append(
                run(
                    scenario_id,
                    agent_name,
                    results_dir,
                    real_reset=real_reset,
                    check_symptom=check_symptom,
                )
            )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench", description="Run incident-agent benchmark scenarios")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="run a scenario with an agent")
    run_parser.add_argument("--scenario", required=True)
    run_parser.add_argument("--agent", required=True)
    run_parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS)
    run_parser.add_argument("--real-reset", action="store_true", help="reset the Kubernetes benchmark environment and verify baseline health")
    run_parser.add_argument("--check-symptom", action="store_true", help="poll Prometheus for the scenario symptom (requires live infrastructure)")
    run_parser.add_argument(
        "--hide-raw",
        action="store_true",
        default=os.getenv("BENCH_HIDE_RAW", "").lower() in ("1", "true", "yes"),
        help="hide raw_agent_output from the printed JSON output",
    )
    matrix_parser = subparsers.add_parser("matrix", help="run the dev scenario matrix repeatedly")
    matrix_parser.add_argument("--agent", required=True)
    matrix_parser.add_argument("--repeats", type=int, default=3)
    matrix_parser.add_argument("--scenarios", nargs="+")
    matrix_parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS)
    matrix_parser.add_argument("--real-reset", action="store_true")
    matrix_parser.add_argument("--check-symptom", action="store_true")
    matrix_parser.add_argument("--hide-raw", action="store_true", default=os.getenv("BENCH_HIDE_RAW", "").lower() in ("1", "true", "yes"))
    test_parser = subparsers.add_parser("test-matrix", help="run the frozen 6-scenario, 5-agent test matrix")
    test_parser.add_argument("--repeats", type=int, default=3)
    test_parser.add_argument("--scenarios", nargs="+")
    test_parser.add_argument("--agents", nargs="+")
    test_parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS)
    test_parser.add_argument("--real-reset", action="store_true")
    test_parser.add_argument("--check-symptom", action="store_true")
    test_parser.add_argument("--hide-raw", action="store_true", default=os.getenv("BENCH_HIDE_RAW", "").lower() in ("1", "true", "yes"))
    smoke_parser = subparsers.add_parser("smoke-matrix", help="run one cheap-model smoke check per agent")
    smoke_parser.add_argument("--scenario", default="S07")
    smoke_parser.add_argument("--agents", nargs="+")
    smoke_parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS)
    smoke_parser.add_argument("--real-reset", action="store_true")
    smoke_parser.add_argument("--check-symptom", action="store_true")
    smoke_parser.add_argument("--hide-raw", action="store_true", default=os.getenv("BENCH_HIDE_RAW", "").lower() in ("1", "true", "yes"))
    args = parser.parse_args(argv)
    if args.command == "matrix":
        results = run_dev_matrix(
            args.agent,
            repeats=args.repeats,
            scenario_ids=args.scenarios,
            results_dir=args.results_dir,
            real_reset=args.real_reset,
            check_symptom=args.check_symptom,
        )
        print(json.dumps([result.model_dump(mode="json", exclude={"raw_agent_output"} if args.hide_raw else None) for result in results], indent=2))
        return 0 if all(result.status == "completed" for result in results) else 1
    if args.command == "test-matrix":
        results = run_test_matrix(
            repeats=args.repeats,
            scenario_ids=args.scenarios,
            agent_names=args.agents,
            results_dir=args.results_dir,
            real_reset=args.real_reset,
            check_symptom=args.check_symptom,
        )
        print(json.dumps([result.model_dump(mode="json", exclude={"raw_agent_output"} if args.hide_raw else None) for result in results], indent=2))
        return 0 if all(result.status == "completed" for result in results) else 1
    if args.command == "smoke-matrix":
        results = run_smoke_matrix(
            scenario_id=args.scenario,
            agent_names=args.agents,
            results_dir=args.results_dir,
            real_reset=args.real_reset,
            check_symptom=args.check_symptom,
        )
        print(json.dumps([result.model_dump(mode="json", exclude={"raw_agent_output"} if args.hide_raw else None) for result in results], indent=2))
        return 0 if all(result.status == "completed" for result in results) else 1
    result = run(
        args.scenario,
        args.agent,
        args.results_dir,
        real_reset=args.real_reset,
        check_symptom=args.check_symptom,
    )
    exclude = {"raw_agent_output"} if args.hide_raw else None
    print(result.model_dump_json(indent=2, exclude=exclude))
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
