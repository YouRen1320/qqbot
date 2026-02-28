"""Contracts for grounded tasks; generated answers are never delivery receipts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

TaskKind = Literal["knowledge", "news"]
ResultStatus = Literal[
    "ready", "no_evidence", "invalid_citations", "cancelled", "superseded", "timeout", "busy", "failed"
]


@dataclass(frozen=True, slots=True)
class WorkflowRequest:
    group_id: int
    user_id: int
    source_message_id: int
    thread_id: str
    query: str
    kind: TaskKind = "knowledge"

    def __post_init__(self) -> None:
        if self.group_id <= 0 or self.user_id <= 0:
            raise ValueError("A task must belong to a group and requesting user")
        if not self.thread_id.strip() or len(self.thread_id) > 128:
            raise ValueError("A task requires a bounded conversation thread ID")
        query = self.query.strip()
        if not query or len(query) > 4000:
            raise ValueError("A task query must contain 1–4000 characters")
        if self.kind not in ("knowledge", "news"):
            raise ValueError("Unknown grounded task kind")
        object.__setattr__(self, "query", query)


@dataclass(frozen=True, slots=True)
class Evidence:
    """Retrieved content with group ownership and its operator-controlled source."""

    group_id: int
    text: str
    title: str
    source: str
    url: str = ""
    document_id: str = ""
    chunk_id: str = ""


@dataclass(frozen=True, slots=True)
class Citation:
    marker: str
    title: str
    source: str
    url: str = ""
    document_id: str = ""
    chunk_id: str = ""


@dataclass(frozen=True, slots=True)
class StageEvent:
    """Anonymous phase metadata: no queries, answers, group IDs or user IDs."""

    task_id: str
    stage: str
    status: str
    latency_ms: int
    evidence_count: int = 0


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    task_id: str
    status: ResultStatus
    text: str = ""
    citations: tuple[Citation, ...] = ()
    stages: tuple[StageEvent, ...] = ()
    error_type: str = ""

    @property
    def ready(self) -> bool:
        """Ready means validated model output, never that QQ received it."""
        return self.status == "ready"


@dataclass(frozen=True, slots=True)
class CheckpointView:
    task_id: str
    request: WorkflowRequest
    status: str
    next_steps: tuple[str, ...]
    has_generated_text: bool
    cancelled: bool
    delivered: bool
    delivery_uncertain: bool = False
    delivery_attempted: bool = False
