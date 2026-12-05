"""
Integration tests for /schedule and /remove listing Booking Goals in the order
they will fire.

Real repository, real scheduler, real use cases, the bot's real Application.
Only Telegram is faked out; these two commands touch no HTTP at all.

These tests seed the store deliberately out of order so that insertion order and
chronological order disagree — the only way to tell which one the bot is using.
"""

from datetime import datetime

import pytest

from infrastructure.persistence.json_repository import JsonRepository
from tests.telegram_harness import (
    REMOVE_PICKER,
    FakeTelegramApi,
    goals,
    start_bot,
    write_schedule_file,
)

# Seeded in an order no member would produce by accident: the goal stored first is
# the one that fires last. Every assertion below would also pass under insertion
# order if these were seeded chronologically.
LAST_STORED_FIRST = {"datetime": "22-06-2027 07:00", "name": "WOD"}
EARLIEST = {"datetime": "15-06-2027 10:00", "name": "WOD"}
MIDDLE = {"datetime": "18-06-2027 19:00", "name": "Halterofilia"}


@pytest.fixture
def schedule_file(tmp_path):
    return write_schedule_file(
        tmp_path, booking_goals=[LAST_STORED_FIRST, EARLIEST, MIDDLE]
    )


@pytest.fixture
def wiring(schedule_file, mocker):
    return start_bot(schedule_file, mocker, FakeTelegramApi())


def _goals_on_disk(schedule_file):
    """What a fresh process would read back, not what the live instance remembers."""
    return goals(JsonRepository(schedule_file))


# ── /schedule ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_schedule_lists_booking_goals_soonest_first(wiring):
    await wiring.chat.send("/schedule")

    assert wiring.chat.texts()[-1] == (
        "1. 15-06-2027 10:00 WOD\n"
        "2. 18-06-2027 19:00 Halterofilia\n"
        "3. 22-06-2027 07:00 WOD\n"
    )


# ── /remove lists the goals in the same order ─────────────────────────────────


@pytest.mark.asyncio
async def test_tapping_the_first_button_removes_the_goal_listed_first(
    wiring, schedule_file
):
    """Under insertion order this deletes the 22-06 WOD — the member's last class."""
    await wiring.chat.send("/remove")
    await wiring.chat.tap(wiring.chat.buttons(REMOVE_PICKER)[0])

    assert _goals_on_disk(schedule_file) == [
        (datetime(2027, 6, 18, 19, 0), "Halterofilia"),
        (datetime(2027, 6, 22, 7, 0), "WOD"),
    ]


@pytest.mark.asyncio
async def test_tapping_the_last_button_removes_the_goal_listed_last(
    wiring, schedule_file
):
    """The far end of the list, where an off-by-one would still look plausible."""
    await wiring.chat.send("/remove")
    await wiring.chat.tap(wiring.chat.buttons(REMOVE_PICKER)[-1])

    assert _goals_on_disk(schedule_file) == [
        (datetime(2027, 6, 15, 10, 0), "WOD"),
        (datetime(2027, 6, 18, 19, 0), "Halterofilia"),
    ]


@pytest.mark.asyncio
async def test_remove_names_the_goal_it_deleted(wiring):
    """Naming the deletion makes a mistaken tap visible instead of silent."""
    await wiring.chat.send("/remove")
    await wiring.chat.tap(wiring.chat.buttons(REMOVE_PICKER)[0])

    assert wiring.chat.texts()[-1] == "Scheduled booking removed: 15-06-2027 10:00 WOD"
