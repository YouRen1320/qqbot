"""容器内运行：python /app/plugins/chat/_spam_guard_test.py"""

from qqbot_app.plugin import spam_guard


class Segment:
    def __init__(self, seg_type: str, data: dict):
        self.type = seg_type
        self.data = data


class Event:
    group_id = 10001
    user_id = 20002  # 管理员也必须受罚
    message_id = 123
    time = 1000
    message = [Segment("text", {"text": "  刷屏   内容  "})]


class Bot:
    self_id = 30003

    def __init__(self):
        self.calls = []
        self.sent = []

    async def set_group_ban(self, **kwargs):
        self.calls.append(kwargs)

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)


async def test_spam_guard_policy():
    spam_guard._reset_for_test()

    # 标准化后相同：大小写和连续空白不应绕过。
    msg_a = [Segment("text", {"text": " Test   Message "})]
    msg_b = [Segment("text", {"text": "test message"})]
    assert spam_guard.message_fingerprint(msg_a) == spam_guard.message_fingerprint(msg_b)

    # QQ 图片下载 URL 会刷新，但同一内容的 file 标识稳定。
    image_a = [
        Segment(
            "image",
            {
                "file": "0EE5E0247BFF4F5A85E3A789BA71EBA3.jpg",
                "url": "https://example.test/first",
                "file_size": "41802",
                "sub_type": 1,
            },
        )
    ]
    image_b = [
        Segment(
            "image",
            {
                "file": "0EE5E0247BFF4F5A85E3A789BA71EBA3.jpg",
                "url": "https://example.test/second",
                "file_size": "41802",
                "sub_type": 1,
            },
        )
    ]
    assert spam_guard.message_fingerprint(image_a) == spam_guard.message_fingerprint(image_b)

    # 30 秒内前四条不触发，第五条触发；其他成员发言不重置。
    for i in range(4):
        hit, _ = spam_guard.register_message(1, 2, msg_a, 100 + i)
        assert hit is False
        spam_guard.register_message(1, 99, msg_a, 100 + i)
    hit, _ = spam_guard.register_message(1, 2, msg_b, 104)
    assert hit is True

    # 超过 30 秒不累计。
    spam_guard._reset_for_test()
    for ts in (100, 101, 102, 103, 131):
        hit, _ = spam_guard.register_message(1, 2, msg_a, ts)
    assert hit is False

    # 管理员不豁免，四次处罚依次升级，之后封顶一天。
    spam_guard._reset_for_test()
    bot = Bot()
    counts = iter((0, 1, 2, 3, 4))

    async def fake_count(**kwargs):
        return next(counts)

    async def fake_log(*args, **kwargs):
        return None

    original_count = spam_guard.db.count_admin_actions_since
    original_log = spam_guard.db.admin_log
    spam_guard.db.count_admin_actions_since = fake_count
    spam_guard.db.admin_log = fake_log
    try:
        for expected in (60, 600, 1800, 86400, 86400):
            for _offset in range(5):
                Event.time += 1
                handled = await spam_guard.check_and_punish(bot, Event())
            assert handled is True
            assert bot.calls[-1]["duration"] == expected
            assert "检测到重复刷屏" in bot.sent[-1]["message"]
    finally:
        spam_guard.db.count_admin_actions_since = original_count
        spam_guard.db.admin_log = original_log

    print("spam_guard tests: PASS")
