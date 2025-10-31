"""Resolve Profile-owned recurring or one-off scheduled messages."""

from datetime import date


def text_for_today(
    messages: dict[str, tuple[str, ...]],
    today: date | None = None,
) -> str | None:
    """Return a deterministic message for YYYY-MM-DD first, then recurring MM-DD."""
    current = today or date.today()
    candidates = messages.get(current.isoformat()) or messages.get(current.strftime("%m-%d"))
    if not candidates:
        return None
    return candidates[current.toordinal() % len(candidates)]
