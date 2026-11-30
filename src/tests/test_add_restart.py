"""
/add restarts instead of getting stuck (issue #3).

The bug lives in how python-telegram-bot routes updates between handlers, so
these tests drive a real ``Application`` through ``process_update`` with the
bot's real handler registration. Only the process edges are stubbed: Telegram's
Bot API at the request layer, and aimharder over HTTP (``responses``). The
repository, scheduler and use cases are real.
"""

import itertools
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
import responses as rsps_lib
from telegram import Update
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest

from constants import LOGIN_ENDPOINT, classes_endpoint
from domain.ports.gym_config import IGymConfig
from application.use_cases.list_day_classes import ListDayClassesUseCase
from application.use_cases.remove_booking import RemoveBookingUseCase
from application.use_cases.schedule_booking import ScheduleBookingUseCase
from infrastructure.aimharder.client_factory import AimHarderClientFactory
from infrastructure.aimharder.gym_config import IAimHarderGym
from infrastructure.persistence.json_repository import JsonRepository
from infrastructure.scheduling.apscheduler import APSchedulerAdapter
from infrastructure.telegram.bot import TelegramBot

USER_ID = 66666666
BOX_NAME = "themonkeybox"
BOX_ID = 9824
AUTH_COOKIE_HEADER = (
    "amhrdrauth=session-token-abc123; expires=Wed, 01 Jan 2028 00:00:00 GMT;"
    " domain=aimharder.com; path=/; secure; HttpOnly"
)
DAY_BUTTON = "15-06 (Tuesday)"

DAY_PICKER = "Select the day for the booking:"
CLASS_PICKER = "Select the class:"
NOTICE = "Unfinished /add cancelled."
EXPIRED = "That class list expired. Please start again with /add"


# ── Telegram's Bot API, stubbed at the request layer ─────────────────────────


class FakeTelegramApi(BaseRequest):
    """Records every Bot API call and answers it the way Telegram would.

    Methods listed in ``failing`` answer 400, which PTB raises as BadRequest.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.failing: set[str] = set()
        self._message_ids = itertools.count(1000)

    @property
    def read_timeout(self) -> float | None:
        return None

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        api_method = url.rsplit("/", 1)[-1]
        params = json.loads(json.dumps(request_data.parameters)) if request_data else {}
        self.calls.append((api_method, params))
        if api_method in self.failing:
            body = {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message to edit not found",
            }
            return 400, json.dumps(body).encode()
        return (
            200,
            json.dumps(
                {"ok": True, "result": self._result(api_method, params)}
            ).encode(),
        )

    def _result(self, api_method: str, params: dict):
        if api_method == "getMe":
            return {
                "id": 1,
                "is_bot": True,
                "first_name": "AimBot",
                "username": "aimbot",
            }
        if api_method == "sendMessage":
            return {
                "message_id": next(self._message_ids),
                "date": 0,
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": params["text"],
            }
        return True


# ── The member's side of the chat ────────────────────────────────────────────


class Chat:
    """Feeds updates into the bot's real Application, as Telegram would."""

    def __init__(self, application, api: FakeTelegramApi) -> None:
        self._application = application
        self.api = api
        self._update_ids = itertools.count(1)

    async def send(self, text: str) -> None:
        message = {**self._message(next(self._update_ids)), "text": text}
        if text.startswith("/"):
            command = text.split(" ")[0]
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(command)}
            ]
        await self._process({"message": message})

    async def tap(self, button: dict) -> None:
        """Tap an inline button taken from one of the bot's messages."""
        update_id = next(self._update_ids)
        await self._process(
            {
                "callback_query": {
                    "id": f"query-{update_id}",
                    "from": self._member(),
                    "chat_instance": "chat-instance",
                    "data": button["callback_data"],
                    "message": {
                        **self._message(button["message_id"]),
                        "text": CLASS_PICKER,
                    },
                }
            }
        )

    # What the member sees

    def sent(self) -> list[dict]:
        return [params for method, params in self.api.calls if method == "sendMessage"]

    def texts(self) -> list[str]:
        return [params["text"] for params in self.sent()]

    def class_buttons(self, list_number: int = -1) -> list[dict]:
        """The buttons of a class list the bot posted, each with its message id."""
        sends = [
            (method, params)
            for method, params in self.api.calls
            if method == "sendMessage" and params["text"] == CLASS_PICKER
        ]
        _, params = sends[list_number]
        message_id = self._message_id_of(params)
        return [
            {**row[0], "message_id": message_id}
            for row in params["reply_markup"]["inline_keyboard"]
        ]

    def class_message_ids(self) -> list[int]:
        return [
            self._message_id_of(p) for p in self.sent() if p["text"] == CLASS_PICKER
        ]

    def keyboards_stripped(self) -> list[int]:
        """Ids of messages whose inline keyboard the bot removed."""
        return [
            params["message_id"]
            for method, params in self.api.calls
            if method == "editMessageReplyMarkup" and "reply_markup" not in params
        ]

    def answered_queries(self) -> list[str]:
        return [
            p["callback_query_id"]
            for m, p in self.api.calls
            if m == "answerCallbackQuery"
        ]

    # Plumbing

    def _message_id_of(self, sent_params: dict) -> int:
        # FakeTelegramApi hands out ids in send order, starting at 1000.
        return 1000 + self.sent().index(sent_params)

    async def _process(self, payload: dict) -> None:
        if not self._application._initialized:
            await self._application.initialize()
        update = Update.de_json(
            {"update_id": next(self._update_ids), **payload}, self._application.bot
        )
        await self._application.process_update(update)

    @staticmethod
    def _member() -> dict:
        return {"id": USER_ID, "is_bot": False, "first_name": "Member"}

    def _message(self, message_id: int) -> dict:
        return {
            "message_id": message_id,
            "date": 0,
            "chat": {"id": USER_ID, "type": "private"},
            "from": self._member(),
        }


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def schedule_file(tmp_path):
    data = [
        {
            "user": {
                "email": "some-email@gmail.com",
                "password": "password",
                "id": USER_ID,
            },
            "bookingGoals": [],
            "recurrentBookingGoals": {},
        }
    ]
    dst = tmp_path / "test_schedule.json"
    dst.write_text(json.dumps(data, indent=4))
    return str(dst)


@pytest.fixture
def wiring(schedule_file, mocker):
    """The real composition around a real Application with a stubbed Bot API."""
    api = FakeTelegramApi()
    mocker.patch(
        "infrastructure.telegram.bot.ApplicationBuilder",
        lambda: ApplicationBuilder()
        .request(api)
        .get_updates_request(FakeTelegramApi()),
    )
    mocker.patch(
        "infrastructure.telegram.bot.get_telegram_token", return_value="123:test"
    )

    gym = mocker.Mock(spec=IAimHarderGym)
    gym.box_id = BOX_ID
    gym.box_name = BOX_NAME
    gym.days_in_advance = 3

    gym_config = mocker.Mock(spec=IGymConfig)
    gym_config.booking_trigger_time.side_effect = lambda class_start: class_start

    json_repo = JsonRepository(schedule_file)
    factory = AimHarderClientFactory(gym=gym)
    apscheduler = APSchedulerAdapter(on_job_execute=mocker.Mock())

    bot = TelegramBot(user_repo=json_repo)
    bot.set_use_cases(
        ScheduleBookingUseCase(json_repo, json_repo, apscheduler, gym_config),
        RemoveBookingUseCase(json_repo, apscheduler),
        ListDayClassesUseCase(json_repo, factory),
    )
    chat = Chat(bot._TelegramBot__application, api)
    return SimpleNamespace(chat=chat, repo=json_repo)


def _goals(wiring) -> list[tuple[datetime, str]]:
    return [
        (g.class_start, g.class_name)
        for g in wiring.repo.get_user(USER_ID).booking_goals
    ]


def _serve_timetable(http_mock, *classes: tuple[str, str]) -> None:
    """One login + listing round trip, answering with ``(timeid, name)`` classes."""
    http_mock.add(
        rsps_lib.POST,
        LOGIN_ENDPOINT,
        json={"user": {"id": 1}},
        headers={"Set-Cookie": AUTH_COOKIE_HEADER},
    )
    bookings = [
        {"id": str(i), "timeid": timeid, "className": name, "ocupation": 5, "limit": 20}
        for i, (timeid, name) in enumerate(classes)
    ]
    http_mock.add(rsps_lib.GET, classes_endpoint(BOX_NAME), json={"bookings": bookings})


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
