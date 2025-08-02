"""回群窗口：受害者登记、时效、自动审批与重启重建。"""

import time

from qqbot_app.plugin import rejoin


class RequestEvent:
    sub_type = "add"
    flag = "test-flag-1"

    def __init__(self, group_id: int, user_id: int):
        self.group_id = group_id
        self.user_id = user_id

    async def approve(self, bot):
        bot.approved.append((self.group_id, self.user_id, self.flag))


class Bot:
    self_id = 30003

    def __init__(self):
        self.approved = []
        self.sent = []

    async def send_group_msg(self, **kwargs):
        self.sent.append(kwargs)


def _patch_db(monkeypatch):
    async def fake_log(*args, **kwargs):
        return None

    async def fake_rows(*args, **kwargs):
        return []

    monkeypatch.setattr(rejoin.db, "admin_log", fake_log)
    monkeypatch.setattr(rejoin.db, "admin_actions_rows_since", fake_rows)


async def test_victim_join_request_is_approved(monkeypatch):
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    await rejoin.register_victims(10001, [111, 222])
    bot = Bot()
    assert await rejoin.handle_group_add_request(bot, RequestEvent(10001, 111)) is True
    assert bot.approved == [(10001, 111, "test-flag-1")]
    assert "欢迎回来" in str(bot.sent[0]["message"])


async def test_non_victim_is_not_touched(monkeypatch):
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    await rejoin.register_victims(10001, [111])
    bot = Bot()
    assert await rejoin.handle_group_add_request(bot, RequestEvent(10001, 999)) is False
    assert bot.approved == []


async def test_window_expires_after_48h(monkeypatch):
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    past = time.time() - (rejoin.WINDOW_SEC + 60)
    await rejoin.register_victims(10001, [111], now=past)
    assert rejoin.is_victim(10001, 111) is False
    assert rejoin.is_victim(10001, 111, now=past + 60) is True


async def test_register_is_idempotent(monkeypatch):
    rejoin._reset_for_test()
    _patch_db(monkeypatch)
    first = await rejoin.register_victims(10001, [111, 222])
    second = await rejoin.register_victims(10001, [111, 333])
    assert (first, second) == (2, 1)
