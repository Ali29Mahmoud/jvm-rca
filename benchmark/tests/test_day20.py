"""Tests for the Day 20 frozen final matrix."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import benchmark.harness as harness
from benchmark.models import RunResult


def test_test_matrix_is_90_runs(monkeypatch, tmp_path):
    calls = []

    def fake_run(scenario_id, agent_name, results_dir, **kwargs):
        calls.append((scenario_id, agent_name))
        now = datetime.now(timezone.utc)
        return RunResult(
            run_id=f"{scenario_id}-{agent_name}-{len(calls)}",
            scenario_id=scenario_id,
            agent_name=agent_name,
            started_at=now,
            finished_at=now,
            status="completed",
        )

    monkeypatch.setattr(harness, "run", fake_run)
    results = harness.run_test_matrix(results_dir=tmp_path)

    assert len(results) == 90
    assert set(harness.TEST_SCENARIO_IDS) == {"S07", "S10", "S11", "S13", "S14", "S15"}
    assert harness.TEST_AGENT_NAMES == ["control", "agent-g", "agent-j", "opensre", "holmesgpt"]
    assert all(calls.count((scenario_id, agent_name)) == 3
               for scenario_id in harness.TEST_SCENARIO_IDS
               for agent_name in harness.TEST_AGENT_NAMES)


def test_test_matrix_rejects_zero_repeats():
    with pytest.raises(ValueError, match="repeats"):
        harness.run_test_matrix(repeats=0)


def test_smoke_matrix_runs_one_per_agent(monkeypatch, tmp_path):
    calls = []

    def fake_run(scenario_id, agent_name, results_dir, **kwargs):
        calls.append((scenario_id, agent_name))
        now = datetime.now(timezone.utc)
        return RunResult(
            run_id=f"smoke-{len(calls)}",
            scenario_id=scenario_id,
            agent_name=agent_name,
            started_at=now,
            finished_at=now,
            status="completed",
        )

    monkeypatch.setattr(harness, "run", fake_run)
    results = harness.run_smoke_matrix(results_dir=tmp_path)

    assert len(results) == 5
    assert calls == [( "S07", agent_name) for agent_name in harness.TEST_AGENT_NAMES]
