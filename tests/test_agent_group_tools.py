"""补齐的群能力 agent 工具：门禁、频率、落地动作。"""

from qqbot_app.plugin import agent_tools


class Bot:
    self_id = 30003

    def __init__(self):
        self.calls = []
        self.sent_private = []

    async def call_api(self, api, **kwargs):
        self.calls.append((api, kwargs))

    async def get_group_member_list(self, group_id=None):
        return [
            {"user_id": 30003, "role": "owner", "card": "小火猴"},
            {"user_id": 50005, "role": "admin", "card": "管理员甲"},
            {"user_id": 60006, "role": "member", "nickname": "路人"},
        ]

    async def get_group_honor_info(self, group_id=None, type=None):
        return {"current_talkative": {"user_id": 60006, "nickname": "龙王哥"}}

    async def set_group_whole_ban(self, group_id=None, enable=None):
        self.calls.append(("set_group_whole_ban", {"group_id": group_id, "enable": enable}))

    async def set_group_name(self, group_id=None, group_name=None):
        self.calls.append(("set_group_name", {"group_id": group_id, "group_name": group_name}))

    async def get_msg(self, message_id=None):
        return {"group_id": 10001, "sender": {"nickname": "某人"}}

    async def send_private_msg(self, user_id=None, message=None):
        self.sent_private.append((user_id, message))

    async def send_group_msg(self, group_id=None, message=None):
        self.calls.append(("send_group_msg", {"group_id": group_id}))


def _make(bot, *, admin=True, text="@小火猴 全体禁言一下 群名 精华 群文件 戳 转发"):
    return agent_tools.make_handlers(
        bot,
        10001,
        30003,
        last_at_me_uid=99999 if admin else 60006,
        request_text=text,
    )


def test_all_new_tools_registered():
    bot = Bot()
    handlers = _make(bot)
    schema_names = {t["function"]["name"] for t in agent_tools.TOOLS_SCHEMA}
    for name in (
        "set_group_whole_ban",
        "set_group_name",
        "set_essence_msg",
        "upload_group_file",
        "group_poke",
        "get_group_member_overview",
        "get_group_honor_info",
        "send_group_forward_msg",
        "notify_admin_private",
    ):
        assert name in handlers, name
        assert name in schema_names, name


async def test_whole_ban_requires_admin(monkeypatch):
    bot = Bot()
    handlers = agent_tools.make_handlers(
        bot, 10001, 30003, last_at_me_uid=60006, request_text="@小火猴 全体禁言"
    )

    async def allowed(*a, **k):
        return True

    monkeypatch.setattr(agent_tools.management_permissions, "ensure_allowed", allowed)
    result = await handlers["set_group_whole_ban"]({"enable": True})
    assert result.startswith("拒绝")
    assert bot.calls == []


async def test_whole_ban_executes_for_admin(monkeypatch):
    bot = Bot()
    handlers = _make(bot)

    async def allowed(*a, **k):
        return True

    from types import SimpleNamespace

    real = agent_tools.SETTINGS
    monkeypatch.setattr(
        agent_tools,
        "SETTINGS",
        SimpleNamespace(
            group_tool_actions=frozenset({"mute", "kick", "recall", "title", "admin"}),
            allow_member_group_tools=real.allow_member_group_tools,
            features=real.features,
        ),
    )
    monkeypatch.setattr(agent_tools.management_permissions, "ensure_allowed", allowed)
    result = await handlers["set_group_whole_ban"]({"enable": True})
    assert result == "成功: 已开启全员禁言"
    assert ("set_group_whole_ban", {"group_id": 10001, "enable": True}) in bot.calls


async def test_group_name_validation(monkeypatch):
    bot = Bot()
    handlers = _make(bot)

    async def allowed(*a, **k):
        return True

    monkeypatch.setattr(agent_tools.management_permissions, "ensure_allowed", allowed)
    assert (await handlers["set_group_name"]({"group_name": "a"})).startswith("拒绝")
    result = await handlers["set_group_name"]({"group_name": "新群名测试"})
    assert result == "成功: 群名已改为「新群名测试」"


async def test_member_overview_and_honor():
    bot = Bot()
    handlers = _make(bot)
    overview = await handlers["get_group_member_overview"]({})
    assert "本群共 3 人" in overview and "管理员甲" in overview
    honor = await handlers["get_group_honor_info"]({})
    assert "龙王" in honor and "龙王哥" in honor


async def test_notify_admin_sends_private_message():
    bot = Bot()
    handlers = _make(bot)
    result = await handlers["notify_admin_private"]({"content": "群里有人吵架很凶"})
    assert result == "成功: 已私信转达给管理员"
    assert bot.sent_private and "群里有人吵架很凶" in bot.sent_private[0][1]


async def test_forward_msg_segments_and_identity():
    bot = Bot()
    handlers = _make(bot)
    result = await handlers["send_group_forward_msg"]({"messages": ["第一段", "第二段"]})
    assert result == "成功: 已发 2 段合并转发"
    api, kwargs = bot.calls[-1]
    assert api == "send_group_forward_msg"
    assert all(node["data"]["uin"] == "30003" for node in kwargs["messages"])
