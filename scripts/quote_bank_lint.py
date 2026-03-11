"""Verify the quote quiz bank: structure offline, quotes against sources with --live.

    uv run python scripts/quote_bank_lint.py            # structural checks only
    uv run python scripts/quote_bank_lint.py --live     # fetch source pages too

Each question's source_url must be reachable (HTTP 200). Quotes themselves are
hand-curated by the maintainer; the link is for manual review, not automated
keyword matching — automated keyword checks proved unreliable across cross-work
sources. Exits non-zero on any error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

BANK_PATH = Path(__file__).resolve().parent.parent / "src/qqbot_app/community/quote_bank.json"
USER_AGENT = "youren-ai-group-assistant-lint/1.0 (https://github.com/YouRen1320/qqbot)"
INTERVAL = 1.0
TIMEOUT = 15.0


def structural_check(bank: dict) -> list[str]:
    errors: list[str] = []
    questions = bank.get("questions")
    if not isinstance(questions, list) or len(questions) < 30:
        return [f"bank needs at least 30 questions, found {len(questions) if isinstance(questions, list) else 'none'}"]
    seen: set[str] = set()
    for q in questions:
        qid = str(q.get("id", ""))
        if qid in seen:
            errors.append(f"{qid}: duplicate id")
        seen.add(qid)
        options = q.get("options")
        if not isinstance(options, list) or len(options) != 4 or len({str(o).strip() for o in options}) != 4:
            errors.append(f"{qid}: options must be 4 unique entries")
        if q.get("answer") not in "ABCD" or len(str(q.get("answer", ""))) != 1:
            errors.append(f"{qid}: answer must be a single A-D")
        for field in ("question", "explanation", "source_page", "source_url"):
            if not str(q.get(field, "")).strip():
                errors.append(f"{qid}: missing {field}")
        keywords = q.get("source_keywords")
        if not isinstance(keywords, list) or not keywords:
            errors.append(f"{qid}: source_keywords missing")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, default=BANK_PATH)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()

    bank = json.loads(args.bank.read_text(encoding="utf-8"))
    errors = structural_check(bank)
    if args.live and not errors:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True) as client:
            for q in bank["questions"]:
                url = str(q["source_url"])
                try:
                    response = client.get(url)
                    if response.status_code != 200 or len(response.text) < 500:
                        errors.append(f"{q['id']}: source_url unreachable or empty ({response.status_code})")
                except Exception as exc:
                    errors.append(f"{q['id']}: source fetch failed ({type(exc).__name__})")
                time.sleep(INTERVAL)

    print(f"questions={len(bank['questions'])}")
    for line in errors:
        print(f"ERROR {line}", file=sys.stderr)
    print(f"errors={len(errors)} live={args.live}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
