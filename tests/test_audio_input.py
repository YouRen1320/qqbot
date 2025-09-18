"""Native audio and local transcription fallback regressions."""

from qqbot_app.plugin import audio_input


async def test_native_audio_response_wins_without_local_transcription(monkeypatch):
    async def native(**kwargs):
        assert kwargs["kind"] == "audio"
        assert kwargs["url"] == "https://grouptalk.c2c.qq.com/voice.amr"
        return "听到了"

    async def should_not_transcribe(_url):
        raise AssertionError("local fallback should not run")

    monkeypatch.setattr(audio_input.multimodal, "respond", native)
    monkeypatch.setattr(audio_input.audio_media, "transcribe_url", should_not_transcribe)

    result = await audio_input.respond(
        "https://grouptalk.c2c.qq.com/voice.amr",
        "",
        "persona",
        group_id=10001,
    )

    assert result == "听到了"


async def test_audio_falls_back_to_transcript_and_normal_text_chain(monkeypatch):
    calls = []

    async def native(**_kwargs):
        return None

    async def transcribe(_url):
        return "明天几点集合"

    async def text_chat(messages, **kwargs):
        calls.append((messages, kwargs))
        return "明天九点"

    monkeypatch.setattr(audio_input.multimodal, "respond", native)
    monkeypatch.setattr(audio_input.audio_media, "transcribe_url", transcribe)
    monkeypatch.setattr(audio_input, "chat_completion", text_chat)

    result = await audio_input.respond(
        "https://grouptalk.c2c.qq.com/voice.amr",
        "回答这段语音",
        "persona",
        group_id=10001,
    )

    assert result == "明天九点"
    assert "明天几点集合" in calls[0][0][-1]["content"]
    assert calls[0][1]["thinking"] == "enabled"
    assert calls[0][1]["max_tokens"] is None
