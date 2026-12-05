import asyncio
import hashlib
import logging
import secrets
from collections.abc import Awaitable, Sequence
from datetime import datetime, timedelta

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from application.use_cases.list_day_classes import ListDayClassesUseCase
from application.use_cases.remove_booking import RemoveBookingUseCase
from application.use_cases.schedule_booking import ScheduleBookingUseCase
from domain.exceptions import AuthenticationFailed, UserNotFound
from domain.models import BookingGoal, GymClass, User
from domain.ports.user_repository import IUserRepository
from infrastructure.telegram.group_notifier import get_telegram_token

logger = logging.getLogger(__name__)

SELECTING_DAY, SELECTING_CLASS = range(2)

# Where the day's Timetable is parked between the two steps of /add. It lives in
# python-telegram-bot's in-memory user_data — no persistence is configured, so a
# restart between the taps empties it.
_DAY_CLASSES = "day_classes"
# Each /add run stamps its class buttons with a short random token, so a tap on a
# list from an earlier run — or from before a restart, when Telegram still shows
# buttons the bot has forgotten — is never mapped by position onto the current
# Timetable. Telegram caps callback data at 64 bytes, so the token stays short.
_RUN_TOKEN = "run_token"
# Where the run's class list was posted, so its buttons can be removed if the run
# ends without a tap. Removing the reply keyboard leaves inline buttons in place.
_CLASS_MESSAGE = "class_message"

_EXPIRED = "That class list expired. Please start again with /add"
_SCHEDULE_FAILED = "❌ Couldn't schedule that class. Please try again with /add"

_NOTHING_SCHEDULED = "You don't have any class booking scheduled yet"
_REMOVE_PICKER = "Select the booking to remove:"
# Marks /remove's callback data, keeping its taps apart from /add's class list.
_REMOVAL_PREFIX = "rm:"
_REMOVAL_TAP = f"^{_REMOVAL_PREFIX}"
# Everything else is /add's: its run-tokened class buttons, and bare positions
# left on lists from before run tokens existed, which only ever expire.
_CLASS_TAP = f"^(?!{_REMOVAL_PREFIX})"
_GONE = "That booking is no longer scheduled — see /schedule"
_REMOVE_FAILED = "❌ Couldn't remove that booking. Please try again with /remove"

_NO_POWER = "You don't have power here! Ask the master for permission"

# PTB runs at most one handler per group, lowest group first. The gate goes
# first so no other handler ever sees an unregistered user's update.
_GATE_GROUP = -2
_CONVERSATION_GROUP = -1

# Telegram's "/" menu, in display order. /start is left out: Telegram already
# shows new users a Start button.
_COMMAND_MENU = [
    BotCommand("add", "Schedule a class booking"),
    BotCommand("cancel", "Stop an unfinished /add"),
    BotCommand("schedule", "List your scheduled bookings"),
    BotCommand("remove", "Remove a scheduled booking"),
]


class TelegramBot:
    def __init__(self, user_repo: IUserRepository) -> None:
        logging.basicConfig(
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            level=logging.INFO,
        )
        self._user_repo = user_repo
        self._schedule_uc: ScheduleBookingUseCase | None = None
        self._remove_uc: RemoveBookingUseCase | None = None
        self._list_day_classes_uc: ListDayClassesUseCase | None = None
        self.__application = (
            ApplicationBuilder()
            .token(get_telegram_token())
            .post_init(_register_command_menu)
            .build()
        )
        self.__register_handlers()

    def set_use_cases(
        self,
        schedule_uc: ScheduleBookingUseCase,
        remove_uc: RemoveBookingUseCase,
        list_day_classes_uc: ListDayClassesUseCase,
    ) -> None:
        self._schedule_uc = schedule_uc
        self._remove_uc = remove_uc
        self._list_day_classes_uc = list_day_classes_uc

    def run(self) -> None:
        self.__application.run_polling()

    def send_message(self, chat_id: int, message: str) -> None:
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        loop.run_until_complete(
            self.__application.bot.send_message(chat_id=chat_id, text=message)
        )

    def __register_handlers(self) -> None:
        self.__application.add_handler(
            TypeHandler(Update, self.__registration_gate), group=_GATE_GROUP
        )
        booking_conv = ConversationHandler(
            entry_points=[CommandHandler("add", self.__start_booking_handler)],
            states={
                SELECTING_DAY: [
                    MessageHandler(filters.TEXT & ~filters.COMMAND, self.__day_selected_handler)
                ],
                SELECTING_CLASS: [
                    CallbackQueryHandler(
                        self.__class_selected_handler, pattern=_CLASS_TAP
                    )
                ],
            },
            fallbacks=[
                CommandHandler("cancel", self.__cancel_booking_handler),
                MessageHandler(filters.COMMAND, self.__interrupted_booking_handler),
                # A /remove tap ends the run the way a typed command does, and
                # carries on to the /remove tap handler below.
                CallbackQueryHandler(
                    self.__interrupted_booking_handler, pattern=_REMOVAL_TAP
                ),
            ],
            # A second /add starts over instead of being swallowed by the open flow.
            allow_reentry=True,
        )
        # PTB runs at most one handler per group, lowest group first. Putting the
        # conversation ahead of the plain commands lets it see every update — and
        # end an unfinished /add — before the command's own handler still answers.
        self.__application.add_handler(booking_conv, group=_CONVERSATION_GROUP)
        self.__application.add_handler(CommandHandler("start", self.__start_handler))
        self.__application.add_handler(CommandHandler("schedule", self.__schedule_handler))
        self.__application.add_handler(CommandHandler("remove", self.__remove_booking_handler))
        self.__application.add_handler(
            CallbackQueryHandler(self.__removal_tapped_handler, pattern=_REMOVAL_TAP)
        )
        # Only reached by class taps no open /add took: the conversation stops
        # the update from travelling on whenever it handles a tap itself.
        self.__application.add_handler(
            CallbackQueryHandler(self.__expired_class_list_handler, pattern=_CLASS_TAP)
        )

    async def __registration_gate(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Stop every command and tap from an unregistered user, with one reply.

        Living in front of every handler, it is the only registration check:
        a command added later can't forget it. Plain text from strangers is let
        through untouched, and no handler answers it.
        """
        user = update.effective_user
        if user is None or self._user_repo.get_user(user.id) is not None:
            return

        query = update.callback_query
        message = update.effective_message
        if query is not None:
            await query.answer()
            await _strip_buttons(query.edit_message_reply_markup(reply_markup=None))
            text = _NO_POWER
        elif message is not None and filters.COMMAND.check_update(update):
            text = _NO_POWER
            if _command_of(message.text) == "start":
                # The id is what the member forwards to the operator to get in.
                text += f"\n\nYour id is: {user.id}"
        else:
            return

        await context.bot.send_message(chat_id=update.effective_chat.id, text=text)
        raise ApplicationHandlerStop

    def __member(self, update: Update) -> User:
        """The member behind an update the registration gate let through."""
        user = self._user_repo.get_user(update.effective_user.id)
        if user is None:
            raise UserNotFound(f"User {update.effective_user.id} not found")
        return user

    @staticmethod
    async def __start_handler(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=(
                "Welcome to Monkey Aim Bot!\n\n"
                "This is a pre-alpha version, so don't be too harsh on me if I fail 🙈\n\n"
                "To start booking classes use the command '/add'\n\n"
                "Don't forget, this will be our little secret 🤫"
            ),
        )

    async def __schedule_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        user = self.__member(update)
        if not user.booking_goals:
            await context.bot.send_message(
                chat_id=update.effective_chat.id, text=_NOTHING_SCHEDULED
            )
            return
        response = ""
        for idx, goal in enumerate(user.booking_goals):
            response += f"{idx + 1}. {_goal_label(goal)}\n"
        await context.bot.send_message(chat_id=update.effective_chat.id, text=response)

    def __generate_days_keyboard(self) -> ReplyKeyboardMarkup:
        keyboard = []
        today = datetime.now() + timedelta(days=3)
        for i in range(7):
            day = today + timedelta(days=i)
            button_text = f"{day.strftime('%d-%m')} ({day.strftime('%A')})"
            keyboard.append([button_text])
        return ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    @staticmethod
    def __generate_classes_keyboard(
        classes: list[GymClass], run_token: str
    ) -> InlineKeyboardMarkup:
        """One button per real class, identified by its run and position in the list.

        The label carries the start time as well as the name because either alone
        can repeat within a day; it deliberately shows no spot count, which would
        be stale by Trigger Time. The identity travels as callback data rather
        than as text the member could mistype.
        """
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"{gym_class.class_start.strftime('%H:%M')} {gym_class.name}",
                        callback_data=f"{run_token}:{idx}",
                    )
                ]
                for idx, gym_class in enumerate(classes)
            ]
        )

    async def __start_booking_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        # Forget anything an abandoned /add left behind.
        await _end_run(context)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Select the day for the booking:",
            reply_markup=self.__generate_days_keyboard(),
        )
        return SELECTING_DAY

    async def __day_selected_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        try:
            day_str = update.message.text.split(" ")[0]
            now = datetime.now()
            selected = datetime.strptime(f"{day_str}-{now.year}", "%d-%m-%Y")
            if selected < now.replace(hour=0, minute=0, second=0, microsecond=0):
                selected = datetime.strptime(f"{day_str}-{now.year + 1}", "%d-%m-%Y")
        except (ValueError, IndexError):
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Invalid day format. Please select a day from the keyboard.",
            )
            return SELECTING_DAY

        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Checking the timetable for {selected.strftime('%d/%m/%Y')}…",
            reply_markup=ReplyKeyboardRemove(),
        )

        classes = await self.__fetch_day_classes(update, context, selected)
        if classes is None:
            return ConversationHandler.END

        if not classes:
            context.user_data.clear()
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"No classes published for {selected.strftime('%d/%m/%Y')}.",
            )
            return ConversationHandler.END

        run_token = secrets.token_hex(4)
        context.user_data[_DAY_CLASSES] = classes
        context.user_data[_RUN_TOKEN] = run_token
        class_message = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Select the class:",
            reply_markup=self.__generate_classes_keyboard(classes, run_token),
        )
        context.user_data[_CLASS_MESSAGE] = (
            class_message.chat_id,
            class_message.message_id,
        )
        return SELECTING_CLASS

    async def __fetch_day_classes(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        day: datetime,
    ) -> list[GymClass] | None:
        """The day's Timetable, or None once the member has been told why not.

        Runs off the event loop: the use case logs in and then lists, two blocking
        round trips that would otherwise freeze every other member's conversation.
        """
        try:
            return await asyncio.to_thread(
                self._list_day_classes_uc.execute, update.effective_user.id, day
            )
        except AuthenticationFailed:
            message = "Couldn't sign in to the gym — check the stored credentials."
        except Exception:
            # Deliberately broad: the class listing has no guard around .json(), so
            # an HTML error page from a 502 surfaces as a bare ValueError. Letting
            # it escape would park the conversation in SELECTING_CLASS and feed the
            # member's next message to the class handler.
            logger.exception("Could not read the timetable for %s", day.date())
            message = "Couldn't reach the gym, try again shortly."

        context.user_data.clear()
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=message
        )
        return None

    async def __class_selected_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Raises ApplicationHandlerStop to end the update here once handled.

        Otherwise the update would travel on to the expired-list handler.
        """
        query = update.callback_query
        await query.answer()
        # Drop the buttons so the same class can't be tapped twice.
        await _strip_buttons(query.edit_message_reply_markup(reply_markup=None))

        gym_class = _tapped_class(query.data, context.user_data)
        if gym_class is None:
            # A list from another run: the current one still works, so keep
            # waiting for a tap on it.
            await context.bot.send_message(
                chat_id=update.effective_chat.id, text=_EXPIRED
            )
            raise ApplicationHandlerStop(SELECTING_CLASS)

        # The tap belongs to this run whatever happens next. An error escaping
        # here would carry the update on to the expired-list handler, which
        # would answer the tap again and wrongly call the list expired.
        context.user_data.clear()
        try:
            text = self.__schedule_tapped_class(update.effective_user.id, gym_class)
        except Exception:
            logger.exception(
                "Could not schedule %s at %s", gym_class.name, gym_class.class_start
            )
            text = _SCHEDULE_FAILED
        try:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=text)
        except Exception:
            # The outcome stands either way; only telling the member failed.
            logger.exception("Could not tell the member how their class tap went")
        raise ApplicationHandlerStop(ConversationHandler.END)

    def __schedule_tapped_class(self, user_id: int, gym_class: GymClass) -> str:
        """Schedule the tapped class; the confirmation to show the member."""
        booking_goal = BookingGoal(
            class_start=gym_class.class_start, class_name=gym_class.name
        )

        user = self._user_repo.get_user(user_id)
        already_scheduled = user is not None and booking_goal in user.booking_goals

        self._schedule_uc.execute(user_id=user_id, booking_goal=booking_goal)

        who = user.email if user else str(user_id)
        when = booking_goal.class_start.strftime("%d/%m/%Y %H:%M")
        if already_scheduled:
            return f"👍 You already had {booking_goal.class_name} on {when} scheduled"
        return (
            f"✅ Booking scheduled for {who}\n"
            f"📅 {when}\n"
            f"🏋️ {booking_goal.class_name}"
        )

    @staticmethod
    async def __expired_class_list_handler(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """A class tap with no /add open, e.g. on buttons left from before a restart."""
        query = update.callback_query
        await query.answer()
        await _strip_buttons(query.edit_message_reply_markup(reply_markup=None))
        await context.bot.send_message(chat_id=update.effective_chat.id, text=_EXPIRED)

    @staticmethod
    async def __cancel_booking_handler(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        await _end_run(context)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Booking cancelled.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    @staticmethod
    async def __interrupted_booking_handler(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Another command or a /remove tap arrived mid-/add: end the flow only.

        The update's own handler, in a later group, answers it after this notice.
        """
        await _end_run(context)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Unfinished /add cancelled.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    async def __remove_booking_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """List the member's goals as buttons, soonest first; arguments are ignored.

        Nothing is remembered between the list and the tap: each button carries
        the goal it names, so any list ever sent keeps working, restarts included.
        """
        user = self.__member(update)
        if not user.booking_goals:
            await context.bot.send_message(
                chat_id=update.effective_chat.id, text=_NOTHING_SCHEDULED
            )
            return
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=_REMOVE_PICKER,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            _goal_label(goal), callback_data=_removal_data(goal)
                        )
                    ]
                    for goal in user.booking_goals
                ]
            ),
        )

    async def __removal_tapped_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Remove the goal a /remove button names, if the member still has it.

        No confirmation step: the reply names what went, so a mistaken tap is
        visible and can be re-added with /add.
        """
        query = update.callback_query
        await query.answer()
        # One removal per list, and no double taps.
        await _strip_buttons(query.edit_message_reply_markup(reply_markup=None))

        goal = _goal_to_remove(query.data, self.__member(update).booking_goals)
        if goal is None:
            # It fired, or a tap on another list already removed it.
            text = _GONE
        else:
            try:
                self._remove_uc.execute(update.effective_user.id, goal)
                text = f"Scheduled booking removed: {_goal_label(goal)}"
            except Exception:
                logger.exception(
                    "Could not remove %s at %s", goal.class_name, goal.class_start
                )
                text = _REMOVE_FAILED
        await context.bot.send_message(chat_id=update.effective_chat.id, text=text)


async def _register_command_menu(application: Application) -> None:
    """Advertise exactly the commands the bot handles, on every start.

    Set with the default scope and no language code, which is the list
    BotFather's /setcommands edits, so this replaces whatever was set by hand
    and the dev and prod bots can never drift from the handlers.
    """
    await application.bot.set_my_commands(_COMMAND_MENU)


def _goal_label(goal: BookingGoal) -> str:
    """How a goal reads to the member, in /schedule and on /remove's buttons."""
    return f"{goal.class_start.strftime('%d-%m-%Y %H:%M')} {goal.class_name}"


def _removal_data(goal: BookingGoal) -> str:
    """A /remove button's callback data: the goal itself, not its position.

    The start time and name identify a Gym Class, so a tap is matched by value
    against the member's schedule as it stands, however it has shifted since.
    The name travels hashed to stay well under Telegram's 64-byte limit; sha256
    rather than hash(), which changes between processes and would break lists
    sent before a restart.
    """
    return f"{_REMOVAL_PREFIX}{goal.class_start:%Y%m%d%H%M}:{_name_hash(goal.class_name)}"


def _goal_to_remove(
    callback_data: str, goals: Sequence[BookingGoal]
) -> BookingGoal | None:
    """The member's goal a /remove button names, or None if it's gone."""
    return next((goal for goal in goals if _removal_data(goal) == callback_data), None)


def _name_hash(class_name: str) -> str:
    return hashlib.sha256(class_name.encode()).hexdigest()[:8]


def _command_of(text: str) -> str:
    """The command a message starts with: "/start@aimbot hi" → "start"."""
    return text.split()[0].lstrip("/").split("@")[0]


def _tapped_class(callback_data: str, user_data: dict) -> GymClass | None:
    """The class a tap picked, or None if it came from another run's list."""
    run_token, _, position = callback_data.partition(":")
    if run_token != user_data.get(_RUN_TOKEN):
        return None
    try:
        return user_data[_DAY_CLASSES][int(position)]
    except (KeyError, ValueError, IndexError):
        return None


async def _end_run(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forget the /add run, removing the buttons of a class list nobody tapped."""
    class_message = context.user_data.get(_CLASS_MESSAGE)
    context.user_data.clear()
    if class_message is not None:
        chat_id, message_id = class_message
        await _strip_buttons(
            context.bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=None
            )
        )


async def _strip_buttons(edit: Awaitable[object]) -> None:
    """Await an edit that removes inline buttons; failing it is only logged.

    The removal is cosmetic — a run token stops stale class buttons from creating
    a Booking Goal, and a /remove button only ever names its own goal — so it must
    never block what the member asked for. The edit fails e.g. when the message
    was deleted or has no buttons left.
    """
    try:
        await edit
    except BadRequest as exc:
        logger.warning("Could not remove inline buttons: %s", exc)
