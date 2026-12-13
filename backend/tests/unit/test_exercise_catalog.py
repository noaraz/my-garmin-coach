from __future__ import annotations

import pytest

from src.garmin.exercise_catalog import display_name, is_valid, suggest


class TestIsValid:
    @pytest.mark.parametrize(
        ("category", "name"),
        [
            ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"),
            ("TRICEPS_EXTENSION", "BENCH_DIP"),
            ("ROW", "BENT_OVER_ROW_WITH_DUMBELL"),  # Garmin's own spelling
        ],
    )
    def test_is_valid_when_pair_in_catalog_returns_true(self, category: str, name: str) -> None:
        assert is_valid(category, name) is True

    @pytest.mark.parametrize(
        ("category", "name"),
        [
            ("DEADLIFT", "BENCH_DIP"),  # name exists but under another category
            ("NOT_A_CATEGORY", "BENCH_DIP"),
            ("ROW", "BENT_OVER_ROW_WITH_DUMBBELL"),  # "correct" spelling is not in catalog
        ],
    )
    def test_is_valid_when_pair_not_in_catalog_returns_false(self, category: str, name: str) -> None:
        assert is_valid(category, name) is False


class TestSuggest:
    def test_suggest_when_typo_returns_closest_keys(self) -> None:
        result = suggest("TRICEPS_EXTENSION/BENCH_DIPS")

        assert "TRICEPS_EXTENSION/BENCH_DIP" in result

    def test_suggest_returns_at_most_n(self) -> None:
        assert len(suggest("ROW/ROW", n=3)) <= 3


class TestDisplayName:
    def test_display_name_title_cases_exercise(self) -> None:
        assert (
            display_name("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL")
            == "Single Leg Romanian Deadlift With Dumbbell"
        )
