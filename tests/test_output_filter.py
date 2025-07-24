"""Casual output stays short without weakening the shared safety filter."""

from qqbot_app.plugin import output_filter


def test_short_period_is_removed():
    assert output_filter.clean_casual("打，拉我。") == "打，拉我"


def test_casual_output_is_one_paragraph_and_at_most_two_sentences():
    cleaned = output_filter.clean_casual("第一句。\n\n第二句！\n第三句？")
    assert cleaned == "第一句。 第二句！"
    assert "\n" not in cleaned


def test_casual_output_has_a_hard_limit_without_ellipsis():
    cleaned = output_filter.clean_casual("这是一段没有任何停顿的超长普通回复" * 10, max_len=60)
    assert cleaned is not None
    assert len(cleaned) <= 60
    assert not cleaned.endswith("...")


def test_casual_output_preserves_safe_face_marker():
    cleaned = output_filter.clean_casual("收到 [表情:赞]")
    assert cleaned is not None
    assert "[CQ:face,id=76]" in cleaned


def test_code_is_not_casual_truncated():
    source = "```python\nprint('hello')\n```"
    assert output_filter.clean_casual(source, max_len=10) == source


def test_casual_output_removes_generic_assistant_boilerplate():
    assert output_filter.clean_casual("作为一个 AI，我理解你的感受，但是这波确实离谱。") == "但是这波确实离谱"
    assert output_filter.clean_casual("总的来说，希望这些建议能帮到你。") is None


def test_near_duplicate_only_normalizes_punctuation_and_whitespace():
    assert output_filter.is_near_duplicate("行！", ["行。"])
    assert output_filter.is_near_duplicate("打，拉我", ["打拉我。"])
    assert not output_filter.is_near_duplicate("打，拉我", ["来，你开"])


def test_repeated_long_banter_is_removed_before_sentence_limit():
    reply = "你这是把胜负全甩给队友了。你这是把胜负全甩给队友了！先看自己的回放。"
    assert output_filter.clean_casual(reply) == "你这是把胜负全甩给队友了。先看自己的回放"


def test_repeated_paragraph_cycle_keeps_first_occurrences():
    first = "你这口锅都快盘出包浆了。"
    second = "先把刚才那局的回放贴出来。"
    assert output_filter.remove_sentence_loops(first + second + first + second) == first + second


def test_tiny_intentional_meme_repetition_is_preserved():
    assert output_filter.clean_casual("好。好。") == "好。好"


def test_default_casual_limit_is_120_and_prefers_a_complete_short_sentence():
    reply = "先看回放。" + "这局的问题需要逐项核对" * 20 + "。"
    assert output_filter.clean_casual(reply) == "先看回放"
    assert len(output_filter.clean_casual("长回复" * 100)) <= 120


def test_truncation_does_not_leave_a_partial_cq_marker():
    reply = "收到，" + "接梗" * 9 + "[CQ:face,id=76]"
    cleaned = output_filter.clean_casual(reply, max_len=30)
    assert cleaned is not None
    assert len(cleaned) <= 30
    assert "[CQ:" not in cleaned or "[CQ:face,id=76]" in cleaned


def test_decimal_math_and_urls_do_not_consume_sentence_budget():
    reply = "阈值设成 0.75，x != 0 时再判断。来源 https://example.invalid/a?b=1。第三句不用发。"
    cleaned = output_filter.clean_casual(reply)
    assert cleaned == "阈值设成 0.75，x != 0 时再判断。来源 https://example.invalid/a?b=1。"


def test_math_syntax_survives_markdown_and_face_cleaning():
    reply = r"先算 (x^2)，再看 $a*b*c$ 和 \(x \times y\)。不用把乘号吞了。第三句。"
    assert output_filter.clean_casual(reply) == (
        r"先算 (x^2)，再看 $a*b*c$ 和 \(x \times y\)。不用把乘号吞了。"
    )


def test_english_sentences_and_decimal_values_are_preserved():
    assert output_filter.clean_casual("Use 0.5 first. Then retry. Ignore this.") == (
        "Use 0.5 first. Then retry."
    )


def test_detailed_cleaning_still_keeps_long_output_and_code_repetitions():
    detailed = "先检查输入。再检查返回值。最后验证输出。" * 8
    assert output_filter.clean(detailed) == detailed
    code = "```python\nprint('again')\nprint('again')\n```"
    assert output_filter.remove_sentence_loops(code) == code
    assert output_filter.clean_casual(code, max_len=10) == code


def test_empty_casual_budget_cannot_emit_text():
    assert output_filter.clean_casual("行，收到。", max_len=0) is None
