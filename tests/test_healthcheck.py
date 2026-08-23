"""Deep healthcheck rejects the production failure modes it is meant to detect."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.py"
    spec = importlib.util.spec_from_file_location("healthcheck_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE community_jobs ("
        "id INTEGER PRIMARY KEY, group_id INTEGER, job_type TEXT, status TEXT)"
    )
    connection.execute(
        "CREATE TABLE outbound_deliveries ("
        "id INTEGER PRIMARY KEY, status TEXT, updated_at REAL)"
    )
    connection.execute("CREATE TABLE ai_requests (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()


def _state(path: Path, **updates) -> None:
    payload = {
        "updated_at": time.time(),
        "db_ready": True,
        "onebot_connected": True,
        "qq_api_ok": True,
        "effective_groups": [10001],
        "last_error_type": "",
    }
    payload.update(updates)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_storage_runtime_and_job_checks_pass(tmp_path, monkeypatch):
    module = _load_module()
    db_path = tmp_path / "qqbot.db"
    state_path = tmp_path / "runtime_health.json"
    _database(db_path)
    _state(state_path)
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    monkeypatch.setattr(module, "DB_PATH", db_path)
    monkeypatch.setattr(module, "STATE_PATH", state_path)
    monkeypatch.setattr(module, "MIN_FREE_BYTES", 0)
    assert module.check_disk() is None
    assert module.check_db() is None
    assert module.check_runtime_state() is None
    assert module.check_old_group_jobs() is None
    assert module.check_outbound_ledger() is None
    assert module.check_ai_request_ledger() is None


def test_expired_qq_session_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    state_path = tmp_path / "runtime_health.json"
    _state(state_path, qq_api_ok=False, last_error_type="ActionFailed")
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    monkeypatch.setattr(module, "STATE_PATH", state_path)
    error = module.check_runtime_state()
    assert error and "QQ API unhealthy" in error


def test_one_missing_group_is_not_a_core_health_failure(tmp_path, monkeypatch):
    module = _load_module()
    state_path = tmp_path / "runtime_health.json"
    _state(state_path, schema_version=2, last_success_at=time.time(), missing_groups=[20002])
    monkeypatch.setenv("ENABLED_GROUPS", "10001,20002")
    monkeypatch.setattr(module, "STATE_PATH", state_path)
    assert module.check_runtime_state() is None


def test_no_effective_configured_group_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    state_path = tmp_path / "runtime_health.json"
    _state(state_path, effective_groups=[30003])
    monkeypatch.setenv("ENABLED_GROUPS", "10001,20002")
    monkeypatch.setattr(module, "STATE_PATH", state_path)
    assert module.check_runtime_state() == "no configured group is effective"


def test_fresh_state_with_stale_successful_probe_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    state_path = tmp_path / "runtime_health.json"
    _state(state_path, schema_version=2, last_success_at=time.time() - 500)
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    monkeypatch.setattr(module, "STATE_PATH", state_path)
    assert "QQ successful probe stale" in module.check_runtime_state()


def test_active_old_group_job_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    db_path = tmp_path / "qqbot.db"
    _database(db_path)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "INSERT INTO community_jobs(id, group_id, job_type, status) VALUES (1, 20002, 'report', 'pending')"
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    monkeypatch.setattr(module, "DB_PATH", db_path)
    assert module.check_old_group_jobs() == "1 active jobs target disabled groups"


def test_disk_threshold_uses_database_filesystem(tmp_path, monkeypatch):
    module = _load_module()
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "qqbot.db")
    monkeypatch.setattr(module, "MIN_FREE_BYTES", 2**63)
    error = module.check_disk()
    assert error and "below required" in error


def test_stale_outbound_send_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    db_path = tmp_path / "qqbot.db"
    _database(db_path)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "INSERT INTO outbound_deliveries(id, status, updated_at) VALUES (1, 'sending', ?)",
        (time.time() - 1000,),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(module, "DB_PATH", db_path)
    monkeypatch.setattr(module, "OUTBOUND_SENDING_STALE_SECONDS", 600)
    assert module.check_outbound_ledger() == "1 outbound deliveries stuck in sending"


def test_missing_ai_request_ledger_is_unhealthy(tmp_path, monkeypatch):
    module = _load_module()
    db_path = tmp_path / "qqbot.db"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE outbound_deliveries (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()
    monkeypatch.setattr(module, "DB_PATH", db_path)
    assert module.check_ai_request_ledger() == "AI request ledger missing"
