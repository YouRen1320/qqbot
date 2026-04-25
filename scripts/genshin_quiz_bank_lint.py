"""Verify the genshin quiz bank: structure offline, facts against sources with --live.

Run with the project environment:

    uv run python scripts/genshin_quiz_bank_lint.py            # structural checks only
    uv run python scripts/genshin_quiz_bank_lint.py --live     # also fetch every source page

Live mode fetches each question's source page (Bilibili wiki via its MediaWiki API)
and checks the recorded keywords appear. This verifies page reachability and keyword
presence; human review must still check the answer, explanation and spoiler label.
Exits non-zero on any structural, fetch or keyword error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

BANK_PATH = Path(__file__).resolve().parent.parent / "src/qqbot_app/community/genshin_quiz_bank.json"
WIKI_API = "https://wiki.biligame.com/ys/api.php"
USER_AGENT = "youren-ai-group-assistant-lint/1.0 (https://github.com/YouRen1320/qqbot)"
REQUEST_INTERVAL_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 15.0
_VALID_ANSWERS = frozenset("ABCD")


def structural_check(bank: dict) -> list[str]:
    errors: list[str] = []
    questions = bank.get("questions")
    if not isinstance(questions, list) or len(questions) < 40:
        return [f"bank must contain at least 40 questions, found {len(questions) if isinstance(questions, list) else 'none'}"]
    seen_ids: set[str] = set()
    categories = {"character", "map", "world", "item", "quest"}
    for index, q in enumerate(questions):
        qid = str(q.get("id", "")).strip()
        if not re.fullmatch(r"gz-\d{3}", qid):
            errors.append(f"question #{index + 1}: invalid id {qid!r}")
        elif qid in seen_ids:
            errors.append(f"{qid}: duplicate id")
        seen_ids.add(qid)
        if q.get("category") not in categories:
            errors.append(f"{qid}: invalid category {q.get('category')!r}")
        if q.get("difficulty") not in (1, 2, 3):
            errors.append(f"{qid}: difficulty must be 1-3")
        if not isinstance(q.get("spoiler"), bool):
            errors.append(f"{qid}: spoiler must be boolean")
        options = q.get("options")
        if not isinstance(options, list) or len(options) != 4:
            errors.append(f"{qid}: options must have exactly 4 entries")
        elif len({str(option).strip() for option in options}) != 4:
            errors.append(f"{qid}: options contain duplicates")
        if q.get("answer") not in _VALID_ANSWERS:
            errors.append(f"{qid}: answer must be one of A-D")
        for field in ("question", "explanation", "source_url", "source_page", "version_note"):
            value = str(q.get(field, "")).strip()
            if not value:
                errors.append(f"{qid}: missing {field}")
        keywords = q.get("source_keywords")
        if not isinstance(keywords, list) or not keywords or not all(str(k).strip() for k in keywords):
            errors.append(f"{qid}: source_keywords must be a non-empty list")
        if not str(q.get("question", "")).strip().endswith("？"):
            errors.append(f"{qid}: question should end with ？")
    return errors


def fetch_wikitext(client: httpx.Client, page: str) -> str | None:
    response = client.get(
        WIKI_API,
        params={"action": "parse", "page": page, "format": "json", "prop": "wikitext", "redirect": "1"},
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        return None
    return str(payload.get("parse", {}).get("wikitext", {}).get("*", ""))


def live_check(bank: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS) as client:
        for q in bank["questions"]:
            qid = q["id"]
            page = str(q.get("source_page", "")).strip()
            url = str(q.get("source_url", ""))
            if not page:
                errors.append(f"{qid}: no source_page for live check")
                continue
            if "wiki.biligame.com/ys/" not in url and quote(page) not in url:
                errors.append(f"{qid}: source_url does not match source_page {page!r}")
                continue
            try:
                text = fetch_wikitext(client, page)
            except Exception as exc:
                errors.append(f"{qid}: source fetch failed ({type(exc).__name__})")
                continue
            if text is None:
                errors.append(f"{qid}: wiki page {page!r} does not exist")
                continue
            for keyword in q.get("source_keywords") or []:
                if str(keyword) not in text:
                    errors.append(f"{qid}: keyword {keyword!r} not found on page {page!r}")
            time.sleep(REQUEST_INTERVAL_SECONDS)
    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, default=BANK_PATH)
    parser.add_argument("--live", action="store_true", help="fetch sources and verify keywords")
    args = parser.parse_args()

    bank = json.loads(args.bank.read_text(encoding="utf-8"))
    errors = structural_check(bank)
    warnings: list[str] = []
    if args.live and not errors:
        errors, warnings = live_check(bank)

    counts: dict[str, int] = {}
    for q in bank["questions"]:
        counts[q["category"]] = counts.get(q["category"], 0) + 1
    print(f"questions={len(bank['questions'])} by_category={counts}")
    for line in warnings:
        print(f"WARN {line}")
    for line in errors:
        print(f"ERROR {line}", file=sys.stderr)
    print(f"errors={len(errors)} warnings={len(warnings)} live={args.live}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
