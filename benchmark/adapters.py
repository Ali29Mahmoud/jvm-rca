"""Adapters for agents evaluated in the benchmark harness."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from benchmark.agent_g import AgentG, AgentGRun, AgentGTools, OpenAICompatiblePolicy
from benchmark.mapping import map_report_to_diagnosis
from benchmark.models import Diagnosis, Scenario


class DummyAgent:
    def run(self, scenario: Scenario) -> tuple[Diagnosis, str]:
        truth = scenario.ground_truth
        culprit = truth.get("culprit", {})
        culprit_name = culprit.get("service", "unknown") if isinstance(culprit, dict) else str(culprit)
        diagnosis = Diagnosis(
            category=str(truth.get("category", "unknown")),
            culprit=culprit_name,
            evidence=["Dummy agent uses scenario ground truth."],
            remediation=str(truth.get("remediation", {}).get("summary", "Investigate and restore the service baseline.")),
            confidence=1.0,
        )
        return diagnosis, diagnosis.model_dump_json()


class ControlAgentError(RuntimeError):
    """The one-call control agent could not return a valid diagnosis."""


class ControlAgent:
    """Single-call, no-tools agent using an OpenAI-compatible chat endpoint."""

    def __init__(self, request_fn=None):
        self.request_fn = request_fn or _post_chat_completion
        self.last_usage: dict[str, int] = {}
        self.last_cost_usd = 0.0

    @staticmethod
    def build_prompt(scenario: Scenario) -> str:
        target = scenario.target
        incident_prompt = scenario.agent_input.get("prompt", "")
        symptom = scenario.symptom_check
        return f"""You are a control agent in an incident diagnosis benchmark.
Diagnose the incident from the supplied scenario context. You have no tools and
must not claim that you queried metrics, logs, traces, Kubernetes, or databases.
Use only the context below. Return one JSON object matching the supplied schema.

Scenario: {scenario.id} — {scenario.name}
Target service: {target.get('service', 'unspecified')}
Target component: {target.get('component', 'unspecified')}
Incident description:
{scenario.description}

Alert context:
{incident_prompt}

Symptom description:
{symptom.get('description', '')}
PromQL definition (query only; no observed value is provided):
{symptom.get('promql', '')}

Diagnosis JSON schema:
{json.dumps(Diagnosis.model_json_schema(), separators=(',', ':'))}

Respond with JSON fields category (string), culprit (string), evidence (array
of strings), remediation (string), and optional confidence (number from 0 to 1).
Do not include markdown fences or fields outside the schema."""

    def run(self, scenario: Scenario) -> tuple[Diagnosis, str]:
        prompt = self.build_prompt(scenario)
        openrouter_key = os.environ.get("OPENROUTER_API_KEY")
        gemini_key = os.environ.get("GEMINI_API_KEY")
        model = (
            os.environ.get("BENCH_LLM_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or ("openrouter/free" if openrouter_key else "gemini-3.8-flash" if gemini_key else "gpt-4o-mini")
        )
        base_url = (
            os.environ.get("BENCH_LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or os.environ.get("ANTHROPIC_BASE_URL")
            or (
                "https://openrouter.ai/api/v1"
                if openrouter_key
                else "https://generativelanguage.googleapis.com/v1beta/openai"
                if gemini_key
                else "https://api.openai.com/v1"
            )
        ).rstrip("/")
        api_key = (
            os.environ.get("BENCH_LLM_API_KEY")
            or openrouter_key
            or gemini_key
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("ANTHROPIC_API_KEY")
        )
        if not api_key:
            raise ControlAgentError(
                "Set BENCH_LLM_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY, or OPENAI_API_KEY "
                "to run the control agent"
            )
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 900,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "Return only a diagnosis JSON object. No tools are available."},
                {"role": "user", "content": prompt},
            ],
        }
        try:
            response = self.request_fn(
                f"{base_url}/chat/completions",
                {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                payload,
                60,
            )
            usage = response.get("usage", {}) if isinstance(response, dict) else {}
            input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            total_tokens = int(usage.get("total_tokens") or input_tokens + output_tokens)
            self.last_usage = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
            }
            input_rate = float(os.getenv("BENCH_COST_PER_MILLION_INPUT_TOKENS", "0"))
            output_rate = float(os.getenv("BENCH_COST_PER_MILLION_OUTPUT_TOKENS", "0"))
            self.last_cost_usd = (
                input_tokens * input_rate / 1_000_000
                + output_tokens * output_rate / 1_000_000
            )
            content = response["choices"][0]["message"]["content"]
            if isinstance(content, dict):
                content = json.dumps(content)
            if not isinstance(content, str):
                raise TypeError("assistant message content must be a string")
            diagnosis = Diagnosis.model_validate_json(content)
        except Exception as exc:
            raise ControlAgentError(f"Control agent failed to produce a valid diagnosis: {exc}") from exc
        return diagnosis, content


class AgentGAdapter:
    """Harness adapter that preserves Agent-G's full, auditable loop trace."""

    def __init__(self, tools: AgentGTools | None = None, policy=None):
        tools = tools or AgentGTools()
        self.tools = tools
        self.policy = policy or OpenAICompatiblePolicy(tools.specs())
        self.last_run: AgentGRun | None = None

    def run(self, scenario: Scenario) -> tuple[Diagnosis, str]:
        incident = {
            "scenario_id": scenario.id,
            "description": scenario.description,
            "alert": scenario.agent_input.get("prompt", ""),
            "target": scenario.target,
            "symptom": scenario.symptom_check,
        }
        max_steps = int(scenario.budgets.get("max_steps", 25))
        self.last_run = AgentG(self.tools, self.policy, Diagnosis, max_steps=max_steps).run(incident)
        return self.last_run.diagnosis, json.dumps({"trace": self.last_run.trace}, indent=2)


class OpenSREAdapterError(RuntimeError):
    """OpenSRE could not complete an investigation or produce a valid diagnosis."""


class OpenSREAdapterTimeoutError(OpenSREAdapterError, TimeoutError):
    """OpenSRE exceeded the scenario investigation timeout."""


class HolmesGPTAdapterError(RuntimeError):
    """HolmesGPT could not complete an investigation or produce a valid diagnosis."""


class HolmesGPTAdapterTimeoutError(HolmesGPTAdapterError, TimeoutError):
    """HolmesGPT exceeded the scenario investigation timeout."""


def build_competitor_prompt(scenario: Scenario) -> str:
    """Build a uniform investigation prompt for external SRE agents (OpenSRE, HolmesGPT)."""
    target = scenario.target
    namespace = target.get("namespace", "eventuate-tram-examples-customers-and-orders")
    incident_prompt = scenario.agent_input.get("prompt", "")
    symptom = scenario.symptom_check
    prom_url = os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090")
    loki_url = os.environ.get("LOKI_URL", "http://127.0.0.1:3100")
    jaeger_url = os.environ.get("JAEGER_URL")
    trace_endpoint = f"\n- Tempo / Jaeger: {jaeger_url}" if jaeger_url else ""
    return f"""Investigate the following Kubernetes incident and provide a root cause analysis report.

Scenario: {scenario.id} — {scenario.name}
Target namespace: {namespace}
Target service: {target.get('service', 'unspecified')}
Target component: {target.get('component', 'unspecified')}

Alert:
{incident_prompt}

Symptom check:
- Description: {symptom.get('description', '')}
- PromQL: {symptom.get('promql', '')}

Telemetry endpoints available from this environment:
- Kubernetes cluster: active kubectl context (namespace {namespace})
- Prometheus: {prom_url}
- Loki: {loki_url}{trace_endpoint}

In your final report, clearly include sections for:
1. Root Cause / Culprit (identify the culprit service or infrastructure component and failure category)
2. Evidence (specific metrics, logs, pod statuses, or Kubernetes events observed)
3. Remediation (concrete steps to fix the issue and restore baseline health)"""


class OpenSREAdapter:
    """Adapter that runs OpenSRE via its HTTP SSE /investigate endpoint."""

    def __init__(self, base_url: str | None = None, post_stream_fn=None):
        self.base_url = (base_url or os.environ.get("OPENSRE_URL", "http://127.0.0.1:8005")).rstrip("/")
        self.post_stream_fn = post_stream_fn
        self.last_steps = 0

    def run(self, scenario: Scenario) -> tuple[Diagnosis, str]:
        prompt = build_competitor_prompt(scenario)
        timeout = int(
            os.environ.get(
                "OPENSRE_TIMEOUT_SECONDS",
                str(scenario.budgets.get("time_limit_seconds", 300)),
            )
        )
        if timeout <= 0:
            raise OpenSREAdapterError("OpenSRE timeout must be a positive number of seconds")
        payload = {"prompt": prompt}
        events = (
            self.post_stream_fn(f"{self.base_url}/investigate", payload, timeout)
            if self.post_stream_fn is not None
            else _stream_opensre_sse(f"{self.base_url}/investigate", payload, timeout)
        )

        text_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        result_text = ""
        result_success: bool | None = None
        errors: list[str] = []
        run_id = None
        thread_id = None

        for event in events:
            etype = event.get("type")
            data = event.get("data") or {}
            thread_id = thread_id or event.get("thread_id")
            if etype == "run_started":
                run_id = data.get("run_id")
            elif etype == "text":
                chunk = data.get("content", "")
                if chunk:
                    text_chunks.append(chunk)
            elif etype == "tool_start":
                tool_calls.append({"name": data.get("name"), "input": data.get("input")})
            elif etype == "error":
                errors.append(str(data.get("message") or data))
            elif etype == "result":
                result = data.get("text") or data.get("content") or ""
                result_text = result if isinstance(result, str) else json.dumps(result)
                result_success = data.get("success")

        self.last_steps = len(tool_calls)
        report_text = result_text.strip() or "".join(text_chunks).strip()
        if result_success is False or (errors and not report_text):
            raise OpenSREAdapterError(
                f"OpenSRE investigation failed: {report_text or '; '.join(errors)}"
            )
        if not report_text:
            raise OpenSREAdapterError("OpenSRE returned an empty investigation report")

        diagnosis = map_report_to_diagnosis(report_text)
        raw = json.dumps(
            {
                "run_id": run_id,
                "thread_id": thread_id,
                "tool_calls": tool_calls,
                "report": report_text,
                "errors": errors,
            },
            indent=2,
        )
        return diagnosis, raw


class HolmesGPTAdapter:
    """Adapter that runs HolmesGPT (`holmes ask`) in non-interactive JSON mode."""

    def __init__(self, holmes_bin: str | None = None, model: str | None = None, runner=None):
        self.holmes_bin = holmes_bin or os.environ.get("HOLMES_BIN", "holmes")
        self.model = model
        self.runner = runner if runner is not None else subprocess.run
        self.last_steps = 0
        self.last_tokens = 0

    def _resolve_model(self) -> str:
        if self.model:
            return self.model
        if os.environ.get("HOLMES_MODEL"):
            return os.environ["HOLMES_MODEL"]
        bench_model = os.environ.get("BENCH_LLM_MODEL", "gemini-3.1-flash-lite")
        return bench_model if "/" in bench_model else f"gemini/{bench_model}"

    def run(self, scenario: Scenario) -> tuple[Diagnosis, str]:
        prompt = build_competitor_prompt(scenario)
        max_steps = min(
            int(scenario.budgets.get("max_steps", 25)),
            int(os.environ.get("HOLMES_MAX_STEPS", "100")),
        )
        default_timeout = max(int(scenario.budgets.get("time_limit_seconds", 300)), 420)
        timeout = int(os.environ.get("HOLMES_TIMEOUT_SECONDS", default_timeout))
        if timeout <= 0:
            raise HolmesGPTAdapterError("HolmesGPT timeout must be a positive number of seconds")
        deadline = time.monotonic() + timeout
        model = self._resolve_model()

        fd, tmp_name = tempfile.mkstemp(prefix="holmes-", suffix=".json")
        os.close(fd)
        tmp_path = Path(tmp_name)
        env = os.environ.copy()
        env.setdefault("TOOL_MEMORY_LIMIT_MB", "2048")
        try:
            cmd = [
                self.holmes_bin,
                "ask",
                prompt,
                "--no-interactive",
                "--bash-always-deny",
                "--max-steps",
                str(max_steps),
                "--model",
                model,
                "--json-output-file",
                str(tmp_path),
            ]
            max_attempts = 3
            payload: dict[str, Any] = {}
            for attempt in range(max_attempts):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HolmesGPTAdapterTimeoutError(
                        f"HolmesGPT timed out after {timeout}s"
                    )
                if tmp_path.exists():
                    tmp_path.unlink()
                run_kwargs: dict[str, Any] = {
                    "capture_output": True,
                    "text": True,
                    "timeout": remaining,
                    "check": False,
                    "env": env,
                }
                try:
                    proc = self.runner(cmd, **run_kwargs)
                except subprocess.TimeoutExpired as exc:
                    raise HolmesGPTAdapterTimeoutError(
                        f"HolmesGPT timed out after {timeout}s"
                    ) from exc
                payload = {}
                if tmp_path.exists() and tmp_path.stat().st_size > 0:
                    try:
                        payload = json.loads(tmp_path.read_text(encoding="utf-8"))
                    except json.JSONDecodeError as exc:
                        raise HolmesGPTAdapterError(f"HolmesGPT wrote invalid JSON output: {exc}") from exc

                if proc.returncode == 0 or payload.get("result"):
                    break
                stderr = "\n".join(filter(None, (proc.stderr, proc.stdout))).strip()
                is_transient = any(
                    marker in stderr
                    for marker in (
                        "503",
                        "UNAVAILABLE",
                        "429",
                        "RESOURCE_EXHAUSTED",
                        "QuotaFailure",
                        "in_flight_budget_exhausted",
                    )
                )
                if is_transient and attempt + 1 < max_attempts:
                    time.sleep(min(15 * (attempt + 1), max(0, deadline - time.monotonic())))
                    continue
                raise HolmesGPTAdapterError(
                    f"HolmesGPT exited with code {proc.returncode}: {stderr[-800:]}"
                )

            if payload.get("success") is False:
                message = payload.get("error") or payload.get("message") or "unspecified failure"
                raise HolmesGPTAdapterError(f"HolmesGPT investigation failed: {message}")

            report = (
                payload.get("result")
                or payload.get("analysis")
                or payload.get("unprocessed_result")
                or ""
            )
            report_text = (
                report.strip()
                if isinstance(report, str)
                else json.dumps(report, ensure_ascii=False) if report else ""
            )
            if not report_text:
                raise HolmesGPTAdapterError("HolmesGPT returned an empty investigation report")

            tool_calls = payload.get("tool_calls") or []
            self.last_steps = len(tool_calls) if isinstance(tool_calls, list) else 0
            self.last_tokens = int(payload.get("total_tokens") or 0)
            diagnosis = map_report_to_diagnosis(report_text)
            raw = json.dumps(payload, indent=2) if payload else report_text
            return diagnosis, raw
        finally:
            tmp_path.unlink(missing_ok=True)


def _stream_opensre_sse(url: str, payload: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    events: list[dict[str, Any]] = []
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[len("data:"):].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                events.append(event)
                if event.get("type") == "result":
                    break
    except TimeoutError as exc:
        raise OpenSREAdapterTimeoutError(f"OpenSRE timed out after {timeout}s") from exc
    except (OSError, urllib.error.URLError) as exc:
        raise OpenSREAdapterError(f"OpenSRE request failed: {exc}") from exc
    return events


def _post_chat_completion(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise ControlAgentError(f"LLM request failed: {exc}") from exc
