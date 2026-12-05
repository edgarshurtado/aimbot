import copy
import json
import os
from datetime import datetime

from domain.exceptions import UserNotFound
from domain.models import User, BookingGoal, BookingSchedule
from domain.ports.booking_repository import IBookingRepository
from domain.ports.user_repository import IUserRepository


class JsonRepository(IUserRepository, IBookingRepository):
    _DATETIME_FMT = "%d-%m-%Y %H:%M"

    def __init__(self, db_file_name: str = "schedule.json") -> None:
        self._db_file_name = db_file_name
        self._data = self._load()

    def _file_path(self) -> str:
        # If db_file_name is absolute, use it directly.
        if os.path.isabs(self._db_file_name):
            return self._db_file_name
        # Resolve relative to src/ directory (two levels up from this file).
        src_dir = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        return os.path.join(src_dir, self._db_file_name)

    def _load(self) -> list:
        with open(self._file_path(), "r") as f:
            return json.load(f)

    def _save(self) -> None:
        with open(self._file_path(), "w", encoding="utf-8") as f:
            f.write(json.dumps(self._data, indent=4))

    # ── helpers ──────────────────────────────────────────────────────────────

    def _find_raw_user(self, user_id: int) -> dict | None:
        return next((d for d in self._data if d["user"]["id"] == user_id), None)

    def _raw_to_booking_goal(self, raw: dict) -> BookingGoal:
        return BookingGoal(
            class_start=datetime.strptime(raw["datetime"], self._DATETIME_FMT),
            class_name=raw["name"],
        )

    def _booking_goal_to_raw(self, goal: BookingGoal) -> dict:
        return {
            "datetime": goal.class_start.strftime(self._DATETIME_FMT),
            "name": goal.class_name,
        }

    def _raw_to_booking_goals(self, raw_entry: dict) -> BookingSchedule:
        """The entry's goals, soonest first — the order they will be attempted in.

        The stored file stays an append log: entries are provisioned by hand,
        which makes a sorted-file invariant one nothing could enforce. Ordering
        is applied on read, by the type.
        """
        return BookingSchedule(
            self._raw_to_booking_goal(bg) for bg in raw_entry.get("bookingGoals", [])
        )

    def _raw_to_user(self, raw_entry: dict) -> User:
        raw_user = raw_entry["user"]
        return User(
            id=raw_user["id"],
            email=raw_user["email"],
            password=raw_user["password"],
            booking_goals=self._raw_to_booking_goals(raw_entry),
        )

    # ── IUserRepository ───────────────────────────────────────────────────────

    def get_user(self, user_id: int) -> User | None:
        raw = self._find_raw_user(user_id)
        if raw is None:
            return None
        return copy.deepcopy(self._raw_to_user(raw))

    def get_all_users(self) -> list[User]:
        return [self._raw_to_user(entry) for entry in self._data]

    # ── IBookingRepository ────────────────────────────────────────────────────

    def get_user_bookings(self, user_id: int) -> BookingSchedule:
        raw = self._find_raw_user(user_id)
        if raw is None:
            return BookingSchedule()
        return self._raw_to_booking_goals(raw)

    def add_booking_goal(self, user_id: int, goal: BookingGoal) -> None:
        raw = self._find_raw_user(user_id)
        if raw is None:
            raise UserNotFound(f"User {user_id} not found")

        goals_list = raw.setdefault("bookingGoals", [])

        # Dedup: if a goal with the same (class_start, name) exists, keep it as-is
        raw_goal = self._booking_goal_to_raw(goal)
        for existing in goals_list:
            if (
                existing["datetime"] == raw_goal["datetime"]
                and existing["name"] == raw_goal["name"]
            ):
                self._save()
                return

        goals_list.append(raw_goal)
        self._save()

    def remove_booking_goal(self, user_id: int, goal: BookingGoal) -> None:
        raw = self._find_raw_user(user_id)
        if raw is None:
            return
        date_str = goal.class_start.strftime(self._DATETIME_FMT)
        before = raw.get("bookingGoals", [])
        raw["bookingGoals"] = [
            bg
            for bg in before
            if not (bg["datetime"] == date_str and bg["name"] == goal.class_name)
        ]
        try:
            self._save()
        except Exception:
            # Memory never runs ahead of the file: a goal that couldn't be
            # removed is still the member's goal.
            raw["bookingGoals"] = before
            raise
