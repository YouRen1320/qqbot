"""显式 TTS 语音回复：触发解析、限频、provider 分发与降级路径测试。"""

from __future__ import annotations

import base64
from dataclasses import replace

from qqbot_app.plugin import state, voice_output


class Event:
    group_id = 10001
    user_id = 40004
    sender = None


class Bot:
    self_id = "30003"

    def __init__(self):
        self.sent = []

    async def send_group_msg(self, group_id=None, message=None):
        self.sent.append(message)


def _patch_synth(monkeypatch, payload: bytes = b"ID3-fake-mp3"):
    captured = []

    async def fake_synth(text):
        captured.append(text)
        return payload

    monkeypatch.setattr(voice_output, "_synth_edge", fake_synth)
    monkeypatch.setattr(voice_output, "_synth_openai", fake_synth)
    return captured


def test_parse_request_variants():
    assert voice_output.parse_request("用语音说我是个大笨蛋") == ("say", "我是个大笨蛋")
    assert voice_output.parse_request("用语音说：早上好") == ("say", "早上好")
    assert voice_output.parse_request("发个语音：今天天气不错") == ("say", "今天天气不错")
    assert voice_output.parse_request("发个语音") == ("bare", "")
    assert voice_output.parse_request("来段语音") == ("bare", "")
    assert voice_output.parse_request("随便聊聊") is None
    assert voice_output.parse_request("用语音说") is None


async def test_say_request_sends_base64_record(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "用语音说 今天股市大涨", at_me=True) is True
    assert captured == ["今天股市大涨"]
    assert len(bot.sent) == 1
    record = bot.sent[0]
    assert "base64://" in str(record)
    encoded = str(record).split("base64://", 1)[1].rstrip("]")
    assert base64.b64decode(encoded) == b"ID3-fake-mp3"


async def test_bare_request_replays_fresh_last_reply(monkeypatch):
    voice_output._reset_for_test()
    state.recent_bot_replies.clear()
    state.group_last_reply_at.clear()
    state.recent_bot_replies[10001].append("这是小火猴刚才说的一句话")
    state.group_last_reply_at[10001] = voice_output.time.time()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "发个语音", at_me=True) is True
    assert captured == ["这是小火猴刚才说的一句话"]


async def test_bare_request_rejects_stale_last_reply(monkeypatch):
    voice_output._reset_for_test()
    state.recent_bot_replies.clear()
    state.group_last_reply_at.clear()
    state.recent_bot_replies[10001].append("很久以前说的一句话")
    state.group_last_reply_at[10001] = voice_output.time.time() - (
        voice_output.LAST_REPLY_FRESH_SEC + 60
    )
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "发个语音", at_me=True) is True
    assert captured == []
    assert "没得重播" in str(bot.sent[-1])


async def test_bare_request_without_history_gives_guidance(monkeypatch):
    voice_output._reset_for_test()
    state.recent_bot_replies.clear()
    _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "发个语音", at_me=True) is True
    assert "没得重播" in str(bot.sent[-1])


async def test_rate_limit_cooldown_consumes_message(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    settings = replace(voice_output._SETTINGS, tts_rate_limit_seconds=60)
    monkeypatch.setattr(voice_output, "_SETTINGS", settings)
    bot = Bot()
    await voice_output.try_handle(bot, Event(), "用语音说 第一条", at_me=True)
    await voice_output.try_handle(bot, Event(), "用语音说 第二条", at_me=True)
    assert captured == ["第一条"]
    assert "冷却" in str(bot.sent[-1])


async def test_over_limit_text_is_refused(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    long_text = "长" * 201
    assert await voice_output.try_handle(bot, Event(), f"用语音说 {long_text}", at_me=True) is True
    assert captured == []
    assert "1～200" in str(bot.sent[-1])


async def test_synthesis_failure_falls_back_to_text(monkeypatch):
    voice_output._reset_for_test()

    async def broken_synth(text):
        raise RuntimeError("provider down")

    monkeypatch.setattr(voice_output, "_synth_edge", broken_synth)
    monkeypatch.setattr(voice_output, "_synth_openai", broken_synth)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "用语音说 重要通知", at_me=True) is True
    assert "先把文字给你：重要通知" in str(bot.sent[-1])


async def test_requires_at_me(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "用语音说 偷偷说的话", at_me=False) is False
    assert captured == []
    assert bot.sent == []


async def test_openai_provider_posts_to_audio_speech(monkeypatch):
    voice_output._reset_for_test()
    settings = replace(
        voice_output._SETTINGS,
        tts_provider="openai",
        tts_api_key="sk-test",
        tts_base_url="https://tts.example.com/v1",
        tts_model="FunAudioLLM/CosyVoice2-0.5B",
        tts_voice="FunAudioLLM/CosyVoice2-0.5B:persona",
    )
    monkeypatch.setattr(voice_output, "_SETTINGS", settings)
    requests = []

    class FakeResp:
        status_code = 200
        content = b"ID3-openai-audio"
        text = ""
        headers = {"content-type": "audio/mpeg"}

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            requests.append((url, headers, json))
            return FakeResp()

    monkeypatch.setattr(voice_output.httpx, "AsyncClient", FakeClient)
    audio = await voice_output._synthesis("早上好")
    assert audio == b"ID3-openai-audio"
    url, headers, payload = requests[0]
    assert url == "https://tts.example.com/v1/audio/speech"
    assert headers["Authorization"] == "Bearer sk-test"
    assert payload["voice"] == "FunAudioLLM/CosyVoice2-0.5B:persona"
    assert payload["input"] == "早上好"


async def test_bare_request_rejects_overlong_last_reply(monkeypatch):
    voice_output._reset_for_test()
    state.recent_bot_replies.clear()
    state.group_last_reply_at.clear()
    state.recent_bot_replies[10001].append("长" * 201)
    state.group_last_reply_at[10001] = voice_output.time.time()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "发个语音", at_me=True) is True
    assert captured == []
    assert "没得重播" in str(bot.sent[-1])


async def test_exact_max_length_is_accepted(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    content = "好" * 200
    assert await voice_output.try_handle(bot, Event(), f"用语音说 {content}", at_me=True) is True
    assert captured == [content]


async def test_colon_without_content_is_not_consumed(monkeypatch):
    voice_output._reset_for_test()
    captured = _patch_synth(monkeypatch)
    bot = Bot()
    assert await voice_output.try_handle(bot, Event(), "发个语音：  ", at_me=True) is False
    assert captured == [] and bot.sent == []
