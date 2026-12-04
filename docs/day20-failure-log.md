# Day 20 Failure Log

| Run | Scenario | Agent | Repeat | Class | Evidence | Action |
| --- | --- | --- | --- | --- | --- | --- |
| Pending | S07/S10/S11/S13/S14/S15 | 5-agent matrix | 1-3 | wrong_diagnosis / infrastructure / timeout / budget / tool_bug | Run JSON and DuckDB row | Rerun infrastructure failures only |

## Classification rules

- **infrastructure**: cluster reset, telemetry, timeout, or provider outage.
- **wrong_diagnosis**: run infrastructure completed but diagnosis is incorrect.
- **budget**: token, cost, or elapsed-time cap reached.
- **tool_bug**: agent tool or harness returned an invalid or unusable result.

Infrastructure failures may be retried. Wrong diagnoses are not retried; they are
recorded as benchmark outcomes.
