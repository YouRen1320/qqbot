"""Guarded group switching validates membership and cancels old durable jobs."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "switch_groups.py"
    spec = importlib.util.spec_from_file_location("switch_groups_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_render_groups_replaces_duplicates_and_preserves_other_values():
    module = _load_module()
    content = module.render_groups(
        ["A=1", "ENABLED_GROUPS=1,2", "ENABLED_GROUPS=3", "B=2"],
        (100000001,),
    )
    assert content == "A=1\nENABLED_GROUPS=100000001\nB=2\n"


def test_membership_requires_every_target_group():
    module = _load_module()
    with pytest.raises(module.GroupSwitchError, match="尚未加入"):
        module.validate_membership({"joined_groups": [10001]}, (10001, 20002))


def test_load_health_rejects_expired_qq_session(tmp_path):
    module = _load_module()
    data = tmp_path / "data"
    data.mkdir()
    (data / "runtime_health.json").write_text(
        json.dumps(
            {
                "updated_at": time.time(),
                "onebot_connected": True,
                "qq_api_ok": False,
                "joined_groups": [10001],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(module.GroupSwitchError, match="不健康"):
        module.load_fresh_health(tmp_path)


def test_cancel_old_jobs_is_scoped_and_transactional(tmp_path):
    module = _load_module()
    db_path = tmp_path / "qqbot.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE community_jobs ("
        "id INTEGER PRIMARY KEY, group_id INTEGER, job_type TEXT, status TEXT, "
        "lease_owner TEXT, lease_until REAL, last_error TEXT, updated_at REAL)"
    )
    connection.executemany(
        "INSERT INTO community_jobs VALUES (?, ?, ?, ?, '', NULL, '', 0)",
        [
            (1, 10001, "report.generate", "pending"),
            (2, 20002, "event.reminder", "running"),
            (3, 20002, "report.generate", "done"),
        ],
    )
    connection.commit()
    connection.close()
    cancelled = module.cancel_old_jobs(db_path, (10001,))
    assert cancelled == [(2, 20002, "event.reminder")]
    connection = sqlite3.connect(db_path)
    rows = connection.execute("SELECT id, status, last_error FROM community_jobs ORDER BY id").fetchall()
    connection.close()
    assert rows == [
        (1, "pending", ""),
        (2, "cancelled", "group_removed_from_enabled_groups"),
        (3, "done", ""),
    ]
