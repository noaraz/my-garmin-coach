"""Pure step-spec parsers for the Plan Coach feature.

``parse_steps_spec`` handles running rows; ``parse_strength_spec`` handles
``sport_type=strength`` rows (see "Strength notation" below).

Parses the step notation used in CSV imports and Gemini chat output:

    10m@Z1, 6x(400s@Z5 + 200s@Z1), 5m@Z1

Units:
    m  = minutes  (duration_type="time", value in seconds)
    s  = seconds  (duration_type="time", value in seconds)
    K  = km       (duration_type="distance", value in metres)

Zones:
    Z1–Z5  (pace zone numbers)

Returns a list of builder-compatible step dicts ready to be stored as JSON.
Raises StepParseError on any invalid input.
"""
from __future__ import annotations

import re

from src.garmin import exercise_catalog

# ---------------------------------------------------------------------------
# Public exception
# ---------------------------------------------------------------------------

class StepParseError(ValueError):
    """Raised when a step spec cannot be parsed."""


# ---------------------------------------------------------------------------
# Regex atoms
# ---------------------------------------------------------------------------

# A single step token:  <value><unit>@Z<zone>
#   value: integer or decimal  (e.g. 10, 0.5, 400)
#   unit:  m | s | K
#   zone:  1-5
_STEP_RE = re.compile(
    r"(?P<value>[0-9]+(?:\.[0-9]+)?)(?P<unit>[msK])@Z(?P<zone>[1-5])",
    re.IGNORECASE,
)

# Repeat group:  <count>x(<inner>)
_REPEAT_RE = re.compile(
    r"(?P<count>[0-9]+)[xX]\((?P<inner>[^)]+)\)",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_single_step(token: str) -> dict:
    """Parse one step token like '10m@Z2' or '2K@Z1'."""
    token = token.strip()
    m = _STEP_RE.fullmatch(token)
    if m is None:
        raise StepParseError(
            f"Invalid step '{token}'. "
            "Expected format: <value><unit>@Z<zone> where unit is m/s/K and zone is 1-5."
        )
    value = float(m.group("value"))
    unit = m.group("unit")
    zone = int(m.group("zone"))

    if unit == "m":
        return {
            "type": "active",
            "duration_type": "time",
            "duration_sec": value * 60,
            "target_type": "pace_zone",
            "zone": zone,
        }
    elif unit == "s":
        return {
            "type": "active",
            "duration_type": "time",
            "duration_sec": value,
            "target_type": "pace_zone",
            "zone": zone,
        }
    else:  # K
        return {
            "type": "active",
            "duration_type": "distance",
            "distance_m": value * 1000,
            "target_type": "pace_zone",
            "zone": zone,
        }


def _parse_repeat(count: int, inner: str) -> dict:
    """Parse the inside of a repeat group: 'step1 + step2 + ...'"""
    inner_tokens = [t.strip() for t in inner.split("+")]
    steps = []
    for tok in inner_tokens:
        tok = tok.strip()
        if not tok:
            continue
        steps.append(_parse_single_step(tok))
    if not steps:
        raise StepParseError(f"Empty repeat group: {count}x()")
    return {
        "type": "repeat",
        "repeat_count": count,
        "steps": steps,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_steps_spec(spec: str) -> list[dict]:
    """Parse a steps spec string into a list of builder-compatible step dicts.

    Args:
        spec: e.g. "10m@Z1, 6x(400s@Z5 + 200s@Z1), 5m@Z1"

    Returns:
        List of step dicts (time-based, distance-based, or repeat groups).

    Raises:
        StepParseError: if any token is invalid.
    """
    if not spec or not spec.strip():
        raise StepParseError("Step spec must not be empty.")

    # Tokenise: split on commas that are not inside parentheses
    tokens = _split_top_level(spec)

    steps = []
    for token in tokens:
        token = token.strip()
        if not token:
            continue

        # Try repeat group first
        rm = _REPEAT_RE.fullmatch(token)
        if rm:
            count = int(rm.group("count"))
            if count < 1:
                raise StepParseError(f"Repeat count must be ≥ 1, got: {count}")
            inner = rm.group("inner")
            steps.append(_parse_repeat(count, inner))
            continue

        # Single step
        steps.append(_parse_single_step(token))

    if not steps:
        raise StepParseError(f"No valid steps found in spec: '{spec}'")

    return steps


def _split_top_level(spec: str) -> list[str]:
    """Split spec on commas OR bare '+' that are outside parentheses.

    LLMs often use '+' as a top-level step separator (e.g. "10m@Z1 + 40m@Z2 + 5m@Z1").
    Inside parentheses '+' is the repeat-group inner separator and is NOT split here.
    """
    tokens: list[str] = []
    depth = 0
    current: list[str] = []
    i = 0
    while i < len(spec):
        ch = spec[i]
        if ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise StepParseError(f"Unmatched ')' in spec: '{spec}'")
            current.append(ch)
        elif ch == "," and depth == 0:
            tokens.append("".join(current).strip())
            current = []
        elif ch == "+" and depth == 0:
            # Only treat bare '+' as separator when surrounded by non-'+'
            # characters (i.e. not inside a repeat group inner expression).
            tokens.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    if depth != 0:
        raise StepParseError(f"Unmatched '(' in spec: '{spec}'")
    tokens.append("".join(current).strip())
    # Filter empty tokens that arise from mixed comma/plus separators
    return [t for t in tokens if t]


# ---------------------------------------------------------------------------
# Strength notation  (sport_type=strength)
#
#   Warmup 10m, 2x(Bench dips x10 [TRICEPS_EXTENSION/BENCH_DIP] + Rest), Plank 45s
#
#   Warmup|Cooldown [<n>m|<n>s]   → warmup/cooldown, time or lap button
#   Rest [<n>m|<n>s]              → rest, time or lap button
#   <label> x<N>                  → interval, reps = N
#   <label> x<N>/side             → interval, reps = 2N (Garmin counts total reps)
#   <label> <n>m|<n>s             → interval, time
#   <label>                       → interval, lap button
#   ... [CATEGORY/EXERCISE_NAME]  → Garmin exercise-catalog key (validated)
#
# The label (minus the catalog key) becomes the step ``notes``, shown on the watch.
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"\[\s*(?P<cat>[A-Za-z0-9_]+)\s*/\s*(?P<name>[A-Za-z0-9_]+)\s*\]")
_DURATION_RE = r"(?P<value>[0-9]+(?:\.[0-9]+)?)(?P<unit>[ms])"
_STRUCTURAL_RE = re.compile(
    rf"(?P<kind>warm[\s-]?up|cool[\s-]?down|rest)(?:\s+{_DURATION_RE})?",
    re.IGNORECASE,
)
_REPS_SUFFIX_RE = re.compile(r"\s*\bx(?P<reps>[0-9]+)(?P<side>\s*/\s*side)?$", re.IGNORECASE)
_TIME_SUFFIX_RE = re.compile(rf"\s+{_DURATION_RE}$")
_STRUCTURAL_TYPES = {"warmup": "warmup", "cooldown": "cooldown", "rest": "rest"}


def _seconds(value: str, unit: str) -> float:
    return float(value) * 60 if unit == "m" else float(value)


def _parse_strength_step(token: str) -> dict:
    """Parse one strength token (no repeat groups) into a builder step dict."""
    token = token.strip()
    if any(ch in token for ch in "()[]") and not _KEY_RE.search(token):
        raise StepParseError(f"Invalid strength step '{token}'.")

    step: dict = {"target_type": "open"}

    key = _KEY_RE.search(token)
    if key:
        category, name = key.group("cat").upper(), key.group("name").upper()
        if not exercise_catalog.is_valid(category, name):
            hints = exercise_catalog.suggest(f"{category}/{name}")
            hint = f" Did you mean: {', '.join(hints)}?" if hints else ""
            raise StepParseError(f"Unknown Garmin exercise '{category}/{name}'.{hint}")
        step["exercise_category"] = category
        step["exercise_name"] = name
        label = (token[: key.start()] + " " + token[key.end():]).strip()
        label = re.sub(r"\s+", " ", label)
        if not label or label.lower().startswith("x"):
            label = f"{exercise_catalog.display_name(category, name)} {label}".strip()
    else:
        label = token
    if any(ch in label for ch in "()[]+"):
        raise StepParseError(f"Invalid strength step '{token}'.")
    if not label:
        raise StepParseError("Empty strength step.")

    structural = _STRUCTURAL_RE.fullmatch(label)
    if structural:
        kind = re.sub(r"[\s-]", "", structural.group("kind").lower())
        step["type"] = _STRUCTURAL_TYPES[kind]
        if structural.group("value"):
            step["duration_type"] = "time"
            step["duration_sec"] = _seconds(structural.group("value"), structural.group("unit"))
        else:
            step["duration_type"] = "lap_button"
        step["notes"] = label
        return step

    step["type"] = "interval"
    step["notes"] = label
    reps = _REPS_SUFFIX_RE.search(label)
    timed = _TIME_SUFFIX_RE.search(label)
    if reps:
        count = int(reps.group("reps"))
        if count < 1:
            raise StepParseError(f"Reps must be ≥ 1 in '{token}'.")
        step["duration_type"] = "reps"
        step["reps"] = count * 2 if reps.group("side") else count
    elif timed:
        step["duration_type"] = "time"
        step["duration_sec"] = _seconds(timed.group("value"), timed.group("unit"))
    else:
        step["duration_type"] = "lap_button"
    return step


def parse_strength_spec(spec: str) -> list[dict]:
    """Parse a strength steps spec into builder-compatible step dicts.

    Raises:
        StepParseError: on empty spec, malformed tokens, or unknown catalog keys.
    """
    if not spec or not spec.strip():
        raise StepParseError("Step spec must not be empty.")

    steps: list[dict] = []
    for token in _split_top_level(spec):
        rm = _REPEAT_RE.fullmatch(token)
        if rm:
            count = int(rm.group("count"))
            if count < 1:
                raise StepParseError(f"Repeat count must be ≥ 1, got: {count}")
            inner = [t.strip() for t in rm.group("inner").split("+") if t.strip()]
            if not inner:
                raise StepParseError(f"Empty repeat group: {count}x()")
            steps.append({
                "type": "repeat",
                "repeat_count": count,
                "steps": [_parse_strength_step(t) for t in inner],
            })
            continue
        steps.append(_parse_strength_step(token))

    if not steps:
        raise StepParseError(f"No valid steps found in spec: '{spec}'")
    return steps
