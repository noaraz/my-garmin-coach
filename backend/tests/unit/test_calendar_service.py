from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

from src.db.models import ScheduledWorkout, TrainingPlan, WorkoutTemplate
from src.services.calendar_service import CalendarService


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


def _make_workout(
    *,
    sync_status: str = "synced",
    workout_date: date = date(2026, 3, 10),
    user_id: int = 1,
) -> ScheduledWorkout:
    return ScheduledWorkout(
        id=1,
        user_id=user_id,
        date=workout_date,
        sync_status=sync_status,
        garmin_workout_id="G123" if sync_status == "synced" else None,
    )


class TestRescheduleSetsSyncStatus:
    async def test_reschedule_sets_modified_when_date_changes_and_was_synced(self) -> None:
        # Arrange
        service = CalendarService()
        workout = _make_workout(sync_status="synced", workout_date=date(2026, 3, 10))
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)

            # Act
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 3, 15), user_id=1)

        # Assert
        assert workout.sync_status == "modified"
        assert workout.date == date(2026, 3, 15)

    async def test_reschedule_does_not_change_status_when_notes_only_updated(self) -> None:
        # Arrange
        service = CalendarService()
        workout = _make_workout(sync_status="synced", workout_date=date(2026, 3, 10))
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)

            # Act — no new_date, only notes
            await service.reschedule(session, scheduled_id=1, new_date=None, user_id=1, notes="feeling good")

        # Assert
        assert workout.sync_status == "synced"  # unchanged
        assert workout.notes == "feeling good"

    async def test_reschedule_does_not_change_status_when_date_is_same(self) -> None:
        # Arrange
        service = CalendarService()
        workout = _make_workout(sync_status="synced", workout_date=date(2026, 3, 10))
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)

            # Act — same date
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 3, 10), user_id=1)

        # Assert — no status change when date didn't actually move
        assert workout.sync_status == "synced"

    async def test_reschedule_does_not_change_status_when_pending(self) -> None:
        # Arrange — pending workout was never synced; stays pending
        service = CalendarService()
        workout = _make_workout(sync_status="pending", workout_date=date(2026, 3, 10))
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)

            # Act
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 3, 17), user_id=1)

        # Assert — pending stays pending (already in sync queue)
        assert workout.sync_status == "pending"

class TestRescheduleUpdatesParsedWorkouts:
    async def test_reschedule_updates_plan_parsed_workouts_when_date_changes(self) -> None:
        # Arrange
        service = CalendarService()
        workout = _make_workout(sync_status="pending", workout_date=date(2026, 4, 24))
        workout.training_plan_id = 7
        plan = TrainingPlan(
            id=7, user_id=1, name="Plan", status="active", source="csv",
            start_date=date(2026, 4, 24),
            parsed_workouts=json.dumps([
                {"date": "2026-04-24", "name": "Long Run 7K", "steps_spec": "10m@Z1 + 50m@Z2"},
                {"date": "2026-04-26", "name": "Easy Run", "steps_spec": "30m@Z2"},
            ]),
        )
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)
        session.get = AsyncMock(return_value=plan)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 4, 23), user_id=1)

        # Assert — April 24 entry updated to April 23; April 26 unchanged
        pws = json.loads(plan.parsed_workouts)
        dates = [pw["date"] for pw in pws]
        assert "2026-04-23" in dates
        assert "2026-04-24" not in dates
        assert "2026-04-26" in dates

    async def test_reschedule_moves_only_matching_entry_when_two_on_same_day(self) -> None:
        # Arrange — run + strength on the same day; the strength SW is moved
        service = CalendarService()
        workout = _make_workout(sync_status="pending", workout_date=date(2026, 12, 13))
        workout.training_plan_id = 7
        workout.workout_template_id = 3
        plan = TrainingPlan(
            id=7, user_id=1, name="Plan", status="active", source="csv",
            start_date=date(2026, 12, 13),
            parsed_workouts=json.dumps([
                {"date": "2026-12-13", "name": "Long Run", "steps_spec": "60m@Z2"},
                {"date": "2026-12-13", "name": "Strength A", "steps_spec": "Bench dips x10"},
            ]),
        )
        template = WorkoutTemplate(id=3, user_id=1, name="Strength A", sport_type="strength")
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)
        session.get = AsyncMock(side_effect=lambda model, _id: plan if model is TrainingPlan else template)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 12, 14), user_id=1)

        # Assert — only the Strength A entry moved
        pws = {pw["name"]: pw["date"] for pw in json.loads(plan.parsed_workouts)}
        assert pws == {"Long Run": "2026-12-13", "Strength A": "2026-12-14"}

    async def test_reschedule_no_plan_does_not_raise(self) -> None:
        # SW with no training_plan_id — reschedule should still succeed silently
        service = CalendarService()
        workout = _make_workout(sync_status="pending", workout_date=date(2026, 4, 24))
        workout.training_plan_id = None
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 4, 23), user_id=1)

        assert workout.date == date(2026, 4, 23)


    async def test_reschedule_does_not_change_status_when_failed(self) -> None:
        # Arrange — failed workout stays failed so sync retries it
        service = CalendarService()
        workout = _make_workout(sync_status="failed", workout_date=date(2026, 3, 10))
        session = _make_session()
        session.refresh = AsyncMock(return_value=None)

        with patch("src.services.calendar_service.scheduled_workout_repository") as mock_repo:
            mock_repo.get = AsyncMock(return_value=workout)

            # Act
            await service.reschedule(session, scheduled_id=1, new_date=date(2026, 3, 17), user_id=1)

        # Assert — failed stays failed (still in sync queue)
        assert workout.sync_status == "failed"
