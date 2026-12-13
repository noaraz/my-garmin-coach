"""Garmin strength exercise catalog — pure lookup helpers.

Data: ``exercise_catalog.json`` is a vendored copy of Garmin's public catalog
(https://connect.garmin.com/web-data/exercises/Exercises.json, downloaded 2026-12-10).
Refresh it with ``scripts/update_exercise_catalog.py``.

Shape: ``{"categories": {CATEGORY: {"exercises": {EXERCISE_NAME: {...muscles}}}}}``.
Garmin drops an ``exerciseName`` silently unless the (category, name) pair exists here,
so validate keys before they reach the formatter.
"""
from __future__ import annotations

import difflib
import json
from functools import cache
from pathlib import Path

_CATALOG_PATH = Path(__file__).parent / "exercise_catalog.json"


@cache
def _keys() -> frozenset[tuple[str, str]]:
    data = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
    return frozenset(
        (category, name)
        for category, body in data["categories"].items()
        for name in body.get("exercises", {})
    )


@cache
def _flat_keys() -> tuple[str, ...]:
    return tuple(sorted(f"{c}/{n}" for c, n in _keys()))


def is_valid(category: str, name: str) -> bool:
    """Return True if (category, name) is a Garmin catalog exercise."""
    return (category, name) in _keys()


def suggest(query: str, n: int = 3) -> list[str]:
    """Return up to *n* closest ``CATEGORY/EXERCISE_NAME`` keys for *query*."""
    return difflib.get_close_matches(query.upper(), _flat_keys(), n=n, cutoff=0.5)


def display_name(category: str, name: str) -> str:  # noqa: ARG001 — category kept for API symmetry
    """Human-readable exercise name, e.g. ``BENCH_DIP`` → ``Bench Dip``."""
    return name.replace("_", " ").title()
