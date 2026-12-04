# Benchmark agents

## Control agent

The `control` agent makes exactly one OpenAI-compatible chat completion call and
has no tools. It receives the scenario description, alert context, target service,
and symptom query definition, but no ground truth or observed telemetry. Its JSON
response is validated against the strict `Diagnosis` model.

Configure an API key using `BENCH_LLM_API_KEY`, `GEMINI_API_KEY`, or
`OPENAI_API_KEY`. When `GEMINI_API_KEY` is set, the adapter defaults to Gemini's
OpenAI-compatible endpoint and `gemini-3.8-flash`. Otherwise it defaults to the
OpenAI endpoint and `gpt-4o-mini`. Override the endpoint with
`BENCH_LLM_BASE_URL` or `OPENAI_BASE_URL`, and override the model with
`BENCH_LLM_MODEL` or `OPENAI_MODEL`.

From the repository root:

```bash
python3 -m benchmark.harness run --scenario S01 --agent control
```

The call is not made by tests. Tests inject a fixed response and verify the
single-request, no-tools contract.

## Day 20 final evaluation

The pinned run manifest is `manifest.yaml` at the repository root. It defines
the six-scenario frozen holdout set, five benchmark agents, three repeats,
scenario specification hashes, model IDs, and runner image.

When Kind pods cannot reach external APIs directly, start the provider relay.
It only permits HTTPS CONNECT to Google AI Studio and OpenRouter, and binds to
the Kind bridge gateway:

```bash
python3 scripts/day20_provider_relay.py
```

The OpenSRE agent is reached through a local port-forward. Keep both helpers
running in separate terminals for smoke and final runs:

```bash
kubectl port-forward -n opensre svc/opensre-agent 8005:8000
```

For the local OpenSRE config-service Secret, use a
`postgresql+psycopg2://` URL: the deployed config-service image includes
`psycopg2-binary`, not the separate psycopg 3 driver.

Run one cheap-model smoke check per agent after setting up the OpenSRE LiteLLM
ConfigMap from `benchmark/litellm-gemini.yaml`:

```bash
kubectl create configmap opensre-gemini-config -n opensre \
  --from-file=config.yaml=benchmark/litellm-gemini.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl rollout restart deploy/opensre-gemini-proxy -n opensre
kubectl rollout status deploy/opensre-gemini-proxy -n opensre --timeout=180s

OPENSRE_URL=http://127.0.0.1:8005 \
BENCH_LLM_MODEL=gemini-3.1-flash-lite \
  ./.venv/bin/python -m benchmark.harness smoke-matrix --scenario S07
```

Before the real batch, switch OpenSRE to the pinned final model, then run all
agents with fallback disabled so a provider fallback cannot silently change
the evaluated model:

```bash
kubectl create configmap opensre-gemini-config -n opensre \
  --from-file=config.yaml=benchmark/litellm-gemini-final.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl rollout restart deploy/opensre-gemini-proxy -n opensre
kubectl rollout status deploy/opensre-gemini-proxy -n opensre --timeout=180s

OPENSRE_URL=http://127.0.0.1:8005 \
BENCH_LLM_MODEL=gemini-3.8-flash \
BENCH_LLM_DISABLE_FALLBACK=1 \
  ./.venv/bin/python -m benchmark.harness test-matrix --repeats 3
```

### Day 20 results (in progress)

**Method:** frozen holdout scenarios S07, S10, S11, S13, S14, and S15;
Control, Agent-G, Agent-J, OpenSRE, and HolmesGPT; three repeats per
scenario-agent pair (90 planned runs). Scenario hashes, agent tags, models,
and deployed image IDs are recorded in `manifest.yaml`.

| Agent | Version tag | Smoke status | Final runs | Mean score | Cost |
| --- | --- | --- | ---: | ---: | ---: |
| Control | Pending | Completed; incorrect diagnosis | Pending | Pending | Pending |
| Agent-G | Pending | Gemini quota; OpenRouter retry exceeded its configured prompt-token limit | Pending | Pending | Pending |
| Agent-J | Pending | Completed; partial diagnosis | Pending | Pending | Pending |
| OpenSRE | Pending | Completed through the host relay; partial diagnosis | Pending | Pending | Pending |
| HolmesGPT | Pending | Gemini quota; OpenRouter retry could not reserve the configured output budget | Pending | Pending | Pending |

| Scenario | Runs complete | Mean score | Infrastructure retries |
| --- | ---: | ---: | ---: |
| S07 | Pending | Pending | Pending |
| S10 | Pending | Pending | Pending |
| S11 | Pending | Pending | Pending |
| S13 | Pending | Pending | Pending |
| S14 | Pending | Pending | Pending |
| S15 | Pending | Pending | Pending |

The run-level evidence and classification of infrastructure failures versus
diagnosis outcomes are tracked in `docs/day20-failure-log.md`. Do not retry
incorrect or partial diagnoses; rerun infrastructure failures only.
