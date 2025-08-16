"""容器内运行：先 nonebot.init()，再执行本文件。"""

from qqbot_app.plugin import image_moderation as moderation


class Segment:
    def __init__(self, seg_type: str, data: dict):
        self.type = seg_type
        self.data = data


class Sender:
    role = "member"
    card = ""
    nickname = "tester"


class Event:
    group_id = 10001
    user_id = 123456
    message_id = 987
    sender = Sender()
    message = [
        Segment(
            "image",
            {
                "file": "ABCDEF.jpg",
                "url": "https://example.test/image?token=one",
            },
        )
    ]


class Bot:
    self_id = 30003

    def __init__(self, role="member"):
        self.role = role
        self.deleted = []
        self.bans = []
        self.kicks = []
        self.sent = []

    async def get_group_member_info(self, **kwargs):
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


class RoleLookupFailureBot(Bot):
    async def get_group_member_info(self, **kwargs):
        raise RuntimeError("role lookup unavailable")


async def test_image_moderation_policy():
    moderation._reset_for_test()

    parsed = moderation._parse_classification(
        "<think>hidden</think>```json\n"
        '{"unsafe":true,"category":"gore","confidence":0.91,"evidence":"visible"}'
        "\n```"
    )
    assert parsed == moderation.Classification(True, "graphic_violence", 0.91, "visible")

    safe = moderation.Classification(False, "safe", 0.99)
    sexual = moderation.Classification(True, "sexual", 0.93)
    minor = moderation.Classification(True, "minor_sexual", 0.91)
    scam = moderation.Classification(True, "scam", 0.92)
    political = moderation.Classification(True, "political", 0.99)
    assert moderation.decide_action(safe, safe) == "safe"
    assert moderation.decide_action(sexual, minor) == "high"
    assert moderation.decide_action(sexual, scam) == "mismatch"
    assert moderation.decide_action(sexual, None) == "unavailable"
    # Confirmed political matches use the same high-severity action as other confirmed unsafe media.
    assert moderation.decide_action(political, political) == "high"

    candidates = moderation.extract_candidates(Event())
    assert len(candidates) == 1
    changed_url = Event()
    changed_url.message = [
        Segment(
            "image",
            {
                "file": "ABCDEF.jpg",
                "url": "https://example.test/image?token=two",
            },
        )
    ]
    assert candidates[0].fingerprint == moderation.extract_candidates(changed_url)[0].fingerprint
    sticker = Event()
    sticker.message = [
        Segment(
            "image",
            {
                "file": "STICKER.gif",
                "url": "https://example.test/sticker",
                "sub_type": 7,
            },
        )
    ]
    # QQ sticker images stay inside the review boundary; subtype metadata must not bypass moderation.
    sticker_candidates = moderation.extract_candidates(sticker)
    assert len(sticker_candidates) == 1
    assert sticker_candidates[0].url == "https://example.test/sticker"

    counts = iter((0, 1, 2, 0))
    logs = []

    async def fake_count(**kwargs):
        return next(counts)

    async def fake_log(*args, **kwargs):
        logs.append((args, kwargs))

    original_count = moderation.db.count_admin_actions_since
    original_log = moderation.db.admin_log
    moderation.db.count_admin_actions_since = fake_count
    moderation.db.admin_log = fake_log
    try:
        bot = Bot()
        for _ in range(3):
            await moderation._enforce(bot, Event(), candidates[0], sexual, minor)
        assert [item["duration"] for item in bot.bans] == [1800, 3600]
        assert len(bot.kicks) == 1

        # 普通管理员与普通成员使用同一图片处罚规则。
        admin_bot = Bot(role="admin")
        await moderation._enforce(admin_bot, Event(), candidates[0], sexual, minor)
        assert [item["duration"] for item in admin_bot.bans] == [1800]
        assert len(admin_bot.deleted) == 1
        assert "检测到违规图片" in admin_bot.sent[-1]["message"]

        # 群主是 QQ 权限边界，无法由机器人自动处罚。
        owner_bot = Bot(role="owner")
        await moderation._enforce(owner_bot, Event(), candidates[0], sexual, minor)
        assert owner_bot.bans == [] and owner_bot.kicks == [] and owner_bot.deleted == []

        # 无法确认成员角色时必须跳过破坏性动作，不能猜测为普通成员。
        unknown_role_bot = RoleLookupFailureBot()
        await moderation._enforce(unknown_role_bot, Event(), candidates[0], sexual, minor)
        assert unknown_role_bot.bans == []
        assert unknown_role_bot.kicks == []
        assert unknown_role_bot.deleted == []

        # 独立复核不可用时，高置信初审只撤回，不禁言也不计处罚。
        fallback_bot = Bot()
        await moderation._recall_only(
            fallback_bot,
            Event(),
            candidates[0],
            sexual,
            None,
            fallback=True,
        )
        assert len(fallback_bot.deleted) == 1
        assert fallback_bot.bans == [] and fallback_bot.kicks == []
        assert "本次不计入升级处罚次数" in fallback_bot.sent[-1]["message"]
    finally:
        moderation.db.count_admin_actions_since = original_count
        moderation.db.admin_log = original_log

    # 观察模式会实际跑完双模型并留审核日志，但绝不撤回、禁言或阻断看图聊天。
    observed = []

    async def fake_classifier(stage, candidate, group_id):
        return sexual if stage == "initial" else minor

    async def fake_observe_log(*args, **kwargs):
        observed.append((args, kwargs))

    async def fake_materialize(candidate):
        return moderation.ImageCandidate(
            url="",
            fingerprint=candidate.fingerprint,
            data_uri="data:image/png;base64,eA==",
            media_kind=candidate.media_kind,
        )

    original_classifier = moderation._call_classifier
    original_materialize = moderation._materialize
    original_log = moderation.db.admin_log
    original_mode = moderation._OBSERVE_ONLY
    moderation._call_classifier = fake_classifier
    moderation._materialize = fake_materialize
    moderation.db.admin_log = fake_observe_log
    moderation._OBSERVE_ONLY = True
    try:
        observe_bot = Bot()
        blocked = await moderation.check_and_enforce(observe_bot, Event())
        assert blocked is False
        assert observe_bot.deleted == [] and observe_bot.bans == [] and observe_bot.kicks == []
        assert observed[-1][0][3]["mode"] == "observe"
        assert observed[-1][0][3]["decision"] == "high"
    finally:
        moderation._call_classifier = original_classifier
        moderation._materialize = original_materialize
        moderation.db.admin_log = original_log
        moderation._OBSERVE_ONLY = original_mode

    print("image_moderation tests: PASS")
