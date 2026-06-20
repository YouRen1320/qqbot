"""Unit checks for the QQ-side Loomy response adapter."""

import pytest

from qqbot_app.plugin.loomy_remote import _response_text


def test_loomy_response_text_extracts_openai_content():
    payload = {"choices": [{"message": {"content": "  hello  "}}]}
    assert _response_text(payload) == "hello"


@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{"message": {"content": ""}}]}])
def test_loomy_response_text_rejects_invalid_payload(payload):
    with pytest.raises(ValueError):
        _response_text(payload)
