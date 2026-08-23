"""Persist deep runtime health for Docker and host-side operational tools.

The health file deliberately contains only non-secret status.  A periodic
OneBot probe catches the important middle state where the Python process and
reverse WebSocket are alive but the QQ client session is no longer usable.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import time
from pathlib import Path
from typing import Any

from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.log import logger

from ..config import get_settings

_SETTINGS = get_settings()
_ENABLED_GROUPS = frozenset(int(group_id) for group_id in _SETTINGS.enabled_groups)
_STATE_PATH = Path(
    os.getenv(
        "QQBOT_HEALTH_STATE_PATH",
        str(Path(_SETTINGS.db_path).parent / "runtime_health.json"),
    )
)
_PROBE_INTERVAL_SECONDS = max(10, int(os.getenv("HEALTHCHECK_QQ_PROBE_INTERVAL_SEC", "30")))
_PROBE_TIMEOUT_SECONDS = max(5, int(os.getenv("HEALTHCHECK_QQ_PROBE_TIMEOUT_SEC", "15")))
_STATE_STALE_SECONDS = max(10, int(os.getenv("HEALTHCHECK_STATE_STALE_SEC", "90")))

_probe_task: asyncio.Task[None] | None = None
_active_bot_id = ""
_state: dict[str, Any] = {
    "schema_version": 2,
    "process_started_at": time.time(),
    "updated_at": 0.0,
    "onebot_connected": False,
    "qq_api_ok": False,
    "db_ready": False,
    "configured_groups": sorted(_ENABLED_GROUPS),
    "joined_groups": [],
    "effective_groups": [],
    "missing_groups": sorted(_ENABLED_GROUPS),
    "group_list_checked_at": 0.0,
    "group_send_status": {},
    "group_warnings": {},
    "last_probe_at": 0.0,
    "last_success_at": 0.0,
    "last_error_type": "not_connected",
}


def _write_state(**updates: Any) -> None:
    """Atomically replace the non-secret state file consumed by health checks."""
    _state.update(updates)
    _state["updated_at"] = time.time()
    temporary = _STATE_PATH.with_suffix(_STATE_PATH.suffix + ".tmp")
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(_state, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        temporary.replace(_STATE_PATH)
    except OSError as exc:
        logger.warning(f"运行健康状态写入失败: {type(exc).__name__}")


def snapshot() -> dict[str, Any]:
    """Return a copy for status commands and tests without exposing mutable state."""
    return copy.deepcopy(_state)


def safe_api_error_type(exc: Exception) -> str:
    """Keep useful numeric OneBot codes without retaining the error payload."""
    kind = type(exc).__name__
    if isinstance(exc, ActionFailed):
        retcode = exc.info.get("retcode")
        # Do not coerce arbitrary provider strings into persisted diagnostic text.
        if isinstance(retcode, int) and not isinstance(retcode, bool):
            return f"{kind}:retcode={retcode}"
        if isinstance(retcode, str) and len(retcode) <= 10 and retcode.isascii() and retcode.removeprefix("-").isdigit():
            return f"{kind}:retcode={int(retcode)}"
    return kind


def group_send_block_reason(group_id: int) -> str:
    """Return a confirmed group restriction from a fresh, connected snapshot.

    A pending or failed global probe is not evidence that every group is gone.
    Unknown member APIs remain eligible; the outbound gateway will audit their
    actual result. Expired mute timestamps also stop blocking naturally.
    """
    now = time.time()
    checked_at = float(_state.get("group_list_checked_at", 0) or 0)
    if not _state.get("onebot_connected") or not 0 <= now - checked_at <= _STATE_STALE_SECONDS:
        return ""
    group = int(group_id)
    if group in _state.get("missing_groups", []):
        return "group_missing"
    status = _state.get("group_send_status", {}).get(str(group), {})
    if status.get("status") == "muted" and float(status.get("muted_until", 0) or 0) > now:
        return "group_muted"
    return ""


def set_database_ready(ready: bool, *, error_type: str = "") -> None:
    updates: dict[str, Any] = {"db_ready": bool(ready)}
    if not ready:
        updates["last_error_type"] = error_type or "database_not_ready"
    _write_state(**updates)


async def _probe_once(bot: Bot) -> None:
    """Verify the session while keeping individual group failures isolated."""
    attempted_at = time.time()
    try:
        login = await asyncio.wait_for(bot.get_login_info(), timeout=_PROBE_TIMEOUT_SECONDS)
        if int(login.get("user_id", 0)) != int(bot.self_id):
            raise RuntimeError("unexpected_login_identity")

        group_list = await asyncio.wait_for(bot.get_group_list(), timeout=_PROBE_TIMEOUT_SECONDS)
        joined = {int(item["group_id"]) for item in group_list}
        effective = joined & _ENABLED_GROUPS
        missing = _ENABLED_GROUPS - joined
        listed_at = time.time()
        semaphore = asyncio.Semaphore(3)

        async def probe_group(group_id: int) -> tuple[int, dict[str, Any]]:
            # Member APIs reach deeper than cached group lists and catch an
            # expired QQ session. Bounded concurrency keeps one bad group from
            # delaying every other group's mute and availability refresh.
            async with semaphore:
                try:
                    member = await asyncio.wait_for(
                        bot.get_group_member_info(
                            group_id=group_id, user_id=int(bot.self_id), no_cache=True,
                        ),
                        timeout=_PROBE_TIMEOUT_SECONDS,
                    )
                    muted_until = max(0, int(member.get("shut_up_timestamp", 0) or 0))
                    return group_id, {
                        "status": "muted" if muted_until > time.time() else "available",
                        "muted_until": muted_until,
                        "checked_at": time.time(),
                        "error_type": "",
                    }
                except Exception as exc:
                    return group_id, {
                        "status": "unknown",
                        "checked_at": time.time(),
                        "error_type": safe_api_error_type(exc),
                    }

        results = await asyncio.gather(*(probe_group(group) for group in sorted(effective)))
        statuses = {str(group): status for group, status in results}
        statuses.update({str(group): {"status": "missing", "checked_at": listed_at} for group in missing})
        warnings = {
            group: ("group_muted" if status["status"] == "muted" else status.get("error_type", "group_missing"))
            for group, status in statuses.items()
            if status["status"] != "available"
        }
        live_member_groups = [group for group, status in results if status["status"] in ("available", "muted")]
        api_ok = bool(live_member_groups)
        error_type = ""
        if not api_ok:
            error_type = results[0][1]["error_type"] if results else "configured_groups_unavailable"

        _write_state(
            onebot_connected=True,
            qq_api_ok=api_ok,
            bot_id=int(bot.self_id),
            configured_groups=sorted(_ENABLED_GROUPS),
            joined_groups=sorted(joined),
            effective_groups=sorted(effective),
            missing_groups=sorted(missing),
            group_list_checked_at=listed_at,
            group_send_status=statuses,
            group_warnings=warnings,
            last_probe_at=attempted_at,
            last_success_at=time.time() if api_ok else _state["last_success_at"],
            last_error_type=error_type,
        )
    except Exception as exc:
        _write_state(
            onebot_connected=True,
            qq_api_ok=False,
            group_list_checked_at=0.0,
            group_send_status={},
            last_probe_at=attempted_at,
            last_error_type=safe_api_error_type(exc),
        )
        logger.warning(f"QQ 深度健康探测失败: {safe_api_error_type(exc)}")


async def _probe_loop(bot: Bot) -> None:
    while True:
        await _probe_once(bot)
        await asyncio.sleep(_PROBE_INTERVAL_SECONDS)


async def connect(bot: Bot) -> None:
    """Start a fresh probe loop for every reverse-WebSocket reconnection."""
    global _active_bot_id, _probe_task
    await stop(mark_disconnected=False)
    _active_bot_id = str(bot.self_id)
    _write_state(
        onebot_connected=True,
        qq_api_ok=False,
        group_list_checked_at=0.0,
        group_send_status={},
        bot_id=int(bot.self_id),
        last_error_type="probe_pending",
    )
    _probe_task = asyncio.create_task(_probe_loop(bot), name="qq-runtime-health-probe")


async def disconnect(bot: Bot) -> None:
    if _active_bot_id and str(bot.self_id) != _active_bot_id:
        return
    await stop(mark_disconnected=True)


async def stop(*, mark_disconnected: bool) -> None:
    global _active_bot_id, _probe_task
    task = _probe_task
    _probe_task = None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _active_bot_id = ""
    if mark_disconnected:
        _write_state(
            onebot_connected=False,
            qq_api_ok=False,
            last_error_type="onebot_disconnected",
        )


async def shutdown() -> None:
    await stop(mark_disconnected=True)
