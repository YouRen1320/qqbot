"""Admin management commands must be grounded, permission-checked, and confirmed."""

import re
from types import SimpleNamespace

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from qqbot_app.plugin import admin_management


class Event:
    group_id = 10001
    user_id = 99999
    message_id = 70001

    def __init__(self, message: Message, *, tome: bool = True):
        self.message = message
        self.original_message = message
        self._tome = tome

    def is_tome(self):
        return self._tome


class Bot:
    self_id = 30003

    def __init__(self):
        self.bans = []
        self.kicks = []
        self.deleted = []
        self.titles = []
        self.sent = []

    async def get_group_member_info(self, **kwargs):
        role = "admin" if kwargs["user_id"] == self.self_id else "member"
        return {"role": role}

    async def set_group_ban(self, **kwargs):
        self.bans.append(kwargs)

    async def set_group_kick(self, **kwargs):
        self.kicks.append(kwargs)

    async def set_group_special_title(self, **kwargs):
        self.titles.append(kwargs)

    async def get_msg(self, **_kwargs):
        return {"group_id": 10001}

    async def delete_msg(self, **kwargs):
        self.deleted.append(kwargs)

    async def send(self, _event, message):
        self.sent.append(message)
        return {"message_id": 1}


def _message(text: str, *, target: int | None = None, reply_id: int | None = None) -> Message:
    message = Message()
    if reply_id is not None:
        message.append(MessageSegment.reply(reply_id))
    message.append(MessageSegment.at(30003))
    if target is not None:
        message.append(MessageSegment.at(target))
    message.append(MessageSegment.text(text))
    return message


def _enable(monkeypatch):
    monkeypatch.setattr(
        admin_management,
        "_SETTINGS",
        SimpleNamespace(features=SimpleNamespace(group_tools=True)),
    )
    monkeypatch.setattr(
        admin_management,
        "_ACTIONS",
        frozenset({"mute", "kick", "recall", "title"}),
    )
    monkeypatch.setattr(admin_management, "_ADMIN_QQ", 99999)
    monkeypatch.setattr(admin_management, "is_group_enabled", lambda _gid: True)

    async def allowed(*_args, **_kwargs):
        return True

    monkeypatch.setattr(admin_management.management_permissions, "ensure_allowed", allowed)
    admin_management._PENDING_KICKS.clear()


async def test_admin_can_mute_one_explicit_target(monkeypatch):
    _enable(monkeypatch)
    bot = Bot()
    event = Event(_message("禁言 2分钟", target=40004))

    assert await admin_management.try_handle(bot, event, "禁言 2分钟")
    assert bot.bans == [{"group_id": 10001, "user_id": 40004, "duration": 120}]


async def test_kick_requires_fresh_confirmation_code(monkeypatch):
    _enable(monkeypatch)
    bot = Bot()
    request = Event(_message("踢出", target=40004))

    assert await admin_management.try_handle(bot, request, "踢出")
    assert bot.kicks == []
    code = re.search(r"确认踢出 (\d{4})", str(bot.sent[-1])).group(1)

    confirm = Event(Message(MessageSegment.text(f"确认踢出 {code}")), tome=False)
    assert await admin_management.try_handle(bot, confirm, f"确认踢出 {code}")
    assert bot.kicks == [{"group_id": 10001, "user_id": 40004, "reject_add_request": False}]


async def test_recall_requires_reply_grounding(monkeypatch):
    _enable(monkeypatch)
    bot = Bot()
    missing = Event(_message("撤回"))
    assert await admin_management.try_handle(bot, missing, "撤回")
    assert bot.deleted == []

    grounded = Event(_message("撤回", reply_id=88001))
    assert await admin_management.try_handle(bot, grounded, "撤回")
    assert bot.deleted == [{"message_id": 88001}]


async def test_admin_can_assign_title_to_one_explicit_target(monkeypatch):
    _enable(monkeypatch)
    bot = Bot()
    event = Event(_message("给他头衔 逻辑鬼才", target=40004))

    assert await admin_management.try_handle(bot, event, "给他头衔 逻辑鬼才")
    assert bot.titles == [
        {
            "group_id": 10001,
            "user_id": 40004,
            "special_title": "逻辑鬼才",
            "duration": -1,
        }
    ]


async def test_non_configured_admin_cannot_trigger_management(monkeypatch):
    _enable(monkeypatch)
    bot = Bot()
    event = Event(_message("禁言", target=40004))
    event.user_id = 12345

    assert not await admin_management.try_handle(bot, event, "禁言")
    assert bot.bans == []
