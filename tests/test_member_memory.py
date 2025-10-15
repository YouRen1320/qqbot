"""成员长期记忆：存储隔离、指令流、提取校验与 prompt 注入测试。"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

from qqbot_app.plugin import db, member_memory
from qqbot_app.plugin.chat_policy import CASUAL_POLICY
from qqbot_app.plugin.prompt_builder import build_chat_messages


@asynccontextmanager
async def memory_database(tmp_path):
    original_db = db._db
    original_persist = db._PERSIST_HISTORY
    original_path = db.DB_PATH
    db._db = None
    db._PERSIST_HISTORY = True
    db.DB_PATH = str(tmp_path / "memory.db")
    await db.init()
    try:
        yield
    finally:
        await db.close()
        db._db = original_db
        db._PERSIST_HISTORY = original_persist
        db.DB_PATH = original_path


class Event:
    group_id = 10001
    user_id = 40004
    sender = None


class AdminEvent:
    group_id = 10001
    user_id = 99999
    sender = None


class Sender:
    def __init__(self, card="", nickname=""):
        self.card = card
        self.nickname = nickname


def _enable_group_memory(monkeypatch):
    monkeypatch.setattr(member_memory, "_GROUP_FEATURE", True)
    monkeypatch.setattr(member_memory, "_ADMIN_QQ", 99999)


class Bot:
    self_id = 30003

    def __init__(self):
        self.sent = []

    async def send_group_msg(self, group_id=None, message=None):
        self.sent.append(str(message))


async def test_store_fetch_isolated_per_group_and_user(tmp_path):
    async with memory_database(tmp_path):
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_member_memory(10001, 50005, "在准备考研", "command")
        await db.store_member_memory(10002, 40004, "只在这个群说过", "command")

        own = await db.fetch_member_memories(10001, 40004)
        assert [m["content"] for m in own] == ["喜欢打羽毛球"]
        assert own[0]["source"] == "command"

        other_user = await db.fetch_member_memories(10001, 50005)
        assert [m["content"] for m in other_user] == ["在准备考研"]

        other_group = await db.fetch_member_memories(10002, 40004)
        assert [m["content"] for m in other_group] == ["只在这个群说过"]


async def test_replace_and_delete_are_scoped_to_owner(tmp_path):
    async with memory_database(tmp_path):
        await db.store_member_memory(10001, 40004, "原始内容", "command")
        await db.store_member_memory(10001, 50005, "别人的记忆", "command")
        foreign_id = (await db.fetch_member_memories(10001, 50005))[0]["id"]

        # 他人的 id 不能被本人改写
        assert await db.replace_member_memory(10001, 40004, foreign_id, "越权改写") is False
        assert (await db.fetch_member_memories(10001, 50005))[0]["content"] == "别人的记忆"

        own = (await db.fetch_member_memories(10001, 40004))[0]
        assert await db.replace_member_memory(10001, 40004, own["id"], "更新后的内容") is True
        assert (await db.fetch_member_memories(10001, 40004))[0]["content"] == "更新后的内容"

        # 关键词删除只作用于 (本群, 本人)
        assert await db.delete_member_memories(10001, 40004, keyword="更新") == 1
        assert await db.fetch_member_memories(10001, 40004) == []
        assert await db.count_member_memories(10001, 50005) == 1


async def test_cap_prunes_oldest_memories(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        monkeypatch.setattr(db, "MEMBER_MEMORY_CAP", 3)
        for i in range(5):
            await db.store_member_memory(10001, 40004, f"记忆第{i}条", "extracted")
            await asyncio.sleep(0)

        stored = await db.fetch_member_memories(10001, 40004)
        assert len(stored) == 3
        assert [m["content"] for m in stored] == ["记忆第4条", "记忆第3条", "记忆第2条"]


async def test_store_command_flow(tmp_path):
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()
        assert await member_memory.try_handle(bot, event, "记住：我喜欢打羽毛球", at_me=True) is True
        assert "记下了" in bot.sent[-1]
        stored = await db.fetch_member_memories(10001, 40004)
        assert [m["content"] for m in stored] == ["我喜欢打羽毛球"]
        assert stored[0]["source"] == "command"


async def test_store_command_requires_at_me(tmp_path):
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()
        assert await member_memory.try_handle(bot, event, "记住：我喜欢打羽毛球", at_me=False) is False
        assert bot.sent == []
        assert await db.count_member_memories(10001, 40004) == 0


async def test_store_command_rejects_secret_and_bad_length(tmp_path):
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()

        assert await member_memory.try_handle(bot, event, "记住：api_key=abc123456", at_me=True) is True
        assert "密钥" in bot.sent[-1]

        assert await member_memory.try_handle(bot, event, "记住：哈", at_me=True) is True
        assert "具体点" in bot.sent[-1]

        assert await member_memory.try_handle(bot, event, "记住：" + "长" * 121, at_me=True) is True
        assert "太长" in bot.sent[-1]

        assert await db.count_member_memories(10001, 40004) == 0


async def test_duplicate_store_is_refused(tmp_path):
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()
        await member_memory.try_handle(bot, event, "记住：我在准备考研", at_me=True)
        assert await member_memory.try_handle(bot, event, "记住：我在准备考研。", at_me=True) is True
        assert "已经记着" in bot.sent[-1]
        assert await db.count_member_memories(10001, 40004) == 1


async def test_list_and_forget_commands(tmp_path):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        bot = Bot()
        event = Event()
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_member_memory(10001, 40004, "在准备考研", "command")

        assert await member_memory.try_handle(bot, event, "我的记忆", at_me=True) is True
        listed = bot.sent[-1]
        assert "喜欢打羽毛球" in listed and "在准备考研" in listed
        assert "1. " in listed and "2. " in listed

        # 关键词删除
        assert await member_memory.try_handle(bot, event, "忘掉：考研", at_me=True) is True
        assert "删了 1 条" in bot.sent[-1]
        assert [m["content"] for m in await db.fetch_member_memories(10001, 40004)] == ["喜欢打羽毛球"]

        # 序号删除
        assert await member_memory.try_handle(bot, event, "忘掉第1条", at_me=True) is True
        assert await db.count_member_memories(10001, 40004) == 0
        assert await member_memory.try_handle(bot, event, "忘掉第9条", at_me=True) is True
        assert "没有第 9 条" in bot.sent[-1]


async def test_forget_all_requires_confirmation(tmp_path):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        bot = Bot()
        event = Event()
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")

        assert await member_memory.try_handle(bot, event, "忘掉我", at_me=True) is True
        assert "60 秒内" in bot.sent[-1]
        assert await db.count_member_memories(10001, 40004) == 1  # 未确认不删

        assert await member_memory.try_handle(bot, event, "算了", at_me=False) is True
        assert await db.count_member_memories(10001, 40004) == 1

        assert await member_memory.try_handle(bot, event, "忘掉我", at_me=True) is True
        assert await member_memory.try_handle(bot, event, "确认清除", at_me=False) is True
        assert "1 条记忆" in bot.sent[-1]
        assert await db.count_member_memories(10001, 40004) == 0


def test_parse_extraction_json_strips_fences():
    assert member_memory._parse_extraction_json('{"new": []}') == {"new": []}
    assert member_memory._parse_extraction_json('```json\n{"new": []}\n```') == {"new": []}
    assert member_memory._parse_extraction_json("随便聊聊") is None
    assert member_memory._parse_extraction_json('["not", "a", "dict"]') is None


async def test_apply_extraction_validates_payload(tmp_path):
    async with memory_database(tmp_path):
        await db.store_member_memory(10001, 40004, "喜欢原神", "extracted")
        await db.store_member_memory(10001, 50005, "别人的记忆", "extracted")
        foreign_id = (await db.fetch_member_memories(10001, 50005))[0]["id"]
        own = (await db.fetch_member_memories(10001, 40004))[0]
        existing = await db.fetch_member_memories(10001, 40004)

        payload = {
            "new": [
                "在准备考研",  # 有效
                "喜欢原神",  # 与已有重复（规范化后相同）
                "api_key=super-secret",  # 密钥
                "x" * 61,  # 超长
            ],
            "updated": [
                {"id": own["id"], "content": "喜欢玩原神，主玩钟离"},  # 有效改写
                {"id": foreign_id, "content": "越权改写"},  # 他人 id
                {"id": 99999, "content": "不存在的 id"},
            ],
        }
        added, updated = await member_memory._apply_extraction(10001, 40004, payload, existing)
        assert (added, updated) == (1, 1)

        stored = await db.fetch_member_memories(10001, 40004)
        contents = [m["content"] for m in stored]
        assert "在准备考研" in contents
        assert "喜欢玩原神，主玩钟离" in contents
        assert "api_key=super-secret" not in contents
        assert (await db.fetch_member_memories(10001, 50005))[0]["content"] == "别人的记忆"


async def test_extract_if_worthwhile_guards_and_cooldown(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        calls = []

        async def fake_completion(messages, **kwargs):
            calls.append((messages, kwargs))
            return '{"new": ["在准备考研"], "updated": []}'

        monkeypatch.setattr(member_memory.ai_client, "chat_completion", fake_completion)

        # 太短不提取
        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "在吗", "在")
        assert calls == []

        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "我最近在准备考研，压力有点大", "加油")
        assert len(calls) == 1
        assert calls[0][1]["profile"] == "memory"  # 用量单独归因，/cost 可见
        assert [m["content"] for m in await db.fetch_member_memories(10001, 40004)] == ["在准备考研"]

        # 冷却期内不再调用
        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "我最近在准备考研，压力有点大", "加油")
        assert len(calls) == 1


def test_memory_profile_resolves_same_transport_as_default():
    from qqbot_app.plugin import ai_client

    assert "memory" in ai_client._PROFILES
    memory_cfg = ai_client._PROFILES["memory"]
    default_cfg = ai_client._PROFILES["default"]
    assert memory_cfg["model"] == default_cfg["model"]
    assert memory_cfg["api_base"] == default_cfg["api_base"]
    assert ai_client._profile_chain("memory")[0] == "memory"


async def test_extract_skips_silently_on_model_failure(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()

        async def fake_completion(messages, **kwargs):
            return None

        monkeypatch.setattr(member_memory.ai_client, "chat_completion", fake_completion)
        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "我最近在准备考研，压力有点大", "加油")
        assert await db.count_member_memories(10001, 40004) == 0


async def test_recall_block_lists_only_own_group_memories(tmp_path):
    async with memory_database(tmp_path):
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_member_memory(10001, 50005, "别人的记忆", "command")
        await db.store_member_memory(10002, 40004, "别的群的记忆", "command")

        assert await member_memory.recall_block(10001, 40004) == "- 喜欢打羽毛球"
        assert await member_memory.recall_block(10001, 50005) == "- 别人的记忆"
        assert await member_memory.recall_block(10002, 40004) == "- 别的群的记忆"


def test_normalize_collapses_punctuation_and_case():
    assert member_memory._normalize("A B！c") == "abc"


def _build_messages(member_memory_block: str) -> list[dict]:
    return build_chat_messages(
        personality="基础人格",
        policy=CASUAL_POLICY,
        gid=100,
        uid=1,
        nick="小明",
        current_text="还记得我吗",
        history=[],
        group_recent=[],
        relationship_hint="当前说话的人是小明。",
        member_memory_block=member_memory_block,
        mood_hint="",
        runtime_facts="",
        moderation_facts=[],
        long_memory=[],
        )


def test_prompt_includes_member_memory_block():
    system_prompt = _build_messages("- 喜欢打羽毛球\n- 在准备考研")[0]["content"]
    assert "长期记忆" in system_prompt
    assert "喜欢打羽毛球" in system_prompt
    assert "不要向其他人转述" in system_prompt


def test_prompt_omits_memory_block_when_empty():
    assert "长期记忆" not in _build_messages("  ")[0]["content"]


async def test_group_memory_isolated_per_group(tmp_path):
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "上次水群大赛冠军是老王", "extracted")
        await db.store_group_memory(10002, "别的群的记忆", "extracted")

        stored = await db.fetch_group_memories(10001)
        assert [m["content"] for m in stored] == ["上次水群大赛冠军是老王"]
        assert await db.count_group_memories(10002) == 1


async def test_group_cap_prunes_only_extracted_rows(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        monkeypatch.setattr(db, "GROUP_EXTRACTED_CAP", 3)
        await db.store_group_memory(10001, "管理员定的群约定", "admin")
        for i in range(5):
            await db.store_group_memory(10001, f"提取记忆{i}", "extracted")
            await asyncio.sleep(0)

        stored = await db.fetch_group_memories(10001)
        sources = [m["source"] for m in stored]
        assert "admin" in sources  # admin 行不参与自动裁剪
        extracted = [m["content"] for m in stored if m["source"] == "extracted"]
        assert len(extracted) == 3
        assert extracted == ["提取记忆4", "提取记忆3", "提取记忆2"]


async def test_group_replace_rejects_admin_rows(tmp_path):
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "提取的旧梗", "extracted")
        admin_row = await db.fetch_group_memories(10001)
        await db.store_group_memory(10001, "管理员定的群约定", "admin")
        rows = await db.fetch_group_memories(10001)
        admin_id = next(m["id"] for m in rows if m["source"] == "admin")
        extracted_id = next(m["id"] for m in rows if m["source"] == "extracted")
        del admin_row

        assert await db.replace_group_memory(10001, admin_id, "越权改写") is False
        assert (await db.fetch_group_memories(10001))[0]["content"] in {
            "管理员定的群约定",
            "提取的旧梗",
        }

        assert await db.replace_group_memory(10001, extracted_id, "改写后的梗") is True
        contents = {m["content"] for m in await db.fetch_group_memories(10001)}
        assert "改写后的梗" in contents and "管理员定的群约定" in contents


async def test_group_store_command_is_admin_only(tmp_path, monkeypatch):
    _enable_group_memory(monkeypatch)
    async with memory_database(tmp_path):
        member_bot, admin_bot = Bot(), Bot()

        # 普通成员：拒绝并消费，不入库
        assert await member_memory.try_handle(member_bot, Event(), "群记：每周五组织水友赛", at_me=True) is True
        assert "管理员" in member_bot.sent[-1]
        assert await db.count_group_memories(10001) == 0

        # 管理员：入库 + 审计
        assert await member_memory.try_handle(admin_bot, AdminEvent(), "群记：每周五组织水友赛", at_me=True) is True
        assert "全群可见" in admin_bot.sent[-1]
        stored = await db.fetch_group_memories(10001)
        assert [m["content"] for m in stored] == ["每周五组织水友赛"]
        assert stored[0]["source"] == "admin"


async def test_group_forget_commands(tmp_path, monkeypatch):
    _enable_group_memory(monkeypatch)
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        bot = Bot()
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")
        await db.store_group_memory(10001, "上次比赛冠军是老王", "extracted")

        # 普通成员触发群级管理指令被拒绝
        assert await member_memory.try_handle(bot, Event(), "群忘掉：比赛", at_me=True) is True
        assert "管理员" in bot.sent[-1]
        assert await db.count_group_memories(10001) == 2

        # 管理员按关键词删
        admin_bot = Bot()
        assert await member_memory.try_handle(admin_bot, AdminEvent(), "群忘掉：比赛", at_me=True) is True
        assert "删了 1 条" in admin_bot.sent[-1]
        assert await db.count_group_memories(10001) == 1

        # 全删需要两步确认
        assert await member_memory.try_handle(admin_bot, AdminEvent(), "群忘掉全部", at_me=True) is True
        assert "60 秒内" in admin_bot.sent[-1]
        assert await db.count_group_memories(10001) == 1
        assert await member_memory.try_handle(admin_bot, AdminEvent(), "确认清除", at_me=False) is True
        assert await db.count_group_memories(10001) == 0


async def test_group_list_and_self_forget(tmp_path, monkeypatch):
    _enable_group_memory(monkeypatch)
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        bot = Bot()
        await db.store_group_memory(10001, "上次比赛冠军是小火苗", "extracted")
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")

        assert await member_memory.try_handle(bot, Event(), "群的记忆", at_me=True) is True
        assert "小火苗" in bot.sent[-1] and "水友赛" in bot.sent[-1]

        event = Event()
        event.sender = Sender(card="小火苗")
        assert await member_memory.try_handle(bot, event, "忘掉群里提到我的", at_me=True) is True
        assert "提到了你" in bot.sent[-1]
        assert await db.count_group_memories(10001) == 2  # 未确认不删

        assert await member_memory.try_handle(bot, event, "确认清除", at_me=False) is True
        assert "已删掉提到你的 1 条" in bot.sent[-1]
        remaining = [m["content"] for m in await db.fetch_group_memories(10001)]
        assert remaining == ["每周五组织水友赛"]


async def test_group_self_forget_needs_card(tmp_path, monkeypatch):
    _enable_group_memory(monkeypatch)
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()
        event.sender = Sender(card="", nickname="")
        assert await member_memory.try_handle(bot, event, "忘掉群里提到我的", at_me=True) is True
        assert "名片" in bot.sent[-1]


async def test_group_apply_extraction_protects_admin_rows(tmp_path):
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "管理员定的群约定", "admin")
        await db.store_group_memory(10001, "旧梗", "extracted")
        rows = await db.fetch_group_memories(10001)
        admin_id = next(m["id"] for m in rows if m["source"] == "admin")
        extracted_id = next(m["id"] for m in rows if m["source"] == "extracted")

        payload = {
            "new": ["上周五水友赛圆满结束", "旧梗"],  # 第二条与已有重复
            "updated": [
                {"id": extracted_id, "content": "群内热门梗：绷不住了"},  # 有效改写
                {"id": admin_id, "content": "越权改写管理员条目"},  # admin 行不可改
            ],
        }
        added, updated = await member_memory._apply_group_extraction(10001, payload, rows)
        assert (added, updated) == (1, 1)

        contents = {m["content"] for m in await db.fetch_group_memories(10001)}
        assert "上周五水友赛圆满结束" in contents
        assert "群内热门梗：绷不住了" in contents
        assert "管理员定的群约定" in contents
        assert "越权改写管理员条目" not in contents


async def test_group_extract_cooldown_and_gate(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        member_memory.state.group_recent.clear()
        member_memory.state.group_recent[10001].extend(
            [
                {"nick": "老王", "content": "周五水友赛报名截止了啊", "uid": 1, "ts": 1.0},
                {"nick": "小李", "content": "我报名了", "uid": 2, "ts": 2.0},
            ]
        )
        calls = []

        async def fake_completion(messages, **kwargs):
            calls.append(messages)
            return '{"new": ["上周五水友赛圆满结束"], "updated": []}'

        monkeypatch.setattr(member_memory.ai_client, "chat_completion", fake_completion)

        # 开关关闭时不提取
        monkeypatch.setattr(member_memory, "_GROUP_FEATURE", False)
        await member_memory.extract_group_if_worthwhile(10001, "上周五的水友赛谁赢了来着", "老王赢了")
        assert calls == []

        monkeypatch.setattr(member_memory, "_GROUP_FEATURE", True)
        await member_memory.extract_group_if_worthwhile(10001, "上周五的水友赛谁赢了来着", "老王赢了")
        assert len(calls) == 1
        # 现场上下文进入提取 prompt，帮助识别群级事实
        assert any("周五水友赛报名截止" in str(m) for m in calls[0])
        # 群级冷却期内不再调用
        await member_memory.extract_group_if_worthwhile(10001, "上周五的水友赛谁赢了来着", "老王赢了")
        assert len(calls) == 1


async def test_recall_group_block_scoped_to_group(tmp_path):
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")
        await db.store_group_memory(10002, "别的群的记忆", "extracted")
        assert await member_memory.recall_group_block(10001) == "- 每周五组织水友赛"
        assert await member_memory.recall_group_block(10002) == "- 别的群的记忆"


def test_prompt_includes_group_memory_block():
    messages = build_chat_messages(
        personality="基础人格",
        policy=CASUAL_POLICY,
        gid=100,
        uid=1,
        nick="小明",
        current_text="咱们群上次活动是啥时候",
        history=[],
        group_recent=[],
        relationship_hint="",
        member_memory_block="",
        group_memory_block="- 每周五组织水友赛",
        mood_hint="",
        runtime_facts="",
        moderation_facts=[],
        long_memory=[],
        )
    system_prompt = messages[0]["content"]
    assert "共同记忆" in system_prompt
    assert "每周五组织水友赛" in system_prompt
    assert "不向其他群透露" in system_prompt


async def test_memory_stats_merges_both_tables(tmp_path):
    async with memory_database(tmp_path):
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_member_memory(10001, 50005, "在准备考研", "extracted")
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")
        await db.store_group_memory(10001, "上次比赛冠军是老王", "extracted")
        # 只有群级数据的群也要出现
        await db.store_group_memory(10002, "别的群的记忆", "extracted")

        stats = await db.memory_stats()
        by_gid = {s["group_id"]: s for s in stats}
        assert set(by_gid) == {10001, 10002}
        first = by_gid[10001]
        assert first["member_rows"] == 2 and first["member_people"] == 2
        assert first["group_rows"] == 2 and first["group_admin_rows"] == 1
        assert first["member_latest"] > 0 and first["group_latest"] > 0
        second = by_gid[10002]
        assert second["member_rows"] == 0 and second["group_rows"] == 1


async def test_recent_member_memories_uses_last_nick_with_fallback(tmp_path):
    async with memory_database(tmp_path):
        await db.observe_user(10001, 40004, "小火苗", time.time())
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_member_memory(10001, 50005, "在准备考研", "extracted")

        rows = await db.recent_member_memories(10001, limit=10)
        by_uid = {r["user_id"]: r for r in rows}
        assert by_uid[40004]["nick"] == "小火苗"
        assert by_uid[50005]["nick"] == "50005"  # 无社交身份时回退为 QQ 号


async def test_memory_stats_overview_and_sample_text(tmp_path, monkeypatch):
    _enable_group_memory(monkeypatch)
    async with memory_database(tmp_path):
        await db.observe_user(10001, 40004, "小火苗", time.time())
        await db.store_member_memory(10001, 40004, "喜欢打羽毛球", "command")
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")

        overview = await member_memory._memory_stats_overview()
        assert "10001" in overview
        assert "个人 1人/1条" in overview
        assert "群级 1条(admin 1)" in overview

        sample = await member_memory._memory_stats_sample(10001)
        assert "[小火苗] 喜欢打羽毛球" in sample
        assert "每周五组织水友赛 (admin," in sample


async def test_memory_stats_overview_without_group_feature(tmp_path, monkeypatch):
    monkeypatch.setattr(member_memory, "_GROUP_FEATURE", False)
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")
        overview = await member_memory._memory_stats_overview()
        assert "群级" not in overview
        sample = await member_memory._memory_stats_sample(10001)
        assert "共同记忆" not in sample


async def test_empty_and_malformed_commands_are_not_consumed(tmp_path):
    async with memory_database(tmp_path):
        bot = Bot()
        event = Event()
        assert await member_memory.try_handle(bot, event, "记住：  ", at_me=True) is False
        assert await member_memory.try_handle(bot, event, "忘掉第0004条", at_me=True) is False
        assert await member_memory.try_handle(bot, event, "群记：", at_me=True) is False
        assert bot.sent == []


async def test_failed_extraction_still_consumes_cooldown(tmp_path, monkeypatch):
    async with memory_database(tmp_path):
        member_memory._reset_for_test()
        calls = []

        async def flaky_completion(messages, **kwargs):
            calls.append(messages)
            return None

        monkeypatch.setattr(member_memory.ai_client, "chat_completion", flaky_completion)
        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "我最近在准备考研，压力有点大", "加油")
        await member_memory.extract_if_worthwhile(10001, 40004, "小明", "我最近在准备考研，压力有点大", "加油")
        assert len(calls) == 1  # 失败也占冷却，防止失败重试风暴
