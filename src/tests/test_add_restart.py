"""
/add restarts instead of getting stuck (issue #3).

The bug lives in how python-telegram-bot routes updates between handlers, so
these tests drive the bot's real ``Application`` through the shared harness.
"""

import os
from datetime import datetime

import pytest

from tests.telegram_harness import (
    DAY_BUTTON,
    DAY_PICKER,
    EXPIRED,
    NOTICE,
    REMOVE_PICKER,
    FakeTelegramApi,
    USER_ID,
    goals,
    serve_timetable as _serve_timetable,
    start_bot,
    write_schedule_file,
)

SCHEDULE_FAILED = "❌ Couldn't schedule that class. Please try again with /add"


@pytest.fixture
def schedule_file(tmp_path):
    return write_schedule_file(tmp_path)


@pytest.fixture
def wiring(schedule_file, mocker):
    return start_bot(schedule_file, mocker, FakeTelegramApi())


def _goals(wiring) -> list[tuple[datetime, str]]:
    return goals(wiring.repo)


def _wod_on_15_june() -> tuple[datetime, str]:
    return (datetime(2027, 6, 15, 18, 30), "WOD")


# ── The normal path is unchanged ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_completed_add_schedules_the_tapped_class(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("0730_60", "OPEN"), ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[1])

    assert _goals(wiring) == [_wod_on_15_june()]
    assert chat.texts()[-1].startswith("✅ Booking scheduled")
    assert NOTICE not in chat.texts()


# ── /add always starts over ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_second_add_shows_the_day_picker_again(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send("/add")

    assert chat.texts() == [DAY_PICKER, DAY_PICKER]

    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[0])

    assert _goals(wiring) == [_wod_on_15_june()]


# ── Any other command ends an unfinished /add and still does its job ─────────


@pytest.mark.asyncio
async def test_schedule_mid_add_cancels_it_before_listing_goals(wiring, http_mock):
    chat = wiring.chat

    await chat.send("/add")
    await chat.send("/schedule")

    assert chat.texts() == [
        DAY_PICKER,
        NOTICE,
        "You don't have any class booking scheduled yet",
    ]
    notice = chat.sent()[1]
    assert notice["reply_markup"] == {"remove_keyboard": True}


@pytest.mark.asyncio
async def test_add_works_again_after_being_interrupted(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send("/schedule")
    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[0])

    assert _goals(wiring) == [_wod_on_15_june()]


@pytest.mark.asyncio
async def test_a_day_sent_after_the_interruption_is_ignored(wiring, http_mock):
    """The interrupted /add is over, so its day keyboard no longer does anything."""
    chat = wiring.chat

    await chat.send("/add")
    await chat.send("/start")
    await chat.send(DAY_BUTTON)  # no timetable is served: nothing may fetch one

    assert chat.texts()[:2] == [DAY_PICKER, NOTICE]
    assert chat.texts()[2].startswith("Welcome to Monkey Aim Bot!")
    assert len(chat.texts()) == 3


@pytest.mark.asyncio
async def test_an_unknown_command_also_cancels_an_unfinished_add(wiring, http_mock):
    chat = wiring.chat

    await chat.send("/add")
    await chat.send("/whatever")

    assert chat.texts() == [DAY_PICKER, NOTICE]


@pytest.mark.asyncio
async def test_cancel_mid_add_sends_only_its_own_reply(wiring, http_mock):
    chat = wiring.chat

    await chat.send("/add")
    await chat.send("/cancel")

    assert chat.texts() == [DAY_PICKER, "Booking cancelled."]


@pytest.mark.asyncio
async def test_a_command_with_no_add_open_sends_no_notice(wiring, http_mock):
    chat = wiring.chat

    await chat.send("/schedule")
    await chat.send("/start")

    assert NOTICE not in chat.texts()
    assert len(chat.texts()) == 2


# ── Class buttons from an abandoned /add are removed ─────────────────────────


@pytest.mark.asyncio
async def test_remove_mid_add_strips_the_class_buttons_and_still_removes(
    wiring, http_mock
):
    from domain.models import BookingGoal

    chat = wiring.chat
    wiring.repo.add_booking_goal(USER_ID, BookingGoal(*_wod_on_15_june()))
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.send("/remove")

    assert chat.keyboards_stripped() == chat.class_message_ids()
    assert chat.texts()[-2:] == [NOTICE, REMOVE_PICKER]

    await chat.tap(chat.buttons(REMOVE_PICKER)[0])

    assert chat.texts()[-1] == "Scheduled booking removed: 15-06-2027 18:30 WOD"
    assert _goals(wiring) == []


@pytest.mark.asyncio
async def test_restarting_add_strips_the_old_class_buttons(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.send("/add")

    assert chat.keyboards_stripped() == chat.class_message_ids()
    assert chat.texts()[-1] == DAY_PICKER
    assert NOTICE not in chat.texts()


@pytest.mark.asyncio
async def test_cancel_strips_the_class_buttons_with_a_single_reply(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.send("/cancel")

    assert chat.keyboards_stripped() == chat.class_message_ids()
    assert chat.texts()[-1] == "Booking cancelled."
    assert NOTICE not in chat.texts()


# ── A leftover class button can never create the wrong Booking Goal ──────────


@pytest.mark.asyncio
async def test_a_tap_on_an_older_list_is_rejected_and_the_new_list_still_works(
    wiring, http_mock
):
    """Positions alone would map the old tap onto the new Timetable's class."""
    chat = wiring.chat
    _serve_timetable(http_mock, ("0730_60", "OPEN"), ("1830_60", "WOD"))
    _serve_timetable(http_mock, ("0900_60", "GYMNASTIC"), ("2000_60", "HYROX"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    old_wod = chat.class_buttons(0)[1]
    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    stripped_before_tap = len(chat.keyboards_stripped())

    await chat.tap(old_wod)

    assert _goals(wiring) == []
    assert chat.texts()[-1] == EXPIRED
    assert chat.keyboards_stripped()[stripped_before_tap:] == [old_wod["message_id"]]
    assert len(chat.answered_queries()) == 1

    await chat.tap(chat.class_buttons(1)[0])

    assert _goals(wiring) == [(datetime(2027, 6, 15, 9, 0), "GYMNASTIC")]


@pytest.mark.asyncio
async def test_a_class_tap_with_no_add_open_says_the_list_expired(wiring, http_mock):
    """As after a restart: Telegram still shows buttons the bot has forgotten."""
    chat = wiring.chat
    leftover = {"callback_data": "0", "message_id": 999}

    await chat.tap(leftover)

    assert chat.texts() == [EXPIRED]
    assert chat.keyboards_stripped() == [999]
    assert len(chat.answered_queries()) == 1
    assert _goals(wiring) == []


@pytest.mark.asyncio
async def test_a_leftover_tap_while_picking_a_day_keeps_the_add_going(
    wiring, http_mock
):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.tap({"callback_data": "0", "message_id": 999})
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[0])

    assert EXPIRED in chat.texts()
    assert _goals(wiring) == [_wod_on_15_june()]


@pytest.mark.asyncio
async def test_a_completed_add_leaves_no_expiry_message(wiring, http_mock):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[0])

    assert EXPIRED not in chat.texts()
    assert chat.keyboards_stripped() == chat.class_message_ids()


# ── Removing buttons is cosmetic: a failure never blocks the member ──────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption, reply",
    [
        ("/schedule", "You don't have any class booking scheduled yet"),
        ("/add", DAY_PICKER),
        ("/cancel", "Booking cancelled."),
    ],
)
async def test_a_failed_button_removal_is_logged_and_the_member_carries_on(
    wiring, http_mock, caplog, interruption, reply
):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    chat.api.failing.add("editMessageReplyMarkup")
    await chat.send(interruption)

    assert chat.texts()[-1] == reply
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any("message to edit not found" in r.getMessage().lower() for r in warnings)


@pytest.mark.asyncio
async def test_a_failed_button_removal_on_tap_still_schedules(
    wiring, http_mock, caplog
):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    chat.api.failing.add("editMessageReplyMarkup")
    await chat.tap(chat.class_buttons()[0])

    assert _goals(wiring) == [_wod_on_15_june()]
    assert chat.texts()[-1].startswith("✅ Booking scheduled")


# ── A failure after a valid tap never reads as an expired list ───────────────


@pytest.mark.asyncio
async def test_a_tap_that_cannot_be_scheduled_says_so(
    wiring, http_mock, schedule_file, caplog
):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    os.chmod(schedule_file, 0o444)  # the Booking Goal can't be stored
    await chat.tap(chat.class_buttons()[0])

    assert chat.texts()[-1] == SCHEDULE_FAILED
    assert EXPIRED not in chat.texts()
    assert len(chat.answered_queries()) == 1
    assert any(r.levelname == "ERROR" for r in caplog.records)

    # The failed run is over: a fresh /add works once storage recovers.
    os.chmod(schedule_file, 0o644)
    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    await chat.tap(chat.class_buttons()[0])

    assert _goals(wiring) == [_wod_on_15_june()]


@pytest.mark.asyncio
async def test_an_undeliverable_confirmation_keeps_the_goal_and_stays_quiet(
    wiring, http_mock, caplog
):
    chat = wiring.chat
    _serve_timetable(http_mock, ("1830_60", "WOD"))

    await chat.send("/add")
    await chat.send(DAY_BUTTON)
    sent_before_tap = len(chat.texts())
    chat.api.failing.add("sendMessage")
    await chat.tap(chat.class_buttons()[0])

    assert _goals(wiring) == [_wod_on_15_june()]
    assert len(chat.answered_queries()) == 1
    # Only the confirmation was attempted — nothing told the member it expired.
    attempted = [p["text"] for m, p in chat.api.calls if m == "sendMessage"]
    assert len(attempted) == sent_before_tap + 1
    assert attempted[-1].startswith("✅ Booking scheduled")
    assert any(r.levelname == "ERROR" for r in caplog.records)
