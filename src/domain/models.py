from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast, overload


@dataclass
class GymClass:
    name: str
    class_start: datetime


@dataclass
class BookingGoal:
    class_start: datetime
    class_name: str


class BookingSchedule(Sequence[BookingGoal]):
    """A member's booking goals, soonest first.

    Ordering is the type's job, not each repository's. Members read their goals
    in this order — /schedule numbers them and /remove lists them as buttons —
    and expect it to be the order the goals fire in, so a repository handing them
    back in storage order would silently misreport what comes next. Positions are
    not an address: /remove identifies a goal by value. Constructing a
    BookingSchedule is the only way to hold a member's goals, and construction
    sorts, so an unordered one cannot exist.

    Sorting on class_start alone leaves ties in the order given, which is the
    best available answer for two goals sharing a start time — a state aimharder
    refuses and AimBot will too.
    """

    def __init__(self, goals: Iterable[BookingGoal] = ()) -> None:
        self._goals = tuple(sorted(goals, key=lambda goal: goal.class_start))

    @overload
    def __getitem__(self, index: int) -> BookingGoal: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[BookingGoal, ...]: ...

    def __getitem__(self, index: int | slice) -> BookingGoal | tuple[BookingGoal, ...]:
        return self._goals[index]

    def __len__(self) -> int:
        return len(self._goals)

    def __eq__(self, other: object) -> bool:
        """Equal to any sequence holding the same goals in the same order.

        Callers and tests hand around plain lists of goals; comparing equal to
        one keeps them readable instead of forcing a wrapper into every
        assertion.
        """
        if isinstance(other, BookingSchedule):
            return self._goals == other._goals
        if isinstance(other, (list, tuple)):
            return list(self._goals) == list(other)
        return NotImplemented

    def __repr__(self) -> str:
        return f"BookingSchedule({list(self._goals)!r})"


@dataclass
class User:
    id: int
    email: str
    password: str
    booking_goals: BookingSchedule = field(default_factory=BookingSchedule)

    def __setattr__(self, name: str, value: object) -> None:
        # Callers pass whatever they have — a list read off disk, a list built in
        # a test — and dataclasses route every field assignment through
        # __setattr__, construction included. Normalizing here, rather than in
        # __post_init__, is what makes the ordering true of every User at every
        # point in its life, not just the moment it was built — a later
        # `user.booking_goals = raw_list` is caught the same way the constructor
        # is.
        if name == "booking_goals" and not isinstance(value, BookingSchedule):
            value = BookingSchedule(cast(Iterable[BookingGoal], value))
        object.__setattr__(self, name, value)
