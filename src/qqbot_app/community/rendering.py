"""Pure text rendering for transport-independent community card DTOs."""

from __future__ import annotations

from .models import CommunityCard


def render_card_text(card: CommunityCard, *, max_chars: int = 4000) -> str:
    lines = [f"【{card.title.strip()}】"]
    if card.subtitle.strip():
        lines.append(card.subtitle.strip())
    for section in card.sections:
        if section.heading.strip():
            lines.extend(("", section.heading.strip()))
        lines.extend(line.strip() for line in section.lines if line.strip())
    if card.footer.strip():
        lines.extend(("", card.footer.strip()))
    text = "\n".join(lines).strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"
