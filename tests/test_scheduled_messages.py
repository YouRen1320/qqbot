"""Profile-owned scheduled messages support recurring and exact dates."""

from datetime import date

from qqbot_app.plugin import scheduled_messages


def test_exact_schedule_overrides_recurring_schedule():
    messages = {
        "01-01": ("recurring",),
        "2030-01-01": ("one-off",),
    }
    assert scheduled_messages.text_for_today(messages, date(2030, 1, 1)) == "one-off"
    assert scheduled_messages.text_for_today(messages, date(2031, 1, 1)) == "recurring"
    assert scheduled_messages.text_for_today(messages, date(2031, 1, 2)) is None
