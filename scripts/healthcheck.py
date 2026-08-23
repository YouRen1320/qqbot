#!/usr/bin/env python3
"""Deep Docker healthcheck for process, storage, SQLite, QQ, and job scope.

Exit 0 = healthy, exit 1 = unhealthy.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

PORT = int(os.getenv("PORT", "8080"))
DB_PATH = Path(os.getenv("QQBOT_DB_PATH", "./data/qqbot.db"))
STATE_PATH = Path(
    os.getenv("QQBOT_HEALTH_STATE_PATH", str(DB_PATH.parent / "runtime_health.json"))
)
MIN_FREE_BYTES = int(os.getenv("HEALTHCHECK_MIN_FREE_BYTES", str(1024**3)))
STATE_STALE_SECONDS = int(os.getenv("HEALTHCHECK_STATE_STALE_SEC", "90"))
OUTBOUND_SENDING_STALE_SECONDS = int(os.getenv("HEALTHCHECK_OUTBOUND_SENDING_STALE_SEC", "600"))


def check_port() -> str | None:
    try:
        s = socket.create_connection(("127.0.0.1", PORT), 2)
        s.close()
        return None
    except OSError:
        return f"port {PORT} not responding"


def check_disk() -> str | None:
    try:
        free_bytes = os.statvfs(DB_PATH.parent).f_bavail * os.statvfs(DB_PATH.parent).f_frsize
    except OSError as exc:
        return f"disk check failed: {type(exc).__name__}"
    if free_bytes < MIN_FREE_BYTES:
        return f"disk free {free_bytes} below required {MIN_FREE_BYTES} bytes"
    return None


def _cleanup_probe(path: Path) -> None:
    for candidate in (path, Path(f"{path}-journal"), Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def check_db() -> str | None:
    if not DB_PATH.exists():
        return f"database missing: {DB_PATH}"
    try:
        connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        try:
            result = connection.execute("PRAGMA quick_check(1)").fetchone()
        finally:
            connection.close()
        if not result or result[0] != "ok":
            return "database quick_check failed"
    except sqlite3.Error as exc:
        return f"database read failed: {type(exc).__name__}"

    probe_path = DB_PATH.parent / f".qqbot-health-{os.getpid()}.sqlite3"
    try:
        probe = sqlite3.connect(probe_path, timeout=2)
        try:
            probe.execute("CREATE TABLE write_probe(value INTEGER NOT NULL)")
            probe.execute("INSERT INTO write_probe(value) VALUES (1)")
            probe.commit()
        finally:
            probe.close()
    except (OSError, sqlite3.Error) as exc:
        return f"database directory write failed: {type(exc).__name__}"
    finally:
        _cleanup_probe(probe_path)
    return None


def _enabled_groups() -> set[int]:
    groups: set[int] = set()
    for value in os.getenv("ENABLED_GROUPS", "").split(","):
        stripped = value.strip()
        if stripped:
            groups.add(int(stripped))
    return groups


def check_runtime_state() -> str | None:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return f"runtime state unavailable: {type(exc).__name__}"
    age = time.time() - float(state.get("updated_at", 0))
    if age > STATE_STALE_SECONDS:
        return f"runtime state stale: {age:.0f}s"
    if state.get("db_ready") is not True:
        return "runtime database not ready"
    if state.get("onebot_connected") is not True:
        return "OneBot disconnected"
    if state.get("qq_api_ok") is not True:
        return f"QQ API unhealthy: {state.get('last_error_type') or 'unknown'}"
    if int(state.get("schema_version", 1)) >= 2:
        probe_age = time.time() - float(state.get("last_success_at", 0))
        if probe_age > STATE_STALE_SECONDS:
            return f"QQ successful probe stale: {probe_age:.0f}s"
    enabled = _enabled_groups()
    effective = {int(group_id) for group_id in state.get("effective_groups", [])}
    if not enabled or not enabled & effective:
        return "no configured group is effective"
    return None


def check_old_group_jobs() -> str | None:
    enabled = _enabled_groups()
    if not enabled:
        return "ENABLED_GROUPS is empty"
    try:
        connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        try:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='community_jobs'"
            ).fetchone()
            if table is None:
                return None
            placeholders = ",".join("?" for _ in enabled)
            count = connection.execute(
                f"SELECT COUNT(*) FROM community_jobs "
                f"WHERE status IN ('pending','running') AND group_id NOT IN ({placeholders})",
                tuple(sorted(enabled)),
            ).fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return f"job scope check failed: {type(exc).__name__}"
    if int(count) > 0:
        return f"{count} active jobs target disabled groups"
    return None


def check_outbound_ledger() -> str | None:
    try:
        connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        try:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbound_deliveries'"
            ).fetchone()
            if table is None:
                return "outbound delivery ledger missing"
            count = connection.execute(
                "SELECT COUNT(*) FROM outbound_deliveries "
                "WHERE status = 'sending' AND updated_at < ?",
                (time.time() - OUTBOUND_SENDING_STALE_SECONDS,),
            ).fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return f"outbound ledger check failed: {type(exc).__name__}"
    if int(count) > 0:
        return f"{count} outbound deliveries stuck in sending"
    return None


def check_ai_request_ledger() -> str | None:
    """Require the privacy-safe AI performance ledger after startup migrations."""
    try:
        connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
        try:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_requests'"
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return f"AI request ledger check failed: {type(exc).__name__}"
    return None if table is not None else "AI request ledger missing"


def main() -> int:
    errors = [
        error
        for error in (
            check_port(),
            check_disk(),
            check_db(),
            check_runtime_state(),
            check_old_group_jobs(),
            check_outbound_ledger(),
            check_ai_request_ledger(),
        )
        if error
    ]
    if errors:
        print("unhealthy: " + "; ".join(errors), file=sys.stderr)
        return 1
    print("healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
