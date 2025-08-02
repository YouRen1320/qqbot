"""自助退群（“把我踢了”）意图识别与两步确认流程测试。"""

from qqbot_app.plugin import self_kick


class Event:
    group_id = 10001
    user_id = 40004


class Bot:
    self_id = 30003

    def __init__(self, *, role="member", kick_fails=False, still_member=False):
        self.role = role
        self.kick_fails = kick_fails
        self.still_member = still_member
        self.sent = []
        self.kicks = []

    async def send_group_msg(self, group_id=None, message=None):
        self.sent.append(str(message))

    async def get_group_member_info(self, group_id=None, user_id=None, no_cache=True):
        return {"role": self.role if user_id == 40004 else "owner"}

    async def get_group_member_list(self, group_id=None):
        members = [{"user_id": 30003}, {"user_id": 99999}]
        if self.still_member:
            members.append({"user_id": 40004})
        return members

    async def set_group_kick(self, group_id=None, user_id=None, reject_add_request=False):
        if self.kick_fails:
            raise RuntimeError("no permission")
        self.kicks.append(user_id)


def _patch_count(monkeypatch, value: int = 0) -> None:
    async def fake_count(**kwargs):
        return value

    async def fake_allowed(bot, group_id):
        return True

    monkeypatch.setattr(self_kick.db, "count_admin_actions_since", fake_count)
    monkeypatch.setattr(self_kick.management_permissions, "ensure_allowed", fake_allowed)


def test_intent_phrases_from_real_chat():
    # 全部取自 2026-08-15/16 群聊真实请求
    for text in (
        "把我踢了",
        "把我踢了。",
        "踢我",
        "踢我吧",
        "把我踢出去",
        "求你踢我",
        "把我从这个群里踢出去",
    ):
        assert self_kick.parse_self_kick_request(text), text


def test_negations_and_normal_chat_are_ignored():
    for text in (
        "别踢我",
        "不要踢我",
        "谁敢踢我",
        "把我禁言",
        "踢他",
        "把那个人踢了",
        "今天的比赛真踢了精彩",
        "菜单",
    ):
        assert not self_kick.parse_self_kick_request(text), text


async def test_full_flow_requires_confirmation_then_kicks(monkeypatch):
    self_kick._reset_for_test()
    _patch_count(monkeypatch)
    bot = Bot()
    event = Event()

    assert await self_kick.try_handle(bot, event, "把我踢了") is True
    assert "60 秒内" in bot.sent[-1]
    assert bot.kicks == []  # 没确认不踢

    assert await self_kick.try_handle(bot, event, "确认踢我") is True
    assert bot.kicks == [40004]
    assert "已把 QQ 40004 踢出" in bot.sent[-1]


async def test_cancel_clears_pending(monkeypatch):
    self_kick._reset_for_test()
    _patch_count(monkeypatch)
    bot = Bot()
    event = Event()
    await self_kick.try_handle(bot, event, "把我踢了")
    assert await self_kick.try_handle(bot, event, "算了") is True
    assert bot.kicks == []
    # 取消后再发“确认”不再匹配待确认状态
    assert await self_kick.try_handle(bot, event, "确认踢我") is False


async def test_admin_self_is_refused(monkeypatch):
    self_kick._reset_for_test()
    _patch_count(monkeypatch)
    bot = Bot(role="admin")
    event = Event()
    await self_kick.try_handle(bot, event, "把我踢了")
    await self_kick.try_handle(bot, event, "确认踢我")
    assert bot.kicks == []
    assert "群主/管理员" in bot.sent[-1]


async def test_silent_failure_is_reported(monkeypatch):
    self_kick._reset_for_test()
    _patch_count(monkeypatch)
    bot = Bot(still_member=True)
    event = Event()
    await self_kick.try_handle(bot, event, "把我踢了")
    await self_kick.try_handle(bot, event, "确认踢我")
    assert bot.kicks == [40004]  # 接口调用了
    assert "人没走" in bot.sent[-1]


async def test_daily_limit_blocks_request(monkeypatch):
    self_kick._reset_for_test()
    _patch_count(monkeypatch, value=self_kick.MAX_PER_USER_24H)
    bot = Bot()
    assert await self_kick.try_handle(bot, Event(), "把我踢了") is True
    assert "用完" in bot.sent[-1]
    assert bot.kicks == []
