"""
/remove lists the member's Booking Goals as buttons; a tap removes one (issue #6).

It used to take a position typed after /schedule, which shifted every time a goal
fired and crashed on anything but a valid number. Each button now names the goal
it removes, so a tap can only ever remove the goal written on its label.

The store is seeded out of chronological order, so insertion order and the order
the goals fire in disagree.
"""

import asyncio
import os
from datetime import datetime

import pytest
import responses as rsps_lib

from constants import book_endpoint
from domain.models import BookingGoal
from infrastructure.persistence.json_repository import JsonRepository
from tests.telegram_harness import (
    BOX_NAME,
    CLASS_PICKER,
    DAY_BUTTON,
    DAY_PICKER,
    EXPIRED,
    NOTHING_SCHEDULED,
    NOTICE,
    REMOVE_PICKER,
    USER_ID,
    FakeTelegramApi,
    goals,
    serve_timetable,
    start_bot,
    write_schedule_file,
)

GONE = "That booking is no longer scheduled — see /schedule"
REMOVE_FAILED = "❌ Couldn't remove that booking. Please try again with /remove"

EARLIEST = (datetime(2027, 6, 15, 10, 0), "WOD")
MIDDLE = (datetime(2027, 6, 18, 19, 0), "Halterofilia")
LATEST = (datetime(2027, 6, 22, 7, 0), "WOD")
ALL_GOALS = [EARLIEST, MIDDLE, LATEST]


def _stored(goal: tuple[datetime, str]) -> dict:
    start, name = goal
    return {"datetime": start.strftime("%d-%m-%Y %H:%M"), "name": name}


@pytest.fixture
def schedule_file(tmp_path):
    # The goal stored first is the one that fires last.
    return write_schedule_file(
        tmp_path, booking_goals=[_stored(LATEST), _stored(EARLIEST), _stored(MIDDLE)]
    )


@pytest.fixture
def api():
    return FakeTelegramApi()


@pytest.fixture
def wiring(schedule_file, mocker, api):
    return start_bot(schedule_file, mocker, api)


def _button(chat, label: str, list_number: int = -1) -> dict:
    [button] = [
        b for b in chat.buttons(REMOVE_PICKER, list_number) if b["text"] == label
    ]
    return button


def _on_disk(schedule_file) -> list[tuple[datetime, str]]:
    """What a fresh process would read back, not what the live one remembers."""
    return goals(JsonRepository(schedule_file))


def _assert_only(wiring, remaining) -> None:
    """Persisted and scheduled: what's left is exactly ``remaining``."""
    assert goals(wiring.repo) == remaining
    assert wiring.scheduled() == remaining


# ── Listing ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_shows_a_button_per_goal_soonest_first(wiring):
    await wiring.chat.send("/remove")

    assert wiring.chat.texts() == [REMOVE_PICKER]
    labels = [b["text"] for b in wiring.chat.buttons(REMOVE_PICKER)]
    assert labels == [
        "15-06-2027 10:00 WOD",
        "18-06-2027 19:00 Halterofilia",
        "22-06-2027 07:00 WOD",
    ]


@pytest.mark.asyncio
async def test_the_buttons_read_like_the_schedule(wiring):
    await wiring.chat.send("/schedule")
    await wiring.chat.send("/remove")

    schedule_lines = wiring.chat.texts()[0].splitlines()
    labels = [b["text"] for b in wiring.chat.buttons(REMOVE_PICKER)]
    assert [line.split(". ", 1)[1] for line in schedule_lines] == labels


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/remove 2", "/remove 0", "/remove wat"])
async def test_arguments_are_ignored(wiring, command):
    """The old positional habit still leads somewhere useful, and never crashes."""
    await wiring.chat.send(command)

    assert wiring.chat.texts() == [REMOVE_PICKER]
    assert len(wiring.chat.buttons(REMOVE_PICKER)) == 3
    _assert_only(wiring, ALL_GOALS)


@pytest.mark.asyncio
async def test_nothing_scheduled_gets_the_schedule_answer(tmp_path, mocker, api):
    wiring = start_bot(write_schedule_file(tmp_path), mocker, api)

    await wiring.chat.send("/remove")

    assert wiring.chat.texts() == [NOTHING_SCHEDULED]


@pytest.mark.asyncio
async def test_callback_data_fits_telegrams_limit_however_long_the_name(
    tmp_path, mocker, api
):
    long_name = "Halterofilia avanzada con técnica olímpica " * 5
    wiring = start_bot(
        write_schedule_file(
            tmp_path, booking_goals=[_stored((EARLIEST[0], long_name))]
        ),
        mocker,
        api,
    )

    await wiring.chat.send("/remove")
    [button] = wiring.chat.buttons(REMOVE_PICKER)
    assert len(button["callback_data"].encode()) <= 64

    await wiring.chat.tap(button)

    _assert_only(wiring, [])


# ── Tapping ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_tap_removes_that_goal_and_says_which(wiring):
    chat = wiring.chat
    await chat.send("/remove")

    await chat.tap(_button(chat, "18-06-2027 19:00 Halterofilia"))

    _assert_only(wiring, [EARLIEST, LATEST])
    assert (
        chat.texts()[-1] == "Scheduled booking removed: 18-06-2027 19:00 Halterofilia"
    )
    assert len(chat.answered_queries()) == 1
    assert chat.keyboards_stripped() == chat.message_ids(REMOVE_PICKER)


@pytest.mark.asyncio
async def test_a_second_removal_takes_a_fresh_list(wiring):
    chat = wiring.chat
    await chat.send("/remove")
    await chat.tap(_button(chat, "15-06-2027 10:00 WOD"))

    await chat.send("/remove")
    labels = [b["text"] for b in chat.buttons(REMOVE_PICKER)]
    assert labels == ["18-06-2027 19:00 Halterofilia", "22-06-2027 07:00 WOD"]

    await chat.tap(_button(chat, "22-06-2027 07:00 WOD"))
    _assert_only(wiring, [MIDDLE])


@pytest.mark.asyncio
async def test_a_tap_removes_its_goal_even_after_the_one_ahead_fired(wiring, http_mock):
    """Positions would shift by one here and remove the member's 22-06 class."""
    chat = wiring.chat
    await chat.send("/remove")
    middle = _button(chat, "18-06-2027 19:00 Halterofilia")

    # The soonest goal's Booking Attempt runs, on the scheduler's thread.
    serve_timetable(http_mock, ("1000_60", "WOD"))
    http_mock.add(rsps_lib.POST, book_endpoint(BOX_NAME), json={})
    await asyncio.to_thread(wiring.execute_uc.execute, USER_ID, BookingGoal(*EARLIEST))
    assert goals(wiring.repo) == [MIDDLE, LATEST]

    await chat.tap(middle)

    assert goals(wiring.repo) == [LATEST]
    assert (
        chat.texts()[-1] == "Scheduled booking removed: 18-06-2027 19:00 Halterofilia"
    )


@pytest.mark.asyncio
async def test_a_tap_on_a_goal_already_gone_says_so_and_changes_nothing(wiring):
    chat = wiring.chat
    await chat.send("/remove")
    first_list = _button(chat, "15-06-2027 10:00 WOD")
    await chat.send("/remove")
    await chat.tap(_button(chat, "15-06-2027 10:00 WOD"))

    await chat.tap(first_list)

    assert chat.texts()[-1] == GONE
    _assert_only(wiring, [MIDDLE, LATEST])
    assert len(chat.answered_queries()) == 2


@pytest.mark.asyncio
async def test_an_older_list_still_works_after_a_newer_one(wiring):
    chat = wiring.chat
    await chat.send("/remove")
    await chat.send("/remove")

    await chat.tap(_button(chat, "22-06-2027 07:00 WOD", list_number=0))

    _assert_only(wiring, [EARLIEST, MIDDLE])
    assert chat.texts()[-1] == "Scheduled booking removed: 22-06-2027 07:00 WOD"


@pytest.mark.asyncio
async def test_a_list_from_before_a_restart_still_works(
    wiring, schedule_file, mocker, api
):
    await wiring.chat.send("/remove")
    before_restart = _button(wiring.chat, "18-06-2027 19:00 Halterofilia")

    restarted = start_bot(schedule_file, mocker, api)
    await restarted.chat.tap(before_restart)

    _assert_only(restarted, [EARLIEST, LATEST])
    assert (
        restarted.chat.texts()[-1]
        == "Scheduled booking removed: 18-06-2027 19:00 Halterofilia"
    )


@pytest.mark.asyncio
async def test_a_removal_that_cannot_be_saved_says_so(wiring, schedule_file, caplog):
    chat = wiring.chat
    await chat.send("/remove")
    os.chmod(schedule_file, 0o444)  # the store can't be written

    try:
        await chat.tap(_button(chat, "18-06-2027 19:00 Halterofilia"))
    finally:
        os.chmod(schedule_file, 0o644)

    assert chat.texts()[-1] == REMOVE_FAILED
    assert len(chat.answered_queries()) == 1
    assert any(r.levelname == "ERROR" for r in caplog.records)
    # "Probably still there" must be true: the goal is still listed, still
    # stored and still due to fire, rather than half-removed until a restart.
    _assert_only(wiring, ALL_GOALS)
    assert _on_disk(schedule_file) == ALL_GOALS

    await chat.send("/remove")
    await chat.tap(_button(chat, "18-06-2027 19:00 Halterofilia"))

    _assert_only(wiring, [EARLIEST, LATEST])
    assert _on_disk(schedule_file) == [EARLIEST, LATEST]


# ── /remove and an unfinished /add ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_typed_remove_mid_add_cancels_the_add_then_lists(wiring, http_mock):
    chat = wiring.chat
    serve_timetable(http_mock, ("1830_60", "WOD"))
    await chat.send("/add")
    await chat.send(DAY_BUTTON)

    await chat.send("/remove")

    assert chat.texts()[-2:] == [NOTICE, REMOVE_PICKER]
    assert chat.keyboards_stripped() == chat.class_message_ids()


@pytest.mark.asyncio
@pytest.mark.parametrize("picking", ["day", "class"])
async def test_a_remove_tap_mid_add_cancels_the_add_then_removes(
    wiring, http_mock, picking
):
    chat = wiring.chat
    await chat.send("/remove")
    middle = _button(chat, "18-06-2027 19:00 Halterofilia")
    await chat.send("/add")
    if picking == "class":
        serve_timetable(http_mock, ("1830_60", "WOD"))
        await chat.send(DAY_BUTTON)

    await chat.tap(middle)

    assert chat.texts()[-2:] == [
        NOTICE,
        "Scheduled booking removed: 18-06-2027 19:00 Halterofilia",
    ]
    notice = chat.sent()[-2]
    assert notice["reply_markup"] == {"remove_keyboard": True}
    assert chat.keyboards_stripped() == [
        *chat.class_message_ids(),
        middle["message_id"],
    ]
    assert EXPIRED not in chat.texts()
    _assert_only(wiring, [EARLIEST, LATEST])

    # The /add is over: the day keyboard no longer does anything.
    sent = len(chat.texts())
    await chat.send(DAY_BUTTON)
    assert len(chat.texts()) == sent


@pytest.mark.asyncio
async def test_a_remove_tap_on_a_gone_goal_mid_add_still_cancels_the_add(wiring):
    chat = wiring.chat
    await chat.send("/remove")
    stale = _button(chat, "15-06-2027 10:00 WOD")
    await chat.send("/remove")
    await chat.tap(_button(chat, "15-06-2027 10:00 WOD"))
    await chat.send("/add")

    await chat.tap(stale)

    assert chat.texts()[-3:] == [DAY_PICKER, NOTICE, GONE]
    _assert_only(wiring, [MIDDLE, LATEST])


@pytest.mark.asyncio
async def test_a_class_tap_never_removes_a_goal(wiring, http_mock):
    """/remove's handler ignores /add taps: a leftover class button still expires."""
    chat = wiring.chat

    await chat.tap({"callback_data": "0", "message_id": 999})
    await chat.tap({"callback_data": "deadbeef:1", "message_id": 998})

    assert chat.texts() == [EXPIRED, EXPIRED]
    _assert_only(wiring, ALL_GOALS)


@pytest.mark.asyncio
async def test_add_still_completes_after_a_removal(wiring, http_mock):
    chat = wiring.chat
    await chat.send("/remove")
    await chat.tap(_button(chat, "15-06-2027 10:00 WOD"))
    serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.buttons(CLASS_PICKER)[0])

    assert chat.texts()[-1].startswith("✅ Booking scheduled")
    _assert_only(wiring, [(datetime(2027, 6, 15, 18, 30), "WOD"), MIDDLE, LATEST])
