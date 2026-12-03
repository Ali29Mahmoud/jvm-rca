"""Shared deterministic mapping from free-text incident reports to Diagnosis."""

from __future__ import annotations

import json
import re

from pydantic import ValidationError

from benchmark.models import Diagnosis

# Ordered from most specific failure mechanism to broader categories.
_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "combined_pool_cpu_config",
        (
            "pool and cpu",
            "combined pool",
            "hikari and cpu",
        ),
    ),
    (
        "network_latency_injection",
        (
            "networkchaos",
            "network delay",
            "network latency",
            "latency injection",
            "injected latency",
            "injected delay",
            "netem",
            "network path",
        ),
    ),
    (
        "connection_pool_exhaustion",
        (
            "hikari",
            "connection pool",
            "pool exhaustion",
            "pool exhausted",
            "connection is not available",
            "maximum-pool-size",
            "maximumpoolsize",
        ),
    ),
    (
        "database_connection_limit",
        (
            "max_connections",
            "max connections",
            "too many clients",
            "remaining connection slots",
        ),
    ),
    (
        "database_lock_contention",
        (
            "row lock",
            "row-level lock",
            "lock contention",
            "pg_locks",
            "deadlock",
            "for update",
        ),
    ),
    (
        "jvm_resource_exhaustion",
        (
            "oomkilled",
            "oom killed",
            "memory limit",
            "memory exhaustion",
            "out of memory",
            "container_memory_working_set_bytes",
        ),
    ),
    (
        "jvm_heap_exhaustion",
        (
            "outofmemoryerror",
            "java heap space",
            "low xmx",
            "-xmx",
            "heap exhaustion",
            "gc overhead",
        ),
    ),
    (
        "resource_exhaustion_cpu",
        (
            "cpu throttling",
            "cfs_throttled",
            "cpu limit",
            "cpu exhaustion",
            "throttled",
        ),
    ),
    (
        "pod_disruption",
        (
            "podchaos",
            "pod kill",
            "pod disruption",
            "pod was killed",
            "pod deleted",
            "deliberately deleted",
        ),
    ),
    (
        "kafka_poison_message",
        (
            "poison message",
            "deserialization",
            "malformed message",
            "dead letter",
            "dlq",
        ),
    ),
    (
        "kafka_partition_skew",
        (
            "partition skew",
            "single-customer",
            "hotspot",
            "skewed partition",
        ),
    ),
    (
        "kill_cdc_service",
        (
            "cdc-service",
            "debezium",
            "cdc service is down",
            "cdc scaled to 0",
        ),
    ),
    (
        "bad_revision",
        (
            "bad revision",
            "rollout undo",
            "imagepullbackoff",
            "errimagepull",
            "bad deployment",
        ),
    ),
]

_KNOWN_CULPRITS: tuple[str, ...] = (
    "order-history-service",
    "api-gateway-service",
    "customer-service",
    "order-service",
    "cdc-service",
    "traffic-generator",
    "mongodb",
    "postgres",
    "kafka",
    "zookeeper",
)

_EVIDENCE_HEADINGS = (
    "evidence",
    "findings",
    "observations",
    "key signals",
    "metrics",
    "logs",
    "traces",
    "kubernetes",
    "investigation",
)

_REMEDIATION_HEADINGS = (
    "remediation",
    "recommended fix",
    "recommendation",
    "recommendations",
    "resolution",
    "next steps",
    "mitigation",
    "fix",
)


def _try_parse_json_diagnosis(text: str) -> Diagnosis | None:
    stripped = text.strip()
    candidates = [stripped]
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    candidates.extend(fenced)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", stripped):
        try:
            payload, _ = decoder.raw_decode(stripped[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            candidates.append(payload)

    for candidate in candidates:
        if isinstance(candidate, dict):
            payload = candidate
        else:
            try:
                payload = json.loads(candidate)
            except json.JSONDecodeError:
                continue
        if isinstance(payload, dict) and {"category", "culprit", "remediation"} <= set(payload):
            try:
                return Diagnosis.model_validate(payload)
            except ValidationError:
                continue
    return None


def _extract_category(lowered: str) -> str:
    has_pool_signal = any(
        keyword in lowered
        for keyword in (
            "hikari",
            "connection pool",
            "pool exhaustion",
            "pool exhausted",
            "maximum-pool-size",
        )
    )
    has_cpu_signal = any(
        keyword in lowered
        for keyword in ("cpu throttling", "cfs_throttled", "cpu limit", "cpu exhaustion", "throttled")
    )
    if has_pool_signal and has_cpu_signal:
        return "combined_pool_cpu_config"

    for category, keywords in _CATEGORY_RULES:
        if any(kw in lowered for kw in keywords):
            return category
    return "unknown"


def _extract_culprit(text: str) -> str:
    # 1. Check explicit culprit / root cause lines first.
    for line in text.splitlines():
        low = line.lower()
        if any(marker in low for marker in ("culprit", "root cause", "primary cause", "caused by")):
            for service in _KNOWN_CULPRITS:
                if service in low:
                    return service

    # 2. Score known services by total mentions, preferring those in problem sentences.
    best_service = "unknown"
    best_score = 0
    for service in _KNOWN_CULPRITS:
        count = len(re.findall(rf"\b{re.escape(service)}\b", text.lower()))
        if count > best_score:
            best_score = count
            best_service = service
    return best_service


def _split_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {"_preamble": []}
    current = "_preamble"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        heading_match = re.match(r"^(?:#{1,6}\s*|\*\*)(.+?)(?:\*\*)?:?\s*$", line)
        if heading_match and len(heading_match.group(1)) <= 60:
            heading = heading_match.group(1).strip().lower().rstrip(":")
            current = heading
            sections.setdefault(current, [])
            continue
        if line:
            sections.setdefault(current, []).append(line)
    return sections


def _clean_bullet(line: str) -> str:
    cleaned = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line).strip()
    return re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)


def _extract_evidence(text: str, sections: dict[str, list[str]]) -> list[str]:
    items: list[str] = []
    for heading, lines in sections.items():
        if any(key in heading for key in _EVIDENCE_HEADINGS):
            for line in lines:
                cleaned = _clean_bullet(line)
                if len(cleaned) >= 12 and cleaned not in items:
                    items.append(cleaned)

    if not items:
        signal_re = re.compile(
            r"(\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds|%|mb|gb|mi|gi)|networkchaos|pod|kubectl|promql|prometheus|loki|lag|timeout|error|latency|delay)",
            re.IGNORECASE,
        )
        for line in text.splitlines():
            cleaned = _clean_bullet(line.strip())
            if len(cleaned) >= 15 and signal_re.search(cleaned) and cleaned not in items:
                items.append(cleaned)

    return items[:10] if items else ["No structured evidence items extracted from free-text report."]


def _extract_remediation(text: str, sections: dict[str, list[str]]) -> str:
    collected: list[str] = []
    for heading, lines in sections.items():
        if any(key in heading for key in _REMEDIATION_HEADINGS):
            collected.extend(_clean_bullet(line) for line in lines if len(line.strip()) >= 8)
    if collected:
        return " ".join(collected[:6])[:1200]

    action_re = re.compile(
        r"\b(delete|remove|increase|scale|rollback|restart|patch|set|restore|disable|adjust)\b",
        re.IGNORECASE,
    )
    action_lines = [
        _clean_bullet(line.strip())
        for line in text.splitlines()
        if len(line.strip()) >= 15 and action_re.search(line)
    ]
    if action_lines:
        return " ".join(action_lines[:4])[:1200]
    return "Investigate and restore the service baseline."


def _extract_confidence(text: str) -> float | None:
    match = re.search(r"confidence\s*[:=]\s*(\d+(?:\.\d+)?)\s*(%?)", text, re.IGNORECASE)
    if not match:
        return None
    val = float(match.group(1))
    if match.group(2) == "%" or val > 1.0:
        val = val / 100.0
    return max(0.0, min(1.0, val))


def map_report_to_diagnosis(report_text: str) -> Diagnosis:
    """Map a free-text (or embedded JSON) SRE report into the strict Diagnosis schema."""
    text = (report_text or "").strip()
    if not text:
        raise ValueError("Cannot map empty agent report to Diagnosis")

    parsed = _try_parse_json_diagnosis(text)
    if parsed is not None:
        return parsed

    lowered = text.lower()
    sections = _split_sections(text)
    return Diagnosis(
        category=_extract_category(lowered),
        culprit=_extract_culprit(text),
        evidence=_extract_evidence(text, sections),
        remediation=_extract_remediation(text, sections),
        confidence=_extract_confidence(text),
    )
