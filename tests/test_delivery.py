"""Message delivery varies reply shape without weakening CQ or long-content handling."""

import base64

import pytest

from qqbot_app.plugin import delivery, outbound, output_filter


@pytest.fixture(autouse=True)
def _allow_test_group(monkeypatch):
    monkeypatch.setattr(outbound, "is_group_enabled", lambda group_id: group_id == 100)


class Event:
    group_id = 100
    message_id = 200


class Bot:
    def __init__(self):
        self.sent = []
        self.api_calls = []

    async def send(self, event, message):
        self.sent.append(message)
        return {"message_id": 300}

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs["message"])
        return {"message_id": 301}

    async def send_private_msg(self, **kwargs):
        self.sent.append(kwargs["message"])
        return {"message_id": 303}

    async def call_api(self, api, **kwargs):
        self.api_calls.append((api, kwargs))
        return {"status": "ok"}


def test_auto_delivery_style_boundaries():
    assert delivery.choose_delivery_style(at_me=True, mode="auto", roll=0.20) == "direct"
    assert delivery.choose_delivery_style(at_me=True, mode="auto", roll=0.70) == "quote"
    assert delivery.choose_delivery_style(at_me=True, mode="auto", roll=0.95) == "at"


def test_explicit_delivery_modes_and_passive_chat():
    assert delivery.choose_delivery_style(at_me=False, mode="auto", roll=0.95) == "direct"
    assert delivery.choose_delivery_style(at_me=True, mode="quote", roll=0.20) == "quote"
    assert delivery.choose_delivery_style(at_me=True, mode="direct", roll=0.95) == "direct"


def test_only_allowlisted_face_markers_become_message_segments():
    message = delivery.build_safe_message(
        "hello [CQ:at,qq=all] [CQ:image,file=https://example.test/x] [CQ:face,id=76] [CQ:face,id=999]",
        allow_faces=True,
    )
    types = [segment.type for segment in message]
    assert "at" not in types
    assert "image" not in types
    assert types.count("face") == 1
    rendered_text = "".join(
        str(segment.data.get("text") or "") for segment in message if segment.type == "text"
    )
    assert "[CQ:at,qq=all]" in rendered_text
    assert "[CQ:image,file=https://example.test/x]" in rendered_text
    assert "[CQ:face,id=999]" in rendered_text


def test_named_face_conversion_remains_supported():
    cleaned = output_filter.clean("收到 [表情:赞]")
    assert cleaned is not None
    message = delivery.build_safe_message(cleaned, allow_faces=True)
    assert [segment.type for segment in message] == ["text", "face"]


def test_code_and_untrusted_text_never_parse_faces():
    message = delivery.build_safe_message("example [CQ:face,id=76]")
    assert all(segment.type == "text" for segment in message)
    rendered_text = "".join(str(segment.data.get("text") or "") for segment in message)
    assert "[CQ:face,id=76]" in rendered_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roll", "expected", "forbidden"),
    ((0.20, "text", {"reply", "at"}), (0.70, "reply", {"at"}), (0.95, "at", {"reply"})),
)
async def test_auto_styles_are_reachable_and_mutually_exclusive(monkeypatch, roll, expected, forbidden):
    monkeypatch.setattr(delivery.random, "random", lambda: roll)
    bot = Bot()

    await delivery.send_segments(bot, Event(), "在", at_me=True, sender_uid=123, delivery_mode="auto")

    types = [segment.type for segment in bot.sent[0]]
    assert expected in types
    assert not (forbidden & set(types))


@pytest.mark.asyncio
async def test_long_code_is_still_uploaded_as_base64_group_file():
    bot = Bot()
    code = "```python\n" + ("print('hello')\n" * 70) + "```"

    await delivery.send_segments(bot, Event(), code, at_me=True, sender_uid=123)

    api, kwargs = bot.api_calls[0]
    assert api == "upload_group_file"
    assert kwargs["file"].startswith("base64://")
    decoded = base64.b64decode(kwargs["file"].removeprefix("base64://")).decode()
    assert "print('hello')" in decoded


@pytest.mark.asyncio
async def test_long_memo_image_honors_forced_quote(monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    bot = Bot()

    await delivery.send_segments(
        bot,
        Event(),
        "很长的认真回答" * 80,
        at_me=True,
        sender_uid=123,
        delivery_mode="quote",
    )

    types = [segment.type for segment in bot.sent[0]]
    assert types == ["reply", "image"]


@pytest.mark.asyncio
async def test_ordinary_reply_over_old_threshold_remains_copyable_text():
    bot = Bot()

    await delivery.send_segments(
        bot,
        Event(),
        "普通群聊回复" * 35,
        at_me=True,
        sender_uid=123,
        delivery_mode="direct",
    )

    assert all(segment.type == "text" for segment in bot.sent[0])


@pytest.mark.asyncio
async def test_standalone_short_group_text_uses_cq_safe_transport():
    bot = Bot()

    message_id = await delivery.send_group_text_or_memo(bot, 100, "群报 [CQ:at,qq=all]")

    assert message_id == 301
    assert [segment.type for segment in bot.sent[0]] == ["text", "text"]
    rendered = "".join(str(segment.data.get("text") or "") for segment in bot.sent[0])
    assert "[CQ:at,qq=all]" in rendered


@pytest.mark.asyncio
async def test_standalone_long_group_text_uses_memo_image(monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    bot = Bot()

    message_id = await delivery.send_group_text_or_memo(bot, 100, "群报正文" * 160)

    assert message_id == 301
    assert bot.sent[0].type == "image"


@pytest.mark.asyncio
async def test_standalone_memo_ambiguous_failure_does_not_fall_back(monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")

    class FallbackBot(Bot):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def send_group_msg(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("image transport unavailable")
            self.sent.append(kwargs["message"])
            return {"message_id": 302}

    bot = FallbackBot()
    with pytest.raises(outbound.DeliveryUncertain):
        await delivery.send_group_text_or_memo(bot, 100, "群报正文" * 160)

    assert bot.calls == 1
    assert bot.sent == []


@pytest.mark.asyncio
async def test_standalone_long_private_preview_uses_memo_image(monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    bot = Bot()

    message_id = await delivery.send_private_text_or_memo(bot, 40004, "群报预览" * 160)

    assert message_id == 303
    assert bot.sent[0].type == "image"


@pytest.fixture
async def delivery_ledger(tmp_path, monkeypatch):
    from qqbot_app.plugin import db

    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "delivery.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "")
    await db.init()
    yield db
    await db.close()


@pytest.mark.parametrize(("error", "expected"), [
    (TimeoutError("ambiguous"), "uncertain"),
    (RuntimeError("ambiguous"), "uncertain"),
])
async def test_short_reply_returns_uncertain_receipt_without_claiming_sent(error, expected):
    class FailingBot(Bot):
        async def send(self, event, message):
            self.sent.append(message)
            raise error

    bot = FailingBot()
    receipt = await delivery.send_segments(bot, Event(), "reply", False, 123, delivery_key="exchange")
    assert receipt.status == expected
    assert receipt.delivery_key == "exchange:text"
    assert receipt.message_id == 0
    assert receipt.error_type == type(error).__name__
    assert len(bot.sent) == 1


async def test_blocked_memo_never_attempts_text_fallback(delivery_ledger, monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_muted")
    bot = Bot()
    receipt = await delivery.send_segments(bot, Event(), "long answer" * 100, False, 123, delivery_key="blocked")
    assert receipt.status == "blocked"
    assert receipt.kind == "image"
    assert receipt.delivery_key == "blocked:image"
    assert bot.sent == []
    rows = await delivery_ledger.fetch_all("SELECT delivery_key, status FROM outbound_deliveries")
    assert [tuple(row) for row in rows] == [("blocked:image", "blocked")]


async def test_definite_image_failure_uses_distinct_text_claim_and_sticky_receipt(delivery_ledger, monkeypatch):
    from nonebot.adapters.onebot.v11.exception import ApiNotAvailable

    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")

    class LocalImageUnavailable(Bot):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def send(self, event, message):
            self.calls += 1
            if self.calls == 1:
                raise ApiNotAvailable()
            self.sent.append(message)
            return {"message_id": -300}

    bot = LocalImageUnavailable()
    text = "long answer" * 100
    receipt = await delivery.send_segments(bot, Event(), text, False, 123, delivery_key="fallback")
    assert receipt.status == "sent"
    assert receipt.kind == "text"
    assert receipt.message_id == -300
    assert receipt.delivery_key == "fallback:text"
    repeated = await delivery.send_segments(bot, Event(), text, False, 123, delivery_key="fallback")
    assert repeated == receipt
    assert bot.calls == 2
    rows = await delivery_ledger.fetch_all("SELECT delivery_key, status, message_id FROM outbound_deliveries ORDER BY id")
    assert [tuple(row) for row in rows] == [("fallback:image", "failed", 0), ("fallback:text", "sent", -300)]


async def test_ambiguous_file_upload_returns_receipt_without_text_fallback(delivery_ledger):
    class FileTimeout(Bot):
        async def call_api(self, api, **kwargs):
            self.api_calls.append((api, kwargs))
            raise TimeoutError()

    bot = FileTimeout()
    code = "```python\n" + "print('hello')\n" * 70 + "```"
    receipt = await delivery.send_segments(bot, Event(), code, True, 123, delivery_key="code")
    assert receipt.status == "uncertain"
    assert receipt.kind == "file"
    assert len(bot.api_calls) == 1
    assert bot.sent == []


async def test_repeat_receipt_keeps_source_and_cq_text(delivery_ledger):
    bot = Bot()
    receipt = await delivery.send_segments(
        bot, Event(), "[CQ:face,id=76]", False, 123,
        delivery_key="repeat", source="chat.repeat_follow", allow_faces=False,
    )
    assert receipt.status == "sent"
    assert all(segment.type == "text" for segment in bot.sent[0])
    row = await delivery_ledger.fetch_one("SELECT source FROM outbound_deliveries")
    assert row[0] == "chat.repeat_follow"


async def test_signed_reply_id_is_remembered_without_clamping(monkeypatch):
    remembered = []
    monkeypatch.setattr(delivery.recall, "remember_sent", lambda group_id, message_id: remembered.append((group_id, message_id)))

    class SignedBot(Bot):
        async def send(self, event, message):
            return {"message_id": -300}

    receipt = await delivery.send_segments(SignedBot(), Event(), "reply", False, 123)
    assert receipt.status == "sent"
    assert receipt.message_id == -300
    assert remembered == [(100, -300)]


async def test_different_reply_cannot_reuse_a_completed_exchange_key(delivery_ledger):
    bot = Bot()
    await delivery.send_segments(bot, Event(), "first", False, 123, delivery_key="one")
    with pytest.raises(ValueError, match="different outbound payload"):
        await delivery.send_segments(bot, Event(), "second", False, 123, delivery_key="one")
    assert len(bot.sent) == 1


async def test_receipt_storage_failure_after_image_send_never_falls_back(delivery_ledger, monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")

    async def failed_outcome_write(*_args, **_kwargs):
        raise RuntimeError("database outcome write unavailable")

    monkeypatch.setattr(outbound, "_mark", failed_outcome_write)
    bot = Bot()
    receipt = await delivery.send_segments(bot, Event(), "long answer" * 100, False, 123, delivery_key="write-fail")
    assert receipt.status == "uncertain"
    assert receipt.error_type == "receipt_write_failed"
    assert receipt.kind == "image"
    assert len(bot.sent) == 1
    again = await delivery.send_segments(bot, Event(), "long answer" * 100, False, 123, delivery_key="write-fail")
    assert again.status == "uncertain"
    assert len(bot.sent) == 1


async def test_standalone_memo_blocked_result_does_not_fall_back(delivery_ledger, monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _group_id: "group_muted")
    bot = Bot()
    with pytest.raises(outbound.DeliveryBlocked):
        await delivery.send_group_text_or_memo(bot, 100, "long answer" * 100, delivery_key="job")
    assert bot.sent == []
    rows = await delivery_ledger.fetch_all("SELECT delivery_key, status FROM outbound_deliveries")
    assert [tuple(row) for row in rows] == [("job", "blocked")]


async def test_standalone_fallback_has_distinct_key_and_does_not_later_send_image(delivery_ledger, monkeypatch):
    from nonebot.adapters.onebot.v11.exception import ApiNotAvailable

    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")

    class ImageMissingOnce(Bot):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def send_group_msg(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ApiNotAvailable()
            self.sent.append(kwargs["message"])
            return {"message_id": -301}

    bot = ImageMissingOnce()
    text = "long answer" * 100
    assert await delivery.send_group_text_or_memo(bot, 100, text, delivery_key="job") == -301
    assert await delivery.send_group_text_or_memo(bot, 100, text, delivery_key="job") == -301
    assert bot.calls == 2
    rows = await delivery_ledger.fetch_all("SELECT delivery_key, status FROM outbound_deliveries ORDER BY id")
    assert [tuple(row) for row in rows] == [("job", "failed"), ("job:text", "sent")]


async def test_stop_arriving_during_claim_blocks_image_before_dispatch(delivery_ledger, monkeypatch):
    from qqbot_app.plugin import render_memo

    monkeypatch.setattr(render_memo, "render_memo", lambda _reply: b"png-bytes")
    original_claim = outbound._claim
    active = True

    async def delayed_claim(**kwargs):
        nonlocal active
        claim = await original_claim(**kwargs)
        active = False
        return claim

    monkeypatch.setattr(outbound, "_claim", delayed_claim)
    bot = Bot()
    receipt = await delivery.send_segments(
        bot, Event(), "long answer" * 100, False, 123,
        delivery_key="stopped", before_dispatch=lambda: active,
    )
    assert receipt.status == "blocked"
    assert receipt.error_type == "superseded_thread"
    assert receipt.kind == "image"
    assert bot.sent == []
    rows = await delivery_ledger.fetch_all("SELECT delivery_key, status, error_type FROM outbound_deliveries")
    assert [tuple(row) for row in rows] == [("stopped:image", "blocked", "superseded_thread")]


async def test_file_dispatch_guard_is_forwarded_to_gateway(delivery_ledger):
    bot = Bot()
    code = "```python\n" + "print('hello')\n" * 70 + "```"
    receipt = await delivery.send_segments(
        bot, Event(), code, True, 123, delivery_key="stopped-code", before_dispatch=lambda: False,
    )
    assert receipt.status == "blocked"
    assert receipt.error_type == "superseded_thread"
    assert bot.api_calls == []
    assert bot.sent == []


async def test_existing_receipt_cannot_be_misattributed_to_another_group(delivery_ledger):
    bot = Bot()
    await delivery.send_segments(bot, Event(), "first", False, 123, delivery_key="one-group")
    another_event = type("OtherEvent", (), {"group_id": 101, "message_id": 200})()
    with pytest.raises(ValueError, match="different outbound payload"):
        await delivery.send_segments(bot, another_event, "first", False, 123, delivery_key="one-group")
    assert len(bot.sent) == 1
