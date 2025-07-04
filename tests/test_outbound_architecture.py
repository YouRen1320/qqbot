"""Keep new message paths from bypassing the audited outbound gateway."""

from __future__ import annotations

import re
from pathlib import Path


def test_only_outbound_gateway_calls_message_transport_directly():
    source_root = Path(__file__).resolve().parents[1] / "src" / "qqbot_app"
    violations: list[str] = []
    forbidden = (
        "bot.send_group_msg(",
        "bot.send_private_msg(",
        "bot.send(event",
        'call_api("send_group_forward_msg"',
        'call_api("send_group_ai_record"',
        'call_api("upload_group_file"',
    )
    matcher_send = re.compile(r"await\s+\w+\.(?:send|finish)\(")
    for path in source_root.rglob("*.py"):
        if path.name == "outbound.py":
            continue
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if any(token in line for token in forbidden):
                violations.append(f"{path.name}:{line_number}: {stripped}")
            if matcher_send.search(line) and not stripped.endswith(".finish()"):
                violations.append(f"{path.name}:{line_number}: {stripped}")
    assert violations == []
