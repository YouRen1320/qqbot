"""Direct UID association, real async cancellation, API budgets and card boundaries."""

from __future__ import annotations

import asyncio
import io
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.genshin_accounts import GenshinAccountService
from qqbot_app.community.genshin_client import (
    MAX_RESPONSE_BYTES,
    EnkaClient,
    GenshinError,
    load_catalog,
    parse_showcase,
    validate_uid,
)
from qqbot_app.community.genshin_repository import GenshinRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.privacy import PrivacyService
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.genshin_cards import genshin_card_text, render_genshin_card

UID = "123456789"
OTHER_UID = "198765432"
T0 = 1_792_080_000.0


class Clock:
    now = T0

    def __call__(self):
        return self.now


def payload(signature: str = "old-signature", uid: str = UID) -> dict:
    names = load_catalog()["names"]

    def name_hash(name):
        return next(key for key, value in names.items() if value == name)

    meta = load_catalog()["characters"]["10000052"]
    order = meta["skill_order"]
    return {
        "uid": uid, "ttl": 60, "owner": {"secret": "provider-secret"},
        "playerInfo": {
            "nickname": "测试旅行者", "signature": signature, "level": 60, "worldLevel": 9,
            "finishAchievementNum": 799, "towerFloorIndex": 12, "towerLevelIndex": 3,
            "showAvatarInfoList": [{"avatarId": 10000052, "level": 90}],
        },
        "avatarInfoList": [{
            "avatarId": 10000052, "propMap": {"4001": {"val": "90"}},
            "talentIdList": [521, 522],
            "fightPropMap": {"2000": 20000, "2001": 1800, "2002": 850, "28": 120,
                             "20": .655, "22": 1.327, "23": 2.654, "41": .466},
            "skillLevelMap": {str(key): 7 for key in order},
            "proudSkillExtraLevelMap": {str(meta["proud_map"][str(order[0])]): 3},
            "equipList": [
                {"itemId": 13509, "weapon": {"level": 90, "affixMap": {"113509": 0}},
                 "flat": {"nameTextMapHash": name_hash("薙草之稻光"), "itemType": "ITEM_WEAPON"}},
                *[{
                    "itemId": 1234, "reliquary": {"level": 21},
                    "flat": {"setNameTextMapHash": name_hash("绝缘之旗印"), "equipType": slot,
                             "reliquaryMainstat": {"mainPropId": "FIGHT_PROP_ATTACK_PERCENT", "statValue": 46.6},
                             "reliquarySubstats": [{"appendPropId": "FIGHT_PROP_CRITICAL", "statValue": 7.8},
                                                   {"appendPropId": "FIGHT_PROP_ELEMENT_MASTERY", "statValue": 23}]},
                } for slot in ("EQUIP_BRACER", "EQUIP_NECKLACE", "EQUIP_SHOES", "EQUIP_RING", "EQUIP_DRESS")],
            ],
        }],
    }


class Provider:
    def __init__(self, clock):
        self.clock = clock
        self.data = payload()
        self.requests: list[httpx.Request] = []

    async def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(200, json=self.data)


@asynccontextmanager
async def account_database(tmp_path):
    original = (db._db, db.DB_PATH, db._PERSIST_HISTORY, db._write_lock)
    if db._db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "accounts.db")
    db._PERSIST_HISTORY = False
    db._write_lock = asyncio.Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        clock = Clock()
        repo = GenshinRepository()
        core = CommunityRepository()
        privacy = PrivacyService(core, AuditService(core))
        provider = Provider(clock)
        client = EnkaClient(repo, transport=httpx.MockTransport(provider), clock=clock)
        service = GenshinAccountService(repo, client, privacy, clock=clock, enabled=lambda: True)
        privacy.register_clear_hook(service.clear_user_data)
        privacy.register_update_hook(service.apply_privacy_update)
        privacy.register_export_hook("genshin_account", service.export_user_data)
        yield SimpleNamespace(repo=repo, core=core, service=service, client=client,
                              provider=provider, privacy=privacy, clock=clock)
    finally:
        await db.close()
        db._db, db.DB_PATH, db._PERSIST_HISTORY, db._write_lock = original


async def bind(env, group_id=10001, user_id=20001, uid=UID):
    reply = await env.service.bind_account(group_id, user_id, uid)
    assert "已绑定" in reply.text
    env.provider.data = payload(uid=uid)
    # Existing cache/privacy tests deliberately load a card after association.
    await env.service.account_view(group_id, user_id)
    return reply


@pytest.mark.parametrize("value", ["", "123", "000000000", "１２３４５６７８９", "123456789/", "https://localhost", "12345678901", "123456789\n"])
def test_uid_rejects_non_game_identifiers_and_urls(value):
    with pytest.raises(GenshinError):
        validate_uid(value)


def test_uid_accepts_current_nine_and_ten_digit_formats():
    assert validate_uid("123456789") == "123456789"
    assert validate_uid("1800000000") == "1800000000"


def test_exact_commands_keep_existing_quiz_and_chat_intact():
    commands = {
        "原神绑定 123456789": ("bind", {"uid": UID}), "原神验证": ("help", {}),
        "我的原神": ("profile", {}), "原神面板 雷电将军": ("panel", {"character_name": "雷电将军"}),
        "原神刷新": ("refresh", {}), "原神解绑": ("unbind", {}), "原神绑定状态": ("status", {}),
        "原神帮助": ("help", {}), "原神绑定": ("help", {}),
    }
    for text, (action, args) in commands.items():
        for prefix in ("", "/", "／"):
            command = parse_community_command(prefix + text)
            assert command.namespace == "genshin_account" and command.action == action and command.args == args
    for text in ("我想绑定原神账号", "我的原神账号很强", "原神验证有用吗", "帮我看看原神面板", "原神解绑啦"):
        command = parse_community_command(text)
        assert command is None or command.namespace != "genshin_account"
    assert parse_community_command("原神抢答").namespace == "genshin_quiz"
    assert parse_community_command("原神老婆").namespace == "waifu"
    assert parse_community_command("原神绑定 https://localhost").namespace == "genshin_account"
    assert parse_community_command("/原神面板 " + "字" * 100).action == "invalid"


def test_live_field_shapes_are_converted_without_raw_signature_or_owner():
    sample = payload("sensitive-signature")
    snapshot = parse_showcase(sample, UID, now=T0)
    character = snapshot.profile["characters"][0]
    assert character["name"] == "雷电将军" and character["constellation"] == 2
    assert character["talents"][0] == 10
    assert character["weapon"]["refinement"] == 1
    assert character["artifacts"][0]["level"] == 20
    assert character["artifacts"][0]["main"]["value"] == 46.6
    assert character["artifacts"][0]["subs"][0]["value"] == 7.8
    assert "sensitive-signature" not in repr(snapshot)
    assert "provider-secret" not in json.dumps(snapshot.profile)


def test_unknown_character_and_hostile_numbers_do_not_break_whole_profile():
    sample = payload()
    raw = sample["avatarInfoList"][0]
    raw["avatarId"] = 99999991
    raw["fightPropMap"]["2001"] = float("nan")
    raw["fightPropMap"]["2002"] = float("inf")
    raw["fightPropMap"]["20"] = "not-a-number"
    parsed = parse_showcase(sample, UID, now=T0)
    character = parsed.profile["characters"][0]
    assert character["name"] == "角色 #99999991"
    assert "2001" not in character["stats"] and "2002" not in character["stats"]
    json.dumps(parsed.profile, allow_nan=False)


@pytest.mark.asyncio
async def test_binding_view_alias_refresh_unbind_and_no_credentials(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        assert len(env.provider.requests) == 1
        request = env.provider.requests[0]
        assert str(request.url) == f"https://enka.network/api/uid/{UID}"
        assert "Cookie" not in request.headers and "Xiaohuohou" in request.headers["User-Agent"]
        rows = await db.fetch_all("SELECT * FROM genshin_bindings")
        assert rows[0][2] == UID
        view = await env.service.account_view(10001, 20001, character_name="雷神")
        assert view.character["name"] == "雷电将军" and view.guard()
        with pytest.raises(GenshinError, match="缓存"):
            await env.service.account_view(10001, 20001, refresh=True)
        assert len(env.provider.requests) == 1
        env.clock.now += 61
        env.provider.data["playerInfo"]["nickname"] = "更新后的名字"
        refreshed = await env.service.account_view(10001, 20001, refresh=True)
        assert refreshed.binding.snapshot["nickname"] == "更新后的名字"
        assert len(env.provider.requests) == 2
        await env.service.unbind(10001, 20001)
        assert not view.guard() and await env.repo.get_binding(10001, 20001) is None
        assert UID not in env.client._cache
        with pytest.raises(GenshinError, match="没有绑定"):
            await env.service.account_view(10001, 20001)


@pytest.mark.asyncio
async def test_one_command_saves_uid_without_network_signature_or_challenge(tmp_path):
    async with account_database(tmp_path) as env:
        env.provider.data["playerInfo"]["signature"] = None
        reply = await env.service.bind_account(10001, 20001, UID)
        assert "已绑定" in reply.text and "XHH-" not in reply.text
        assert not env.provider.requests and reply.guard()
        binding = await env.repo.get_binding(10001, 20001)
        assert binding.uid == UID and binding.bound_at == T0 and binding.snapshot == {}
        assert (await db.fetch_one("SELECT COUNT(*) FROM genshin_binding_challenges"))[0] == 0
        status = await env.service.binding_status(10001, 20001)
        assert UID in status.text and "待验证" not in status.text


@pytest.mark.asyncio
async def test_binding_survives_unavailable_provider_and_process_restart(tmp_path):
    async with account_database(tmp_path) as env:
        env.client._transport = httpx.MockTransport(lambda _: httpx.Response(503))
        await env.service.bind_account(10001, 20001, UID)
        with pytest.raises(GenshinError, match="不可用"):
            await env.service.account_view(10001, 20001)
        assert (await env.repo.get_binding(10001, 20001)).uid == UID
        restarted = GenshinAccountService(env.repo, EnkaClient(env.repo), env.privacy,
                                         clock=env.clock, enabled=lambda: True)
        assert UID in (await restarted.binding_status(10001, 20001)).text


@pytest.mark.asyncio
async def test_same_uid_is_idempotent_without_budget_charge_or_cache_loss(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        before = await env.repo.get_binding(10001, 20001)
        usage = await db.fetch_one("SELECT COUNT(*) FROM community_media_usage WHERE action_type='genshin_bind'")
        reply = await env.service.bind_account(10001, 20001, UID)
        assert reply.guard()
        assert await env.repo.get_binding(10001, 20001) == before
        assert await db.fetch_one("SELECT COUNT(*) FROM community_media_usage WHERE action_type='genshin_bind'") == usage
        assert len(env.provider.requests) == 1


@pytest.mark.asyncio
async def test_direct_rebind_replaces_only_one_row_and_revokes_old_ready_card(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        old_card = await env.service.account_view(10001, 20001)
        env.clock.now += 16
        reply = await env.service.bind_account(10001, 20001, OTHER_UID)
        assert reply.guard() and not old_card.guard()
        current = await env.repo.get_binding(10001, 20001)
        assert current.uid == OTHER_UID and current.snapshot == {}
        assert current.binding_id != old_card.binding.binding_id
        assert (await db.fetch_one("SELECT COUNT(*) FROM genshin_bindings"))[0] == 1
        assert len(env.provider.requests) == 1


@pytest.mark.asyncio
async def test_invalid_or_throttled_rebind_retains_original_account(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        current = await env.repo.get_binding(10001, 20001)
        with pytest.raises(GenshinError, match="UID"):
            await env.service.bind_account(10001, 20001, "https://example.test")
        with pytest.raises(GenshinError, match="频繁"):
            await env.service.bind_account(10001, 20001, OTHER_UID)
        assert await env.repo.get_binding(10001, 20001) == current
        await env.service.unbind(10001, 20001)
        with pytest.raises(GenshinError, match="频繁"):
            await env.service.bind_account(10001, 20001, OTHER_UID)
        assert await env.repo.get_binding(10001, 20001) is None


@pytest.mark.asyncio
async def test_legacy_pending_requests_cleared_without_changing_existing_binding(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        existing = await env.repo.get_binding(10001, 20001)
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """INSERT INTO genshin_binding_challenges
                   (group_id,user_id,uid,challenge_id,signature_hash,created_at,expires_at)
                   VALUES (10001,20001,?,'legacy','obsolete-hash',?,?)""", (OTHER_UID,T0,T0+1800),
            )
            await connection.execute("DELETE FROM community_schema_migrations WHERE version=18")
        assert await run_migrations(now=T0+1) == (18,)
        assert (await db.fetch_one("SELECT COUNT(*) FROM genshin_binding_challenges"))[0] == 0
        assert await env.repo.get_binding(10001, 20001) == existing
        assert await run_migrations(now=T0+2) == ()


@pytest.mark.asyncio
async def test_same_qq_different_groups_and_different_users_are_isolated(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        with pytest.raises(GenshinError, match="没有绑定"):
            await env.service.account_view(10002, 20001)
        with pytest.raises(GenshinError, match="没有绑定"):
            await env.service.account_view(10001, 20002)
        env.clock.now += 61
        await bind(env, group_id=10002, uid=OTHER_UID)
        await env.privacy.clear_derived_profile(10001, 20001)
        assert await env.repo.get_binding(10001, 20001) is None
        assert (await env.repo.get_binding(10002, 20001)).uid == OTHER_UID
        export = (await env.privacy.export_user_data(10001, 20001))["genshin_account"]
        assert export == {"binding": None}


@pytest.mark.asyncio
async def test_privacy_export_excludes_signature_and_visibility_revokes_ready_reply(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        view = await env.service.account_view(10001, 20001)
        exported = await env.privacy.export_user_data(10001, 20001)
        serialized = json.dumps(exported)
        assert UID in serialized and "old-signature" not in serialized and "signature_hash" not in serialized
        assert exported["genshin_account"]["binding"]["bound_at"] == T0
        assert "verified_at" not in serialized and "pending" not in exported["genshin_account"]
        await env.privacy.update(10001, 20001, {"allow_profile_card": False})
        assert not view.guard() and (await env.repo.get_binding(10001, 20001)).snapshot == {}
        before = len(env.provider.requests)
        with pytest.raises(GenshinError, match="关闭"):
            await env.service.account_view(10001, 20001)
        assert len(env.provider.requests) == before
        await env.privacy.update(10001, 20001, {"allow_profile_card": True})
        # Hiding a card erased its content cache. Re-enabling must still honor
        # the provider TTL rather than fetching again to recreate that cache.
        with pytest.raises(GenshinError, match="缓存"):
            await env.service.account_view(10001, 20001)
        env.clock.now += 61
        assert (await env.service.account_view(10001, 20001)).guard()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["unbind", "privacy_clear"])
async def test_binding_queued_on_sqlite_cannot_restore_deleted_state(tmp_path, monkeypatch, operation):
    async with account_database(tmp_path) as env:
        entered = asyncio.Event()
        original = env.repo.bind_uid
        guards = []

        async def mark_queued(*args, **kwargs):
            guards.append(kwargs["is_current"])
            entered.set()
            return await original(*args, **kwargs)

        monkeypatch.setattr(env.repo, "bind_uid", mark_queued)
        await db._write_lock.acquire()
        task = asyncio.create_task(env.service.bind_account(10001, 20001, UID))
        await entered.wait()
        if operation == "unbind":
            removal = asyncio.create_task(env.service.unbind(10001, 20001))
        else:
            removal = asyncio.create_task(env.privacy.clear_derived_profile(10001, 20001))
        try:
            for _ in range(10):
                if not guards[0]():
                    break
                await asyncio.sleep(0)
            assert not guards[0]()
        finally:
            db._write_lock.release()
        with pytest.raises(GenshinError, match="取消"):
            await task
        await removal
        assert await env.repo.get_binding(10001, 20001) is None
        assert not env.provider.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["unbind", "privacy_clear", "hide_card", "replace"])
async def test_refresh_in_flight_cannot_restore_cleared_snapshot(tmp_path, operation):
    async with account_database(tmp_path) as env:
        await bind(env)
        env.clock.now += 61
        started, resume = asyncio.Event(), asyncio.Event()

        async def delayed_fetch(*_args):
            started.set()
            await resume.wait()
            return parse_showcase(payload(), UID, now=env.clock())

        env.client.fetch = delayed_fetch
        task = asyncio.create_task(env.service.account_view(10001, 20001, refresh=True))
        await started.wait()
        if operation == "unbind":
            await env.service.unbind(10001, 20001)
        elif operation == "privacy_clear":
            await env.privacy.clear_derived_profile(10001, 20001)
        elif operation == "replace":
            await env.service.bind_account(10001, 20001, OTHER_UID)
        else:
            await env.privacy.update(10001, 20001, {"allow_profile_card": False})
        resume.set()
        with pytest.raises(GenshinError, match="取消"):
            await task
        binding = await env.repo.get_binding(10001, 20001)
        assert binding is None or not binding.snapshot


@pytest.mark.asyncio
async def test_concurrent_direct_binding_has_one_row_and_one_live_reply(tmp_path):
    async with account_database(tmp_path) as env:
        replies = await asyncio.gather(
            env.service.bind_account(10001, 20001, UID),
            env.service.bind_account(10001, 20001, UID), return_exceptions=True,
        )
        assert sum(not isinstance(reply, Exception) and reply.guard() for reply in replies) == 1
        assert (await env.repo.get_binding(10001, 20001)).uid == UID
        assert (await db.fetch_one("SELECT COUNT(*) FROM genshin_bindings"))[0] == 1
        assert (await db.fetch_one("SELECT COUNT(*) FROM community_media_usage WHERE action_type='genshin_bind'"))[0] == 1
        assert not env.provider.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["replace", "unbind", "privacy_clear"])
async def test_revoked_binding_rolls_back_after_insert_before_commit(tmp_path, monkeypatch, operation):
    async with account_database(tmp_path) as env:
        inserted, resume = asyncio.Event(), asyncio.Event()
        original = db._db.execute
        guards = []
        original_bind = env.repo.bind_uid

        async def capture_guard(*args, **kwargs):
            guards.append(kwargs["is_current"])
            return await original_bind(*args, **kwargs)

        async def pause_binding_insert(sql, parameters=()):
            cursor = await original(sql, parameters)
            if "INSERT INTO genshin_bindings" in sql and not inserted.is_set():
                inserted.set()
                await resume.wait()
            return cursor

        monkeypatch.setattr(db._db, "execute", pause_binding_insert)
        monkeypatch.setattr(env.repo, "bind_uid", capture_guard)
        first = asyncio.create_task(env.service.bind_account(10001, 20001, UID))
        await inserted.wait()
        if operation == "replace":
            next_action = asyncio.create_task(env.service.bind_account(10001, 20001, OTHER_UID))
        elif operation == "unbind":
            next_action = asyncio.create_task(env.service.unbind(10001, 20001))
        else:
            next_action = asyncio.create_task(env.privacy.clear_derived_profile(10001, 20001))
        try:
            for _ in range(10):
                if not guards[0]():
                    break
                await asyncio.sleep(0)
            assert not guards[0]()
        finally:
            resume.set()
        with pytest.raises(GenshinError, match="取消"):
            await first
        await next_action
        binding = await env.repo.get_binding(10001, 20001)
        assert (binding.uid if binding else None) == (OTHER_UID if operation == "replace" else None)


@pytest.mark.asyncio
async def test_persisted_uid_ttl_prevents_duplicate_requests_across_clients(tmp_path):
    async with account_database(tmp_path) as env:
        await env.client.fetch(UID, 10001, 20001)
        other = EnkaClient(env.repo, transport=httpx.MockTransport(env.provider), clock=env.clock)
        with pytest.raises(GenshinError, match="缓存"):
            await other.fetch(UID, 10002, 20002)
        assert len(env.provider.requests) == 1
        row = await db.fetch_one("SELECT next_request_at FROM genshin_api_state WHERE uid = ?", (UID,))
        assert row[0] == T0 + 60


@pytest.mark.asyncio
async def test_concurrent_network_clients_share_durable_request_lease(tmp_path):
    async with account_database(tmp_path) as env:
        started, resume = asyncio.Event(), asyncio.Event()
        calls = []

        async def delayed(request):
            calls.append(request)
            started.set()
            await resume.wait()
            return httpx.Response(200, json=payload())

        first = EnkaClient(env.repo, transport=httpx.MockTransport(delayed), clock=env.clock)
        second = EnkaClient(env.repo, transport=httpx.MockTransport(delayed), clock=env.clock)
        task = asyncio.create_task(first.fetch(UID, 10001, 20001))
        await started.wait()
        try:
            with pytest.raises(GenshinError, match="冷却"):
                await second.fetch(UID, 10002, 20002)
        finally:
            resume.set()
        await task
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_public_query_is_blocked_while_privacy_hook_precedes_preference_commit(tmp_path, monkeypatch):
    async with account_database(tmp_path) as env:
        await bind(env)
        prepared = await env.service.account_view(10001, 20001)
        started, resume = asyncio.Event(), asyncio.Event()
        original = env.core.set_privacy

        async def slow_write(*args, **kwargs):
            started.set()
            await resume.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(env.core, "set_privacy", slow_write)
        update = asyncio.create_task(env.privacy.update(10001, 20001, {"allow_profile_card": False}))
        await started.wait()
        try:
            assert not prepared.guard()
            with pytest.raises(GenshinError, match="取消"):
                await env.service.account_view(10001, 20001)
            assert len(env.provider.requests) == 1
        finally:
            resume.set()
        await update


@pytest.mark.asyncio
async def test_real_outbound_claim_queued_before_unbind_does_not_send_old_card(tmp_path):
    from qqbot_app.plugin import outbound
    from qqbot_app.plugin.delivery import build_safe_message

    async with account_database(tmp_path) as env:
        await bind(env)
        prepared = await env.service.account_view(10001, 20001)
        bot = SimpleNamespace(send=AsyncMock(return_value={"message_id": 42}))
        event = SimpleNamespace(group_id=10001, user_id=20001)
        await db._write_lock.acquire()
        task = asyncio.create_task(outbound.send_event(
            bot, event, build_safe_message("old account card"), source="community.genshin_account",
            delivery_key="genshin-queued-test", before_dispatch=prepared.guard,
        ))
        await asyncio.sleep(0)
        removal = asyncio.create_task(env.service.unbind(10001, 20001))
        try:
            for _ in range(10):
                if not prepared.guard():
                    break
                await asyncio.sleep(0)
            assert not prepared.guard()
        finally:
            db._write_lock.release()
        with pytest.raises(outbound.DeliveryBlocked) as caught:
            await task
        assert caught.value.error_type == "superseded_thread"
        await removal
        assert bot.send.await_count == 0


@pytest.mark.asyncio
async def test_provider_outage_uses_labeled_old_cache_without_claiming_refresh(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        env.clock.now += 61
        env.client._transport = httpx.MockTransport(lambda _: httpx.Response(503, text="private-provider-secret"))
        view = await env.service.account_view(10001, 20001, character_name="雷电将军")
        assert view.stale and view.binding.fetched_at == T0
        text = genshin_card_text(view.binding, view.character, stale=view.stale)
        assert "旧缓存" in text and "private-provider-secret" not in text
        with pytest.raises(GenshinError):
            await env.service.account_view(10001, 20001, refresh=True)
        assert (await env.repo.get_binding(10001, 20001)).fetched_at == T0


@pytest.mark.asyncio
async def test_network_budget_is_atomic_but_cached_views_do_not_consume_it(tmp_path, monkeypatch):
    async with account_database(tmp_path) as env:
        from qqbot_app.community import genshin_client

        settings = replace(get_settings().community, genshin_api_max_per_user_day=1)
        monkeypatch.setattr(genshin_client, "get_community_settings", lambda: settings)
        await bind(env)
        for _ in range(3):
            await env.service.account_view(10001, 20001)
        assert len(env.provider.requests) == 1
        env.clock.now += 61
        with pytest.raises(GenshinError, match="额度"):
            await env.service.account_view(10001, 20001, refresh=True)
        assert len(env.provider.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 400, 404, 424, 429, 500, 503])
async def test_http_failure_backoff_does_not_leak_provider_body_or_follow_redirect(tmp_path, status):
    async with account_database(tmp_path) as env:
        requests = []

        def fail(request):
            requests.append(request)
            return httpx.Response(status, text="cookie=private-provider-secret", headers={"Location": "http://127.0.0.1", "Retry-After": "120"})

        client = EnkaClient(env.repo, transport=httpx.MockTransport(fail), clock=env.clock)
        with pytest.raises(GenshinError) as caught:
            await client.fetch(UID, 10001, 20001)
        assert "private-provider-secret" not in str(caught.value) and len(requests) == 1
        row = await db.fetch_one("SELECT next_request_at FROM genshin_api_state WHERE uid = ?", (UID,))
        assert row[0] >= T0 + (120 if status == 429 else 60)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"<html>not-json</html>", b"x" * (MAX_RESPONSE_BYTES + 1)])
async def test_bad_or_oversized_api_response_is_rejected(tmp_path, body):
    async with account_database(tmp_path) as env:
        client = EnkaClient(env.repo, transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body)), clock=env.clock)
        with pytest.raises(GenshinError):
            await client.fetch(UID, 10001, 20001)
        assert UID not in client._cache


@pytest.mark.asyncio
async def test_closed_showcase_can_bind_but_panel_explains_how_to_enable(tmp_path):
    async with account_database(tmp_path) as env:
        await env.service.bind_account(10001, 20001, UID)
        env.provider.data = payload()
        del env.provider.data["avatarInfoList"]
        view = await env.service.account_view(10001, 20001)
        assert "显示角色详情" in genshin_card_text(view.binding)
        with pytest.raises(GenshinError, match="显示角色详情"):
            await env.service.account_view(10001, 20001, character_name="雷电将军")


@pytest.mark.asyncio
async def test_cards_preserve_percentages_refinement_and_artifact_levels(tmp_path):
    async with account_database(tmp_path) as env:
        await bind(env)
        reply = await env.service.account_view(10001, 20001, character_name="雷电将军")
        text = genshin_card_text(reply.binding, reply.character)
        assert "65.5%" in text and "132.7%" in text and "265.4%" in text
        assert "+46.6%" in text and "+7.8%" in text and "精炼 1" in text and "+20" in text
        assert "签名验证通过" not in text and "本人" not in text
        for character in (None, reply.character):
            image = render_genshin_card(reply.binding, character)
            assert image and len(image) < 1024 * 1024
            with Image.open(io.BytesIO(image)) as card:
                assert card.format == "PNG" and card.width == 820 and card.height <= 2400


@pytest.mark.asyncio
async def test_binding_handler_sends_one_confirmation_without_network(tmp_path, monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as adapter

    async with account_database(tmp_path) as env:
        monkeypatch.setattr(adapter, "get_genshin_account_service", lambda: env.service)
        send = AsyncMock()
        monkeypatch.setattr(adapter.outbound, "send_event", send)
        event = SimpleNamespace(group_id=10001, user_id=20001, message_id=42)
        await adapter._handle_genshin_account(None, event, "bind", {"uid": UID})
        assert send.await_count == 1
        text = str(send.await_args.args[2])
        assert UID in text and "已绑定" in text and "XHH-" not in text
        assert not env.provider.requests and (await env.repo.get_binding(10001, 20001)).uid == UID
        assert send.await_args.kwargs["before_dispatch"]()
        legacy = parse_community_command("原神验证")
        assert legacy.action == "help"
        send.reset_mock()
        await adapter._handle_genshin_account(None, event, legacy.action, legacy.args)
        assert "直接保存" in str(send.await_args.args[2]) and not env.provider.requests


@pytest.mark.asyncio
async def test_real_handler_sends_one_image_or_safe_text_and_never_replays_uncertain(tmp_path, monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as adapter
    from qqbot_app.plugin import outbound

    async with account_database(tmp_path) as env:
        await bind(env)
        monkeypatch.setattr(adapter, "get_genshin_account_service", lambda: env.service)
        send = AsyncMock()
        monkeypatch.setattr(adapter.outbound, "send_event", send)
        event = SimpleNamespace(group_id=10001, user_id=20001, message_id=42)
        await adapter._handle_genshin_account(None, event, "profile", {})
        message = send.await_args.args[2]
        assert len([item for item in message if item.type == "image"]) == 1
        assert send.await_args.kwargs["before_dispatch"]()
        monkeypatch.setattr(adapter, "render_genshin_card", lambda *_, **_kw: None)
        await adapter._handle_genshin_account(None, event, "panel", {"character_name": "雷电将军"})
        assert "雷电将军" in str(send.await_args.args[2])
        assert not any(item.type == "image" for item in send.await_args.args[2])
        send.reset_mock(side_effect=True)
        send.side_effect = outbound.DeliveryUncertain("uncertain", delivery_key="test", error_type="timeout")
        with pytest.raises(outbound.DeliveryUncertain):
            await adapter._handle_genshin_account(None, event, "profile", {})
        assert send.await_count == 1


@pytest.mark.asyncio
async def test_disabled_feature_does_no_database_or_network_work(tmp_path, monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as adapter

    async with account_database(tmp_path) as env:
        env.service._enabled = lambda: False
        with pytest.raises(GenshinError, match="开启"):
            await env.service.bind_account(10001, 20001, UID)
        assert not env.provider.requests and await env.repo.get_binding(10001, 20001) is None
        base = adapter._SETTINGS
        monkeypatch.setattr(adapter, "_SETTINGS", replace(base, features=replace(base.features, enabled=True, genshin_account=False)))
        send = AsyncMock()
        monkeypatch.setattr(adapter, "_send_text", send)
        await adapter.handle_extended_command(None, SimpleNamespace(group_id=10001, user_id=20001), "genshin_account", "bind", {"uid": UID})
        assert "还没有" in send.await_args.args[2] and not env.provider.requests


def test_feature_defaults_and_configuration_limits_are_validated():
    settings = get_settings()
    assert settings.community.features.genshin_account is False
    invalid = replace(settings.community, features=replace(settings.community.features, enabled=False, genshin_account=True),
                      genshin_api_timeout_seconds=999,
                      genshin_api_max_per_user_day=-1)
    errors = replace(settings, community=invalid).startup_errors()
    assert "FEATURE_GENSHIN_ACCOUNT=true requires FEATURE_COMMUNITY=true" in errors
    assert any("GENSHIN_API_TIMEOUT_SECONDS" in message for message in errors)
    assert any("GENSHIN_API_MAX_PER_USER_DAY" in message for message in errors)


@pytest.mark.asyncio
async def test_runtime_registers_privacy_hooks_and_menu_only_when_enabled(tmp_path, monkeypatch):
    from qqbot_app.community import runtime
    from qqbot_app.plugin import community_extended_plugin as adapter

    async with account_database(tmp_path):
        ready = runtime._ready
        try:
            await runtime.initialize()
            exported = await runtime.get_privacy_service().export_user_data(10001, 20001)
            assert exported["genshin_account"] == {"binding": None}
            assert runtime.get_genshin_account_service().clear_user_data in runtime.get_privacy_service()._clear_hooks
            base = adapter._SETTINGS
            monkeypatch.setattr(adapter, "_SETTINGS", replace(base, features=replace(base.features, enabled=True, genshin_account=True)))
            assert any("原神绑定 UID" in line for line in adapter.extended_help_lines())
            monkeypatch.setattr(adapter, "_SETTINGS", replace(base, features=replace(base.features, enabled=True, genshin_account=False)))
            assert not any("原神绑定 UID" in line for line in adapter.extended_help_lines())
        finally:
            runtime._ready = ready
