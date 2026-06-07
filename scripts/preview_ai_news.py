#!/usr/bin/env python3
"""Lightweight real-source smoke test. Run in a separate container, never in the live bot process."""

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from qqbot_app.news import editor, sources
from qqbot_app.news.config import get_news_settings


async def run(output: Path) -> None:
    """Exercise the real editor with a thin HTTP transport, without loading NoneBot or LiteLLM."""
    settings = get_news_settings()
    end = datetime.now(ZoneInfo(settings.timezone))
    start = end - timedelta(days=1)
    collection = await sources.collect(start, end)
    output.with_suffix(".sources.json").write_text(json.dumps({
        "articles": [a.to_dict() for a in collection.articles],
        "failed_sources": collection.failed_sources, "successful_sources": collection.successful_sources,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"collected={len(collection.articles)} failed_sources={collection.failed_sources}", flush=True)
    primary_keys = [v.strip() for v in (os.getenv("AI_PRIMARY_API_KEYS", "").replace("\n", ",") + "," + os.getenv("AI_PRIMARY_API_KEY", "")).split(",") if v.strip()]
    key = os.getenv("AI_PRO_API_KEY", "").strip() or (primary_keys[0] if primary_keys else "")
    base = (os.getenv("AI_PRO_BASE_URL") or os.getenv("AI_PRIMARY_BASE_URL", "")).rstrip("/")
    model = os.getenv("AI_PRIMARY_MODEL_PRO") or os.getenv("AI_PRIMARY_MODEL", "")
    if not key or not base or not model:
        raise RuntimeError("news smoke requires configured pro/primary provider")
    calls = []

    async def model_call(system: str, payload: dict, max_tokens: int) -> dict:
        active_key, active_base, active_model = key, base, model
        if system == editor.REVIEW_PROMPT and settings.review_profile != "pro":
            prefix = "AI_" + settings.review_profile.upper()
            active_key = os.environ[prefix + "_API_KEY"]
            active_base = os.environ[prefix + "_BASE_URL"].rstrip("/")
            active_model = os.environ[prefix + "_MODEL"]
        body = {"model": active_model, "messages": [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                "temperature": 0.2, "max_tokens": max_tokens}
        headers = {"Authorization": f"Bearer {active_key}"}
        if active_model.lower().startswith("dots"):
            body["chat_template_kwargs"] = {"enable_thinking": False}
            headers["api-key"] = active_key
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(active_base + "/chat/completions", json=body, headers=headers)
            if not response.is_success:
                raise RuntimeError(f"news_smoke_model_http_{response.status_code}")
            data = response.json()
        raw = data["choices"][0]["message"]["content"]
        calls.append({"response": raw, "usage": data.get("usage"), "finish_reason": data["choices"][0].get("finish_reason")})
        output.with_suffix(".editor.json").write_text(json.dumps(calls, ensure_ascii=False, indent=2), encoding="utf-8")
        return editor.parse_json(raw)

    editor._model = model_call
    payload = await editor.edit(collection, start, end, [], settings.max_items)
    output.write_text(editor.render(payload, preview=True) + "\n", encoding="utf-8")
    output.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"news-preview-ok items={len(payload['items'])}; no QQ connection or messages", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.output))
