"""管理员乱踢保护：双阈值处置 + 踢出作案人 + 受害者登记（2026-08-16 爆破复盘）。"""

import time

from qqbot_app.plugin import admin_abuse, rejoin


class Event:
    group_id = 10001
    operator_id = 20002
    user_id = 10000
    sub_type = "kick"
    time = 0

    def __init__(self, target: int, ts: float | None = None):
        self.user_id = target
        self.time = int(ts if ts is not None else time.time())
        self.operator_id = 20002
        self.group_id = 10001
        self.sub_type = "kick"


class Bot:
    self_id = 30003

    def __init__(self, role="admin"):
        self.role = role
        self.demotions = []
        self.kicks = []
        self.sent = []
        self.private_sent = []

    async def get_group_member_info(self, **kwargs):
        return {"role": self.role, "nickname": "测试管理员", "card": ""}

    async def set_group_admin(self, **kwargs):
        self.demotions.append(kwargs)
        self.role = "member"

    async def set_group_kick(self, **kwargs):
        self.kicks.append(kwargs)

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)

    async def send_private_msg(self, **kwargs):
        self.private_sent.append(kwargs)


def _patch_db(monkeypatch):
    """admin_log / 行查询打桩；register_victims 直写内存。"""

    monkeypatch.setattr(admin_abuse, "_KICK_ACTION_ENABLED", True)

    async def fake_log(*args, **kwargs):
        return None

    async def fake_rows(tool, since_ts, group_id=None, limit=1000):
        return []

    async def fake_register(group_id, victims, now=None):
        book = rejoin._victims.setdefault(int(group_id), {})
        ts = now if now is not None else time.time()
        for uid in victims:
            book.setdefault(int(uid), ts)
        return len(victims)

    monkeypatch.setattr(admin_abuse.db, "admin_log", fake_log)
    monkeypatch.setattr(admin_abuse.db, "admin_actions_rows_since", fake_rows)
    monkeypatch.setattr(rejoin.db, "admin_log", fake_log)
    monkeypatch.setattr(rejoin.db, "admin_actions_rows_since", fake_rows)
    monkeypatch.setattr(rejoin, "register_victims", fake_register)


async def test_fast_threshold_triggers_on_third_kick_within_60s(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    bot = Bot()
    now = time.time()

    assert await admin_abuse.handle_kick(bot, Event(10001, now)) is False
    assert await admin_abuse.handle_kick(bot, Event(10002, now + 1)) is False
    assert bot.demotions == []

    third = await admin_abuse.handle_kick(bot, Event(10003, now + 2))
    assert third is True
    assert bot.demotions == [{"group_id": 10001, "user_id": 20002, "enable": False}]
    # 作案人被踢出群（双保险）
    assert bot.kicks == [{"group_id": 10001, "user_id": 20002, "reject_add_request": True}]
    # 受害者已登记回群窗口
    assert rejoin.is_victim(10001, 10001) and rejoin.is_victim(10001, 10003)
    assert "撤销管理员权限" in str(bot.sent[0]["message"])


async def test_slow_threshold_still_works(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    bot = Bot()
    base = time.time()
    # 可注入时钟推进虚拟时间：50 秒间隔踢人 —— 滚动 60s 窗口内最多 2 人（快档不触发），
    # 但 600s 窗口累计第 11 人触发慢档。
    tick = {"t": base}
    monkeypatch.setattr(admin_abuse, "_clock", lambda: tick["t"])
    for i in range(11):
        tick["t"] = base + i * 50
        result = await admin_abuse.handle_kick(bot, Event(10000 + i, tick["t"]))
        if i < 10:
            assert result is False, f"过早触发于第 {i + 1} 人"
    assert bot.demotions == [{"group_id": 10001, "user_id": 20002, "enable": False}]


async def test_disabled_kick_action_demotes_without_kicking(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    monkeypatch.setattr(admin_abuse, "_KICK_ACTION_ENABLED", False)
    bot = Bot()
    now = time.time()

    for i in range(3):
        await admin_abuse.handle_kick(bot, Event(10000 + i, now + i))

    assert bot.demotions == [{"group_id": 10001, "user_id": 20002, "enable": False}]
    assert bot.kicks == []
    assert "踢人动作已关闭" in str(bot.sent[0]["message"])


async def test_owner_operator_not_demoted(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    bot = Bot(role="owner")
    now = time.time()
    for i in range(3):
        assert await admin_abuse.handle_kick(bot, Event(10000 + i, now + i)) is False
    assert bot.demotions == []


async def test_duplicate_event_replay_not_recounted(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    bot = Bot()
    now = time.time()
    event = Event(10001, now)
    assert await admin_abuse.handle_kick(bot, event) is False
    assert await admin_abuse.handle_kick(bot, Event(10002, now + 1)) is False
    # 同一事件重放不计数
    assert await admin_abuse.handle_kick(bot, event) is False
    assert await admin_abuse.handle_kick(bot, Event(10003, now + 2)) is True
    assert len(bot.demotions) == 1


async def test_react_cooldown_prevents_double_punishment(monkeypatch):
    admin_abuse._reset_for_test()
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    bot = Bot()
    now = time.time()
    for i in range(3):
        await admin_abuse.handle_kick(bot, Event(10000 + i, now + i))
    assert len(bot.demotions) == 1
    # 冷却期内再来事件不重复处置
    bot.role = "admin"
    await admin_abuse.handle_kick(bot, Event(20000, now + 5))
    assert len(bot.demotions) == 1
