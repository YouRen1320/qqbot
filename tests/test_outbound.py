from __future__ import annotations

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed, ApiNotAvailable
from nonebot.exception import FinishedException
from nonebot.matcher import current_bot, current_event, current_matcher

from qqbot_app.plugin import db, outbound


@pytest.fixture(autouse=True)
def unknown_group_health(monkeypatch):
    """Focused tests opt into restrictions; unrelated cases have no probe yet."""
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "")


class FakeBot:
    def __init__(self, *, error: Exception | None = None):
        self.error = error
        self.group_calls: list[dict] = []
        self.private_calls: list[dict] = []

    async def send_group_msg(self, **kwargs):
        self.group_calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"message_id": 321}

    async def send_private_msg(self, **kwargs):
        self.private_calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"message_id": 654}

    async def send(self, event, message):
        if getattr(event, "group_id", 0):
            return await self.send_group_msg(group_id=event.group_id, message=message)
        return await self.send_private_msg(user_id=event.user_id, message=message)


@pytest.fixture
async def ledger_db(tmp_path, monkeypatch):
    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "outbound.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    yield
    await db.close()


@pytest.mark.asyncio
async def test_durable_key_suppresses_duplicate_transport(ledger_db, monkeypatch):
    monkeypatch.setattr(outbound, "is_group_enabled", lambda group_id: group_id == 100)
    bot = FakeBot()

    first = await outbound.send_group(
        bot, 100, "hello", source="test", delivery_key="report:100:1"
    )
    second = await outbound.send_group(
        bot, 100, "hello", source="test", delivery_key="report:100:1"
    )

    assert first == {"message_id": 321}
    assert second["message_id"] == 321
    assert second["_delivery_suppressed"] is True
    assert len(bot.group_calls) == 1
    row = await db.fetch_one(
        "SELECT status, attempt_count, message_id FROM outbound_deliveries WHERE delivery_key = ?",
        ("report:100:1",),
    )
    assert tuple(row) == ("sent", 1, 321)


@pytest.mark.asyncio
async def test_ambiguous_failure_is_not_automatically_retried(ledger_db, monkeypatch):
    monkeypatch.setattr(outbound, "is_group_enabled", lambda _group_id: True)
    bot = FakeBot(error=TimeoutError("adapter timed out"))

    with pytest.raises(outbound.DeliveryUncertain):
        await outbound.send_group(
            bot, 100, "hello", source="test", delivery_key="daily:100:2026-08-26"
        )
    with pytest.raises(outbound.DeliveryUncertain):
        await outbound.send_group(
            bot, 100, "hello", source="test", delivery_key="daily:100:2026-08-26"
        )

    assert len(bot.group_calls) == 1
    row = await db.fetch_one(
        "SELECT status, error_type FROM outbound_deliveries WHERE delivery_key = ?",
        ("daily:100:2026-08-26",),
    )
    assert tuple(row) == ("uncertain", "TimeoutError")


@pytest.mark.asyncio
async def test_disabled_group_is_recorded_and_never_called(ledger_db, monkeypatch):
    monkeypatch.setattr(outbound, "is_group_enabled", lambda _group_id: False)
    bot = FakeBot()

    with pytest.raises(outbound.DeliveryBlocked):
        await outbound.send_group(
            bot, 999, "hello", source="test", delivery_key="welcome:999:1"
        )

    assert bot.group_calls == []
    row = await db.fetch_one(
        "SELECT status, error_type FROM outbound_deliveries WHERE delivery_key = ?",
        ("welcome:999:1",),
    )
    assert tuple(row) == ("blocked", "group_not_enabled")


@pytest.mark.parametrize("reason", ["group_missing", "group_muted"])
async def test_confirmed_group_restriction_is_recorded_before_transport_claim(
    ledger_db, monkeypatch, reason,
):
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: reason)

    async def unexpected_claim(**_kwargs):
        raise AssertionError("known restriction must be rejected before claim")

    monkeypatch.setattr(outbound, "_claim", unexpected_claim)
    bot = FakeBot()
    with pytest.raises(outbound.DeliveryBlocked):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="blocked:100:1")
    assert bot.group_calls == []
    row = await db.fetch_one(
        "SELECT status, error_type, attempt_count FROM outbound_deliveries WHERE delivery_key = ?", ("blocked:100:1",),
    )
    assert tuple(row) == ("blocked", reason, 0)


async def test_action_failed_retcode_is_safe_and_not_retried(ledger_db, monkeypatch):
    bot = FakeBot(error=ActionFailed(retcode=1200, message="secret account URL https://secret.example"))
    with pytest.raises(outbound.DeliveryUncertain):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="uncertain:100:1")
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_muted")
    with pytest.raises(outbound.DeliveryUncertain):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="uncertain:100:1")
    row = await db.fetch_one(
        "SELECT status, error_type FROM outbound_deliveries WHERE delivery_key = ?", ("uncertain:100:1",),
    )
    assert tuple(row) == ("uncertain", "ActionFailed:retcode=1200")
    assert len(bot.group_calls) == 1


async def test_new_restriction_does_not_overwrite_sent_result(ledger_db, monkeypatch):
    bot = FakeBot()
    await outbound.send_group(bot, 100, "hello", source="test", delivery_key="sent:100:1")
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_missing")
    result = await outbound.send_group(bot, 100, "hello", source="test", delivery_key="sent:100:1")
    assert result["_delivery_suppressed"] is True
    row = await db.fetch_one(
        "SELECT status, error_type FROM outbound_deliveries WHERE delivery_key = ?", ("sent:100:1",),
    )
    assert tuple(row) == ("sent", "")
    assert len(bot.group_calls) == 1


async def test_previously_blocked_key_is_not_replayed_after_recovery(ledger_db, monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_muted")
    with pytest.raises(outbound.DeliveryBlocked):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="blocked:100:1")
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "")
    with pytest.raises(outbound.DeliveryBlocked):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="blocked:100:1")
    assert bot.group_calls == []


async def test_blocked_key_cannot_be_reused_for_another_payload(ledger_db, monkeypatch):
    bot = FakeBot()
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_muted")
    with pytest.raises(outbound.DeliveryBlocked):
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="blocked:100:1")
    with pytest.raises(ValueError, match="different outbound payload"):
        await outbound.send_group(bot, 100, "different", source="test", delivery_key="blocked:100:1")
    assert bot.group_calls == []


@pytest.mark.asyncio
async def test_private_messages_are_audited_without_storing_content(ledger_db):
    bot = FakeBot()
    await outbound.send_private(bot, 42, "private secret", source="test.private")

    row = await db.fetch_one(
        "SELECT channel, target_id, source, status, payload_sha256 FROM outbound_deliveries"
    )
    assert tuple(row[:4]) == ("private", 42, "test.private", "sent")
    assert row[4] != "private secret"
    assert len(row[4]) == 64


@pytest.mark.asyncio
async def test_definitive_failure_can_fall_back_once_under_same_logical_key(
    ledger_db, monkeypatch
):
    monkeypatch.setattr(outbound, "is_group_enabled", lambda _group_id: True)
    bot = FakeBot(error=ApiNotAvailable())
    with pytest.raises(ApiNotAvailable):
        await outbound.send_group(
            bot,
            100,
            "memo transport",
            source="test",
            delivery_key="logical:1",
            payload_identity="logical content",
        )

    bot.error = None
    await outbound.send_group(
        bot,
        100,
        "text fallback",
        source="test",
        delivery_key="logical:1",
        payload_identity="logical content",
    )
    duplicate = await outbound.send_group(
        bot,
        100,
        "text fallback",
        source="test",
        delivery_key="logical:1",
        payload_identity="logical content",
    )

    assert len(bot.group_calls) == 2
    assert duplicate["_delivery_suppressed"] is True


@pytest.mark.asyncio
async def test_restart_turns_inflight_claim_into_uncertain(tmp_path, monkeypatch):
    await db.close()
    path = tmp_path / "restart.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    async with db.transaction() as connection:
        await connection.execute(
            """
            INSERT INTO outbound_deliveries(
                delivery_key, channel, target_id, source, payload_sha256,
                status, created_at, updated_at
            ) VALUES ('inflight', 'group', 100, 'test', 'digest', 'sending', 1, 1)
            """
        )
    await db.close()

    await db.init()
    row = await db.fetch_one(
        "SELECT status, error_type FROM outbound_deliveries WHERE delivery_key = 'inflight'"
    )
    assert tuple(row) == ("uncertain", "process_restarted")
    await db.close()


@pytest.mark.asyncio
async def test_matcher_finish_uses_gateway_and_preserves_control_flow(monkeypatch):
    bot = FakeBot()
    event = type("PrivateEvent", (), {"user_id": 42})()
    bot_token = current_bot.set(bot)
    event_token = current_event.set(event)
    matcher_token = current_matcher.set(type("CurrentMatcher", (), {"state": {}})())
    try:
        with pytest.raises(FinishedException):
            await outbound.matcher_finish(type("Matcher", (), {}), "done", source="test.matcher")
    finally:
        current_matcher.reset(matcher_token)
        current_event.reset(event_token)
        current_bot.reset(bot_token)
    assert bot.private_calls[0]["message"] == "done"


async def test_signed_message_id_survives_ledger_and_duplicate_suppression(ledger_db):
    class SignedBot(FakeBot):
        async def send_group_msg(self, **kwargs):
            self.group_calls.append(kwargs)
            return {"message_id": -321}

    bot = SignedBot()
    first = await outbound.send_group(bot, 100, "signed", source="test", delivery_key="signed")
    second = await outbound.send_group(bot, 100, "signed", source="test", delivery_key="signed")
    assert first["message_id"] == -321
    assert second["message_id"] == -321
    row = await db.fetch_one("SELECT message_id FROM outbound_deliveries WHERE delivery_key = 'signed'")
    assert row[0] == -321
    assert len(bot.group_calls) == 1


async def test_outcome_write_failure_keeps_ambiguous_adapter_error_uncertain(ledger_db, monkeypatch):
    async def failed_outcome_write(*_args, **_kwargs):
        raise RuntimeError("database write unavailable")

    monkeypatch.setattr(outbound, "_mark", failed_outcome_write)
    bot = FakeBot(error=TimeoutError())
    with pytest.raises(outbound.DeliveryUncertain) as raised:
        await outbound.send_group(bot, 100, "hello", source="test", delivery_key="db-down")
    assert raised.value.error_type == "TimeoutError"
    assert raised.value.delivery_key == "db-down"
    assert len(bot.group_calls) == 1
