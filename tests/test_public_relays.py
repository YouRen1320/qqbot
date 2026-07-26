from unittest.mock import AsyncMock

from qqbot_app.plugin import music


async def test_music_without_relays_never_contacts_a_private_server(monkeypatch):
    def unexpected_request(*args, **kwargs):
        raise AssertionError("Unexpected relay request")

    for key in ("_NETEASE_RELAY_URL", "_NETEASE_RELAY_AUDIO_URL", "_NETEASE_RELAY_DAILY_URL"):
        monkeypatch.setattr(music, key, "")
    monkeypatch.setattr(music.httpx, "AsyncClient", unexpected_request)
    reply = AsyncMock()
    monkeypatch.setattr(music, "_reply", reply)
    assert await music._search_netease_relay("song") == []
    assert await music._audio_via_relay(10) is None
    await music._handle_recommend(None, None, 1)
    assert reply.await_args.kwargs["source"] == "music.recommend_disabled"
