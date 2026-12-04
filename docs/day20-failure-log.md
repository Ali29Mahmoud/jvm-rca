# Day 20 Failure Log

| Run | Scenario | Agent | Type | Evidence | Action |
| --- | --- | --- | --- | --- | --- |
| `70d9ccaf` | S07 | Control | Wrong diagnosis | Completed, score 0.114, verdict `incorrect` | Keep as benchmark outcome; do not retry |
| `2b3cc78c` | S07 | Agent-G | Infrastructure | HTTP 429 provider rate/quota limit | Retry after provider quota is available |
| `bba9d1d8` | S07 | Agent-G | Budget | OpenRouter rejected the 442,088-token prompt against the configured 83,946-token limit | Reduce prompt/context or obtain a suitable provider/model limit |
| `262ee221` | S07 | Agent-J | Partial diagnosis | Completed, score 0.558, verdict `partial` | Keep as benchmark outcome; do not retry |
| `054666b3` | S07 | OpenSRE | Infrastructure | Connection refused; required host port-forward was not running | Fixed by starting port-forward |
| `8efdf2c6` | S07 | OpenSRE | Infrastructure | Timed out after 300s; LiteLLM could not reach Gemini from the cluster | Requires working cluster egress or an approved reachable provider |
| `1c7cb426` | S07 | OpenSRE | Partial diagnosis | Completed through the allow-listed host relay, score 0.626 | Keep as benchmark outcome; do not retry |
| `ed8c97c8` | S07 | HolmesGPT | Infrastructure | Google API quota exhausted | Retry after provider quota is available |
| `2db6eaf7` | S07 | HolmesGPT | Budget | OpenRouter could not reserve the requested 65,536-token output budget | Reduce the CLI output-token cap or increase available provider credits |

## Classification rules

- **Infrastructure**: cluster reset, telemetry, connection, timeout, or provider outage.
- **Wrong diagnosis**: the run completed but the diagnosis is incorrect.
- **Partial diagnosis**: the run completed but the diagnosis only partially matches ground truth.
- **budget**: token, cost, or elapsed-time cap reached.
- **tool_bug**: agent tool or harness returned an invalid or unusable result.

Infrastructure failures may be retried once the root cause is addressed. Wrong
and partial diagnoses are recorded as benchmark outcomes and are not retried.

## Recovery performed

- Restored all four benchmark application deployments to one ready replica.
- Repaired the local reset script to restore replicas if a reset fails.
- Restored the OpenSRE config-service database URL to the installed psycopg2 driver.
- Loaded LiteLLM into Kind, raised its memory limit to 2Gi, and enabled its local model-cost map.
- Added a host-gateway CONNECT relay restricted to Google AI Studio and OpenRouter, then routed LiteLLM through it.
- Started `kubectl port-forward -n opensre svc/opensre-agent 8005:8000` for host-side OpenSRE runs.

OpenSRE now completes smoke investigations through the relay. The final matrix
remains blocked until provider quota/credit limits are addressed; Agent-G and
HolmesGPT have not completed a smoke run.
