"""Append-only JSONL audit log for remediation proposals, decisions, and outcomes."""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from pathlib import Path
from typing import Any

from benchmark.remediation.models import AuditEvent


class AuditLogger:
    """Thread- and process-safe append-only JSONL audit logger."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def append(
        self,
        *,
        event_type: str,
        proposal_id: str,
        action: str,
        target: str,
        namespace: str,
        actor: str,
        status: str,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditEvent:
        """Append one JSON line to the audit log without ever modifying prior lines."""
        event = AuditEvent(
            event_id=f"evt-{uuid.uuid4().hex[:12]}",
            event_type=event_type,
            proposal_id=proposal_id,
            action=action,
            target=target,
            namespace=namespace,
            actor=actor,
            status=status,
            reason=reason,
            details=details or {},
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = event.model_dump_json() + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return event

    def read_events(
        self,
        *,
        proposal_id: str | None = None,
        event_type: str | None = None,
        limit: int | None = None,
    ) -> list[AuditEvent]:
        """Read audit events in chronological order with optional filters."""
        if not self.path.exists():
            return []
        events: list[AuditEvent] = []
        with self.path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            try:
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    event = AuditEvent.model_validate(json.loads(stripped))
                    if proposal_id is not None and event.proposal_id != proposal_id:
                        continue
                    if event_type is not None and event.event_type != event_type:
                        continue
                    events.append(event)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        if limit is not None and limit > 0:
            return events[-limit:]
        return events
