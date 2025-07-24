"""
AI 输出过滤 —— 发送前最后一道防线
- 剥离模型原生的工具调用标记（dots/openai XML 形态，防泄漏进群）
- 剥离泄漏的推理过程（<think> 块、"推理步骤"长文），只保留结论
- 剥 markdown（* # ` >）
- 去掉颜文字 / emoji（人设禁止）
- 按调用方提供的上限截断特定短回复
- 命中输出侧黑名单 → 返回 None（上游静默放弃）
"""

import re

from ..config import get_settings
from .reactions import NAMED_FACES

_SETTINGS = get_settings()
_CONTENT_FILTER_ENABLED = _SETTINGS.features.text_moderation and _SETTINGS.moderation_mode == "enforce"
if _CONTENT_FILTER_ENABLED:
    from .blacklist import is_output_blacklisted, is_political_content

SAFE_FACE_IDS = frozenset(NAMED_FACES.values())

# [表情:笑死] / [表情:doge] → 提取名字, 转 [CQ:face,id=178] 给 NoneBot 解析
# 同时容忍中文冒号
_FACE_MARKER_RE = re.compile(r"\[表情[:：]\s*([^\]]{1,12}?)\s*\]")


def _convert_face_markers(s: str) -> str:
    """把命名表情标记转成 OneBot CQ 码, 未知名直接删(免得显示成 '[表情:xxx]' 这种 raw)"""

    def repl(m):
        name = m.group(1).strip()
        face_id = NAMED_FACES.get(name) or NAMED_FACES.get(name.lower())
        return f"[CQ:face,id={face_id}]" if face_id else ""

    return _FACE_MARKER_RE.sub(repl, s)


# markdown 标记残留
_MD_HEAD = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_MD_CODE_BLOCK = re.compile(r"```[\s\S]*?```")
_MD_INLINE_CODE = re.compile(r"`([^`]+)`")
_MD_QUOTE = re.compile(r"^>\s*", re.MULTILINE)
_MD_LIST = re.compile(r"^[-*+]\s+", re.MULTILINE)

# 颜文字（人设禁止）
# 触发字符集只保留几乎只出现在颜文字里的：ω Θ ・ ´ ` 〃 ≧ ≦ ˇ ^ \
# 不再把 > < / = 当触发字符 —— 它们在正常技术/数学输出中太常见（如 "(100 m/s)"、"(a=1)"、"(b<c)"、"(x > 0)"）
# 代价：失去对 (>_<) (=_=) (/_\) 这类纯 ASCII 颜文字的识别；人设禁止颜文字 + Unicode 颜文字更常见，权衡可接受
_KAOMOJI = re.compile(r"[（(][^）)]*[ωΘ・´`〃≧ˇ≦^\\][^）)]*[）)]")
# emoji 范围（粗略）
_EMOJI = re.compile(
    "[\U0001f300-\U0001faff\U00002600-\U000027bf\U0001f000-\U0001f02f]+",
    flags=re.UNICODE,
)

# 收尾的奶音 / 刷屏尾巴：只剥"哒"、波浪号、以及 哦/呢 连发 3+；
# 保留单个语气词，只清理连续卖萌尾巴。
_CUTESY_TAIL = re.compile(r"(哒+|[～~]+|哦{3,}|呢{3,})$")

# ---- 未解析的工具调用标记（模型没走 tool_calls 通道、把调用原文当正文吐出）----
# 形态实例（dots3 私有格式，参数可能是 <parameter> 对或裸 JSON）：
#   <dots_function_call>\n<invoke name="kick">\n{"user_id": "123"}\n</invoke>\n</dots_function_call>
#   <dots_function_call>\n<invoke name="kick">\n<parameter name="target_id">yy</parameter>\n</invoke>\n</dots_function_call>
_TOOL_MARKUP_TAGS = (
    "dots_function_call",
    "function_call",
    "tool_call",
    "tool_use",
    "invoke",
)
_TOOL_MARKUP_BLOCK_RE = re.compile(
    r"<(?:" + "|".join(_TOOL_MARKUP_TAGS) + r")\b[\s\S]*?</(?:" + "|".join(_TOOL_MARKUP_TAGS) + r")\s*>",
    re.IGNORECASE,
)
# 自闭合/残缺的开闭标记也一并清掉（模型截断时会出现半截标记）
_TOOL_MARKUP_LOOSE_RE = re.compile(
    r"</?(?:" + "|".join(_TOOL_MARKUP_TAGS) + r")(?:\s[^<>]*)?/?>", re.IGNORECASE
)
_TOOL_HINT_RE = re.compile(r"<(?:dots_function_call|function_call|tool_call)\b", re.IGNORECASE)


def contains_tool_markup(text: str) -> bool:
    """供发送侧告警使用：正文里是否携带未解析的工具调用标记。"""
    return bool(text) and bool(_TOOL_HINT_RE.search(text) or _TOOL_MARKUP_LOOSE_RE.search(text))


def _strip_tool_markup(s: str) -> str:
    s = _TOOL_MARKUP_BLOCK_RE.sub("", s)
    s = _TOOL_MARKUP_LOOSE_RE.sub("", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


# ---- 泄漏的推理过程 ----
_THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>[\s\S]*?</think(?:ing)?>", re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think(?:ing)?>", re.IGNORECASE)
# 常见 CoT 头：模型把"推理步骤/分析过程"当正文输出
_REASONING_HEAD_RE = re.compile(
    r"(?:\*{0,2})(?:推理步骤|推理过程|思考过程|分析过程|画面分析|逐步分析|分析如下)(?:\*{0,2})\s*[：:]"
)
# 结论头：推理正文后通常跟着这几个标记，保留从这里开始的内容
_FINAL_HEAD_RE = re.compile(
    r"(?:\*{0,2})(?:最终答案|结论与重点总结|重点与核心结论|最终结论|总结)[^：:\n]{0,20}(?:\*{0,2})\s*[：:]"
)


def _strip_reasoning_leak(s: str) -> str:
    """剥掉泄漏的推理过程：有结论标记 → 只留结论；全是过程 → 返回空（上游弃用）。"""
    if _THINK_BLOCK_RE.search(s):
        s = _THINK_BLOCK_RE.sub("", s)
    if not _REASONING_HEAD_RE.search(s):
        # 只有 <think> 开标签没有闭标签：后面全是思考内容，直接弃掉
        if _THINK_OPEN_RE.search(s):
            return ""
        return s
    finals = list(_FINAL_HEAD_RE.finditer(s))
    if finals:
        keep = finals[-1].end()
        return s[keep:].strip()
    return ""


_DUPLICATE_PUNCT_RE = re.compile(r"[\s，。！？、,.!?；;：:'\"“”‘’]+")
_CASUAL_BOILERPLATE_RE = re.compile(
    r"(?:作为一个\s*AI[，,：:]?|我理解你的感受[，,。]?|请(?:保持)?友善交流[，,。]?|"
    r"每个人都有自己的(?:看法|观点)[，,。]?|让我们一起来分析[，,。]?|总的来说[，,：:]?|"
    r"希望(?:这些)?(?:建议)?能帮到你[，,。]?|如果(?:你)?还有问题[，,。]?欢迎继续(?:询问|提问)[，,。]?)",
    re.IGNORECASE,
)

_CODE_HINT_TOKENS = (
    "```",
    "<!DOCTYPE",
    "<html",
    "def ",
    "import ",
    "from ",
    "class ",
    "function ",
    "const ",
    "let ",
    "var ",
    "return ",
    "console.log",
    "if __name__",
    "=>",
    "public ",
    "private ",
    "package ",
    "namespace ",
    "SELECT ",
    "select ",
)


def looks_like_code(text: str) -> bool:
    """识别需要原样保留的代码输出，避免 Markdown 清洗破坏乘号等语法。"""
    if not text:
        return False
    if "```" in text or "<!DOCTYPE" in text or "<html" in text.lower():
        return True
    return text.count("\n") >= 2 and any(token in text for token in _CODE_HINT_TOKENS)


def _strip_markdown(s: str) -> str:
    s = _MD_CODE_BLOCK.sub(lambda m: m.group(0).strip("`"), s)
    s = _MD_INLINE_CODE.sub(r"\1", s)
    s = _MD_HEAD.sub("", s)
    s = _MD_BOLD.sub(r"\1", s)
    s = _MD_ITALIC.sub(r"\1", s)
    s = _MD_QUOTE.sub("", s)
    s = _MD_LIST.sub("", s)
    return s


def _strip_emoji(s: str) -> str:
    def strip_kaomoji(match: re.Match[str]) -> str:
        candidate = match.group(0)
        # Carets and backslashes also occur in real equations. Keep exponent
        # and LaTeX expressions rather than treating every parenthesis as a face.
        if re.search(r"[A-Za-z0-9]\s*(?:\^|\\)[A-Za-z0-9{(]", candidate) or re.search(
            r"\\[A-Za-z]{2,}", candidate
        ):
            return candidate
        return ""

    s = _KAOMOJI.sub(strip_kaomoji, s)
    s = _EMOJI.sub("", s)
    return s


def _truncate(s: str, max_len: int) -> str:
    """按句末标点把超长回复切在"完整句子"边界, 尽量不留半句 + '...'。
    优先级: 窗口内句末标点 → 往前回退到最后一个完整句末(保住 ≥55% 内容) → 软标点 → 硬切。
    目的: 配合 max_len 抬高, 让"说不完"几乎不再出现; 真要截也截在句号处而非半句。
    """
    if len(s) <= max_len:
        return s
    # 1) 优先在 [max_len-20, max_len+10] 区间找硬标点(句号问号叹号), 软切最自然
    for hard in ("。", "！", "？", ".", "!", "?"):
        idx = s.rfind(hard, max_len - 20, max_len + 10)
        if idx >= max_len - 20:
            return s[: idx + 1].rstrip()
    # 2) 窗口里没句末标点 → 往前找最后一个完整句子的结尾, 宁可少说也别断在半句
    #    仅当能保住 ≥55% 内容时回退到完整句; 否则走 3) 软标点, 避免砍得太狠
    sentence_end = max(
        (s.rfind(h, 0, max_len + 10) for h in ("。", "！", "？", ".", "!", "?")),
        default=-1,
    )
    if sentence_end >= int(max_len * 0.55):
        return s[: sentence_end + 1].rstrip()
    # 3) 退一步找软标点(逗号/空格)
    for soft in ("，", ",", " ", "、"):
        idx = s.rfind(soft, max_len - 20, max_len + 10)
        if idx >= max_len - 20:
            return s[: idx + 1].rstrip().rstrip(soft) + "..."
    # 4) 实在找不到: 直接到 max_len, 加 '...' 明示截断(不补'。' 防造单字"句")
    return s[:max_len].rstrip() + "..."


def clean(reply: str, max_len: int | None = None) -> str | None:
    """
    清洗 AI 回复；返回干净文本 or None（命中黑名单要弃用）
    max_len: 硬截断长度。默认 None = ★不截断, 全部打全★（长内容由 __init__ 转成图片卡片）；
             只有"随手看图点评"这类要压成一句话的调用方才传具体值。
    """
    if not reply:
        return None
    s = reply.strip()
    code_mode = looks_like_code(s)

    # 0) 未解析的工具调用标记与泄漏的推理过程必须在所有其他处理之前剥掉。
    #    这些内容一旦发进群就是事故，宁可整条弃用。
    if contains_tool_markup(s):
        import logging as _lg

        _lg.getLogger("chat").warning(f"输出携带未解析工具标记，已剥离 content_chars={len(s)}")
    s = _strip_tool_markup(s)
    s = _strip_reasoning_leak(s)
    if not s:
        return None

    # 1) 黑名单(输出侧窄子集; 通用政治词汇放过, 允许讨论历史/教育内容)
    if _CONTENT_FILTER_ENABLED:
        hit, word = is_output_blacklisted(s)
        if hit:
            # Log the matching rule for operator review without persisting the full reply.
            import logging as _lg

            _lg.getLogger("chat").info(f"输出黑名单命中 rule={word!r} content_chars={len(s)}")
            return None
        political, rule = is_political_content(s)
        if political:
            import logging as _lg

            _lg.getLogger("chat").info(f"输出政治内容命中 rule={rule!r} content_chars={len(s)}")
            return None

    if not code_mode:
        # 普通聊天剥 Markdown 和表情；代码必须原样保留，不能误删乘号或拆坏 HTML。
        math_spans: dict[str, str] = {}

        def preserve_math(match: re.Match[str]) -> str:
            span = match.group(0)
            if span.startswith(("$", r"\(", r"\[")):
                marker = f"\ue000{len(math_spans)}\ue001"
                math_spans[marker] = span
                return marker
            return span

        s = _PROTECTED_SPAN_RE.sub(preserve_math, s)
        s = _strip_markdown(s)
        s = _strip_emoji(s)
        s = _CUTESY_TAIL.sub("", s).rstrip()
        s = _convert_face_markers(s)
        for marker, span in math_spans.items():
            s = s.replace(marker, span)
        s = re.sub(r"\n{2,}", "\n", s).strip()
    if not s:
        return None

    # 7) 截断: 默认 None = 不截断(全部打全); 仅当调用方显式传 max_len 才压短(如随手看图点评)
    if max_len is not None:
        s = _truncate(s, max_len)

    return s.strip() or None


def _trim_outer_quotes(text: str) -> str:
    pairs = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))
    for opening, closing in pairs:
        if len(text) >= 2 and text.startswith(opening) and text.endswith(closing):
            return text[len(opening) : -len(closing)].strip()
    return text


_PROTECTED_SPAN_RE = re.compile(
    r"\[CQ:[^\]\r\n]{1,200}\]|https?://[^\s。！？]+|"
    r"\$\$[\s\S]*?\$\$|(?<!\$)\$[^$\r\n]+\$|"
    r"\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]"
)
_SENTENCE_END_RE = re.compile(r"[。！？?]+[”’\"']?|!(?!=)!*[”’\"']?|\.(?=\s|$)")


def _sentence_parts(text: str) -> list[str]:
    """Find prose boundaries without splitting decimals, URLs, faces or math."""
    protected = list(_PROTECTED_SPAN_RE.finditer(text))
    parts: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(text):
        if any(span.start() <= match.start() < span.end() for span in protected):
            continue
        parts.append(text[start : match.end()])
        start = match.end()
    if text[start:].strip():
        parts.append(text[start:])
    return parts


def remove_sentence_loops(text: str) -> str:
    """Keep the first occurrence of repeated prose; leave tiny meme repeats alone.

    This is deliberately an exact comparison after punctuation normalization,
    rather than a semantic guess that could erase distinct claims or equations.
    """
    if not text or looks_like_code(text):
        return text
    seen: set[str] = set()
    kept: list[str] = []
    for part in _sentence_parts(text):
        key = _DUPLICATE_PUNCT_RE.sub("", part).casefold()
        meaningful = len(key) >= 8 and not _PROTECTED_SPAN_RE.fullmatch(part.strip())
        if meaningful and key in seen:
            continue
        if meaningful:
            seen.add(key)
        kept.append(part)
    return "".join(kept).strip()


def _first_two_sentences(text: str) -> str:
    return "".join(_sentence_parts(text)[:2]).strip()


def _is_complete_sentence(text: str) -> bool:
    stripped = text.rstrip()
    protected = list(_PROTECTED_SPAN_RE.finditer(stripped))
    return any(
        match.end() == len(stripped)
        and not any(span.start() <= match.start() < span.end() for span in protected)
        for match in _SENTENCE_END_RE.finditer(stripped)
    )


def _truncate_casual(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    cut = max_len
    # Atomic spans must never become a broken CQ marker, URL or formula.
    for match in _PROTECTED_SPAN_RE.finditer(text):
        if match.start() < cut < match.end():
            cut = match.start()
            break
    prefix = text[:cut].rstrip()
    complete = [part for part in _sentence_parts(prefix) if _is_complete_sentence(part)]
    if complete:
        return "".join(complete).rstrip()
    minimum_boundary = max(1, int(max_len * 0.55))
    soft = max((prefix.rfind(mark) for mark in ("，", ",", "、", " ")), default=-1)
    if soft >= minimum_boundary:
        # A clause boundary is a readable last resort when the model produces
        # one oversized sentence. Reserve one character for a complete stop.
        return prefix[:soft].rstrip() + "。"
    return prefix


def clean_casual(reply: str, max_len: int = 120) -> str | None:
    """Apply the concise one-paragraph contract only to ordinary non-code chat."""
    cleaned = clean(reply)
    if not cleaned:
        return None
    if looks_like_code(cleaned):
        return cleaned
    text = re.sub(r"\s*\n+\s*", " ", cleaned).strip()
    # Casual chat should not retain generic assistant boilerplate. Serious and
    # technical replies use clean() directly and are intentionally unaffected.
    text = _CASUAL_BOILERPLATE_RE.sub("", text).strip(" ，,。:：")
    if not text:
        return None
    text = _trim_outer_quotes(text)
    text = remove_sentence_loops(text)
    text = _first_two_sentences(text)
    text = _truncate_casual(text, max_len)
    if len(text) <= 24 and text.endswith("。"):
        text = text[:-1]
    return text.strip() or None


def is_near_duplicate(reply: str, recent: list[str]) -> bool:
    """Detect exact repeats after removing only punctuation and whitespace."""
    normalized = _DUPLICATE_PUNCT_RE.sub("", reply).casefold()
    if not normalized:
        return False
    return any(
        _DUPLICATE_PUNCT_RE.sub("", previous).casefold() == normalized for previous in recent if previous
    )
