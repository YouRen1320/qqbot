"""One-step UID association, scoped public caches and revocable card responses."""

from __future__ import annotations

import math
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .config import is_enabled
from .genshin_client import EnkaClient, EnkaError, GenshinError, validate_uid
from .genshin_repository import GenshinBinding, GenshinRepository
from .privacy import PrivacyService

ACCOUNT_HELP = (
    "原神绑定 UID：直接保存或替换本群的一个 UID，无需验证\n"
    "我的原神：资料图片和公开展示角色\n"
    "原神面板 角色名：角色属性、武器、圣遗物图片\n"
    "原神刷新：缓存到期后更新资料\n"
    "原神绑定状态 / 原神解绑\n"
    "不需要密码或 Cookie；绑定仅在本群生效。"
)
_ALIASES = {"雷神": "雷电将军", "影": "雷电将军", "草神": "纳西妲", "小草神": "纳西妲", "芙芙": "芙宁娜"}


@dataclass(frozen=True)
class AccountReply:
    text: str
    binding: GenshinBinding | None = None
    character: dict[str, Any] | None = None
    guard: Callable[[], bool] = field(default=lambda: True, repr=False, compare=False)
    stale: bool = False


class GenshinAccountService:
    def __init__(
        self, repository: GenshinRepository, client: EnkaClient, privacy: PrivacyService, *,
        clock: Callable[[], float] = time.time, enabled: Callable[[], bool] | None = None,
    ):
        self._repository = repository
        self._client = client
        self._privacy = privacy
        self._clock = clock
        self._enabled = enabled or (lambda: is_enabled("genshin_account"))
        self._tickets: OrderedDict[tuple[int, int], str] = OrderedDict()
        self._visibility_blocks: set[tuple[int, int]] = set()

    def _ensure_enabled(self) -> None:
        if not self._enabled():
            raise GenshinError("原神账号功能还没有开启。")

    def _guard(
        self, group_id: int, user_id: int, *, replace: bool = False, public: bool = False,
    ) -> Callable[[], bool]:
        key = (group_id, user_id)
        if replace or key not in self._tickets:
            self._tickets[key] = uuid.uuid4().hex
        self._tickets.move_to_end(key)
        ticket = self._tickets[key]
        while len(self._tickets) > 1024:
            self._tickets.popitem(last=False)
        # This synchronous guard also runs after the outbound SQLite claim, with
        # no await between revocation checking and starting the QQ send operation.
        return lambda: (
            self._enabled() and self._tickets.get(key) == ticket
            and (not public or (
                key not in self._visibility_blocks
                and self._privacy.can_show_profile_card_cached(group_id, user_id)
            ))
        )

    def _invalidate(self, group_id: int, user_id: int) -> None:
        self._tickets.pop((group_id, user_id), None)

    async def bind_account(self, group_id: int, user_id: int, uid: str) -> AccountReply:
        self._ensure_enabled()
        uid = validate_uid(uid)
        guard = self._guard(group_id, user_id, replace=True)
        # Association does not require a network lookup. An unavailable public
        # showcase must not make users repeat the binding command.
        binding = await self._repository.bind_uid(
            group_id, user_id, uid, clock=self._clock, is_current=guard,
        )
        if binding is None or not guard():
            raise GenshinError("绑定请求过于频繁或已被新的操作取消，请稍后再试。")
        return AccountReply(
            f"本群已绑定 UID {binding.uid}。\n"
            "发送“我的原神”看资料，或“原神面板 角色名”看公开角色配装。", guard=guard,
        )

    async def account_view(
        self, group_id: int, user_id: int, *, character_name: str = "", refresh: bool = False,
    ) -> AccountReply:
        self._ensure_enabled()
        guard = self._guard(group_id, user_id, public=True)
        if not await self._privacy.can_show_profile_card(group_id, user_id):
            raise GenshinError("你已关闭公开角色卡或统计；需要展示时可发送“角色卡开启”和“统计加入”。")
        binding = await self._repository.get_binding(group_id, user_id)
        if not guard():
            raise GenshinError("本次查询已被绑定或隐私操作取消。")
        if binding is None:
            raise GenshinError("本群还没有绑定账号，请发送“原神绑定 UID”直接绑定。")
        now = self._clock()
        stale = False
        if binding.snapshot and binding.next_fetch_at > now:
            if refresh:
                wait = max(1, math.ceil(binding.next_fetch_at - now))
                raise GenshinError(f"资料缓存还有效，请约 {wait} 秒后再刷新；“我的原神”可以查看现有资料。")
        else:
            try:
                snapshot = await self._client.fetch(binding.uid, group_id, user_id)
            except EnkaError:
                if not binding.snapshot or refresh:
                    raise
                # An explicit refresh reports failure. Read-only views can
                # retain prior public facts, visibly marked as an old cache.
                snapshot = None
                stale = True
            if not guard() or not await self._privacy.can_show_profile_card(group_id, user_id):
                raise GenshinError("本次查询已被绑定或隐私操作取消。")
            if snapshot is not None:
                updated = await self._repository.update_snapshot(
                    binding, snapshot.profile, now=snapshot.fetched_at, next_fetch_at=snapshot.expires_at, is_current=guard,
                )
                if not updated:
                    raise GenshinError("绑定已经变更或删除，本次查询已取消。")
                binding = await self._repository.get_binding(group_id, user_id)
        if binding is None or not guard() or not await self._privacy.can_show_profile_card(group_id, user_id):
            raise GenshinError("绑定或隐私设置已经变更，本次查询已取消。")
        character = None
        if character_name:
            wanted = "".join(character_name.split()).casefold()
            wanted = _ALIASES.get(wanted, wanted)
            matches = [
                item for item in binding.snapshot.get("characters", [])
                if wanted in {"".join(item["name"].split()).casefold(), str(item["id"])}
            ]
            if not matches:
                raise GenshinError(
                    "没有这个角色的公开面板。请在游戏角色展柜中展示该角色并开启“显示角色详情”，再等缓存到期刷新。\n"
                    "发送“我的原神”查看当前公开展柜。"
                )
            character = matches[0]
        return AccountReply("资料已刷新。" if refresh else "", binding, character, guard, stale)

    async def binding_status(self, group_id: int, user_id: int) -> AccountReply:
        self._ensure_enabled()
        guard = self._guard(group_id, user_id)
        binding = await self._repository.get_binding(group_id, user_id)
        lines = [f"本群已绑定 UID {binding.uid}。" if binding else "本群尚未绑定原神账号。"]
        lines.append("“原神绑定 新UID”可替换；“原神解绑”删除本群绑定，不影响其他群。")
        return AccountReply("\n".join(lines), guard=guard)

    async def unbind(self, group_id: int, user_id: int) -> AccountReply:
        self._ensure_enabled()
        await self.clear_user_data(group_id, user_id)
        return AccountReply("本群原神绑定和资料缓存已清除。", guard=self._guard(group_id, user_id))

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        self._invalidate(group_id, user_id)
        self._client.evict("")
        for uid in await self._repository.clear_user_data(group_id, user_id):
            self._client.evict(uid)

    async def apply_privacy_update(self, group_id: int, user_id: int, changes: dict[str, bool]) -> None:
        if changes.get("allow_public_stats") is False or changes.get("allow_profile_card") is False:
            # Privacy hooks run before the preference write. Block even newly
            # started public queries during that interval, when the old cache
            # can still report that cards are allowed.
            self._visibility_blocks.add((group_id, user_id))
            self._invalidate(group_id, user_id)
            self._client.evict("")
            binding = await self._repository.get_binding(group_id, user_id)
            if binding:
                self._client.evict(binding.uid)
            await self._repository.clear_snapshot(group_id, user_id)
        elif changes.get("allow_public_stats") is True or changes.get("allow_profile_card") is True:
            self._visibility_blocks.discard((group_id, user_id))

    async def export_user_data(self, group_id: int, user_id: int) -> dict:
        binding = await self._repository.get_binding(group_id, user_id)
        return {
            "binding": {"uid": binding.uid, "bound_at": binding.bound_at, "fetched_at": binding.fetched_at,
                        "public_profile": binding.snapshot} if binding else None,
        }
