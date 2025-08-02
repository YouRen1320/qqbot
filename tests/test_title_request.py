"""容器内运行：测试自助头衔直达分支。"""

from qqbot_app.plugin import title_request


class Event:
    group_id = 10001
    user_id = 40004


class Bot:
    self_id = 30003

    def __init__(self):
        self.titles = []
        self.sent = []

    async def set_group_special_title(self, **kwargs):
        self.titles.append(kwargs)

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)


async def test_title_request_policy():
    assert title_request.parse_self_title_request("给我一个头衔，星河旅人") == (True, "星河旅人")
    assert title_request.parse_self_title_request("我要头衔摸鱼达人") == (True, "摸鱼达人")
    assert title_request.parse_self_title_request("给我一个帅哥头衔") == (True, "帅哥")
    assert title_request.parse_self_title_request("我要小火猴老公的称号") == (True, "小火猴老公")
    assert title_request.parse_self_title_request("给我换个头衔") == (True, "")
    assert title_request.parse_self_title_request("把你称号给我") == (False, "")
    assert title_request.parse_admin_title_request("给他头衔 逻辑鬼才") == (True, "逻辑鬼才")
    assert title_request.validate_title("超级无敌宇宙旅行家").startswith("头衔最多")
    assert title_request.validate_title("管理员") != ""

    async def fake_count(**kwargs):
        return 0

    logs = []

    async def fake_log(*args, **kwargs):
        logs.append((args, kwargs))

    original_count = title_request.db.count_admin_actions_since
    original_log = title_request.db.admin_log
    title_request.db.count_admin_actions_since = fake_count
    title_request.db.admin_log = fake_log
    try:
        bot = Bot()
        handled = await title_request.try_handle(bot, Event(), "给我一个头衔，星河旅人")
        assert handled is True
        assert bot.titles == [
            {
                "group_id": 10001,
                "user_id": 40004,
                "special_title": "星河旅人",
                "duration": -1,
            }
        ]
        assert "已给你设头衔" in str(bot.sent[-1]["message"])
        assert logs

        bot = Bot()
        handled = await title_request.try_handle(bot, Event(), "给我一个帅哥头衔")
        assert handled is True
        assert bot.titles[-1]["special_title"] == "帅哥"
    finally:
        title_request.db.count_admin_actions_since = original_count
        title_request.db.admin_log = original_log

    print("title_request tests: PASS")
