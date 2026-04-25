"""Update packaged Chinese names from fixed Enka sources; review the diff before release."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "https://raw.githubusercontent.com/EnkaNetwork/API-docs/master/store/"


def main() -> None:
    sources: dict[str, dict] = {}
    digests: dict[str, str] = {}
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        for filename in ("characters.json", "loc.json"):
            with client.stream("GET", SOURCE + filename) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 4 * 1024 * 1024:
                        raise ValueError("catalog source exceeds size limit")
            sources[filename] = json.loads(body)
            digests[filename] = hashlib.sha256(body).hexdigest()
    names = sources["loc.json"]["zh-cn"]
    characters = {}
    for key, value in sources["characters.json"].items():
        # Traveler element variants inherit their name from the base avatar.
        merged = {**sources["characters.json"].get(str(key).split("-", 1)[0], {}), **value}
        if "NameTextMapHash" not in merged:
            # Upstream also contains empty placeholders for unreleased avatars.
            continue
        characters[str(key)] = {
            "name_hash": str(merged["NameTextMapHash"]),
            "element": merged.get("Element", ""),
            "skill_order": merged.get("SkillOrder", []),
            "proud_map": merged.get("ProudMap", {}),
        }
    if len(characters) < 50 or len(names) < 200:
        raise ValueError("incomplete Enka catalog; existing snapshot was not changed")
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": SOURCE,
        "source_sha256": digests,
        "characters": characters,
        "names": names,
    }
    target = ROOT / "src/qqbot_app/community/genshin_catalog.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"catalog: {len(characters)} character variants, {len(names)} Chinese names")


if __name__ == "__main__":
    main()
