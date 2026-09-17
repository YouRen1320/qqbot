"""Initialize NoneBot and deterministic, non-secret settings for tests."""

import os

import nonebot
import pytest

os.environ.setdefault("ENABLED_GROUPS", "10001")
os.environ.setdefault("ADMIN_QQ", "99999")
os.environ.setdefault("AI_PRIMARY_API_KEY", "test-key")
os.environ.setdefault("QQBOT_STRICT_CONFIG", "false")

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init()


@pytest.fixture(autouse=True)
def _allow_synthetic_outbound_groups(monkeypatch):
    """Most unit fixtures use invented group IDs; gateway policy has focused tests."""
    from qqbot_app.plugin import outbound

    monkeypatch.setattr(outbound, "is_group_enabled", lambda _group_id: True)
