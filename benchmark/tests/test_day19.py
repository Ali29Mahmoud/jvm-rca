"""Tests for Day 19 dev-matrix and per-run cost/budget accounting."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import duckdb
import pytest

import benchmark.harness as harness
from benchmark.models import Diagnosis, RunResult
from benchmark.storage import store_result


def test_dev_matrix_runs_all_nine_scenarios_three_times(monkeypatch, tmp_path):
    calls = []

    def fake_run(scenario_id, agent_name, results_dir, **kwargs):
        calls.append((scenario_id, agent_name))
        now = datetime.now(timezone.utc)
        return RunResult(
            run_id=f"{scenario_id}-{len(calls)}",
            scenario_id=scenario_id,
            agent_name=agent_name,
            started_at=now,
            finished_at=now,
            status="completed",
        )

    monkeypatch.setattr(harness, "run", fake_run)
    results = harness.run_dev_matrix("agent-j", results_dir=tmp_path)

    assert len(results) == 27
    assert {scenario_id for scenario_id, _ in calls} == set(harness.DEV_SCENARIO_IDS)
    assert len(harness.DEV_SCENARIO_IDS) == 9
    assert all(agent_name == "agent-j" for _, agent_name in calls)
    assert all(calls.count((scenario_id, "agent-j")) == 3 for scenario_id in harness.DEV_SCENARIO_IDS)


def test_dev_matrix_rejects_zero_repeats(monkeypatch, tmp_path):
    monkeypatch.setattr(harness, "run", lambda *_args, **_kwargs: None)
    with pytest.raises(ValueError, match="repeats"):
        harness.run_dev_matrix("agent-g", repeats=0, results_dir=tmp_path)


def test_dev_matrix_keeps_agent_g_as_fixed_ablation(monkeypatch, tmp_path):
    calls = []

    def fake_run(scenario_id, agent_name, results_dir, **kwargs):
        calls.append(agent_name)
        now = datetime.now(timezone.utc)
        return RunResult(
            run_id=f"g-{len(calls)}",
            scenario_id=scenario_id,
            agent_name=agent_name,
            started_at=now,
            finished_at=now,
            status="completed",
        )

    monkeypatch.setattr(harness, "run", fake_run)
    harness.run_dev_matrix("agent-g", repeats=1, scenario_ids=["S01", "S07"], results_dir=tmp_path)

    assert calls == ["agent-g", "agent-g"]


def test_control_agent_tracks_tokens_and_dollar_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_LLM_API_KEY", "test-key")
    monkeypatch.setenv("BENCH_COST_PER_MILLION_INPUT_TOKENS", "2")
    monkeypatch.setenv("BENCH_COST_PER_MILLION_OUTPUT_TOKENS", "4")

    reply = Diagnosis(
        category="jvm_resource_exhaustion",
        culprit="order-service",
        evidence=["Memory limit reached."],
        remediation="Increase the memory limit.",
        confidence=0.8,
    )

    def request(_url, _headers, _payload, _timeout):
        return {
            "choices": [{"message": {"content": reply.model_dump_json()}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
            },
        }

    from benchmark.adapters import ControlAgent

    result = harness.run(
        "S01",
        "control",
        tmp_path,
        control_agent=ControlAgent(request_fn=request),
    )

    assert result.status == "completed"
    assert result.cost == {
        "input_tokens": 100,
        "output_tokens": 50,
        "total_tokens": 150,
        "cost_usd": 0.0004,
    }


def test_token_cap_marks_run_as_budget_exceeded(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCH_LLM_API_KEY", "test-key")
    monkeypatch.setenv("BENCH_TOKEN_CAP", "10")

    reply = Diagnosis(
        category="jvm_resource_exhaustion",
        culprit="order-service",
        evidence=["Memory limit reached."],
        remediation="Increase the memory limit.",
    )

    def request(_url, _headers, _payload, _timeout):
        return {
            "choices": [{"message": {"content": reply.model_dump_json()}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 5, "total_tokens": 13},
        }

    from benchmark.adapters import ControlAgent

    result = harness.run(
        "S01",
        "control",
        tmp_path,
        control_agent=ControlAgent(request_fn=request),
    )

    assert result.status == "budget_exceeded"
    assert "token_budget=10" in result.errors[0]


def test_duckdb_persists_cost_columns_and_json(tmp_path):
    now = datetime.now(timezone.utc)
    result = RunResult(
        run_id="day19-cost",
        scenario_id="S01",
        agent_name="agent-j",
        started_at=now,
        finished_at=now,
        status="completed",
        cost={"total_tokens": 123, "input_tokens": 100, "output_tokens": 23, "cost_usd": 0.0125},
    )

    store_result(result, tmp_path)

    with duckdb.connect(str(tmp_path / "runs.duckdb"), read_only=True) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info('runs')").fetchall()}
        row = connection.execute(
            "SELECT cost, total_tokens, cost_usd FROM runs WHERE run_id = 'day19-cost'"
        ).fetchone()

    assert {"cost", "total_tokens", "cost_usd"} <= columns
    assert json.loads(row[0])["cost_usd"] == 0.0125
    assert row[1:] == (123, 0.0125)
