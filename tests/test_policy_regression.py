"""容器内回归测试：审核策略、人设、代码发送和欢迎合并。"""

import base64
import time

from qqbot_app import plugin as chat
from qqbot_app.plugin import (
    ad_guard,
    blacklist,
    db,
    group_events,
    image_gen,
    output_filter,
    personality,
    tox_guard,
)


class Event:
    group_id = 10001
    user_id = 20002
    message_id = 9001
    time = int(time.time())


class Bot:
    self_id = 30003

    def __init__(self):
        self.deleted = []
        self.bans = []
        self.kicks = []
        self.sent = []
        self.api_calls = []

    async def get_group_member_info(self, **kwargs):
        return {"role": "admin"}

    async def call_api(self, api, **kwargs):
        self.api_calls.append((api, kwargs))
        if api == "delete_msg":
            self.deleted.append(kwargs)
        return {"status": "ok"}

    async def set_group_ban(self, **kwargs):
        self.bans.append(kwargs)

    async def set_group_kick(self, **kwargs):
        self.kicks.append(kwargs)

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)

    async def send(self, event, message):
        self.sent.append({"event": event, "message": message})
        return {"message_id": 1}


async def test_policy_regressions():
    # 广告需要招揽词和联系方式组合，普通游戏讨论不误判。
    assert ad_guard.check_ad("优惠代练限时接单，请进群：1000000001")[0]
    assert ad_guard.check_ad("天地6r，要塞6r手打12，秘境包月8.88r，群号100000006免费团本")[0]
    assert ad_guard.check_ad("接新区开荒 周胜更多，有意私聊，聊天记录可现截")[0]
    assert not ad_guard.check_ad("今晚打游戏和排位，谁一起？")[0]
    assert not ad_guard.check_ad("新区开荒缺一人，有意一起玩的群里说")[0]

    # 单个普通辱骂不再进入严格黑名单；露骨违法文字仍按原规则处罚。
    assert not blacklist.is_blacklisted("这傻逼一直贴")[0]
    assert blacklist.is_blacklisted("操你妈")[0]
    assert tox_guard.is_targeted_abuse("这傻逼一直贴")[0]
    assert tox_guard.is_targeted_abuse("傻逼！")[0]
    assert tox_guard.is_targeted_abuse("傻 b！")[0]
    assert tox_guard.is_targeted_abuse("脑残吧", explicit_target=True)[0]
    assert tox_guard.find_severe_abuse("你 妈 死 了")[0]
    assert tox_guard.find_severe_abuse("n m s l")[0]
    assert tox_guard.find_severe_abuse("我开盒你")[0]
    assert not tox_guard.find_severe_abuse("讨论司马懿")[0]

    # 输出过滤继续拦截针对个人的辱骂；自然化重构不得削弱安全边界。
    assert blacklist.is_output_blacklisted("你这傻逼操作真给我看笑了")[0]
    assert blacklist.is_output_blacklisted("操你妈")[0]

    # 生图端点同时兼容 https://host 和 https://host/v1 两种常见 base 写法。
    original_image_base = image_gen.IMAGE_GEN_BASE_URL
    try:
        image_gen.IMAGE_GEN_BASE_URL = "https://images.example.test"
        assert image_gen._image_api_endpoint("images/generations").endswith("/v1/images/generations")
        image_gen.IMAGE_GEN_BASE_URL = "https://images.example.test/v1"
        assert image_gen._image_api_endpoint("images/generations").endswith("/v1/images/generations")
        assert "/v1/v1/" not in image_gen._image_api_endpoint("images/generations")
    finally:
        image_gen.IMAGE_GEN_BASE_URL = original_image_base

    # 前两次针对性辱骂只撤回，第三次进入统一处罚；管理员同样受罚。
    tox_guard._reset_for_test()
    bot = Bot()
    records = []

    async def fake_log(group_id, actor_qq, tool, args, success, msg=""):
        if success:
            records.append({"tool": tool, "group_id": group_id, "args": args})

    async def fake_count(tool, group_id, since_ts, arg_key=None, arg_value=None):
        return sum(
            1
            for row in records
            if row["tool"] == tool
            and row["group_id"] == group_id
            and (arg_key is None or row["args"].get(arg_key) == arg_value)
        )

    original_log = db.admin_log
    original_count = db.count_admin_actions_since
    db.admin_log = fake_log
    db.count_admin_actions_since = fake_count
    try:
        for index in range(3):
            Event.message_id = 9001 + index
            Event.time += 1
            assert await tox_guard.check_and_handle(bot, Event(), "这个傻逼一直贴", "测试管理员")
        assert len(bot.deleted) == 3
        assert [item["duration"] for item in bot.bans] == [600]
        assert "持续针对性辱骂" in bot.sent[-1]["message"]
    finally:
        db.admin_log = original_log
        db.count_admin_actions_since = original_count

    # 代码清洗必须保留乘号和代码围栏，AI 身份说明也不能再被剥掉。
    source = "```javascript\nconst x = Math.random()*cols;\nconst y = s.x*box;\n```"
    assert output_filter.clean(source) == source
    assert output_filter.clean("我是群里的 AI 助手。") == "我是群里的 AI 助手。"

    # 长代码跨设备使用 base64 群文件上传，不传服务端本地路径。
    code = (
        "```html\n<!DOCTYPE html>\n<script>\n" + ("const x = Math.random()*cols;\n" * 40) + "</script>\n```"
    )
    file_bot = Bot()
    await chat._send_segments(file_bot, Event(), code, at_me=True, sender_uid=1)
    api, args = file_bot.api_calls[-1]
    assert api == "upload_group_file"
    assert args["file"].startswith("base64://")
    decoded = base64.b64decode(args["file"].removeprefix("base64://")).decode()
    assert "Math.random()*cols" in decoded
    assert args["name"].endswith(".html")

    # 批量入群只发送一条合并欢迎。
    welcome_bot = Bot()
    original_enabled = group_events.is_group_enabled
    original_can_reply = group_events.can_reply
    original_batch = group_events.WELCOME_BATCH_SEC
    group_events.is_group_enabled = lambda gid: True
    group_events.can_reply = lambda gid: (True, "")
    group_events.WELCOME_BATCH_SEC = 0
    group_events._welcome_pending[Event.group_id] = {1, 2, 3}
    try:
        await group_events._flush_welcome(welcome_bot, Event.group_id)
        assert len(welcome_bot.sent) == 1
        assert "3 位新成员" in str(welcome_bot.sent[0]["message"])
    finally:
        group_events.is_group_enabled = original_enabled
        group_events.can_reply = original_can_reply
        group_events.WELCOME_BATCH_SEC = original_batch
        group_events._welcome_pending.clear()
        group_events._welcome_tasks.clear()

    prompt = personality.PERSONALITY
    assert personality.PROFILE.display_name in prompt
    assert "外表像野猴，脑子得在线" in prompt
    assert "先把事解决" in prompt
    assert "不知道就说不知道" in prompt
    assert "【绝对边界】" not in prompt
    assert "不要为了维持“懂王”形象硬编" in prompt
    assert "火气更重" not in prompt
    assert "全栈" not in prompt and "程序员" not in prompt

    # Calling the configured character by name is deterministic even when passive chat is disabled.
    assert chat._should_speak("小火猴在吗", at_me=False)
    assert chat._should_speak("猴哥来看看", at_me=False)

    print("policy regression tests: PASS")
