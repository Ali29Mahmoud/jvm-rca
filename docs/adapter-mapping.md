# Adapter Mapping Rules & Competitor Deviations

This document specifies how every evaluated agent in the JVM-RCA benchmark is wired to the shared telemetry and LLM configuration, how free-text reports are deterministically mapped into the strict `Diagnosis` schema, and every observed deviation across agents.

## 1. Shared Environment & Telemetry

All agents are evaluated against the same `kind-jvm-rca` cluster and benchmark namespace (`eventuate-tram-examples-customers-and-orders`). Host-run agents use the local port-forwards; OpenSRE uses the corresponding in-cluster service URLs:

- **Kubernetes API**: Host agents use the active `kubectl` context (`kind-jvm-rca`); OpenSRE uses a read-only service account scoped to the benchmark namespace.
- **Prometheus**: `http://127.0.0.1:9090` for host agents; the in-cluster Prometheus Service for OpenSRE.
- **Loki**: `http://127.0.0.1:3100` for host agents; the in-cluster Loki Service for OpenSRE.
- **Tempo / Traces**: `http://127.0.0.1:3200` for host agents; the in-cluster Tempo Service for OpenSRE.
- **Shared LLM target**: `gemini-3.1-flash-lite` (via `GEMINI_API_KEY`)

## 2. Prompt & Schema Alignment

- **Structured-native agents (`control`, `agent-g`, `agent-j`)**: Receive the scenario context and `Diagnosis` JSON schema directly and return structured JSON validated by `Diagnosis.model_validate` / `Diagnosis.model_validate_json`.
- **Competitor agents (`opensre`, `holmesgpt`)**: Run in their documented workflows using `build_competitor_prompt(scenario)` in [adapters.py](../benchmark/adapters.py), which supplies the scenario ID/name, target namespace/service/component, alert prompt, symptom check description/PromQL, and telemetry endpoints, and asks for a standard RCA report with Root Cause / Culprit, Evidence, and Remediation sections.

## 3. Deterministic Free-Text -> `Diagnosis` Mapping Rules

Free-text reports from `opensre` and `holmesgpt` (and any agent returning free-text or JSON) are mapped identically by `map_report_to_diagnosis(report_text)` in [mapping.py](../benchmark/mapping.py) without consulting `scenario.ground_truth`:

1. **Embedded JSON fast path**: If the report contains a valid JSON object (raw, embedded in prose, or inside a fenced block) with `category`, `culprit`, and `remediation`, validate it directly with `Diagnosis.model_validate`.
2. **`category`**: Case-insensitive ordered keyword matching against the benchmark failure taxonomy:
   - A pool signal together with a CPU signal -> `combined_pool_cpu_config`
   - `networkchaos`, `network delay`, `network latency`, `latency injection`, `injected latency`, `injected delay`, `netem`, `network path` -> `network_latency_injection`
   - `hikari`, `connection pool`, `pool exhaustion`, `pool exhausted`, `connection is not available`, `maximum-pool-size`, `maximumpoolsize` -> `connection_pool_exhaustion`
   - `max_connections`, `max connections`, `too many clients`, `remaining connection slots` -> `database_connection_limit`
   - `row lock`, `row-level lock`, `lock contention`, `pg_locks`, `deadlock`, `for update` -> `database_lock_contention`
   - `oomkilled`, `oom killed`, `memory limit`, `memory exhaustion`, `out of memory`, `container_memory_working_set_bytes` -> `jvm_resource_exhaustion`
   - `outofmemoryerror`, `java heap space`, `low xmx`, `-xmx`, `heap exhaustion`, `gc overhead` -> `jvm_heap_exhaustion`
   - `cpu throttling`, `cfs_throttled`, `cpu limit`, `cpu exhaustion`, `throttled` -> `resource_exhaustion_cpu`
   - `podchaos`, `pod kill`, `pod disruption`, `pod was killed`, `pod deleted`, `deliberately deleted` -> `pod_disruption`
   - `poison message`, `deserialization`, `malformed message`, `dead letter`, `dlq` -> `kafka_poison_message`
   - `partition skew`, `single-customer`, `hotspot`, `skewed partition` -> `kafka_partition_skew`
   - `cdc-service`, `debezium`, `cdc service is down`, `cdc scaled to 0` -> `kill_cdc_service`
   - `bad revision`, `rollout undo`, `imagepullbackoff`, `errimagepull`, `bad deployment` -> `bad_revision`
   - Fallback: `"unknown"`
3. **`culprit`**:
   - First scan lines containing `culprit`, `root cause`, `primary cause`, or `caused by` for known services/components (`order-history-service`, `api-gateway-service`, `customer-service`, `order-service`, `cdc-service`, `traffic-generator`, `mongodb`, `postgres`, `kafka`, `zookeeper`).
   - Otherwise select the known service/component with the highest whole-word mention count in the report.
   - Fallback: `"unknown"`.
4. **`evidence`**:
   - Extract cleaned bullet/numbered/line items under headings matching `evidence`, `findings`, `observations`, `key signals`, `metrics`, `logs`, `traces`, `kubernetes`, or `investigation` (length >= 12 chars, deduplicated, capped at 10).
   - Fallback: extract lines containing concrete numeric/telemetry signal tokens (`ms`, `seconds`, `%`, `pod`, `kubectl`, `promql`, `prometheus`, `loki`, `lag`, `timeout`, `error`, `latency`, `delay`, `networkchaos`).
5. **`remediation`**:
   - Concatenate cleaned lines under headings matching `remediation`, `recommended fix`, `recommendation(s)`, `resolution`, `next steps`, `mitigation`, or `fix` (up to 6 items / 1200 chars).
   - Fallback: extract lines containing remediation action verbs (`delete`, `remove`, `increase`, `scale`, `rollback`, `restart`, `patch`, `set`, `restore`, `disable`, `adjust`), or `"Investigate and restore the service baseline."`.
6. **`confidence`**:
   - Parse explicit `confidence: <value>` (normalizing percentages to `[0.0, 1.0]`); otherwise `None`.

## 4. Per-Agent Deviations

| Agent | LLM Configuration | Telemetry / Data Sources | Execution & Harness Deviations |
| :--- | :--- | :--- | :--- |
| **Control (`control`)** | `gemini-3.1-flash-lite` via Gemini OpenAI-compatible endpoint (`BENCH_LLM_MODEL`). | **None** (single-call, no tools). Receives scenario description, alert prompt, and PromQL definition only. | Single chat completion with `response_format={"type": "json_object"}`. |
| **Agent-G (`agent-g`)** | `gemini-3.1-flash-lite` (`BENCH_LLM_REASONING_EFFORT=none`, `BENCH_LLM_MAX_TOKENS=2000`). | Kubernetes (`kubectl`), Prometheus, Loki, Tempo/Jaeger. | Native tool loop with `AgentGTools`. |
| **Agent-J (`agent-j`)** | `gemini-3.1-flash-lite` (same as Agent-G). | Same as Agent-G **plus** JVM/domain tools (`jcmd` thread/heap/GC, Hikari summary, Kafka consumer lag/topics, read-only Postgres, CDC outbox, BM25 runbooks). | Extends `AgentGTools` with `AgentJTools`. |
| **OpenSRE (`opensre`)** | `gemini/gemini-3.1-flash-lite` via in-cluster LiteLLM and the cache-strip proxy in `benchmark/opensre-gemini-proxy.yaml`. | OpenSRE runs in the `opensre` namespace. Its Kubernetes read-only Role is scoped to the benchmark namespace; Prometheus, Loki, and Tempo use their in-cluster service URLs. Skills are limited to `infrastructure-kubernetes,metrics-analysis,observability-loki,observability-jaeger,investigate` (no Neo4j KG / AWS / SaaS integrations). | The Anthropic-compatible SDK request is routed through `opensre-gemini-proxy`, whose sidecar strips `cache_control` before forwarding to LiteLLM. The proxy uses `benchmark/litellm-gemini.yaml`; `CLAUDE_CODE_MAX_OUTPUT_TOKENS=4096` and `litellm_params.max_tokens=4096` are set. The host benchmark reaches OpenSRE through `kubectl port-forward` to `svc/opensre-agent`. |
| **HolmesGPT (`holmesgpt`)** | `gemini/gemini-3.1-flash-lite` via `holmes ask --model gemini/gemini-3.1-flash-lite` (LiteLLM). | The **host Holmes CLI** uses its enabled `kubernetes/core` and `kubernetes/logs` toolsets with the active `kubectl` context; Prometheus (`http://localhost:9090`) and Loki (`http://localhost:3100`) are configured locally. The in-cluster Holmes pod is not used by this adapter (it does not contain the CLI). **No Tempo/Jaeger trace toolset** configured. | Invoked via `holmes ask --no-interactive --bash-always-deny --json-output-file ...`; arbitrary host shell commands are denied so investigations use configured toolsets. Transient `503`/`429` retry (up to 3 attempts). |
