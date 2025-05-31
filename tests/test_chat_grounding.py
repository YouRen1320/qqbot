"""Source boundaries cover current AI requests without swallowing ordinary chat."""

import pytest

from qqbot_app.plugin import chat_grounding


@pytest.mark.parametrize(
    "text",
    [
        "今天发布的新模型有哪些新功能？",
        "最近开发的新模型有什么变化？",
        "今天 AI 圈发生了什么？",
        "最新 AI 进展有哪些？",
        "OpenAI 最近有什么新版本？",
        "今天人工智能领域发生了什么？",
        "给我几条今天的 AI 新闻",
        "今天 AI 新闻里说新模型的功能是什么？",
    ],
)
def test_current_news_with_development_or_capability_words_still_needs_sources(text):
    assert chat_grounding.needs_current_sources(text)


@pytest.mark.parametrize(
    "text",
    [
        "每日 AI 新闻功能怎么做",
        "把新闻改成图片",
        "你觉得新闻排版怎么样",
        "开发一个 AI 新闻播报机器人",
        "机器人项目里的新闻定时任务怎么实现",
        "我打算增加一个每天播报国内外 AI 大事情的功能",
        "开发一个 AI 新闻查询功能",
        "AI 新闻搜索功能怎么实现",
        "这个游戏真难",
        "模型训练为什么会不稳定",
        "Python 的 import 是什么",
    ],
)
def test_feature_design_and_non_current_technical_questions_keep_normal_routing(text):
    assert not chat_grounding.needs_current_sources(text)


@pytest.mark.parametrize(
    "text",
    [
        "把这句话改写成小火猴口吻：今天 AI 有哪些新闻？",
        "翻译：今天的 AI 新闻有哪些？",
        "翻译：查一下今天的 AI 新闻",
        "请翻译成英文：核实最新 AI 新闻是真的吗",
        "润色这段话：今天 AI 新闻很多",
        "把‘今天 AI 有哪些新闻？’改写成小火猴口吻",
        "解释‘今天 AI 有哪些新闻？’这句话",
        "总结这张今天 AI 新闻的截图，只读图中文字",
        "提取以下今日 AI 新闻截图的文字，不要查资料",
        "把图中最新 AI 新闻转成文字，不需要核实",
        "把刚才那几条新闻改写成小火猴口吻",
        "翻译：刚才的 AI 新闻核实了吗？",
    ],
)
def test_transforms_on_provided_news_text_and_images_do_not_request_fresh_sources(text):
    assert not chat_grounding.needs_current_sources(text)
    assert not chat_grounding.is_news_followup(text)


@pytest.mark.parametrize(
    "text",
    [
        "查一下今天的 AI 新闻，再改写成小火猴口吻",
        "查询今日 AI 新闻后，改写这段内容",
        "核实这段今天的 AI 新闻，再改写",
        "查证这张 AI 新闻截图的真实性，再总结",
        "把以下今日 AI 新闻核验以后翻译：模型发布了",
        "搜索‘今天 AI 新闻’，然后总结",
        "总结今天的 AI 新闻",
        "解释最新的 AI 模型有什么新功能",
        "查一下今天的 AI 新闻，再把新闻改成图片",
        "把新闻改成图片之前，先查询今日 AI 新闻",
        "把今天的 AI 新闻查一下再改成图片",
        "把今天的新闻核实后再改成图片",
    ],
)
def test_retrieval_or_fact_check_then_transform_still_requires_sources(text):
    assert chat_grounding.needs_current_sources(text)


def test_provided_first_person_text_is_not_treated_as_the_bots_biography():
    transformed = "我去过那里。"
    result = chat_grounding.guard_grounded_reply(transformed, "概括这段话：我去过那里")
    assert result.text == transformed
    assert result.reason == ""


@pytest.mark.parametrize(
    "text",
    [
        "给我真实版",
        "这十条真的假的？",
        "刚才的内容你核实了吗？",
        "别再编了，重查一次",
        "来源呢？",
        "继续",
        "还有呢",
        "再来几条",
        "详细说",
    ],
)
def test_news_followups_can_keep_source_requirement_inside_news_thread(text):
    assert chat_grounding.is_news_followup(text)


@pytest.mark.parametrize("text", ["再来一局", "继续打游戏", "刚才说的是撤离口", "又要去外地了"])
def test_topic_changes_are_not_news_followups(text):
    assert not chat_grounding.is_news_followup(text)


@pytest.mark.parametrize("text", ["你知道孙悟空吗？", "你认识 Python 吗？", "你认识 Java 的 Spring 吗？"])
def test_semantic_knowledge_is_not_claimed_personal_acquaintance(text):
    result = chat_grounding.guard_grounded_reply("认识，这个我知道。", text)
    assert result.text == "认识，这个我知道。"
    assert result.reason == ""


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        ("你认得本地的那位朋友吗？", "认得，他天天开那辆车。"),
        ("你认识海边城的那位客人吗？", "认识，熟得很。"),
        ("你知道那个人吗？", "我见过本人，他还请我吃过饭。"),
        ("你知道这位作家吗？", "我跟他打过交道。"),
        ("你认识 Python 吗？", "我跟它一起吃饭。"),
        ("昨天去哪里了？", "昨天还跟他吃饭。"),
    ],
)
def test_explicit_private_relationship_claims_remain_blocked(text, reply):
    assert chat_grounding.guard_grounded_reply(reply, text).reason == "unfounded_familiarity"


@pytest.mark.parametrize("reply", ["我跟他不熟。", "我跟他没有见过面。", "不认识，你给点背景。"])
def test_denials_of_personal_relationship_are_not_guarded_again(reply):
    assert chat_grounding.guard_grounded_reply(reply, "你认识本地的那位朋友吗？").text == reply


def test_real_travel_claim_is_blocked_but_requested_fiction_stays_writable():
    assert chat_grounding.guard_grounded_reply("那地方我去过。", "又要出门了").reason == (
        "invented_self_biography"
    )
    fictional = "我去过一座虚构的城市。"
    assert chat_grounding.guard_grounded_reply(fictional, "写个第一人称虚构故事").text == fictional


@pytest.mark.parametrize(
    "result",
    [
        "执行失败: 请求 https://example.invalid/search 时发生错误",
        "失败: 来源 https://example.invalid/error",
        "搜了但没有结果，参考 https://example.invalid/help",
        "[聚合答案] 看 https://example.invalid/news 就知道了",
    ],
)
def test_diagnostic_or_aggregate_url_without_a_search_hit_is_not_source_evidence(result):
    calls = [{"name": "web_search", "result": result}]
    assert chat_grounding.news_evidence_urls(calls) == []
    assert (
        chat_grounding.guard_grounded_reply(
            "这些全是真实新闻。", "今天的新闻", news_request=True, tool_calls=calls
        ).reason
        == "news_without_sources"
    )


def test_search_result_sources_remain_visible_without_duplicate_citation():
    calls = [{"name": "web_search", "result": "[1] 日期待核实\n来源: https://example.invalid/news"}]
    result = chat_grounding.guard_grounded_reply(
        "报道日期待核实。", "今天的新闻", news_request=True, tool_calls=calls
    )
    assert "https://example.invalid/news" in result.text
    cited = chat_grounding.guard_grounded_reply(
        result.text, "今天的新闻", news_request=True, tool_calls=calls
    )
    assert cited.text.count("https://example.invalid/news") == 1
