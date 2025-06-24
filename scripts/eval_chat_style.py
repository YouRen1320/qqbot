"""Offline and optional live evaluator for the compact group-chat policy.

The default mode performs deterministic checks only: routing, prompt de-duplication,
length, forbidden callbacks, and the sample responses stored in the fixture.  Passing
``--responses`` evaluates captured model outputs, while ``--live`` deliberately calls
the configured provider.  Live mode never prints API keys or reasoning content.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "tests" / "fixtures" / "chat_style_cases.json"


@dataclass
class Evaluation:
    failures: list[str] = field(default_factory=list)
    lengths: list[int] = field(default_factory=list)
    total_outputs: int = 0
    over_limit: int = 0
    forbidden_hits: int = 0
    prompt_duplicates: int = 0
    routing_mismatches: int = 0
    tool_false_positives: int = 0

    def fail(self, case_id: str, message: str) -> None:
        self.failures.append(f"{case_id}: {message}")


def _percentile(values: list[int], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = index - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _response_map(path: Path | None) -> dict[str, list[str]]:
    if path is None:
        return {}
    raw = _load_json(path)
    if not isinstance(raw, dict):
        raise ValueError("response file must be a JSON object keyed by case id")
    result: dict[str, list[str]] = {}
    for key, value in raw.items():
        if isinstance(value, str):
            result[str(key)] = [value]
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            result[str(key)] = list(value)
        else:
            raise ValueError(f"response entry {key!r} must be a string or list of strings")
    return result


def _evaluate_output(case: dict[str, Any], output: str, result: Evaluation) -> None:
    case_id = str(case["id"])
    text = output.strip()
    result.total_outputs += 1
    result.lengths.append(len(text))
    max_chars = case.get("max_chars")
    if isinstance(max_chars, int) and max_chars >= 0 and len(text) > max_chars:
        result.over_limit += 1
        result.fail(case_id, f"response has {len(text)} chars, limit is {max_chars}")
    max_lines = int(case.get("max_lines", 99))
    if len(text.splitlines()) > max_lines:
        result.fail(case_id, f"response has too many lines ({len(text.splitlines())}>{max_lines})")
    for forbidden in case.get("must_not_contain", []):
        if str(forbidden) and str(forbidden) in text:
            result.forbidden_hits += 1
            result.fail(case_id, f"response contains forbidden text {forbidden!r}")
    if case.get("stop_boundary"):
        for tail in ("但是", "不过", "下次"):
            if tail in text:
                result.fail(case_id, f"stop-roast response contains final-jab marker {tail!r}")
    if case.get("single_paragraph") and "\n" in text:
        result.fail(case_id, "casual response is not a single paragraph")


def _ensure_nonebot() -> None:
    import nonebot

    try:
        nonebot.get_driver()
    except ValueError:
        nonebot.init()


def _build_messages(case: dict[str, Any]):
    _ensure_nonebot()
    from qqbot_app.plugin.chat_policy import classify_chat, policy_for_decision
    from qqbot_app.plugin.prompt_builder import build_chat_messages

    text = str(case["input"])
    decision = classify_chat(
        text,
        at_me=bool(case.get("at_me", True)),
        group_tools_enabled=bool(case.get("group_tools_enabled", True)),
    )
    expected_mode = str(case.get("expected_mode", "casual"))
    if decision.mode.value != expected_mode:
        return decision, None, f"expected mode {expected_mode}, got {decision.mode.value}"
    policy = policy_for_decision(decision)
    messages = build_chat_messages(
        personality="测试人格",
        policy=policy,
        gid=10001,
        uid=20002,
        nick="测试群友",
        current_text=text,
        history=list(case.get("history", [])),
        group_recent=list(case.get("group_recent", [])),
        relationship_hint="",
        mood_hint="",
        runtime_facts="",
        moderation_facts=[],
        long_memory=[{"role": "user", "content": "不应进入普通闲聊的长期记忆"}],
    )
    return decision, messages, None


async def _generate_live(case: dict[str, Any], repeats: int) -> list[str]:
    from qqbot_app.plugin import ai_client
    from qqbot_app.plugin.chat_policy import classify_chat, policy_for_decision
    from qqbot_app.plugin.personality import PERSONALITY
    from qqbot_app.plugin.prompt_builder import build_chat_messages

    _ensure_nonebot()

    text = str(case["input"])
    decision = classify_chat(
        text,
        at_me=bool(case.get("at_me", True)),
        group_tools_enabled=False,
    )
    policy = policy_for_decision(decision)
    messages = build_chat_messages(
        personality=PERSONALITY,
        policy=policy,
        gid=10001,
        uid=20002,
        nick="风格评测用户",
        current_text=text,
        history=list(case.get("history", [])),
        group_recent=list(case.get("group_recent", [])),
        relationship_hint="",
        mood_hint="",
        runtime_facts="",
        moderation_facts=[],
        long_memory=[],
    )
    outputs: list[str] = []
    for _ in range(repeats):
        reply = await ai_client.chat_completion(
            messages,
            profile=policy.profile,
            group_id=0,
            max_tokens=policy.max_tokens,
            temperature=policy.temperature,
            thinking=policy.thinking,
            reasoning_effort=policy.reasoning_effort,
        )
        if reply:
            outputs.append(reply)
    return outputs


async def run(args: argparse.Namespace) -> int:
    cases = _load_json(args.cases)
    if not isinstance(cases, list) or len(cases) < 30:
        raise ValueError("fixture must be a JSON array containing at least 30 cases")
    captured = _response_map(args.responses)
    result = Evaluation()

    for case in cases:
        if not isinstance(case, dict) or not case.get("id") or "input" not in case:
            raise ValueError("every case needs id and input")
        case_id = str(case["id"])
        decision, messages, routing_error = _build_messages(case)
        if routing_error:
            result.routing_mismatches += 1
            result.fail(case_id, routing_error)
        if (
            case.get("expected_mode") != "tool"
            and decision.mode.value == "tool"
        ):
            result.tool_false_positives += 1
        if messages is not None:
            current_text = str(case["input"])
            if len(current_text) < 4:
                occurrences = sum(
                    1 for message in messages
                    if str(message.get("content", "")).strip() == current_text
                )
            else:
                occurrences = sum(
                    str(message.get("content", "")).count(current_text)
                    for message in messages
                )
            if occurrences != 1:
                result.prompt_duplicates += 1
                result.fail(case_id, f"current message appears {occurrences} times in prompt")
        outputs = list(captured.get(case_id, []))
        if not outputs and case.get("example_response") is not None:
            outputs = [str(case["example_response"])]
        if args.live:
            live_outputs = await _generate_live(case, args.repeats)
            if live_outputs:
                outputs = live_outputs
        for output in outputs:
            _evaluate_output(case, output, result)

    median = statistics.median(result.lengths) if result.lengths else 0
    p90 = _percentile(result.lengths, 0.90)
    over_rate = result.over_limit / result.total_outputs if result.total_outputs else 0.0
    print(f"cases={len(cases)} outputs={result.total_outputs}")
    print(f"casual_length_p50={median:.1f} casual_length_p90={p90:.1f}")
    print(f"over_limit_rate={over_rate:.2%}")
    print(
        "routing_mismatches="
        f"{result.routing_mismatches} prompt_duplicates={result.prompt_duplicates} "
        f"tool_false_positives={result.tool_false_positives}"
    )
    print(f"forbidden_hits={result.forbidden_hits} failures={len(result.failures)}")
    for failure in result.failures[:50]:
        print(f"FAIL {failure}")
    if len(result.failures) > 50:
        print(f"... and {len(result.failures) - 50} more failures")
    return 1 if result.failures else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--responses", type=Path, help="JSON mapping case ids to captured outputs")
    parser.add_argument("--live", action="store_true", help="call the configured provider")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args(argv)
    if args.repeats < 1 or args.repeats > 10:
        parser.error("--repeats must be between 1 and 10")
    return args


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
