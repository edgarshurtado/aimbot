from domain.models import BookingGoal
from domain.ports.booking_repository import IBookingRepository
from domain.ports.scheduler import IJobScheduler


class RemoveBookingUseCase:
    def __init__(
        self,
        booking_repo: IBookingRepository,
        scheduler: IJobScheduler,
    ) -> None:
        self._booking_repo = booking_repo
        self._scheduler = scheduler

    def execute(self, user_id: int, booking_goal: BookingGoal) -> None:
        # The store goes first: if it can't be written, the goal is still listed
        # and its job still fires, instead of being unscheduled while it lingers
        # on disk to come back at the next restart.
        self._booking_repo.remove_booking_goal(user_id, booking_goal)
        try:
            self._scheduler.remove_job(user_id, booking_goal)
        except Exception:
            pass
