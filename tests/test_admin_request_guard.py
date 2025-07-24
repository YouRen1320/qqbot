from types import SimpleNamespace

import pytest

from qqbot_app.plugin import admin_management


class Bot:
    self_id = "100000002"

    async def send(self, event, message):
        self.sent = str(message)


def event(user_id):
    return SimpleNamespace(
        group_id=100000004, user_id=user_id, message_id=1, message=[], original_message=[]
    )


@pytest.mark.asyncio
async def test_non_config_admin_gets_local_permission_denial(monkeypatch):
    settings = SimpleNamespace(
        admin_qq=100000003,
        features=SimpleNamespace(group_tools=True),
        group_tool_actions=frozenset({"admin"}),
    )
    monkeypatch.setattr(admin_management, "_SETTINGS", settings)
    monkeypatch.setattr(admin_management, "_ADMIN_QQ", 100000003)
    monkeypatch.setattr(admin_management, "_is_called", lambda event, text: True)
    monkeypatch.setattr(admin_management, "is_group_enabled", lambda group_id: True)
    bot = Bot()
    handled = await admin_management.try_handle(bot, event(123456), "给我管理员")
    assert handled is True
    assert "只允许配置管理员" in bot.sent
