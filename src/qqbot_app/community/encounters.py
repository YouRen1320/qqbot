"""Character encounters: pick a place, meet someone from a curated pool.

Locations are hand-curated subsets of the waifu roster (the location↔member list
is data, reviewable in PRs). Encounters are intentionally re-rollable — the fun is
meeting different characters — so they are stateless and rate-limited instead of
persisted like the daily draws. Scene lines are fictional flavor, clearly not
character lore; the character blurb comes from the roster's own intro.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class EncounterLocation:
    key: str
    label: str
    intro: str
    scenes: tuple[str, ...]
    member_ids: tuple[int, ...]


LOCATIONS: dict[str, EncounterLocation] = {
    "图书馆": EncounterLocation(
        key="图书馆",
        label="图书馆",
        intro="安静的午后，书页翻动的声音里坐着几位熟面孔。",
        scenes=(
            "推开图书馆的木门，午后的光刚好落在{who}摊开的书页上。",
            "你在书架间转角，差点和抱着资料的{who}撞个满怀。",
            "靠窗的老位置，{who}早早就占下了，面前堆着一座小书山。",
        ),
        member_ids=(
            19040,  # 雪之下雪乃
            24092,  # 霞之丘诗羽
            61551,  # 双叶理央
            86246,  # 芙莉莲
            112644,  # 纳西妲
            76270,  # 椎名真昼
            46465,  # 洛琪希
            10570,  # 两仪式
            17949,  # 食蜂操祈
            24094,  # 加藤惠
            3,  # C.C.
        ),
    ),
    "咖啡厅": EncounterLocation(
        key="咖啡厅",
        label="咖啡厅",
        intro="甜香和研磨声里，总有那么一桌让人想坐下打个招呼。",
        scenes=(
            "你端着刚点的饮品落座，邻桌的{who}冲你举了举杯子。",
            "排队时回头，{who}正对着甜品柜认真纠结。",
            "靠窗的位子，{who}的拉花刚完成，正好请你当第一位品鉴官。",
        ),
        member_ids=(
            23647,  # 保登心爱
            23648,  # 香风智乃
            35615,  # 蕾姆
            71479,  # 阿尼亚
            72355,  # 伊蕾娜
            10439,  # 鹿目圆
            10452,  # 初音未来
            19041,  # 由比滨结衣
            61405,  # 中野二乃
            57306,  # 灶门祢豆子
        ),
    ),
    "冒险者公会": EncounterLocation(
        key="冒险者公会",
        label="冒险者公会",
        intro="委托板前人声鼎沸，新任务一贴出来就被抢着认领。",
        scenes=(
            "委托板前，{who}撕下一张高悬赏单，冲你挑了挑眉。",
            "你在装备摊前驻足，{who}正和铁匠为报价争得面红耳赤。",
            "委托大厅传来欢呼——{who}刚领完任务奖励，请全桌喝了一轮果汁。",
        ),
        member_ids=(
            18102,  # 三笠
            19618,  # 亚妮
            85766,  # 可莉
            273,  # 阿尔托莉雅
            10596,  # 远坂凛
            3575,  # 御坂美琴
            19529,  # 时崎狂三
            71339,  # 帕瓦
            71337,  # 玛奇玛
            46464,  # 艾莉丝
            35678,  # 阿克娅
            35681,  # 惠惠
            35683,  # 达克妮丝
            98862,  # 雷电将军
            91909,  # 胡桃
            98864,  # 宵宫
            86312,  # 甘雨
        ),
    ),
}


def render_menu() -> str:
    lines = ["【角色邂逅】今晚想去哪儿转转？", ""]
    for location in LOCATIONS.values():
        lines.append(f"· {location.label} —— {location.intro}")
    lines.append("")
    lines.append(f"发送「邂逅 {LOCATIONS['图书馆'].label}」等指令开始，随机遇到一位角色。")
    return "\n".join(lines)


def resolve_location(raw: str) -> EncounterLocation:
    key = (raw or "").strip()
    location = LOCATIONS.get(key)
    if location is None:
        known = "、".join(LOCATIONS)
        raise ValueError(f"没有这个地方，可去：{known}。")
    return location


class EncounterService:
    """Stateless location-based encounters over the curated waifu roster."""

    def __init__(self, roster_loader):
        self._roster_loader = roster_loader
        self._roster = None

    def roster(self):
        if self._roster is None:
            self._roster = self._roster_loader()
        return self._roster

    def menu(self) -> str:
        return render_menu()

    def encounter(self, location: EncounterLocation, *, rng: random.Random | None = None) -> tuple[object, str]:
        by_id = {c.character_id: c for c in self.roster().characters}
        unique_ids = sorted(set(location.member_ids))
        missing = [cid for cid in unique_ids if cid not in by_id]
        if missing:
            raise ValueError(f"邂逅地点配置了不在名单中的角色：{missing}，请联系管理员。")
        pool = [by_id[cid] for cid in unique_ids]
        if not pool:
            raise ValueError("这个地点暂时空无一人，换个地方吧。")
        picker = rng or random.Random()
        character = picker.choice(pool)
        scene = picker.choice(location.scenes).format(who=character.name_cn)
        text = (
            f"【角色邂逅 · {location.label}】\n"
            f"{scene}\n\n"
            f"【{character.name_cn} · {character.work}】\n"
            f"「{character.intro}」\n"
            f"图鉴：https://bgm.tv/character/{character.character_id}\n"
            "（邂逅场景为虚构小剧场。）"
        )
        return character, text
