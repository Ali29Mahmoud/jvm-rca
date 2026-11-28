"""Persistent file-backed store for remediation proposals."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from benchmark.remediation.models import ProposalStatus, RemediationProposal


class ProposalStore:
    """Multi-process-safe JSON file store for remediation proposals."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _load_unlocked(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Proposal store {self.path} must hold a JSON object")
        return data

    def _save_unlocked(self, records: dict[str, dict]) -> None:
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(records, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.path)

    def save(self, proposal: RemediationProposal) -> RemediationProposal:
        with self._locked():
            records = self._load_unlocked()
            records[proposal.proposal_id] = json.loads(proposal.model_dump_json())
            self._save_unlocked(records)
        return proposal

    def get(self, proposal_id: str) -> RemediationProposal | None:
        with self._locked():
            records = self._load_unlocked()
            raw = records.get(proposal_id)
            return RemediationProposal.model_validate(raw) if raw is not None else None

    def list(self, *, status: ProposalStatus | None = None) -> list[RemediationProposal]:
        with self._locked():
            records = self._load_unlocked()
            proposals = [RemediationProposal.model_validate(item) for item in records.values()]
        if status is not None:
            proposals = [p for p in proposals if p.status == status]
        proposals.sort(key=lambda item: item.created_at)
        return proposals
