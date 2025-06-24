"""The offline chat-style fixture and evaluator remain runnable without an API key."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def test_chat_style_fixture_has_required_coverage():
    root = Path(__file__).resolve().parents[1]
    cases = json.loads((root / "tests/fixtures/chat_style_cases.json").read_text(encoding="utf-8"))
    assert len(cases) >= 30
    modes = {item["expected_mode"] for item in cases}
    assert {"casual", "detailed", "tool"} <= modes
    assert any(item.get("history") for item in cases)
    case_ids = {item["id"] for item in cases}
    assert {
        "audit-help-before-banter",
        "audit-real-person-unknown",
        "audit-no-fake-travel",
        "audit-fresh-topic",
        "audit-rewrite-before-roast",
        "audit-stop-without-final-jab",
        "audit-correction-before-banter",
    } <= case_ids


def test_chat_style_evaluator_offline_passes():
    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, str(root / "scripts/eval_chat_style.py")],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "prompt_duplicates=0" in completed.stdout
    assert "tool_false_positives=0" in completed.stdout
