from __future__ import annotations

import pytest

from src.garmin.exceptions import FormatterError
from src.garmin.formatter import format_step, format_workout


class TestWarmupTimeOpen:
    def test_warmup_time_open_returns_correct_json_structure(self) -> None:
        # Arrange
        step = {
            "step_type": "warmup",
            "end_condition": "time",
            "end_condition_value": 600,
            "target_type": "open",
        }

        # Act
        result = format_step(step, step_order=1)

        # Assert
        assert result["type"] == "ExecutableStepDTO"
        assert result["stepOrder"] == 1
        assert result["stepType"]["stepTypeId"] == 1
        assert result["stepType"]["stepTypeKey"] == "warmup"
        assert result["endCondition"]["conditionTypeKey"] == "time"
        assert result["endConditionValue"] == 600
        assert result["targetType"]["workoutTargetTypeKey"] == "no.target"
        assert result["targetValueOne"] == 0
        assert result["targetValueTwo"] == 0


class TestIntervalTimeHr:
    def test_interval_time_hr_returns_correct_targets(self) -> None:
        # Arrange
        step = {
            "step_type": "active",
            "end_condition": "time",
            "end_condition_value": 300,
            "target_type": "hr_range",
            "target_value_one": 155,
            "target_value_two": 170,
        }

        # Act
        result = format_step(step, step_order=2)

        # Assert
        assert result["type"] == "ExecutableStepDTO"
        assert result["stepOrder"] == 2
        assert result["stepType"]["stepTypeKey"] == "interval"
        assert result["endCondition"]["conditionTypeKey"] == "time"
        assert result["endConditionValue"] == 300
        assert result["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
        assert result["targetValueOne"] == 155
        assert result["targetValueTwo"] == 170


class TestIntervalDistancePace:
    def test_interval_distance_pace_applies_speed_conversion(self) -> None:
        # Arrange: pace zone with pace values in s/km → should be stored as m/s
        step = {
            "step_type": "active",
            "end_condition": "distance",
            "end_condition_value": 1000,
            "target_type": "pace_range",
            "target_value_one": 300,  # 5:00/km in s/km → will be converted to m/s
            "target_value_two": 330,  # 5:30/km in s/km → will be converted to m/s
        }

        # Act
        result = format_step(step, step_order=3)

        # Assert
        assert result["endCondition"]["conditionTypeKey"] == "distance"
        assert result["endConditionValue"] == 1000
        assert result["targetType"]["workoutTargetTypeKey"] == "pace.zone"
        # Pace values must be converted to m/s: 1000/300 ≈ 3.333, 1000/330 ≈ 3.030
        assert abs(result["targetValueOne"] - 3.333) < 0.001
        assert abs(result["targetValueTwo"] - 3.030) < 0.001


class TestCooldownLapButton:
    def test_cooldown_lap_button_sets_condition_type_key(self) -> None:
        # Arrange
        step = {
            "step_type": "cooldown",
            "end_condition": "lap_button",
            "end_condition_value": None,
            "target_type": "open",
        }

        # Act
        result = format_step(step, step_order=4)

        # Assert
        assert result["stepType"]["stepTypeKey"] == "cool_down"
        assert result["endCondition"]["conditionTypeKey"] == "lap.button"


class TestRepeatGroup:
    def test_repeat_group_returns_repeat_group_dto_structure(self) -> None:
        # Arrange
        child_step = {
            "step_type": "active",
            "end_condition": "time",
            "end_condition_value": 60,
            "target_type": "open",
        }
        step = {
            "step_type": "repeat",
            "repeat_count": 4,
            "steps": [child_step],
        }

        # Act
        result = format_step(step, step_order=2)

        # Assert
        assert result["type"] == "RepeatGroupDTO"
        assert result["stepOrder"] == 2
        assert result["numberOfIterations"] == 4
        assert result["stepType"]["stepTypeKey"] == "repeat"
        assert len(result["workoutSteps"]) == 1
        assert result["workoutSteps"][0]["type"] == "ExecutableStepDTO"


class TestFullWorkout:
    def test_full_workout_returns_complete_garmin_json_structure(self) -> None:
        # Arrange
        steps = [
            {
                "step_type": "warmup",
                "end_condition": "time",
                "end_condition_value": 600,
                "target_type": "open",
            },
            {
                "step_type": "active",
                "end_condition": "time",
                "end_condition_value": 1800,
                "target_type": "open",
            },
            {
                "step_type": "cooldown",
                "end_condition": "time",
                "end_condition_value": 300,
                "target_type": "open",
            },
        ]

        # Act
        result = format_workout("Easy 10K", steps)

        # Assert
        assert result["workoutName"] == "Easy 10K"
        assert result["sportType"]["sportTypeId"] == 1
        assert result["sportType"]["sportTypeKey"] == "running"
        assert len(result["workoutSegments"]) == 1
        segment = result["workoutSegments"][0]
        assert segment["segmentOrder"] == 1
        assert segment["sportType"]["sportTypeKey"] == "running"
        assert len(segment["workoutSteps"]) == 3


class TestPreservesStepOrder:
    def test_preserves_step_order_5_steps_numbered_1_to_5(self) -> None:
        # Arrange
        steps = [
            {
                "step_type": "warmup",
                "end_condition": "time",
                "end_condition_value": 600,
                "target_type": "open",
            },
            {
                "step_type": "active",
                "end_condition": "time",
                "end_condition_value": 300,
                "target_type": "open",
            },
            {
                "step_type": "recovery",
                "end_condition": "time",
                "end_condition_value": 120,
                "target_type": "open",
            },
            {
                "step_type": "active",
                "end_condition": "time",
                "end_condition_value": 300,
                "target_type": "open",
            },
            {
                "step_type": "cooldown",
                "end_condition": "time",
                "end_condition_value": 300,
                "target_type": "open",
            },
        ]

        # Act
        result = format_workout("Interval Run", steps)

        # Assert
        workout_steps = result["workoutSegments"][0]["workoutSteps"]
        assert len(workout_steps) == 5
        for i, ws in enumerate(workout_steps, start=1):
            assert ws["stepOrder"] == i


class TestEmptyRaises:
    def test_empty_steps_raises_formatter_error(self) -> None:
        # Arrange
        steps: list = []

        # Act & Assert
        with pytest.raises(FormatterError):
            format_workout("Empty Workout", steps)


class TestUnknownStepTypeRaises:
    def test_unknown_step_type_raises_formatter_error(self) -> None:
        # Arrange — line 41: unknown step_type key
        step = {
            "step_type": "sprint",  # not in STEP_TYPES
            "end_condition": "time",
            "end_condition_value": 60,
            "target_type": "open",
        }

        # Act & Assert
        with pytest.raises(FormatterError, match="Unknown step type"):
            format_step(step, step_order=1)


class TestUnknownEndConditionRaises:
    def test_unknown_end_condition_raises_formatter_error(self) -> None:
        # Arrange — line 62: unknown end_condition key
        step = {
            "step_type": "active",
            "end_condition": "calories",  # not in END_CONDITIONS
            "end_condition_value": 200,
            "target_type": "open",
        }

        # Act & Assert
        with pytest.raises(FormatterError, match="Unknown end condition"):
            format_step(step, step_order=1)


class TestUnknownTargetTypeRaises:
    def test_unknown_target_type_raises_formatter_error(self) -> None:
        # Arrange — line 70: unknown target_type key
        step = {
            "step_type": "active",
            "end_condition": "time",
            "end_condition_value": 300,
            "target_type": "power_zone",  # not in TARGET_TYPES
        }

        # Act & Assert
        with pytest.raises(FormatterError, match="Unknown target type"):
            format_step(step, step_order=1)


class TestWorkoutDescription:
    _step = {
        "step_type": "active",
        "end_condition": "time",
        "end_condition_value": 600,
        "target_type": "open",
    }

    def test_description_included_when_provided(self) -> None:
        """format_workout includes 'description' key when workout_description given."""
        result = format_workout("Easy Run", [self._step], workout_description="10m@Z2, 5m@Z4")
        assert result["description"] == "10m@Z2, 5m@Z4"

    def test_description_empty_string_by_default(self) -> None:
        """format_workout defaults to empty string description when not provided."""
        result = format_workout("Easy Run", [self._step])
        assert result["description"] == ""

    def test_description_does_not_affect_workout_name(self) -> None:
        """Providing description does not change workoutName."""
        result = format_workout("My Workout", [self._step], workout_description="notes here")
        assert result["workoutName"] == "My Workout"


_STRENGTH_STEP = {
    "step_type": "active",
    "end_condition": "reps",
    "end_condition_value": 16,
    "target_type": "open",
    "description": "Single-leg RDL x8/side",
    "exercise_category": "DEADLIFT",
    "exercise_name": "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL",
}


class TestSportType:
    def test_format_workout_defaults_to_running(self) -> None:
        result = format_workout("Run", [_STRENGTH_STEP])

        assert result["sportType"]["sportTypeKey"] == "running"
        assert result["workoutSegments"][0]["sportType"]["sportTypeKey"] == "running"

    def test_format_workout_strength_uses_strength_training_sport(self) -> None:
        result = format_workout("Strength A", [_STRENGTH_STEP], sport_type="strength")

        expected = {"sportTypeId": 5, "sportTypeKey": "strength_training"}
        assert result["sportType"] == expected
        assert result["workoutSegments"][0]["sportType"] == expected

    @pytest.mark.parametrize("sport_type", ["cycling", "run", "", None])
    def test_format_workout_unknown_sport_falls_back_to_running(self, sport_type: str | None) -> None:
        """Legacy templates with unsupported sport types still sync (as running), as before."""
        result = format_workout("X", [_STRENGTH_STEP], sport_type=sport_type)  # type: ignore[arg-type]

        assert result["sportType"]["sportTypeKey"] == "running"
        assert result["workoutSegments"][0]["sportType"]["sportTypeKey"] == "running"


class TestStrengthStep:
    def test_reps_end_condition_formats_reps_key(self) -> None:
        result = format_step(_STRENGTH_STEP, step_order=1)

        assert result["endCondition"] == {"conditionTypeId": 10, "conditionTypeKey": "reps"}
        assert result["endConditionValue"] == 16

    def test_exercise_keys_map_to_garmin_fields(self) -> None:
        result = format_step(_STRENGTH_STEP, step_order=1)

        assert result["category"] == "DEADLIFT"
        assert result["exerciseName"] == "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"

    def test_step_description_passed_through(self) -> None:
        result = format_step(_STRENGTH_STEP, step_order=1)

        assert result["description"] == "Single-leg RDL x8/side"

    def test_step_without_exercise_or_description_omits_fields(self) -> None:
        step = {"step_type": "rest", "end_condition": "lap_button", "target_type": "open"}

        result = format_step(step, step_order=1)

        assert "category" not in result
        assert "exerciseName" not in result
        assert "description" not in result
