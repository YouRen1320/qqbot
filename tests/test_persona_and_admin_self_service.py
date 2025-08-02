"""人设开关（PERSONA_TRASH_TALK）与管理员自助操作测试。"""

from qqbot_app.plugin import blacklist as bl
from qqbot_app.plugin import self_kick


class _Event:
    group_id = 10001
    user_id = 40004


class _Bot:
    self_id = 30003

    def __init__(self, *, role="member"):
        self.role = role
        self.sent = []
        self.kicks = []
        self.admin_sets = []
        self.titles = []

    async def send_group_msg(self, group_id=None, message=None):
        self.sent.append(str(message))

    async def get_group_member_info(self, group_id=None, user_id=None, no_cache=True):
        return {"role": self.role if user_id == 40004 else "owner"}

    async def get_group_member_list(self, group_id=None):
        return [{"user_id": 30003}, {"user_id": 99999}]

    async def set_group_kick(self, group_id=None, user_id=None, reject_add_request=False):
        self.kicks.append(user_id)

    async def set_group_admin(self, group_id=None, user_id=None, enable=True):
        self.admin_sets.append((user_id, enable))

    async def set_group_special_title(self, group_id=None, user_id=None, special_title="", duration=-1):
        self.titles.append((user_id, special_title))


# —— 人设开关：普通辱骂词输出侧放行，敏感词永远拦截 ——
def test_insult_words_pass_with_trash_talk_enabled(monkeypatch):
    monkeypatch.setattr(
        bl,
        "_OUTPUT_WORDS",
        set(bl._OUTPUT_POLITICS) | set(bl._EUPHEMISMS) | set(bl._PORN_MANUAL),
        raising=False,
    )
    monkeypatch.setattr(
        bl, "_OUTPUT_CN_WORDS", [w for w in bl._OUTPUT_WORDS if any(ord(c) >= 128 for c in w)]
    )
    hit, _ = bl.is_output_blacklisted("你就是个傻逼")
    assert hit is False


def test_sensitive_words_blocked_even_with_trash_talk(monkeypatch):
    monkeypatch.setattr(
        bl,
        "_OUTPUT_WORDS",
        set(bl._OUTPUT_POLITICS) | set(bl._EUPHEMISMS) | set(bl._PORN_MANUAL),
        raising=False,
    )
    monkeypatch.setattr(
        bl, "_OUTPUT_CN_WORDS", [w for w in bl._OUTPUT_WORDS if any(ord(c) >= 128 for c in w)]
    )
    politics_sample = next(iter(bl._OUTPUT_POLITICS))
    hit, _ = bl.is_output_blacklisted(f"说点{politics_sample}的坏话")
    assert hit is True


def test_insult_words_blocked_by_default():
    hit, word = bl.is_output_blacklisted("你就是个傻逼")
    assert hit is True and word


# —— 管理员自踢：self_kick 对配置管理员放行 ——
async def test_admin_self_kick_allowed(monkeypatch):
    self_kick._reset_for_test()

    async def fake_count(**kwargs):
        return 0

    async def fake_allowed(bot, group_id):
        return True

    from qqbot_app.config import get_settings

    admin_qq = get_settings().admin_qq
    assert admin_qq, "测试环境需配置 ADMIN_QQ"

    monkeypatch.setattr(self_kick.db, "count_admin_actions_since", fake_count)
    monkeypatch.setattr(self_kick.management_permissions, "ensure_allowed", fake_allowed)

    bot = _Bot(role="admin")  # 请求者是群管理员（=配置管理员本人）
    event = _Event()
    event.user_id = admin_qq
    await self_kick.try_handle(bot, event, "把我踢了")
    await self_kick.try_handle(bot, event, "确认踢我")
    assert bot.kicks == [admin_qq]


async def test_group_admin_other_than_configured_still_refused(monkeypatch):
    self_kick._reset_for_test()

    async def fake_count(**kwargs):
        return 0

    async def fake_allowed(bot, group_id):
        return True

    from qqbot_app.config import get_settings

    monkeypatch.setattr(self_kick.db, "count_admin_actions_since", fake_count)
    monkeypatch.setattr(self_kick.management_permissions, "ensure_allowed", fake_allowed)

    bot = _Bot(role="admin")
    event = _Event()  # user 40004 不是配置管理员
    assert event.user_id != get_settings().admin_qq
    await self_kick.try_handle(bot, event, "把我踢了")
    await self_kick.try_handle(bot, event, "确认踢我")
    assert bot.kicks == []
    assert "群主/管理员" in bot.sent[-1]


# —— “取消我的管理员头衔”应走降级而不是头衔分支 ——
async def test_cancel_admin_title_routes_to_demotion(monkeypatch):
    from types import SimpleNamespace

    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    from qqbot_app.plugin import admin_management

    class _AdminEvent:
        group_id = 10001
        user_id = 99999
        message_id = 70001
        message = Message([MessageSegment.at(30003), MessageSegment.text("取消我的管理员头衔")])
        original_message = message

        def is_tome(self):
            return True

    class _AdminBot(_Bot):
        async def get_group_member_info(self, group_id=None, user_id=None, no_cache=True):
            return {"role": "owner" if user_id == 30003 else "admin"}

        async def send(self, _event, message):
            self.sent.append(str(message))
            return {"message_id": 1}

    monkeypatch.setattr(
        admin_management,
        "_SETTINGS",
        SimpleNamespace(features=SimpleNamespace(group_tools=True)),
    )
    monkeypatch.setattr(admin_management, "_ACTIONS", frozenset({"mute", "kick", "recall", "title", "admin"}))
    monkeypatch.setattr(admin_management, "_ADMIN_QQ", 99999)
    monkeypatch.setattr(admin_management, "is_group_enabled", lambda _gid: True)

    async def allowed(*_args, **_kwargs):
        return True

    monkeypatch.setattr(admin_management.management_permissions, "ensure_allowed", allowed)

    bot = _AdminBot()
    consumed = await admin_management.try_handle(bot, _AdminEvent(), "取消我的管理员头衔")
    assert consumed is True
    assert bot.admin_sets == [(99999, False)]  # 降级执行
    assert bot.titles == []  # 没被头衔分支截胡
