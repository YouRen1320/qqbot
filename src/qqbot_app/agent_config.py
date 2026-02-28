"""Bounds for the knowledge workflow, separate from casual-chat configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from .config import _env_bool, _env_int, _env_int_set


@dataclass(frozen=True)
class AgentSettings:
    enabled: bool = False
    allowed_groups: frozenset[int] = frozenset()
    timeout_seconds: int = 45
    max_concurrency: int = 2
    max_evidence: int = 5
    max_output_tokens: int = 700
    checkpoint_path: str = "./data/knowledge-checkpoints.db"
    checkpoint_keep_hours: int = 24
    persist_checkpoints: bool = False
    embedding_base_url: str = ""
    embedding_api_key: str = field(default="", repr=False)
    embedding_model: str = ""

    def errors(self) -> list[str]:
        errors = []
        for name, value, low, high in (
            ("KNOWLEDGE_AGENT_TIMEOUT_SECONDS", self.timeout_seconds, 10, 90),
            ("KNOWLEDGE_AGENT_MAX_CONCURRENCY", self.max_concurrency, 1, 4),
            ("KNOWLEDGE_AGENT_MAX_EVIDENCE", self.max_evidence, 1, 8),
            ("KNOWLEDGE_AGENT_MAX_OUTPUT_TOKENS", self.max_output_tokens, 100, 1500),
            ("KNOWLEDGE_AGENT_CHECKPOINT_KEEP_HOURS", self.checkpoint_keep_hours, 1, 168),
        ):
            if not low <= value <= high:
                errors.append(f"{name} must be between {low} and {high}")
        embedding = (self.embedding_base_url, self.embedding_api_key, self.embedding_model)
        if any(embedding) and not all(embedding):
            errors.append("RAG_EMBEDDING_BASE_URL, RAG_EMBEDDING_API_KEY and RAG_EMBEDDING_MODEL are all-or-none")
        if self.embedding_base_url:
            try:
                parsed = urlparse(self.embedding_base_url)
                valid = (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                         and not any((parsed.username, parsed.password, parsed.query, parsed.fragment)))
            except ValueError:
                valid = False
            if not valid:
                errors.append("RAG_EMBEDDING_BASE_URL must be an absolute http(s) URL without credentials")
        if self.enabled and self.persist_checkpoints and not self.checkpoint_path.strip():
            errors.append("KNOWLEDGE_AGENT_CHECKPOINT_PATH must not be empty")
        if self.enabled and self.persist_checkpoints and self.checkpoint_path.strip():
            if Path(self.checkpoint_path).resolve() == Path(os.getenv("QQBOT_DB_PATH", "./data/qqbot.db")).resolve():
                errors.append("KNOWLEDGE_AGENT_CHECKPOINT_PATH must be separate from QQBOT_DB_PATH")
        enabled_groups = _env_int_set("ENABLED_GROUPS")
        if self.allowed_groups - enabled_groups:
            errors.append("KNOWLEDGE_AGENT_GROUPS must be a subset of ENABLED_GROUPS")
        return errors


@lru_cache(maxsize=1)
def get_agent_settings() -> AgentSettings:
    data_dir = Path(os.getenv("QQBOT_DB_PATH", "./data/qqbot.db")).parent
    return AgentSettings(
        enabled=_env_bool("FEATURE_KNOWLEDGE_AGENT", False),
        allowed_groups=_env_int_set("KNOWLEDGE_AGENT_GROUPS"),
        timeout_seconds=_env_int("KNOWLEDGE_AGENT_TIMEOUT_SECONDS", 45),
        max_concurrency=_env_int("KNOWLEDGE_AGENT_MAX_CONCURRENCY", 2),
        max_evidence=_env_int("KNOWLEDGE_AGENT_MAX_EVIDENCE", 5),
        max_output_tokens=_env_int("KNOWLEDGE_AGENT_MAX_OUTPUT_TOKENS", 700),
        checkpoint_path=os.getenv("KNOWLEDGE_AGENT_CHECKPOINT_PATH", str(data_dir / "knowledge-checkpoints.db")),
        checkpoint_keep_hours=_env_int("KNOWLEDGE_AGENT_CHECKPOINT_KEEP_HOURS", 24),
        # Internal graph state contains query/evidence; honor the chat-text storage choice.
        persist_checkpoints=_env_bool("FEATURE_PERSISTENT_HISTORY", False),
        embedding_base_url=os.getenv("RAG_EMBEDDING_BASE_URL", "").strip().rstrip("/"),
        embedding_api_key=os.getenv("RAG_EMBEDDING_API_KEY", "").strip(),
        embedding_model=os.getenv("RAG_EMBEDDING_MODEL", "").strip(),
    )
