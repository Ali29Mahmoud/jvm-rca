"""Unit tests for Day 18 competitor adapters and free-text Diagnosis mapping."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from benchmark.adapters import (
    HolmesGPTAdapter,
    HolmesGPTAdapterError,
    HolmesGPTAdapterTimeoutError,
    OpenSREAdapter,
    OpenSREAdapterError,
    OpenSREAdapterTimeoutError,
)
from benchmark.cluster import find_scenario
from benchmark.mapping import map_report_to_diagnosis
from benchmark.models import Scenario


def test_map_report_to_diagnosis_s07_markdown():
    report = """
## Root Cause / Culprit
The culprit is `mongodb` due to a Chaos Mesh NetworkChaos delay (2500ms) injected on the network path.

## Evidence
- `order-history-service` HTTP latency on `/customers/.*/orderhistory` exceeded 2.5s.
- Kafka consumer lag increased for `order-history-service`.
- `order-service` and `customer-service` remain healthy.

## Remediation
- Delete the `s07-mongodb-network-delay` NetworkChaos resource in `eventuate-tram-examples-customers-and-orders`.
- Verify consumer lag returns to 0.
"""
    diag = map_report_to_diagnosis(report)
    assert diag.category == "network_latency_injection"
    assert diag.culprit == "mongodb"
    assert len(diag.evidence) >= 3
    assert "NetworkChaos" in diag.remediation


def test_map_report_to_diagnosis_json_passthrough():
    payload = {
        "category": "connection_pool_exhaustion",
        "culprit": "order-service",
        "evidence": ["HikariPool-1 pending threads > 10"],
        "remediation": "Increase maximum-pool-size to 10",
        "confidence": 0.9,
    }
    diag = map_report_to_diagnosis(f"```json\n{json.dumps(payload)}\n```")
    assert diag.category == "connection_pool_exhaustion"
    assert diag.culprit == "order-service"
    assert diag.confidence == 0.9


def test_map_report_to_diagnosis_combined_pool_and_cpu():
    diag = map_report_to_diagnosis(
        "Hikari connection pool exhaustion is compounded by CPU throttling."
    )
    assert diag.category == "combined_pool_cpu_config"


def test_map_report_to_diagnosis_finds_json_amid_prose():
    payload = {
        "category": "network_latency_injection",
        "culprit": "mongodb",
        "evidence": ["NetworkChaos injects 2500ms of latency."],
        "remediation": "Remove the NetworkChaos resource.",
    }
    report = f"Diagnostic notes {{not JSON}}. Result: {json.dumps(payload)}. Done."
    diag = map_report_to_diagnosis(report)
    assert diag.category == "network_latency_injection"
    assert diag.culprit == "mongodb"


def test_opensre_adapter_maps_sse_stream():
    scenario = Scenario.from_yaml(find_scenario("S07"))
    requested_urls = []
    events = [
        {"type": "run_started", "data": {"run_id": "r1"}, "thread_id": "t1"},
        {"type": "tool_start", "data": {"name": "Bash", "input": {"command": "kubectl get networkchaos"}}},
        {
            "type": "result",
            "data": {
                "success": True,
                "text": (
                    "### Root Cause\nCulprit: mongodb network delay via NetworkChaos.\n"
                    "### Evidence\n- NetworkChaos s07-mongodb-network-delay active (2500ms).\n"
                    "### Remediation\n- Delete the NetworkChaos resource."
                ),
            },
            "thread_id": "t1",
        },
    ]
    adapter = OpenSREAdapter(
        post_stream_fn=lambda url, payload, timeout: requested_urls.append(url) or events
    )
    diag, raw = adapter.run(scenario)
    assert requested_urls == ["http://127.0.0.1:8005/investigate"]
    assert diag.category == "network_latency_injection"
    assert diag.culprit == "mongodb"
    assert adapter.last_steps == 1
    assert "s07-mongodb-network-delay" in raw


def test_opensre_adapter_raises_on_failed_result():
    scenario = Scenario.from_yaml(find_scenario("S07"))
    events = [{"type": "result", "data": {"success": False, "text": "API Error: 429"}}]
    adapter = OpenSREAdapter(post_stream_fn=lambda url, payload, timeout: events)
    with pytest.raises(OpenSREAdapterError):
        adapter.run(scenario)


def test_opensre_adapter_wraps_socket_timeout(monkeypatch):
    scenario = Scenario.from_yaml(find_scenario("S07"))

    def timeout(*args, **kwargs):
        raise TimeoutError("read timed out")

    monkeypatch.setattr("benchmark.adapters.urllib.request.urlopen", timeout)
    with pytest.raises(OpenSREAdapterTimeoutError, match="timed out"):
        OpenSREAdapter().run(scenario)


def test_holmesgpt_adapter_maps_json_output():
    scenario = Scenario.from_yaml(find_scenario("S07"))

    def fake_runner(cmd, **kwargs):
        assert cmd[cmd.index("--max-steps") + 1] == "30"
        assert "--bash-always-deny" in cmd
        assert "--bash-always-allow" not in cmd
        assert kwargs["timeout"] <= 420
        assert "env" in kwargs
        out_idx = cmd.index("--json-output-file") + 1
        out_path = Path(cmd[out_idx])
        out_path.write_text(
            json.dumps(
                {
                    "total_tokens": 1234,
                    "tool_calls": [{"tool_name": "kubectl_get"}],
                    "result": (
                        "## Root Cause\nNetworkChaos latency injection on mongodb.\n"
                        "## Evidence\n- order-history-service latency > 2.5s in Prometheus.\n"
                        "## Remediation\nRemove NetworkChaos s07-mongodb-network-delay."
                    ),
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    adapter = HolmesGPTAdapter(runner=fake_runner)
    diag, raw = adapter.run(scenario)
    assert diag.category == "network_latency_injection"
    assert diag.culprit == "mongodb"
    assert adapter.last_steps == 1
    assert adapter.last_tokens == 1234
    assert "total_tokens" in raw


def test_holmesgpt_adapter_raises_on_nonzero_exit():
    scenario = Scenario.from_yaml(find_scenario("S07"))
    adapter = HolmesGPTAdapter(
        runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
    )
    with pytest.raises(HolmesGPTAdapterError):
        adapter.run(scenario)


def test_holmesgpt_adapter_retries_transient_error_and_cleans_output(monkeypatch):
    scenario = Scenario.from_yaml(find_scenario("S07"))
    calls = 0
    temp_paths = []
    monkeypatch.setattr("benchmark.adapters.time.sleep", lambda _: None)

    def fake_runner(cmd, **kwargs):
        nonlocal calls
        calls += 1
        output_path = Path(cmd[cmd.index("--json-output-file") + 1])
        temp_paths.append(output_path)
        if calls == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="503 UNAVAILABLE")
        output_path.write_text(
            json.dumps(
                {
                    "result": (
                        "## Root Cause\nNetworkChaos latency injection on mongodb.\n"
                        "## Evidence\n- MongoDB path has 2500ms delay.\n"
                        "## Remediation\nRemove the NetworkChaos resource."
                    )
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    diag, _ = HolmesGPTAdapter(runner=fake_runner).run(scenario)
    assert calls == 2
    assert diag.culprit == "mongodb"
    assert all(not path.exists() for path in temp_paths)


def test_holmesgpt_adapter_timeout_cleans_output():
    scenario = Scenario.from_yaml(find_scenario("S07"))
    temp_paths = []

    def fake_runner(cmd, **kwargs):
        temp_paths.append(Path(cmd[cmd.index("--json-output-file") + 1]))
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    with pytest.raises(HolmesGPTAdapterTimeoutError):
        HolmesGPTAdapter(runner=fake_runner).run(scenario)
    assert len(temp_paths) == 1
    assert not temp_paths[0].exists()


def test_holmesgpt_adapter_rejects_invalid_json_and_cleans_output():
    scenario = Scenario.from_yaml(find_scenario("S07"))
    temp_paths = []

    def fake_runner(cmd, **kwargs):
        output_path = Path(cmd[cmd.index("--json-output-file") + 1])
        temp_paths.append(output_path)
        output_path.write_text("{invalid", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(HolmesGPTAdapterError, match="invalid JSON"):
        HolmesGPTAdapter(runner=fake_runner).run(scenario)
    assert not temp_paths[0].exists()


def test_harness_persists_adapter_timeout_status(tmp_path, monkeypatch):
    import benchmark.harness as harness

    class TimedOutAdapter:
        def run(self, _scenario):
            raise OpenSREAdapterTimeoutError("timed out")

    monkeypatch.setattr(harness, "reset", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(harness, "inject_fault", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(harness, "OpenSREAdapter", TimedOutAdapter)

    result = harness.run("S07", "opensre", results_dir=tmp_path)
    assert result.status == "timeout"
    assert result.errors == ["OpenSREAdapterTimeoutError: timed out"]
