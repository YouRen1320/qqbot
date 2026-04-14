"""Manually verify recorded birthdays against Bangumi's public character API."""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "qqbot-birthday-review/1.0 (https://github.com/YouRen1320/qqbot)"


def main() -> int:
    checked = errors = 0
    with httpx.Client(timeout=15, headers={"User-Agent": USER_AGENT}) as client:
        for filename in ("waifu_roster.json", "husbando_roster.json"):
            roster = json.loads((ROOT / "src/qqbot_app/community" / filename).read_text())
            for character in roster["characters"]:
                birthday = character.get("birthday", "")
                if not birthday:
                    continue
                cid = int(character["character_id"])
                try:
                    response = client.get(f"https://api.bgm.tv/v0/characters/{cid}")
                    response.raise_for_status()
                    detail = response.json()
                    month, day = detail.get("birth_mon"), detail.get("birth_day")
                    actual = f"{int(month):02d}-{int(day):02d}" if month and day else ""
                    if birthday != actual:
                        errors += 1
                        print(f"ERROR {cid}: roster={birthday}, api={actual or 'unknown'}")
                except (httpx.HTTPError, ValueError) as exc:
                    errors += 1
                    print(f"ERROR {cid}: fetch failed ({type(exc).__name__})")
                checked += 1
                time.sleep(0.5)
    print(f"checked={checked} errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
