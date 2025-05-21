"""Optional real-API smoke test for DeepSeek V4 thinking-mode policy."""

from __future__ import annotations

import asyncio
import os
import time

from dotenv import load_dotenv


async def _run_case(label: str, *, thinking: str, effort: str | None, temperature, max_tokens: int):
    from qqbot_app.plugin import ai_client

    cfg = ai_client._PROFILES["default"]
    started = time.perf_counter()
    try:
        response = await ai_client.acompletion(
            model=f"{ai_client._PROVIDER_PREFIX}/{cfg['model']}",
            messages=[
                {"role": "system", "content": "只按要求简洁回答，不输出分析过程。"},
                {
                    "role": "user",
                    "content": "只回复‘在’" if thinking == "disabled" else "用两句话解释异步 IO 的作用。",
                },
            ],
            max_tokens=max_tokens,
            api_base=cfg["api_base"],
            api_key=cfg["api_key"],
            timeout=45,
            num_retries=0,
            **ai_client._provider_request_kwargs(
                cfg=cfg,
                thinking=thinking,
                reasoning_effort=effort,
                temperature=temperature,
            ),
        )
    except Exception as exc:
        print(f"{label}: status=error type={type(exc).__name__}")
        return False

    message = response.choices[0].message
    reasoning = getattr(message, "reasoning_content", None)
    if not reasoning:
        fields = getattr(message, "provider_specific_fields", None) or {}
        reasoning = fields.get("reasoning_content")
    content = str(getattr(message, "content", None) or "")
    latency_ms = int((time.perf_counter() - started) * 1000)
    reasoning_present = bool(reasoning)
    expected_reasoning = thinking == "enabled"
    ok = bool(content.strip()) and reasoning_present == expected_reasoning
    print(
        f"{label}: status={'ok' if ok else 'failed'} thinking={thinking} "
        f"reasoning_present={str(reasoning_present).lower()} chars={len(content)} latency_ms={latency_ms}"
    )
    return ok


async def main() -> int:
    load_dotenv()
    import nonebot

    nonebot.init()
    key = os.getenv("AI_PRIMARY_API_KEY", "").strip()
    model = os.getenv("AI_PRIMARY_MODEL", "").strip()
    api_base = os.getenv("AI_PRIMARY_BASE_URL", "").strip().lower()
    if not key:
        print("DeepSeek smoke test skipped: AI_PRIMARY_API_KEY is not configured.")
        return 0
    if not model.startswith("deepseek-v4-") and "api.deepseek.com" not in api_base:
        print("DeepSeek smoke test skipped: primary profile is not configured for DeepSeek V4.")
        return 0

    casual_ok = await _run_case(
        "casual",
        thinking="disabled",
        effort=None,
        temperature=1.2,
        max_tokens=80,
    )
    detailed_ok = await _run_case(
        "detailed",
        thinking="enabled",
        effort="high",
        temperature=None,
        max_tokens=800,
    )
    return 0 if casual_ok and detailed_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
