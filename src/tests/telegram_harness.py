"""
Drives the bot's real ``Application`` the way Telegram would.

Tests built on this harness exercise python-telegram-bot's real update routing
through ``process_update`` with the bot's real handler registration. Only the
process edges are stubbed: Telegram's Bot API at the request layer
(``FakeTelegramApi``) and aimharder over HTTP (``responses``). The repository,
scheduler and use cases are real.
"""

import itertools
import json
from datetime import datetime
from types import SimpleNamespace

import responses as rsps_lib
from telegram import Update
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest

from constants import LOGIN_ENDPOINT, classes_endpoint
from domain.ports.gym_config import IGymConfig
from application.use_cases.execute_booking import ExecuteBookingUseCase
from application.use_cases.list_day_classes import ListDayClassesUseCase
from application.use_cases.remove_booking import RemoveBookingUseCase
from application.use_cases.schedule_booking import ScheduleBookingUseCase
from infrastructure.aimharder.client_factory import AimHarderClientFactory
from infrastructure.aimharder.gym_config import IAimHarderGym
from infrastructure.persistence.json_repository import JsonRepository
from infrastructure.scheduling.apscheduler import APSchedulerAdapter
from infrastructure.telegram.bot import TelegramBot
from infrastructure.telegram.user_notifier import TelegramUserNotifier

USER_ID = 66666666
BOX_NAME = "themonkeybox"
BOX_ID = 9824
AUTH_COOKIE_HEADER = (
    "amhrdrauth=session-token-abc123; expires=Wed, 01 Jan 2028 00:00:00 GMT;"
    " domain=aimharder.com; path=/; secure; HttpOnly"
)
DAY_BUTTON = "15-06 (Tuesday)"
FIRST_MESSAGE_ID = 1000

DAY_PICKER = "Select the day for the booking:"
CLASS_PICKER = "Select the class:"
NOTICE = "Unfinished /add cancelled."
EXPIRED = "That class list expired. Please start again with /add"
NOTHING_SCHEDULED = "You don't have any class booking scheduled yet"
REMOVE_PICKER = "Select the booking to remove:"


# ── Telegram's Bot API, stubbed at the request layer ─────────────────────────


class FakeTelegramApi(BaseRequest):
    """Records every Bot API call and answers it the way Telegram would.

    Methods listed in ``failing`` answer 400, which PTB raises as BadRequest.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        # The id Telegram gave each sent message, by its index in ``calls``.
        self.message_ids: dict[int, int] = {}
        self.failing: set[str] = set()
        self._message_ids = itertools.count(FIRST_MESSAGE_ID)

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
            message_id = next(self._message_ids)
            self.message_ids[len(self.calls) - 1] = message_id
            return {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": params["text"],
            }
        return True


# ── The member's side of the chat ────────────────────────────────────────────


class Chat:
    """Feeds updates into the bot's real Application, as Telegram would."""

    def __init__(self, application, api: FakeTelegramApi, user_id: int = USER_ID):
        self._application = application
        self.api = api
        self.user_id = user_id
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
                        "text": button.get("message_text", ""),
                    },
                }
            }
        )

    # What the member sees

    def sent(self) -> list[dict]:
        return [params for method, params in self.api.calls if method == "sendMessage"]

    def texts(self) -> list[str]:
        return [params["text"] for params in self.sent()]

    def buttons(self, message_text: str, list_number: int = -1) -> list[dict]:
        """The inline buttons of a message the bot posted, each tappable.

        ``list_number`` picks among the messages carrying that text, oldest first.
        """
        _, params, message_id = self._sent_with_ids(message_text)[list_number]
        return [
            {**row[0], "message_id": message_id, "message_text": message_text}
            for row in params["reply_markup"]["inline_keyboard"]
        ]

    def class_buttons(self, list_number: int = -1) -> list[dict]:
        """The buttons of a class list the bot posted, each with its message id."""
        return self.buttons(CLASS_PICKER, list_number)

    def message_ids(self, message_text: str) -> list[int]:
        return [message_id for _, _, message_id in self._sent_with_ids(message_text)]

    def class_message_ids(self) -> list[int]:
        return self.message_ids(CLASS_PICKER)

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

    def _sent_with_ids(self, message_text: str) -> list[tuple[int, dict, int]]:
        return [
            (index, params, self.api.message_ids[index])
            for index, (method, params) in enumerate(self.api.calls)
            if method == "sendMessage"
            and params["text"] == message_text
            and index in self.api.message_ids
        ]

    async def _process(self, payload: dict) -> None:
        if not self._application._initialized:
            await self._application.initialize()
        update = Update.de_json(
            {"update_id": next(self._update_ids), **payload}, self._application.bot
        )
        await self._application.process_update(update)

    def _member(self) -> dict:
        return {"id": self.user_id, "is_bot": False, "first_name": "Member"}

    def _message(self, message_id: int) -> dict:
        return {
            "message_id": message_id,
            "date": 0,
            "chat": {"id": self.user_id, "type": "private"},
            "from": self._member(),
        }


# ── Wiring ────────────────────────────────────────────────────────────────────


def write_schedule_file(tmp_path, booking_goals: list[dict] | None = None) -> str:
    """A store holding one registered member, ``USER_ID``."""
    data = [
        {
            "user": {
                "email": "some-email@gmail.com",
                "password": "password",
                "id": USER_ID,
            },
            "bookingGoals": booking_goals or [],
            "recurrentBookingGoals": {},
        }
    ]
    dst = tmp_path / "test_schedule.json"
    dst.write_text(json.dumps(data, indent=4))
    return str(dst)


def patch_telegram(mocker, api: FakeTelegramApi) -> None:
    """Point every Application the bot builds at ``api`` instead of Telegram."""
    mocker.patch(
        "infrastructure.telegram.bot.ApplicationBuilder",
        lambda: ApplicationBuilder()
        .request(api)
        .get_updates_request(FakeTelegramApi()),
    )
    mocker.patch(
        "infrastructure.telegram.bot.get_telegram_token", return_value="123:test"
    )


def start_bot(schedule_file: str, mocker, api: FakeTelegramApi) -> SimpleNamespace:
    """The real composition, wired as main.bootstrap() does, over ``schedule_file``.

    Calling it again over the same file and ``api`` simulates a restart: a new
    process with fresh memory, reading the same store, in the same chat.
    Persisted goals are re-scheduled as on startup; no test starts the scheduler.
    """
    patch_telegram(mocker, api)

    gym = mocker.Mock(spec=IAimHarderGym)
    gym.box_id = BOX_ID
    gym.box_name = BOX_NAME
    gym.days_in_advance = 3

    gym_config = mocker.Mock(spec=IGymConfig)
    gym_config.booking_trigger_time.side_effect = lambda class_start: class_start

    json_repo = JsonRepository(schedule_file)
    factory = AimHarderClientFactory(gym=gym)

    bot = TelegramBot(user_repo=json_repo)
    notifier = TelegramUserNotifier(send_fn=bot.send_message)
    execute_uc = ExecuteBookingUseCase(json_repo, json_repo, factory, notifier)
    apscheduler = APSchedulerAdapter(on_job_execute=execute_uc.execute)
    schedule_uc = ScheduleBookingUseCase(json_repo, json_repo, apscheduler, gym_config)
    bot.set_use_cases(
        schedule_uc,
        RemoveBookingUseCase(json_repo, apscheduler),
        ListDayClassesUseCase(json_repo, factory),
    )
    for user in json_repo.get_all_users():
        for goal in user.booking_goals:
            schedule_uc.execute(user_id=user.id, booking_goal=goal)

    application = bot._TelegramBot__application
    return SimpleNamespace(
        chat=Chat(application, api),
        repo=json_repo,
        application=application,
        execute_uc=execute_uc,
        scheduled=lambda: _scheduled_goals(apscheduler),
    )


def _scheduled_goals(apscheduler: APSchedulerAdapter) -> list[tuple[datetime, str]]:
    """The goals the real scheduler holds a job for, soonest first."""
    jobs = apscheduler._scheduler.get_jobs()
    return sorted((job.args[1].class_start, job.args[1].class_name) for job in jobs)


def goals(repo: JsonRepository, user_id: int = USER_ID) -> list[tuple[datetime, str]]:
    return [(g.class_start, g.class_name) for g in repo.get_user(user_id).booking_goals]


def serve_timetable(http_mock, *classes: tuple[str, str]) -> None:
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
