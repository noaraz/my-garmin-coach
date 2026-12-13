"""Refresh the vendored Garmin exercise catalog.

Usage (from backend/):  python scripts/update_exercise_catalog.py
Writes src/garmin/exercise_catalog.json (minified, sorted keys) from Garmin's public catalog.
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

URL = "https://connect.garmin.com/web-data/exercises/Exercises.json"
OUT = Path(__file__).resolve().parent.parent / "src" / "garmin" / "exercise_catalog.json"


def main() -> None:
    with urllib.request.urlopen(URL, timeout=60) as resp:  # noqa: S310 — fixed https URL
        data = json.load(resp)
    if "categories" not in data:
        raise SystemExit("Unexpected catalog format: missing 'categories'")
    OUT.write_text(json.dumps(data, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    count = sum(len(c.get("exercises", {})) for c in data["categories"].values())
    print(f"Wrote {OUT} — {len(data['categories'])} categories, {count} exercises")


if __name__ == "__main__":
    main()
