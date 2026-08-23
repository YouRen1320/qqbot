"""Runtime probes distinguish a connected socket from a working QQ session."""

from __future__ import annotations

import copy
import json
import time

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed

from qqbot_app.plugin import runtime_health


@pytest.fixture(autouse=True)
def isolated_runtime_state(monkeypatch):
    monkeypatch.setattr(runtime_health, "_state", copy.deepcopy(runtime_health._state))


class WorkingBot:
    self_id = "100000002"

    async def get_login_info(self):
        return {"user_id": 100000002, "nickname": "bot"}

    async def get_group_list(self):
        return [{"group_id": 10001}]

    async def get_group_member_info(self, **kwargs):
        return {"group_id": kwargs["group_id"], "user_id": kwargs["user_id"], "role": "member"}


class BrokenBot(WorkingBot):
    async def get_group_member_info(self, **kwargs):
        raise TimeoutError


async def test_probe_records_live_qq_and_groups(tmp_path, monkeypatch):
    state_path = tmp_path / "runtime_health.json"
    monkeypatch.setattr(runtime_health, "_STATE_PATH", state_path)
    monkeypatch.setattr(runtime_health, "_ENABLED_GROUPS", frozenset((10001,)))
    await runtime_health._probe_once(WorkingBot())
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["qq_api_ok"] is True
    assert state["effective_groups"] == [10001]
    assert state["last_error_type"] == ""


async def test_probe_marks_expired_qq_api_unhealthy(tmp_path, monkeypatch):
    state_path = tmp_path / "runtime_health.json"
    monkeypatch.setattr(runtime_health, "_STATE_PATH", state_path)
    monkeypatch.setattr(runtime_health, "_ENABLED_GROUPS", frozenset((10001,)))
    await runtime_health._probe_once(BrokenBot())
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["onebot_connected"] is True
    assert state["qq_api_ok"] is False
    assert state["last_error_type"] == "TimeoutError"


async def test_missing_group_warns_without_failing_live_session(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_health, "_STATE_PATH", tmp_path / "health.json")
    monkeypatch.setattr(runtime_health, "_ENABLED_GROUPS", frozenset((10001, 20002)))
    await runtime_health._probe_once(WorkingBot())

    state = runtime_health.snapshot()
    assert state["schema_version"] == 2
    assert state["qq_api_ok"] is True
    assert state["missing_groups"] == [20002]
    assert state["group_warnings"]["20002"] == "group_missing"
    assert runtime_health.group_send_block_reason(20002) == "group_missing"
    assert runtime_health.group_send_block_reason(10001) == ""


async def test_single_member_api_failure_is_only_group_warning(tmp_path, monkeypatch):
    class PartlyBrokenBot(WorkingBot):
        async def get_group_list(self):
            return [{"group_id": 10001}, {"group_id": 20002}]

        async def get_group_member_info(self, **kwargs):
            assert kwargs["no_cache"] is True
            if kwargs["group_id"] == 10001:
                raise ActionFailed(retcode=1200, message="secret QQ details")
            return await super().get_group_member_info(**kwargs)

    monkeypatch.setattr(runtime_health, "_STATE_PATH", tmp_path / "health.json")
    monkeypatch.setattr(runtime_health, "_ENABLED_GROUPS", frozenset((10001, 20002)))
    await runtime_health._probe_once(PartlyBrokenBot())
    state = runtime_health.snapshot()
    assert state["qq_api_ok"] is True
    assert state["group_send_status"]["10001"]["status"] == "unknown"
    assert state["group_warnings"]["10001"] == "ActionFailed:retcode=1200"
    assert "secret" not in json.dumps(state)
    assert runtime_health.group_send_block_reason(10001) == ""


async def test_muted_bot_is_live_but_group_send_is_blocked(tmp_path, monkeypatch):
    muted_until = int(time.time()) + 30

    class MutedBot(WorkingBot):
        async def get_group_member_info(self, **kwargs):
            return {"shut_up_timestamp": muted_until}

    monkeypatch.setattr(runtime_health, "_STATE_PATH", tmp_path / "health.json")
    monkeypatch.setattr(runtime_health, "_ENABLED_GROUPS", frozenset((10001,)))
    await runtime_health._probe_once(MutedBot())
    assert runtime_health.snapshot()["qq_api_ok"] is True
    assert runtime_health.group_send_block_reason(10001) == "group_muted"
    monkeypatch.setattr(runtime_health.time, "time", lambda: muted_until + 1)
    assert runtime_health.group_send_block_reason(10001) == ""


@pytest.mark.parametrize("restriction", ["missing", "muted"])
@pytest.mark.parametrize("condition", ["pending", "stale", "disconnected"])
def test_unknown_or_stale_snapshot_does_not_disable_groups(monkeypatch, restriction, condition):
    now = time.time()
    runtime_health._state.update(
        onebot_connected=condition != "disconnected",
        group_list_checked_at=now if condition != "pending" else 0,
        missing_groups=[10001] if restriction == "missing" else [],
        group_send_status={"10001": {"status": "muted", "muted_until": now + 3600}},
    )
    if condition == "stale":
        runtime_health._state["group_list_checked_at"] = now - 300
    assert runtime_health.group_send_block_reason(10001) == ""


async def test_global_api_failure_invalidates_old_group_snapshot(tmp_path, monkeypatch):
    class BadLoginBot(WorkingBot):
        async def get_login_info(self):
            raise ActionFailed(retcode=1400, message="account expired")

    monkeypatch.setattr(runtime_health, "_STATE_PATH", tmp_path / "health.json")
    runtime_health._state.update(
        group_list_checked_at=time.time(), onebot_connected=True, missing_groups=[10001],
    )
    await runtime_health._probe_once(BadLoginBot())
    assert runtime_health.snapshot()["qq_api_ok"] is False
    assert runtime_health.group_send_block_reason(10001) == ""


def test_snapshot_does_not_expose_mutable_group_status():
    runtime_health._state["group_send_status"] = {"10001": {"status": "available"}}
    result = runtime_health.snapshot()
    result["group_send_status"]["10001"]["status"] = "muted"
    assert runtime_health.snapshot()["group_send_status"]["10001"]["status"] == "available"


@pytest.mark.parametrize("retcode", ["---1", "https://example.com/secret", "99999 private", True, None])
def test_error_category_rejects_unsafe_retcode_values(retcode):
    assert runtime_health.safe_api_error_type(ActionFailed(retcode=retcode)) == "ActionFailed"
