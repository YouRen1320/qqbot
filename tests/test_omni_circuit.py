"""omni 共享 401 熔断器：阈值开启、成功复位、chat_completion 前置短路。"""

from __future__ import annotations

import pytest

from qqbot_app.plugin import ai_client, omni_circuit


@pytest.fixture(autouse=True)
def _reset_circuit():
    omni_circuit.reset()
    yield
    omni_circuit.reset()


def test_breaker_opens_after_three_failures():
    assert not omni_circuit.is_open()
    omni_circuit.record_fail()
    omni_circuit.record_fail()
    assert not omni_circuit.is_open()
    omni_circuit.record_fail()
    assert omni_circuit.is_open()
    assert omni_circuit.remaining_sec() > 0


def test_reset_clears_the_counter():
    omni_circuit.record_fail()
    omni_circuit.record_fail()
    omni_circuit.reset()
    omni_circuit.record_fail()
    assert not omni_circuit.is_open()


async def test_open_breaker_short_circuits_omni_calls(monkeypatch):
    omni_circuit.record_fail()
    omni_circuit.record_fail()
    omni_circuit.record_fail()
    assert omni_circuit.is_open()

    def fail_if_called(*args, **kwargs):
        raise AssertionError("熔断开启时不应解析 provider 链，更不应发起请求")

    monkeypatch.setattr(ai_client, "_capability_chain", fail_if_called)
    assert await ai_client.chat_completion([{"role": "user", "content": "hi"}], profile="omni") is None
