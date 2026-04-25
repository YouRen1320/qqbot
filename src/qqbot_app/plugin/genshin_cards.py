"""Render public showcase facts as a single bounded PNG, with a plain-text fallback."""

from __future__ import annotations

import io
from datetime import datetime
from zoneinfo import ZoneInfo

from ..community.config import get_community_settings
from ..community.genshin_repository import GenshinBinding
from . import render_memo

_ELEMENTS = {"Fire": "火", "Water": "水", "Wind": "风", "Electric": "雷", "Ice": "冰", "Rock": "岩", "Grass": "草"}
_BONUSES = {"Fire": "40", "Electric": "41", "Water": "42", "Grass": "43", "Wind": "44", "Rock": "45", "Ice": "46"}
_SLOTS = {"EQUIP_BRACER": "生之花", "EQUIP_NECKLACE": "死之羽", "EQUIP_SHOES": "时之沙", "EQUIP_RING": "空之杯", "EQUIP_DRESS": "理之冠"}
_PROPS = {
    "FIGHT_PROP_HP": "生命值", "FIGHT_PROP_ATTACK": "攻击力", "FIGHT_PROP_DEFENSE": "防御力",
    "FIGHT_PROP_HP_PERCENT": "生命值", "FIGHT_PROP_ATTACK_PERCENT": "攻击力", "FIGHT_PROP_DEFENSE_PERCENT": "防御力",
    "FIGHT_PROP_CRITICAL": "暴击率", "FIGHT_PROP_CRITICAL_HURT": "暴击伤害",
    "FIGHT_PROP_CHARGE_EFFICIENCY": "元素充能", "FIGHT_PROP_ELEMENT_MASTERY": "元素精通",
    "FIGHT_PROP_HEAL_ADD": "治疗加成", "FIGHT_PROP_PHYSICAL_ADD_HURT": "物理伤害",
    "FIGHT_PROP_FIRE_ADD_HURT": "火元素伤害", "FIGHT_PROP_ELEC_ADD_HURT": "雷元素伤害",
    "FIGHT_PROP_WATER_ADD_HURT": "水元素伤害", "FIGHT_PROP_WIND_ADD_HURT": "风元素伤害",
    "FIGHT_PROP_ICE_ADD_HURT": "冰元素伤害", "FIGHT_PROP_ROCK_ADD_HURT": "岩元素伤害",
    "FIGHT_PROP_GRASS_ADD_HURT": "草元素伤害",
}
_FLAT_PROPS = {"FIGHT_PROP_HP", "FIGHT_PROP_ATTACK", "FIGHT_PROP_DEFENSE", "FIGHT_PROP_ELEMENT_MASTERY"}


def _stat(item: dict) -> str:
    name = item.get("name", "")
    if name not in _PROPS:
        return "未知属性"
    value = float(item.get("value", 0))
    suffix = f"{value:g}" if name in _FLAT_PROPS else f"{value:g}%"
    return f"{_PROPS[name]} +{suffix}"


def _details(binding: GenshinBinding, character: dict | None) -> tuple[str, list[tuple[str, list[str]]]]:
    data = binding.snapshot
    sections: list[tuple[str, list[str]]] = []
    if character is None:
        title = f"{data.get('nickname', '旅行者')} · 旅行者档案"
        sections.append(("冒险资料", [
            f"冒险等级 {data.get('level', 0)}    世界等级 {data.get('world_level', 0)}",
            f"已完成成就 {data.get('achievements', 0)}",
        ]))
        shown = data.get("showcase", [])
        sections.append(("公开角色展柜", [f"{item['name']}  ·  Lv.{item['level']}" for item in shown] or ["暂无展示角色"]))
        characters = data.get("characters", [])
        if characters:
            sections.append(("查看配装", ["发送：原神面板 角色名", "已公开详情：" + "、".join(item["name"] for item in characters)]))
        else:
            sections.append(("查看配装", ["角色面板尚未公开。", "请在游戏展柜开启“显示角色详情”，等待缓存到期刷新。", "发送：原神刷新"]))
    else:
        title = f"{character['name']} · 角色面板"
        element = _ELEMENTS.get(character.get("element"), "未知")
        sections.append(("角色", [f"{element}元素  ·  Lv.{character['level']}  ·  {character['constellation']} 命",
                                 "天赋（普攻 / 战技 / 爆发）：" + (" / ".join(str(v) for v in character['talents']) or "暂无数据")]))
        stats = character.get("stats", {})

        def value(key: str, *, percent: bool = False) -> str:
            if key not in stats:
                return "—"
            return f"{stats[key] * 100:.1f}%" if percent else f"{stats[key]:,.0f}"

        lines = [f"生命值 {value('2000')}    攻击力 {value('2001')}",
                 f"防御力 {value('2002')}    元素精通 {value('28')}",
                 f"暴击率 {value('20', percent=True)}    暴击伤害 {value('22', percent=True)}",
                 f"元素充能效率 {value('23', percent=True)}"]
        bonus = _BONUSES.get(character.get("element"))
        if bonus:
            lines.append(f"{element}元素伤害加成 {value(bonus, percent=True)}")
        sections.append(("面板属性", lines))
        weapon = character.get("weapon", {})
        sections.append(("武器", [f"{weapon['name']}  ·  Lv.{weapon['level']}  ·  精炼 {weapon['refinement']}" if weapon else "暂无公开武器数据"]))
        for artifact in character.get("artifacts", []):
            lines = [_stat(artifact["main"])]
            subs = [_stat(item) for item in artifact.get("subs", [])]
            lines.extend("    ".join(subs[i:i + 2]) for i in range(0, len(subs), 2))
            slot = _SLOTS.get(artifact["slot"], "圣遗物")
            sections.append((f"{slot} · {artifact['set']} +{artifact['level']}", lines))
    return title, sections


def genshin_card_text(binding: GenshinBinding, character: dict | None = None, *, stale: bool = False) -> str:
    title, sections = _details(binding, character)
    timestamp = datetime.fromtimestamp(binding.fetched_at, ZoneInfo(get_community_settings().timezone)).strftime("%m-%d %H:%M")
    lines = [title, f"UID {binding.uid} · 公开角色资料"]
    for heading, body in sections:
        lines.extend([f"【{heading}】", *body])
    lines.append(f"数据：Enka · 查询于 {timestamp} · 仅展示公开角色资料")
    if stale:
        lines.append("旧缓存：接口暂时不可用或查询受限，本图不是最新资料。")
    return "\n".join(lines)


def render_genshin_card(binding: GenshinBinding, character: dict | None = None, *, stale: bool = False) -> bytes | None:
    if not render_memo.PIL_OK:
        return None
    try:
        from PIL import Image, ImageDraw

        title, sections = _details(binding, character)
        width, padding = 820, 38
        body_font, heading_font, title_font = render_memo._font(24), render_memo._font(24), render_memo._font(34)
        small_font = render_memo._font(19)
        blocks = []
        for heading, body in sections:
            wrapped = [line for text in body for line in render_memo._wrap(text, body_font, width - 2 * padding - 40)]
            blocks.append((heading, wrapped, 60 + 34 * len(wrapped)))
        height = 168 + sum(item[2] + 14 for item in blocks) + 86
        if height > 2400:
            return None
        img = Image.new("RGB", (width, height), "#eef2f4")
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((18, 18, width - 18, 145), radius=20, fill="#163b43")
        title = render_memo._wrap(title, title_font, width - 2 * padding)[0]
        draw.text((padding, 40), title, font=title_font, fill="#fff8e8")
        draw.text((padding, 94), f"UID {binding.uid}  ·  公开角色资料", font=body_font, fill="#d5e7e7")
        y = 168
        for heading, body, block_height in blocks:
            draw.rounded_rectangle((18, y, width - 18, y + block_height), radius=16, fill="white")
            draw.rectangle((padding, y + 19, padding + 4, y + 43), fill="#bb8a35")
            heading = render_memo._wrap(heading, heading_font, width - 2 * padding - 24)[0]
            draw.text((padding + 16, y + 15), heading, font=heading_font, fill="#22464d")
            for i, line in enumerate(body):
                draw.text((padding + 16, y + 54 + i * 34), line, font=body_font, fill="#364b50")
            y += block_height + 14
        stamp = datetime.fromtimestamp(binding.fetched_at, ZoneInfo(get_community_settings().timezone)).strftime("%m-%d %H:%M")
        draw.text((padding, y + 4), f"Enka · 查询于 {stamp} · 小火猴", font=small_font, fill="#687b80")
        note = "旧缓存 · 接口暂时不可用或查询受限，非最新资料" if stale else "仅展示公开角色资料；更新受游戏展柜缓存影响"
        draw.text((padding, y + 34), note, font=small_font, fill="#956b28" if stale else "#687b80")
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        result = buf.getvalue()
        return result if len(result) <= 1024 * 1024 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
