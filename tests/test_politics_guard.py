"""Political-content classification and graduated enforcement tests."""

import time

from qqbot_app.plugin import db, politics_guard, punishment


class Event:
    group_id = 10001
    user_id = 20002
    message_id = 30003


class Bot:
    self_id = 40004

    def __init__(self, role="member"):
        self.role = role
        self.deleted = []
        self.bans = []
        self.kicks = []
        self.sent = []

    async def get_group_member_info(self, **_kwargs):
        return {"role": self.role}

    async def call_api(self, api, **kwargs):
        assert api == "delete_msg"
        self.deleted.append(kwargs)

    async def set_group_ban(self, **kwargs):
        self.bans.append(kwargs)

    async def set_group_kick(self, **kwargs):
        self.kicks.append(kwargs)

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)


async def test_politics_policy():
    politics_guard._reset_for_test()

    assert politics_guard.is_political_content("聊聊习 近 平")[0]
    assert politics_guard.is_political_content("美国总统选举")[0]
    assert politics_guard.is_political_content("台湾独立")[0]
    assert politics_guard.is_political_content("政府与议会的选举制度")[0]
    assert not politics_guard.is_political_content("美国服务器延迟很高")[0]
    assert not politics_guard.is_political_content("台湾奶茶挺好喝")[0]

    records = []

    async def fake_log(group_id, actor_qq, tool, args, success, msg=""):
        if success:
            records.append(
                {
                    "group_id": group_id,
                    "tool": tool,
                    "args": args,
                    "ts": time.time(),
                }
            )

    async def fake_count(tool, group_id, since_ts, arg_key=None, arg_value=None):
        return sum(
            1
            for row in records
            if row["tool"] == tool
            and row["group_id"] == group_id
            and row["ts"] >= since_ts
            and (arg_key is None or row["args"].get(arg_key) == arg_value)
        )

    original_log = db.admin_log
    original_count = db.count_admin_actions_since
    db.admin_log = fake_log
    db.count_admin_actions_since = fake_count
    try:
        bot = Bot()
        for index in range(4):
            event = Event()
            event.message_id += index
            assert await politics_guard.check_and_handle(bot, event, "讨论总统选举", "测试成员")
        assert len(bot.deleted) == 4
        assert [item["duration"] for item in bot.bans] == [600, 1800]
        assert len(bot.kicks) == 1
        assert "本群不讨论政治" in bot.sent[0]["message"]

        original_admin = punishment.ADMIN_QQ
        punishment.ADMIN_QQ = 70007
        try:
            admin_event = Event()
            admin_event.user_id = 70007
            admin_event.message_id = 70008
            admin_bot = Bot()
            await politics_guard.handle_match(admin_bot, admin_event, "配置管理员", "政治")
            assert admin_bot.deleted == [{"message_id": 70008}]
            assert admin_bot.bans == [] and admin_bot.kicks == []
        finally:
            punishment.ADMIN_QQ = original_admin
    finally:
        db.admin_log = original_log
        db.count_admin_actions_since = original_count
