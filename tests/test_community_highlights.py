"""Release 1 highlight museum domain and OneBot boundary tests."""

from __future__ import annotations

from pathlib import Path
from time import time
from types import SimpleNamespace

import pytest
from test_community_core import community_database

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.highlights import HighlightService
from qqbot_app.community.media_archive import archive_reviewed_image, delete_archived_media
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.models import HighlightSource
from qqbot_app.community.privacy import PrivacyService
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.plugin import community_plugin
from qqbot_app.plugin.community_plugin import _review_highlight_source
from qqbot_app.plugin.community_sources import resolve_highlight_source


def source(message_id: int = 101, user_id: int = 20001, text: str = "哈哈这也太离谱了"):
    return HighlightSource(
        message_id=message_id,
        user_id=user_id,
        nick="原作者",
        text=text,
        sent_at=1_765_000_000.0,
    )


def services():
    repository = CommunityRepository()
    audit = AuditService(repository)
    privacy = PrivacyService(repository, audit)
    highlights = HighlightService(repository, privacy, audit)
    return repository, privacy, highlights


@pytest.mark.asyncio
async def test_nomination_is_idempotent_group_scoped_and_privacy_removes_snapshot(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository, privacy, highlights = services()
        privacy.register_update_hook(highlights.apply_privacy_update)

        first = await highlights.nominate(10001, 30001, source(), now=1_765_000_100.0)
        duplicate = await highlights.nominate(10001, 30002, source(), now=1_765_000_200.0)
        assert first.created is True
        assert duplicate.created is False
        assert duplicate.highlight.id == first.highlight.id
        assert await repository.get_highlight(10002, first.highlight.id) is None

        await privacy.update(10001, 20001, {"allow_highlights": False}, now=1_765_000_300.0)
        assert await repository.get_highlight(10001, first.highlight.id) is None
        internal = await repository.get_highlight_internal(10001, first.highlight.id)
        assert internal is not None
        assert internal.status == "removed"
        assert internal.source_text_snapshot == ""
        assert internal.source_nick_snapshot == ""


@pytest.mark.asyncio
async def test_votes_do_not_double_count_and_publish_exactly_once(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        _, _, highlights = services()
        created = await highlights.nominate(10001, 30001, source(), now=100.0)

        one = await highlights.vote(10001, 40001, created.highlight.id, enabled=True, now=101.0)
        repeated = await highlights.vote(10001, 40001, created.highlight.id, enabled=True, now=102.0)
        published = await highlights.vote(10001, 40002, created.highlight.id, enabled=True, now=103.0)
        after = await highlights.vote(10001, 40002, created.highlight.id, enabled=True, now=104.0)

        assert one is not None and one.highlight.vote_count == 1
        assert repeated is not None and repeated.highlight.vote_count == 1
        assert published is not None and published.highlight.vote_count == 2
        assert published.published_now is True
        assert after is not None and after.published_now is False

        unvoted = await highlights.vote(10001, 40001, created.highlight.id, enabled=False, now=105.0)
        assert unvoted is not None
        assert unvoted.highlight.vote_count == 1
        assert unvoted.highlight.status == "published"


@pytest.mark.asyncio
async def test_only_source_author_or_admin_can_remove_and_removed_is_hidden(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository, _, highlights = services()
        created = await highlights.nominate(10001, 30001, source(), now=100.0)

        with pytest.raises(PermissionError):
            await highlights.remove(10001, 999, created.highlight.id, now=101.0)
        assert await repository.get_highlight(10001, created.highlight.id) is not None

        changed, _, _ = await highlights.remove(10001, 20001, created.highlight.id, now=102.0)
        assert changed is True
        assert await repository.get_highlight(10001, created.highlight.id) is None
        assert await repository.list_highlights(10001, published_only=False) == []


@pytest.mark.asyncio
async def test_search_is_literal_and_user_export_excludes_other_authors(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository, privacy, highlights = services()
        privacy.register_export_hook("highlights", highlights.export_user_data)
        privacy.register_export_hook("votes", highlights.export_user_votes)
        mine = await highlights.nominate(
            10001, 30001, source(101, 20001, "十一万金币"), direct_publish=True, now=100.0
        )
        await highlights.nominate(
            10001, 20001, source(102, 20002, "另一个人的原话"), direct_publish=True, now=101.0
        )
        await highlights.vote(10001, 20001, mine.highlight.id, enabled=True, now=102.0)

        found = await repository.list_highlights(10001, query="十一万金币")
        assert [item.id for item in found] == [mine.highlight.id]
        assert await repository.list_highlights(10001, query="%' OR 1=1 --") == []

        exported = await privacy.export_user_data(10001, 20001)
        assert [item["id"] for item in exported["highlights"]] == [mine.highlight.id]
        assert exported["votes"] == [
            {"highlight_id": mine.highlight.id, "created_at": 102.0, "updated_at": 102.0}
        ]
        assert "另一个人的原话" not in str(exported)


@pytest.mark.asyncio
async def test_random_does_not_repeat_the_same_item_on_the_same_day(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        _, _, highlights = services()
        created = await highlights.nominate(10001, 30001, source(), direct_publish=True, now=1_765_000_000.0)
        first = await highlights.random(10001, now=1_765_000_100.0)
        second = await highlights.random(10001, now=1_765_000_200.0)
        assert first is not None and first.id == created.highlight.id
        assert second is None


@pytest.mark.asyncio
async def test_privacy_opt_out_queues_essence_cleanup_before_returning(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository, privacy, highlights = services()
        privacy.register_update_hook(highlights.apply_privacy_update)
        created = await highlights.nominate(10001, 30001, source(), direct_publish=True, now=100.0)
        await repository.set_highlight_essence_synced(10001, created.highlight.id, True)

        await privacy.update(10001, 20001, {"allow_highlights": False}, now=101.0)
        jobs = await repository.claim_due("cleanup-worker", now=time() + 1, lease_seconds=30, limit=20)
        cleanup = [job for job in jobs if job.job_type == "highlight.essence.remove"]
        assert len(cleanup) == 1
        assert cleanup[0].payload == {
            "highlight_id": created.highlight.id,
            "message_id": source().message_id,
        }


@pytest.mark.asyncio
async def test_daily_limit_still_allows_idempotent_readback(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository = CommunityRepository()
        first, created = await repository.create_highlight(
            10001,
            source(101),
            30001,
            category="funny",
            title="one",
            now=100.0,
            day_start=0.0,
            day_end=86400.0,
            max_per_day=1,
        )
        duplicate, duplicate_created = await repository.create_highlight(
            10001,
            source(101),
            30002,
            category="funny",
            title="ignored",
            now=101.0,
            day_start=0.0,
            day_end=86400.0,
            max_per_day=1,
        )
        assert created is True
        assert duplicate_created is False
        assert duplicate.id == first.id
        with pytest.raises(ValueError, match="daily limit"):
            await repository.create_highlight(
                10001,
                source(102),
                30001,
                category="other",
                title="two",
                now=102.0,
                day_start=0.0,
                day_end=86400.0,
                max_per_day=1,
            )


def test_media_archive_is_opt_in_bounded_and_deletable(tmp_path):
    root = tmp_path / "data"
    assert (
        archive_reviewed_image(
            b"not-written",
            "image/png",
            group_id=10001,
            enabled=False,
            max_mb=1,
            data_root=root,
        )
        == ""
    )
    assert not root.exists()
    with pytest.raises(ValueError, match="size limit"):
        archive_reviewed_image(
            b"x" * (1024 * 1024 + 1),
            "image/png",
            group_id=10001,
            enabled=True,
            max_mb=1,
            data_root=root,
        )
    with pytest.raises(ValueError, match="signature"):
        archive_reviewed_image(
            b"not-a-real-png",
            "image/png",
            group_id=10001,
            enabled=True,
            max_mb=1,
            data_root=root,
        )
    saved = archive_reviewed_image(
        b"\x89PNG\r\n\x1a\nreviewed-image-bytes",
        "image/png",
        group_id=10001,
        enabled=True,
        max_mb=1,
        data_root=root,
    )
    assert Path(saved).is_file()
    assert delete_archived_media(saved, data_root=root) is True
    assert not Path(saved).exists()
    assert delete_archived_media(str(tmp_path / "outside.png"), data_root=root) is False


@pytest.mark.asyncio
async def test_archive_off_keeps_only_media_type_and_unsafe_text_is_rejected():
    media = source(text="")
    media = HighlightSource(
        message_id=media.message_id,
        user_id=media.user_id,
        nick=media.nick,
        text="",
        sent_at=media.sent_at,
        media_kind="image",
        media_url="https://gchat.qpic.cn/temporary.png",
        media_summary="图片",
    )
    reviewed_source, reviewed = await _review_highlight_source(media, 10001)
    assert reviewed is None
    assert reviewed_source.media_url == ""
    assert "未归档" in reviewed_source.media_summary

    with pytest.raises(ValueError, match="安全规则"):
        await _review_highlight_source(source(text="习近平"), 10001)


@pytest.mark.asyncio
async def test_reply_source_resolution_rejects_cross_group_and_extracts_snapshot():
    event = SimpleNamespace(
        group_id=10001,
        time=1_765_000_100,
        reply=None,
        message=[SimpleNamespace(type="reply", data={"id": "55"})],
    )

    class Bot:
        async def get_msg(self, **_kwargs):
            return {
                "message_id": 55,
                "group_id": 10001,
                "user_id": 20001,
                "time": 1_765_000_000,
                "sender": {"user_id": 20001, "card": "群昵称", "nickname": "昵称"},
                "message": [
                    {"type": "text", "data": {"text": "原消息"}},
                    {"type": "image", "data": {"url": "https://gchat.qpic.cn/test.png"}},
                ],
            }

    resolved = await resolve_highlight_source(Bot(), event)
    assert resolved is not None
    assert resolved.message_id == 55
    assert resolved.user_id == 20001
    assert resolved.nick == "群昵称"
    assert resolved.text == "原消息"
    assert resolved.media_kind == "image"

    class CrossGroupBot(Bot):
        async def get_msg(self, **_kwargs):
            payload = await super().get_msg()
            payload["group_id"] = 99999
            return payload

    assert await resolve_highlight_source(CrossGroupBot(), event) is None


def test_highlight_commands_require_explicit_bounded_intent():
    cases = {
        "收录名场面": ("nominate", {}),
        "/名场面 直接收录": ("publish_direct", {}),
        "/名场面 投票 42": ("vote", {"highlight_id": 42}),
        "/名场面 撤票 42": ("unvote", {"highlight_id": 42}),
        "/名场面 删除 42": ("remove", {"highlight_id": 42}),
        "/名场面 搜索 十一万金币": ("search", {"query": "十一万金币"}),
        "/名场面 分类 游戏高光": ("category", {"category": "gaming"}),
    }
    for text, (action, args) in cases.items():
        command = parse_community_command(text)
        assert command is not None
        assert command.namespace == "highlight"
        assert command.action == action
        assert command.args == args
    assert parse_community_command("活动很好玩，应该有名场面") is None
    assert parse_community_command("群报写得不错") is None
    invalid = parse_community_command("/名场面 分类 不存在")
    assert invalid is not None and invalid.action == "invalid"


@pytest.mark.asyncio
async def test_recognized_command_stops_propagation_before_runtime_check(monkeypatch):
    stopped: list[bool] = []

    async def finish(*_args, **_kwargs):
        return None

    event = SimpleNamespace(
        group_id=10001,
        get_plaintext=lambda: "/名场面 最近",
    )
    monkeypatch.setattr(community_plugin, "is_group_enabled", lambda _group_id: True)
    monkeypatch.setattr(community_plugin, "is_ready", lambda: False)
    monkeypatch.setattr(community_plugin.outbound, "matcher_finish", finish)
    matcher = SimpleNamespace(stop_propagation=lambda: stopped.append(True))
    await community_plugin._(SimpleNamespace(), event, matcher)
    assert stopped == [True]
