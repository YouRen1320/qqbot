"""Provider-native multimodal message construction."""

from qqbot_app.plugin import multimodal


def test_multiple_images_preserve_order_before_the_text_instruction():
    messages = multimodal.build_messages(
        kind="image",
        urls=["https://media.test/one.jpg", "https://media.test/two.jpg"],
        prompt="比较两张图",
        personality="persona",
    )

    content = messages[-1]["content"]
    assert [item["type"] for item in content] == ["image_url", "image_url", "text"]
    assert content[0]["image_url"]["url"].endswith("one.jpg")
    assert content[1]["image_url"]["url"].endswith("two.jpg")
    assert content[2]["text"] == "比较两张图"
    assert "只依据实际可见内容" in messages[0]["content"]
    assert "不得把聊天历史中的旧描述" in messages[0]["content"]
