"""
One registration gate in front of every handler (issue #6).

Each handler used to check registration itself, inconsistently: /start and /add
refused, /schedule claimed nothing was scheduled, /remove crashed and taps were
never checked. Now a single gate answers every command and every tap from an
unregistered user the same way, before any other handler sees the update.
"""

import json
from datetime import datetime

import pytest

from tests.telegram_harness import (
    DAY_BUTTON,
    NOTHING_SCHEDULED,
    Chat,
    FakeTelegramApi,
    serve_timetable,
    start_bot,
    write_schedule_file,
)

STRANGER_ID = 77777777
NO_POWER = "You don't have power here! Ask the master for permission"

GOAL_ON_DISK = {"datetime": "15-06-2027 18:30", "name": "WOD"}
GOAL_ON_DISK_START = datetime(2027, 6, 15, 18, 30)


@pytest.fixture
def schedule_file(tmp_path):
    return write_schedule_file(tmp_path, booking_goals=[GOAL_ON_DISK])


@pytest.fixture
def wiring(schedule_file, mocker):
    return start_bot(schedule_file, mocker, FakeTelegramApi())


@pytest.fixture
def stranger(wiring):
    """A chat with someone the store doesn't know."""
    return Chat(wiring.application, wiring.chat.api, user_id=STRANGER_ID)


def _store(schedule_file) -> list:
    with open(schedule_file) as f:
        return json.load(f)


# ── Unregistered users ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_tells_a_stranger_their_id(stranger):
    await stranger.send("/start")

    assert stranger.texts() == [f"{NO_POWER}\n\nYour id is: {STRANGER_ID}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["/add", "/schedule", "/remove", "/remove 1", "/cancel", "/whatever"]
)
async def test_every_other_command_gets_no_power_and_nothing_else(
    stranger, wiring, schedule_file, command
):
    store_before = _store(schedule_file)

    await stranger.send(command)

    assert stranger.texts() == [NO_POWER]
    assert _store(schedule_file) == store_before
    assert wiring.scheduled() == [(GOAL_ON_DISK_START, "WOD")]


@pytest.mark.asyncio
async def test_a_strangers_tap_is_answered_stripped_and_refused(
    stranger, wiring, schedule_file
):
    store_before = _store(schedule_file)

    await stranger.tap({"callback_data": "rm:202706151830:abcd", "message_id": 999})

    assert stranger.texts() == [NO_POWER]
    assert len(stranger.answered_queries()) == 1
    assert stranger.keyboards_stripped() == [999]
    assert _store(schedule_file) == store_before
    assert wiring.scheduled() == [(GOAL_ON_DISK_START, "WOD")]


@pytest.mark.asyncio
async def test_plain_text_from_a_stranger_stays_ignored(stranger):
    await stranger.send("hello?")

    # Only the startup handshake: nothing was sent, answered or edited.
    assert [method for method, _ in stranger.api.calls] == ["getMe"]


# ── Registered members don't notice it ────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_member_still_gets_the_welcome(wiring):
    await wiring.chat.send("/start")

    assert wiring.chat.texts()[0].startswith("Welcome to Monkey Aim Bot!")
    assert NO_POWER not in wiring.chat.texts()[0]


@pytest.mark.asyncio
async def test_a_member_can_still_add_a_class(wiring, http_mock):
    serve_timetable(http_mock, ("0730_60", "OPEN"))

    await wiring.chat.send("/add")
    await wiring.chat.send(DAY_BUTTON)
    await wiring.chat.tap(wiring.chat.class_buttons()[0])

    assert wiring.chat.texts()[-1].startswith("✅ Booking scheduled")
    assert all(NO_POWER not in text for text in wiring.chat.texts())


@pytest.mark.asyncio
async def test_a_member_with_no_goals_still_hears_nothing_is_scheduled(
    tmp_path, mocker
):
    wiring = start_bot(write_schedule_file(tmp_path), mocker, FakeTelegramApi())

    await wiring.chat.send("/schedule")

    assert wiring.chat.texts() == [NOTHING_SCHEDULED]
