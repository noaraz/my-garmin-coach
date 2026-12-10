from __future__ import annotations

import pytest

from src.services.plan_step_parser import StepParseError, parse_strength_spec


class TestStructuralSteps:
    @pytest.mark.parametrize(
        ("token", "expected"),
        [
            ("Warmup 10m", {"type": "warmup", "duration_type": "time", "duration_sec": 600}),
            ("warm-up 90s", {"type": "warmup", "duration_type": "time", "duration_sec": 90}),
            ("Cooldown 5m", {"type": "cooldown", "duration_type": "time", "duration_sec": 300}),
            ("Rest 90s", {"type": "rest", "duration_type": "time", "duration_sec": 90}),
            ("Rest", {"type": "rest", "duration_type": "lap_button"}),
            ("Warmup", {"type": "warmup", "duration_type": "lap_button"}),
        ],
    )
    def test_structural_token_parses_to_expected_step(self, token: str, expected: dict) -> None:
        [step] = parse_strength_spec(token)

        for key, value in expected.items():
            assert step[key] == value
        assert step["target_type"] == "open"


class TestExerciseSteps:
    def test_reps_suffix_sets_reps_end_condition(self) -> None:
        [step] = parse_strength_spec("Bench dips x10")

        assert step["type"] == "interval"
        assert step["duration_type"] == "reps"
        assert step["reps"] == 10
        assert step["notes"] == "Bench dips x10"
        assert step["target_type"] == "open"

    def test_per_side_reps_doubles_total(self) -> None:
        [step] = parse_strength_spec("Single-leg RDL x8/side")

        assert step["reps"] == 16
        assert step["notes"] == "Single-leg RDL x8/side"

    def test_time_suffix_sets_time_end_condition(self) -> None:
        [step] = parse_strength_spec("Plank hold 45s")

        assert step["duration_type"] == "time"
        assert step["duration_sec"] == 45

    def test_plain_label_is_lap_button(self) -> None:
        [step] = parse_strength_spec("Plank knee drives to failure then hold 8s hard")

        assert step["duration_type"] == "lap_button"
        assert step["notes"] == "Plank knee drives to failure then hold 8s hard"

    def test_catalog_key_sets_exercise_fields_and_is_stripped_from_notes(self) -> None:
        [step] = parse_strength_spec("Bench dips x10 [TRICEPS_EXTENSION/BENCH_DIP]")

        assert step["exercise_category"] == "TRICEPS_EXTENSION"
        assert step["exercise_name"] == "BENCH_DIP"
        assert step["notes"] == "Bench dips x10"

    def test_key_only_uses_display_name_as_notes(self) -> None:
        [step] = parse_strength_spec("[TRICEPS_EXTENSION/BENCH_DIP] x10")

        assert step["notes"] == "Bench Dip x10"
        assert step["reps"] == 10

    def test_invalid_catalog_key_raises_with_suggestions(self) -> None:
        with pytest.raises(StepParseError, match="TRICEPS_EXTENSION/BENCH_DIP"):
            parse_strength_spec("Dips x10 [TRICEPS_EXTENSION/BENCH_DIPS]")


class TestStructure:
    def test_full_session_parses_repeat_and_top_level_steps(self) -> None:
        spec = (
            "Warmup 10m, 2x(Bench dips x10 [TRICEPS_EXTENSION/BENCH_DIP]"
            " + Sumo floor row x10 [ROW/BENT_OVER_ROW_WITH_DUMBELL] + Rest),"
            " Bench dips x10, Sumo floor row x10"
        )

        steps = parse_strength_spec(spec)

        assert [s["type"] for s in steps] == ["warmup", "repeat", "interval", "interval"]
        repeat = steps[1]
        assert repeat["repeat_count"] == 2
        assert [s["type"] for s in repeat["steps"]] == ["interval", "interval", "rest"]

    @pytest.mark.parametrize("spec", ["", "   ", "0x(Dips x10)", "2x()", "Dips x0"])
    def test_invalid_spec_raises(self, spec: str) -> None:
        with pytest.raises(StepParseError):
            parse_strength_spec(spec)
