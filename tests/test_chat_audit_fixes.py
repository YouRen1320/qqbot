"""Regression tests for fixes from docs/chat-audit-2026-08-15_16.md.

Covers: tool-markup/reasoning leak stripping (P0-1/P0-2), dots markup
parsing, ad price-sheet detection (P1-12), title word list (P1-11),
and community command no-slash hints (P1-7).
"""

from qqbot_app.community.commands import parse_community_command
from qqbot_app.plugin import output_filter
from qqbot_app.plugin.ad_guard import check_ad
from qqbot_app.plugin.ai_client import _parse_dots_tool_markup
from qqbot_app.plugin.title_request import validate_title


def test_pure_dots_markup_is_dropped():
    t1 = '<dots_function_call>\n<invoke name="kick">\n{"user_id": "12345"}\n</invoke>\n</dots_function_call>'
    t2 = (
        '<dots_function_call>\n<invoke name="kick">\n'
        '<parameter name="target_id">yy</parameter>\n</invoke>\n</dots_function_call>'
    )
    assert output_filter.clean(t1) is None
    assert output_filter.clean(t2) is None


def test_mixed_tool_markup_keeps_surrounding_text():
    t3 = (
        '我看一下。<dots_function_call>\n<invoke name="web_search">\n'
        '{"query": "x"}\n</invoke>\n</dots_function_call>然后再告诉你。'
    )
    out = output_filter.clean(t3)
    assert out is not None
    assert "invoke" not in out
    assert "看一下" in out and "告诉你" in out


def test_reasoning_leak_keeps_final_answer_only():
    t4 = (
        "**推理步骤：**\n\n1. **画面分析**：视频是火影手游。\n\n---\n\n"
        "**最终答案（小火猴风格总结）：**\n这个视频是火影忍者手游，我们这个区是火影忍者手游4945区，大家一起提升战力，一起跨服。"
    )
    out = output_filter.clean(t4)
    assert out is not None
    assert "推理步骤" not in out and "画面分析" not in out
    assert "火影忍者手游" in out and "4945区" in out


def test_reasoning_without_final_is_dropped():
    assert output_filter.clean("**推理步骤：**\n1. 先分析画面。\n2. 再分析声音。") is None


def test_think_block_is_stripped():
    out = output_filter.clean("<think>用户想要总结</think>视频讲的是保持童心，别卷了。")
    assert out is not None and "think" not in out and "童心" in out


def test_final_only_and_normal_replies_are_untouched():
    assert output_filter.clean("**结论与重点总结：** 这视频是主界面展示。") is not None
    assert output_filter.clean("正常回复：今天天气不错。") is not None


def test_dots_markup_parses_to_tool_calls():
    s1 = '<dots_function_call>\n<invoke name="kick">\n{"user_id": "宇智波带土（漂泊浪客）"}\n</invoke>\n</dots_function_call>'
    calls = _parse_dots_tool_markup(s1)
    assert len(calls) == 1 and calls[0].name == "kick"
    assert "宇智波带土" in calls[0].arguments

    s2 = (
        '<dots_function_call>\n<invoke name="kick">\n'
        '<parameter name="target_id">yy</parameter>\n</invoke>\n</dots_function_call>'
    )
    calls = _parse_dots_tool_markup(s2)
    assert len(calls) == 1 and calls[0].name == "kick"
    assert '"target_id": "yy"' in calls[0].arguments.replace(", ", ", ")

    assert _parse_dots_tool_markup("他说他要点歌") == []


# —— P1-12: 带价格表的代练广告（两天内真实漏判样本）——
def test_price_sheet_boost_ads_are_detected():
    ad1 = (
        "组织争霸15全程🔥🔥🔥 天地6r，要塞6r手打12🌹（全程送叛忍，可包月，结束不上号送周胜更多）"
        "更多0.1周胜1r（清空加追回，可包月）秘境包月8.88r 日常包月，25r拉满活跃，送周胜更多 "
        "群号100000006免费团本 不时免费周胜更多"
    )
    ad2 = (
        "4R接今天要塞+叛忍全程 可送周胜更多团本秘境 周胜0.1R/更多0.1R/团本0.5R "
        "接8R金币日常包月（减负必备） 接回流秘境包月3R 包月回流秘境送周胜更多月卡 如有需要请进：100000005"
    )
    assert check_ad(ad1)[0] is True
    assert check_ad(ad2)[0] is True


def test_normal_price_chat_is_not_flagged():
    for text in (
        "这车队市场价是多少米",
        "3块钱一个月 闲鱼上有",
        "那就0.2一次 一天3次 1个月30次 一共6块钱",
        "有没有哪里可以获得体力的软件",
    ):
        assert check_ad(text)[0] is False


# —— P1-11: 两天内实际放行过的低俗头衔全部拦截 ——
def test_vulgar_titles_are_rejected():
    for title in ("小火猴sb", "打飞机大王", "肏小火猴的冯", "肏所有人"):
        assert validate_title(title) != ""


def test_neutral_titles_still_pass():
    for title in ("小火猴他爹", "小火猴老公"):
        assert validate_title(title) == ""


# —— P1-7: 无斜杠的无效社区命令给出纠错提示 ——
def test_no_slash_invalid_report_command_is_intercepted():
    parsed = parse_community_command("群报 昨天")
    assert parsed is not None and parsed.action == "invalid"
    parsed = parse_community_command("/群报 昨天")
    assert parsed is not None and parsed.action == "invalid"
    assert parse_community_command("群报 今天").action == "view_today"


def test_natural_chat_with_ambiguous_prefixes_is_untouched():
    assert parse_community_command("活动 明天有事") is None
    assert parse_community_command("报名 明天截止") is None
