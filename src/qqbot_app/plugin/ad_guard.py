"""
群广告检测。

使用高精度本地启发式规则，不调用模型。强广告词可直接命中；普通推广词必须和
联系方式、群号或多个招揽信号组合出现，避免误伤正常聊天和技术链接。
"""

import re

_STRONG_WORDS = (
    "刷单",
    "代刷",
    "日结工资",
    "急招兼职",
    "兼职群",
    "加v详谈",
    "加微详谈",
    "低价出售",
    "高价回收",
    "包赚",
    "稳赚",
    "躺赚",
    "月入过万",
    "日入过千",
    "菠菜",
    "博彩",
    "下注",
    "彩票计划",
    "上分平台",
    "无抵押放款",
    "借款渠道",
    "解封代办",
    "一手货源",
    "厂家直销",
    "招代理",
    "扫码进群",
    "进群领福利",
    "网赚项目",
    "副业带你",
    "带你赚钱",
)

_STRONG_PATTERNS = (
    # QQ groups do not require an explicit phone number: users can contact the
    # sender directly. Keep the no-contact rule narrow to paid-gaming language.
    re.compile(r"(?:代练|代打|接(?:新区)?开荒).{0,60}(?:有意)?(?:私聊|私我)"),
)

_WEAK_WORDS = (
    "兼职",
    "日结",
    "代练",
    "代充",
    "接单",
    "优惠",
    "折扣",
    "低价",
    "出售",
    "收购",
    "加我",
    "私我",
    "私聊",
    "咨询",
    "合作",
    "推广",
    "引流",
    "进群",
    "报名",
    "限时",
    "名额",
    "福利",
    "返现",
    "佣金",
    "招学员",
    "收徒",
    "课程",
    "培训",
    "包月",
)

_CONTACT_PATTERNS = (
    re.compile(r"(加|\+|➕)\s*(v|vx|wx|微|薇|微信)", re.IGNORECASE),
    re.compile(r"(vx|wx|微信|薇信|威信)\s*[:：号]?\s*[a-z0-9_-]{4,}", re.IGNORECASE),
    re.compile(r"([qQ]{1,2}群|群号|扣群|进群|请进群|请进|加群)\s*[:：号]?\s*\d{6,}"),
    re.compile(r"\b\d{7,12}\b"),
)

# chat-audit 2026-08-15 P1-12：带价格表的代练广告（"周胜0.1R/包月8.88r"）。
# 两个及以上"服务词+价格"组合即可判定，普通聊价格不会同时叠多个服务词。
_PRICE_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?\s*[rR元￥¥块]")
_SERVICE_WORDS = ("周胜", "包月", "团本", "秘境", "要塞", "叛忍", "代练", "代打", "日常", "金币")

_MIN_LEN = 8


def check_ad(text: str) -> tuple[bool, str]:
    """返回是否为高置信广告及不含原文的命中说明。"""
    value = (text or "").strip()
    if len(value) < _MIN_LEN:
        return False, ""
    lowered = value.casefold()

    for word in _STRONG_WORDS:
        if word in lowered:
            return True, f"强广告词:{word}"
    for pattern in _STRONG_PATTERNS:
        if pattern.search(value):
            return True, "强广告模式:游戏服务招揽"

    weak_hits = [word for word in _WEAK_WORDS if word in lowered]
    contact_hits = sum(1 for pattern in _CONTACT_PATTERNS if pattern.search(value))

    # 价格表判定：服务词 >=2 且出现定价 → 高置信广告（无需联系方式也成立）
    service_hits = [word for word in _SERVICE_WORDS if word in value]
    if len(service_hits) >= 2 and len(_PRICE_TOKEN_RE.findall(value)) >= 2:
        return True, "强广告模式:代练价格表"

    # 联系方式加一个招揽词才按广告处理；单纯讨论游戏内容不处罚。
    if contact_hits:
        weak_hits.append(f"联系方式x{contact_hits}")
    if contact_hits and len(weak_hits) >= 2:
        return True, "广告信号:" + "+".join(weak_hits[:5])
    return False, ""
