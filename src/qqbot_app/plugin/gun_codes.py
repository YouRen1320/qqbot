"""Optional operator-supplied loadout-code lookup example."""

import json
import os
import random
from pathlib import Path
from typing import Optional

from nonebot.log import logger

_DATA_PATH = Path(
    os.getenv("GUN_CODES_PATH", str(Path(__file__).parent / "data" / "gun_codes.json"))
).expanduser()

# 触发词：含其中任意一个 + 命中枪名才算意图明确
_INTENT_WORDS = (
    "改枪码",
    "改枪",
    "配装码",
    "配装",
    "压枪",
    "怎么改",
    "改成",
    "改件",
    "配件码",
    "枪码",
)

_PREFIXES = [
    "{name} 的可用配置如下：",
    "查到 {name} 的这些配置：",
]

_SUFFIXES = [
    "配置码可能随版本更新失效，请以当前版本为准。",
    "使用前请确认它适用于当前版本。",
]


class _WeaponDB:
    def __init__(self) -> None:
        self.weapons: list[dict] = []
        self.alias_map: dict[str, dict] = {}  # lowercase alias → weapon dict
        self._load()

    def _load(self) -> None:
        try:
            raw = _DATA_PATH.read_text(encoding="utf-8")
            data = json.loads(raw)
            self.weapons = data.get("weapons", [])
            self.alias_map = {}
            for w in self.weapons:
                for a in w.get("aliases", []) + [w["name"]]:
                    self.alias_map[a.lower()] = w
            logger.info(f"gun_codes 加载完成: {len(self.weapons)} 把枪 / {len(self.alias_map)} 个别名")
        except FileNotFoundError:
            logger.warning(f"gun_codes 数据文件不存在: {_DATA_PATH}")
        except Exception as e:
            logger.warning(f"gun_codes 加载失败: {e}")

    def find(self, text: str) -> Optional[dict]:
        """文本里扫枪名/别名，命中最长的一个（避免 AKM 被 AK 抢匹配）"""
        text_lower = text.lower()
        hits: list[tuple[int, dict]] = []
        for alias, weapon in self.alias_map.items():
            if alias in text_lower:
                hits.append((len(alias), weapon))
        if not hits:
            return None
        hits.sort(key=lambda x: -x[0])  # 长别名优先
        return hits[0][1]


_DB = _WeaponDB()


def _has_intent(text: str) -> bool:
    return any(w in text for w in _INTENT_WORDS)


def try_match(text: str) -> Optional[str]:
    """
    检查文本是否在问改枪码，命中返回拼好的回复，否则 None。
    要求：触发词 + 命中枪名同时满足，避免误触发。
    """
    if not text or not _has_intent(text):
        return None
    weapon = _DB.find(text)
    if not weapon:
        return None

    name = weapon["name"]
    codes = weapon.get("codes", [])
    if not codes:
        return None

    prefix = random.choice(_PREFIXES).format(name=name)
    lines = [prefix]
    for c in codes:
        lines.append(f"{c['mode']} {c['tag']}: {c['code']}")
    lines.append(random.choice(_SUFFIXES))
    return "\n".join(lines)
