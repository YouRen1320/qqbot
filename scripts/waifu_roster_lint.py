"""Verify the curated waifu roster against the live Bangumi API.

Run manually (or in a scheduled job) with the project environment:

    uv run python scripts/waifu_roster_lint.py

Checks per entry: the character exists, is female, is not NSFW, and the stored
Japanese name matches. A ``name_cn`` mismatch is reported as a warning because
Bangumi's simplified-Chinese alias is edited by the community and occasionally
differs from the display name chosen in the roster. Exits non-zero on errors.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROSTER_PATH = Path(__file__).resolve().parent.parent / "src/qqbot_app/community/waifu_roster.json"
USER_AGENT = (
    "youren-ai-group-assistant-lint/1.0 (https://github.com/YouRen1320/qqbot)"
)
REQUEST_INTERVAL_SECONDS = 0.5
REQUEST_TIMEOUT_SECONDS = 15.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", type=Path, default=ROSTER_PATH, help="roster JSON path")
    parser.add_argument("--gender", default="female", help="expected Bangumi gender (female/male)")
    args = parser.parse_args()

    payload = json.loads(args.roster.read_text(encoding="utf-8"))
    characters = payload.get("characters") or []
    if not characters:
        print("roster has no characters", file=sys.stderr)
        return 1

    errors: list[str] = []
    warnings: list[str] = []
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        for entry in characters:
            character_id = int(entry["character_id"])
            url = f"https://api.bgm.tv/v0/characters/{character_id}"
            try:
                response = client.get(url)
                response.raise_for_status()
                detail = response.json()
            except Exception as exc:
                errors.append(f"character {character_id}: fetch failed ({type(exc).__name__})")
                continue
            label = f"{entry.get('name_cn') or entry.get('name')} ({character_id})"
            if detail.get("gender") != args.gender:
                errors.append(f"{label}: gender is {detail.get('gender')!r}, expected {args.gender}")
            if detail.get("nsfw"):
                errors.append(f"{label}: marked NSFW on Bangumi")
            if str(detail.get("name", "")).strip() != str(entry.get("name", "")).strip():
                errors.append(
                    f"{label}: name mismatch roster={entry.get('name')!r} api={detail.get('name')!r}"
                )
            api_cn = ""
            for box in detail.get("infobox") or []:
                if box.get("key") == "简体中文名":
                    value = box.get("value")
                    api_cn = value if isinstance(value, str) else "/".join(map(str, value))
                    break
            roster_cn = str(entry.get("name_cn", "")).strip()
            if roster_cn and api_cn and roster_cn != api_cn:
                warnings.append(f"{label}: name_cn={roster_cn!r} differs from Bangumi alias {api_cn!r}")
            if not roster_cn and not api_cn and not str(entry.get("name", "")).strip().isascii():
                warnings.append(f"{label}: no simplified-Chinese alias recorded on Bangumi")
            time.sleep(REQUEST_INTERVAL_SECONDS)

    for line in warnings:
        print(f"WARN {line}")
    for line in errors:
        print(f"ERROR {line}", file=sys.stderr)
    print(f"checked={len(characters)} errors={len(errors)} warnings={len(warnings)}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
