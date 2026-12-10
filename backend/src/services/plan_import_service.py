"""Plan import service for the Plan Coach feature.

Handles the validate → commit pipeline:
- validate_plan: parse steps, compute diff vs active plan, store draft
- commit_plan: replace active plan, create WorkoutTemplates + ScheduledWorkouts
- delete_plan: remove plan and its ScheduledWorkouts
- get_active_plan: return the current active TrainingPlan for a user
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date as date_type, datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import delete, update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.models import ScheduledWorkout, TrainingPlan, WorkoutTemplate
from src.garmin.constants import SPORT_TYPES
from src.services.plan_step_parser import StepParseError, parse_steps_spec, parse_strength_spec
from src.services.workout_description import generate_description_from_steps

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class ParsedWorkout(BaseModel):
    date: str        # ISO format YYYY-MM-DD
    name: str
    description: str | None = None
    steps_spec: str
    sport_type: str = "running"
    steps: list[dict] | None = None   # populated after parsing


class ValidateRow(BaseModel):
    row: int
    date: str
    name: str
    steps_spec: str
    sport_type: str
    valid: bool
    error: str | None = None
    template_status: Literal["new", "existing"] = "new"


class WorkoutDiff(BaseModel):
    date: str
    name: str
    old_name: str | None = None        # populated for "changed" only
    old_steps_spec: str | None = None  # populated for "changed" only
    new_steps_spec: str | None = None  # populated for "changed" only


class DiffResult(BaseModel):
    added: list[WorkoutDiff]
    removed: list[WorkoutDiff]
    changed: list[WorkoutDiff]
    unchanged: list[WorkoutDiff] = []
    completed_locked: list[WorkoutDiff] = []
    past_locked: list[WorkoutDiff] = []


class ValidateResult(BaseModel):
    plan_id: int
    rows: list[ValidateRow]
    diff: DiffResult | None = None


class CommitResult(BaseModel):
    plan_id: int
    name: str
    workout_count: int
    start_date: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _normalize_steps(steps_str: str | None) -> str:
    """Normalize steps JSON for dedup key comparison.

    Parses and re-serializes with sort_keys=True to ensure byte-identical
    comparison regardless of the original serialization path.
    """
    if not steps_str:
        return ""
    try:
        return json.dumps(json.loads(steps_str), sort_keys=True)
    except (ValueError, TypeError):
        return steps_str


# Plan entries are identified by (date, name): any number of workouts per day, any sport.
EntryKey = tuple[str, str]


@dataclass
class _Entry:
    """One plan entry (or existing ScheduledWorkout) for per-date matching."""

    date: str
    name: str
    steps_spec: str | None
    ref: Any = None  # caller payload (ParsedWorkout / dict / ScheduledWorkout)

    @property
    def key(self) -> EntryKey:
        return (self.date, self.name)


@dataclass
class _Match:
    unchanged: list[tuple[_Entry, _Entry]] = field(default_factory=list)  # (active, incoming)
    changed: list[tuple[_Entry, _Entry]] = field(default_factory=list)    # (active, incoming)
    added: list[_Entry] = field(default_factory=list)                     # incoming
    removed: list[_Entry] = field(default_factory=list)                   # active


def _match_entries(active: list[_Entry], incoming: list[_Entry]) -> _Match:
    """Match active vs incoming entries per date (pure).

    Within each date:
    1. same name + same steps_spec → unchanged
    2. same name, different steps  → changed
    3. remaining entries paired in order → changed (e.g. a renamed single workout)
    4. leftover incoming → added; leftover active → removed
    """
    result = _Match()
    dates = sorted({e.date for e in active} | {e.date for e in incoming})
    for day in dates:
        act = [e for e in active if e.date == day]
        inc = [e for e in incoming if e.date == day]

        for match_steps in (True, False):
            remaining: list[_Entry] = []
            for i in inc:
                hit = next(
                    (a for a in act
                     if a.name == i.name and (not match_steps or a.steps_spec == i.steps_spec)),
                    None,
                )
                if hit is None:
                    remaining.append(i)
                    continue
                act.remove(hit)
                (result.unchanged if match_steps else result.changed).append((hit, i))
            inc = remaining

        for a, i in zip(act, inc):
            result.changed.append((a, i))
        result.added.extend(inc[len(act):])
        result.removed.extend(act[len(inc):])
    return result


def _compute_diff(
    incoming: list[ParsedWorkout],
    active_parsed: list[dict],
    completed_keys: set[EntryKey] | None = None,
    reference_date: date_type | None = None,
) -> DiffResult:
    """Compute added/removed/changed/unchanged/completed_locked/past_locked vs the active plan.

    Entries are keyed by (date, name) — several workouts may share a date.
    completed_locked takes precedence over past_locked.

    reference_date: the cutoff for "past" (defaults to UTC today). Inject in tests for
    deterministic results.
    """
    completed_keys = completed_keys or set()
    today = reference_date or datetime.now(timezone.utc).date()

    completed_locked = [
        WorkoutDiff(date=w.date, name=w.name)
        for w in incoming if (w.date, w.name) in completed_keys
    ]
    match = _match_entries(
        [
            _Entry(w["date"], w.get("name", ""), w.get("steps_spec"))
            for w in active_parsed
            if (w["date"], w.get("name", "")) not in completed_keys
        ],
        [
            _Entry(w.date, w.name, w.steps_spec)
            for w in incoming if (w.date, w.name) not in completed_keys
        ],
    )

    removed: list[WorkoutDiff] = []
    past_locked: list[WorkoutDiff] = []
    for a in match.removed:
        target = past_locked if date_type.fromisoformat(a.date) <= today else removed
        target.append(WorkoutDiff(date=a.date, name=a.name))

    return DiffResult(
        added=[WorkoutDiff(date=i.date, name=i.name) for i in match.added],
        removed=removed,
        changed=[
            WorkoutDiff(
                date=i.date,
                name=i.name,
                old_name=a.name,
                old_steps_spec=a.steps_spec,
                new_steps_spec=i.steps_spec,
            )
            for a, i in match.changed
        ],
        unchanged=[WorkoutDiff(date=i.date, name=i.name) for _, i in match.unchanged],
        completed_locked=completed_locked,
        past_locked=past_locked,
    )


# ---------------------------------------------------------------------------
# Service functions
# ---------------------------------------------------------------------------

async def _get_completed_keys(
    session: AsyncSession,
    plan_id: int,
    active_parsed: list[dict],
) -> set[EntryKey]:
    """Return (date, name) keys treated as completed in _compute_diff / commit_plan.

    Includes the actual DB date of each paired SW AND the original plan-entry key
    for workouts that were rescheduled after import (matched by name + steps JSON).
    """
    result = await session.exec(
        select(ScheduledWorkout.date, WorkoutTemplate.name, WorkoutTemplate.steps)
        .join(WorkoutTemplate, ScheduledWorkout.workout_template_id == WorkoutTemplate.id)  # type: ignore[arg-type]
        .where(
            ScheduledWorkout.training_plan_id == plan_id,
            ScheduledWorkout.matched_activity_id.isnot(None),  # type: ignore[union-attr]
            ScheduledWorkout.workout_template_id.isnot(None),  # type: ignore[union-attr]
        )
    )
    rows = result.all()
    completed = {(str(sw_date), name) for sw_date, name, _ in rows}

    # Also add the plan-entry key for any paired SW that was rescheduled.
    # Match by (name, steps_json) — not name alone — to avoid false positives
    # when a plan has two workouts with the same name but different steps.
    paired_name_steps = {(name, steps or "") for _, name, steps in rows}
    for pw in active_parsed:
        pw_steps_json = (
            json.dumps(pw.get("steps"), sort_keys=True) if pw.get("steps") else ""
        )
        if (pw.get("name"), pw_steps_json) in paired_name_steps and pw.get("date"):
            completed.add((pw["date"], pw.get("name", "")))

    return completed


async def get_active_plan(session: AsyncSession, user_id: int) -> TrainingPlan | None:
    """Return the current active TrainingPlan for the user, or None."""
    result = await session.exec(
        select(TrainingPlan).where(
            TrainingPlan.user_id == user_id,
            TrainingPlan.status == "active",
        )
    )
    return result.first()


async def _cleanup_stale_drafts(session: AsyncSession, user_id: int) -> None:
    """Delete all draft TrainingPlans older than 24h for this user.

    Does NOT commit — callers commit once after all mutations.
    """
    cutoff = _now() - timedelta(hours=24)
    await session.execute(
        delete(TrainingPlan).where(
            TrainingPlan.user_id == user_id,
            TrainingPlan.status == "draft",
            TrainingPlan.created_at < cutoff,
        )
    )


async def validate_plan(
    session: AsyncSession,
    user_id: int,
    workouts: list[dict[str, Any]],
    plan_name: str,
    source: str = "csv",
) -> ValidateResult:
    """Parse and validate a list of workout dicts.

    Steps:
    1. Cleanup stale drafts (>24h) for this user.
    2. Parse all steps_spec; collect row-level errors.
    3. If any parse errors: return 422 with rows but NO DB write (no plan_id).
       Callers should raise HTTPException(422) when plan_id is absent.
    4. If user has active plan: compute diff.
    5. Create TrainingPlan(status="draft"), store parsed_workouts.
    6. Return ValidateResult.

    Note: if there are validation errors, plan_id will be -1 (sentinel) and
    the caller must NOT call commit. The caller should surface row errors.
    """
    await _cleanup_stale_drafts(session, user_id)

    rows: list[ValidateRow] = []
    parsed_list: list[ParsedWorkout] = []
    all_valid = True
    seen_keys: set[EntryKey] = set()

    for i, w in enumerate(workouts):
        date_str = str(w.get("date", "")).strip()
        name = str(w.get("name", "")).strip()
        steps_spec = str(w.get("steps_spec", "")).strip()
        sport_type = str(w.get("sport_type", "running")).strip() or "running"
        description = w.get("description")

        if not date_str or not name or not steps_spec:
            rows.append(ValidateRow(
                row=i + 1,
                date=date_str,
                name=name,
                steps_spec=steps_spec,
                sport_type=sport_type,
                valid=False,
                error="date, name, and steps_spec are required",
            ))
            all_valid = False
            continue

        row_error: str | None = None
        if sport_type not in SPORT_TYPES:
            row_error = (
                f"Unsupported sport_type '{sport_type}'. "
                f"Supported: {', '.join(SPORT_TYPES)}"
            )
        elif (date_str, name) in seen_keys:
            row_error = (
                f"Two workouts named '{name}' on {date_str} — give them distinct names "
                "(e.g. 'Easy AM' / 'Easy PM')"
            )
        seen_keys.add((date_str, name))
        if row_error:
            rows.append(ValidateRow(
                row=i + 1,
                date=date_str,
                name=name,
                steps_spec=steps_spec,
                sport_type=sport_type,
                valid=False,
                error=row_error,
            ))
            all_valid = False
            continue

        parse = parse_strength_spec if sport_type == "strength" else parse_steps_spec
        try:
            parsed_steps = parse(steps_spec)
            pw = ParsedWorkout(
                date=date_str,
                name=name,
                description=description,
                steps_spec=steps_spec,
                sport_type=sport_type,
                steps=parsed_steps,
            )
            parsed_list.append(pw)
            rows.append(ValidateRow(
                row=i + 1,
                date=date_str,
                name=name,
                steps_spec=steps_spec,
                sport_type=sport_type,
                valid=True,
            ))
        except StepParseError as exc:
            rows.append(ValidateRow(
                row=i + 1,
                date=date_str,
                name=name,
                steps_spec=steps_spec,
                sport_type=sport_type,
                valid=False,
                error=str(exc),
            ))
            all_valid = False

    if not all_valid:
        # Sentinel — no DB write
        return ValidateResult(plan_id=-1, rows=rows, diff=None)

    # Annotate valid rows with template_status (new vs existing in library).
    # Only runs when all rows are valid — zip(valid_rows, parsed_list) is safe.
    if parsed_list:
        tmpl_result = await session.exec(
            select(WorkoutTemplate).where(WorkoutTemplate.user_id == user_id)
        )
        existing_keys: set[tuple[str, str]] = {
            (t.name, _normalize_steps(t.steps)) for t in tmpl_result.all()
        }
        valid_rows = [r for r in rows if r.valid]
        for vrow, pw in zip(valid_rows, parsed_list):
            steps_json = json.dumps(pw.steps, sort_keys=True) if pw.steps else None
            incoming_key = (pw.name, steps_json or "")
            if incoming_key in existing_keys:
                vrow.template_status = "existing"

    # Compute diff against active plan if one exists
    diff: DiffResult | None = None
    active = await get_active_plan(session, user_id)
    if active and active.parsed_workouts:
        active_parsed = json.loads(active.parsed_workouts)
        completed_keys = await _get_completed_keys(session, active.id, active_parsed)
        diff = _compute_diff(parsed_list, active_parsed, completed_keys)

    # Determine start_date from the earliest workout date
    from datetime import date as date_type
    dates = []
    for pw in parsed_list:
        try:
            dates.append(date_type.fromisoformat(pw.date))
        except ValueError:
            pass
    start_date = min(dates) if dates else datetime.now(timezone.utc).date()

    # Serialise parsed workouts for storage
    parsed_workouts_json = json.dumps([pw.model_dump() for pw in parsed_list])

    plan = TrainingPlan(
        user_id=user_id,
        name=plan_name,
        source=source,
        status="draft",
        parsed_workouts=parsed_workouts_json,
        start_date=start_date,
    )
    session.add(plan)
    await session.commit()
    await session.refresh(plan)

    return ValidateResult(plan_id=plan.id, rows=rows, diff=diff)  # type: ignore[arg-type]


async def commit_plan(
    session: AsyncSession,
    user_id: int,
    plan_id: int,
    garmin: Any | None = None,
    reference_date: date_type | None = None,
) -> CommitResult:
    """Commit a draft plan with smart merge.

    Entries are matched per date by (date, name) — any number of workouts per day.

    - Unchanged workouts (same date, name, steps_spec): kept as-is.
    - Completed workouts (matched_activity_id IS NOT NULL): never touched.
    - Past workouts (date < today, not in incoming, not completed): re-associated to new plan.
    - Changed workouts: old SW deleted (Garmin cleanup), new SW created.
    - Added workouts: new SW created.
    - Removed workouts (date >= today, not in incoming, not completed): old SW deleted.

    reference_date: the cutoff for "past" (defaults to UTC today). Inject in tests for
    deterministic results. Note: validate and commit each compute "today" independently —
    a workout dated exactly today at validate time may be classified differently if commit
    runs after midnight (it will be preserved rather than deleted, which is safe).
    """

    plan = await session.get(TrainingPlan, plan_id)
    if plan is None or plan.status != "draft":
        raise ValueError(f"TrainingPlan {plan_id} not found or not a draft")
    if plan.user_id != user_id:
        raise ValueError(f"TrainingPlan {plan_id} does not belong to user {user_id}")

    parsed_workouts: list[dict] = json.loads(plan.parsed_workouts or "[]")

    active = await get_active_plan(session, user_id)

    # -----------------------------------------------------------------------
    # Smart merge setup: batch-load existing SWs, user templates, completed keys
    # -----------------------------------------------------------------------
    all_sws: list[ScheduledWorkout] = []
    template_name_by_id: dict[int, str] = {}
    active_steps_by_key: dict[EntryKey, str] = {}
    completed_keys: set[EntryKey] = set()

    templates_result = await session.exec(
        select(WorkoutTemplate).where(WorkoutTemplate.user_id == user_id)
    )
    user_templates = list(templates_result.all())

    if active is not None:
        # Batch 1: all scheduled workouts for active plan — single query
        sw_result = await session.exec(
            select(ScheduledWorkout).where(
                ScheduledWorkout.training_plan_id == active.id
            )
        )
        all_sws = list(sw_result.all())
        template_name_by_id = {t.id: t.name for t in user_templates if t.id is not None}

        active_parsed: list[dict] = json.loads(active.parsed_workouts or "[]")
        completed_keys = await _get_completed_keys(session, active.id, active_parsed)
        for pw_dict in active_parsed:
            key = (pw_dict.get("date", ""), pw_dict.get("name", ""))
            active_steps_by_key[key] = pw_dict.get("steps_spec", "")

        active.status = "superseded"
        active.updated_at = _now()
        session.add(active)

    # -----------------------------------------------------------------------
    # Classify: existing SWs vs incoming entries, matched per date by (date, name)
    # -----------------------------------------------------------------------
    ids_to_delete: list[int] = []
    kept_sw_ids: list[int] = []
    garmin_ids_to_delete: list[str] = []
    sws_to_create: list[dict] = []

    def _sw_entry(sw: ScheduledWorkout) -> _Entry:
        name = template_name_by_id.get(sw.workout_template_id or -1, "")
        key = (str(sw.date), name)
        return _Entry(key[0], name, active_steps_by_key.get(key), ref=sw)

    def _drop(sw: ScheduledWorkout) -> None:
        ids_to_delete.append(sw.id)  # type: ignore[arg-type]
        if sw.garmin_workout_id:
            garmin_ids_to_delete.append(sw.garmin_workout_id)

    sw_entries = [_sw_entry(sw) for sw in all_sws]
    # Completed — never touch content, but re-associate to new plan
    kept_sw_ids.extend(e.ref.id for e in sw_entries if e.key in completed_keys)
    incoming_entries = [
        _Entry(pw_dict["date"], pw_dict["name"], pw_dict.get("steps_spec"), ref=pw_dict)
        for pw_dict in parsed_workouts
        if (pw_dict["date"], pw_dict["name"]) not in completed_keys
    ]
    match = _match_entries(
        [e for e in sw_entries if e.key not in completed_keys], incoming_entries
    )

    for existing, _ in match.unchanged:
        kept_sw_ids.append(existing.ref.id)  # unchanged — keep row, re-associate below
    for existing, new in match.changed:
        _drop(existing.ref)
        sws_to_create.append(new.ref)
    sws_to_create.extend(e.ref for e in match.added)

    # Removed: past workouts (date <= today) are re-associated instead of deleted
    today = reference_date or datetime.now(timezone.utc).date()
    for existing in match.removed:
        if date_type.fromisoformat(existing.date) <= today:
            kept_sw_ids.append(existing.ref.id)
        else:
            _drop(existing.ref)

    # -----------------------------------------------------------------------
    # Garmin cleanup (must happen before DB delete — one API call per workout)
    # -----------------------------------------------------------------------
    if garmin is not None:
        for garmin_id in garmin_ids_to_delete:
            try:
                garmin.delete_workout(garmin_id)
                logger.info("Smart merge: deleted Garmin workout %s", garmin_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not delete Garmin workout %s: %s", garmin_id, exc)

    # -----------------------------------------------------------------------
    # Bulk delete — single statement
    # -----------------------------------------------------------------------
    if ids_to_delete:
        await session.execute(
            delete(ScheduledWorkout).where(ScheduledWorkout.id.in_(ids_to_delete))
        )

    # Re-associate kept SWs (unchanged + completed_locked + past_locked) to the new plan
    if kept_sw_ids:
        await session.execute(
            update(ScheduledWorkout)
            .where(ScheduledWorkout.id.in_(kept_sw_ids))
            .values(training_plan_id=plan_id)
        )

    # -----------------------------------------------------------------------
    # Garmin dedup: fetch existing Garmin workouts to pre-link new SWs
    # -----------------------------------------------------------------------
    garmin_workout_by_name: dict[str, str] = {}  # lowercase name → garmin_workout_id
    if garmin is not None:
        try:
            raw_garmin_workouts: list[dict[str, Any]] = garmin.get_workouts()
            for gw in raw_garmin_workouts:
                gw_name = gw.get("workoutName", "")
                if isinstance(gw_name, str) and gw_name:
                    garmin_workout_by_name.setdefault(gw_name.lower(), str(gw["workoutId"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not fetch Garmin workouts for dedup: %s", exc)

    # -----------------------------------------------------------------------
    # Batch-load/create templates; batch-add new SWs
    # -----------------------------------------------------------------------
    existing_templates: dict[tuple[str, str], WorkoutTemplate] = {
        (t.name, _normalize_steps(t.steps)): t for t in user_templates
    }

    now = _now()
    new_sw_count = 0

    for pw_dict in sws_to_create:
        pw = ParsedWorkout(**pw_dict)
        try:
            workout_date = date_type.fromisoformat(pw.date)
        except ValueError:
            continue

        steps_json = json.dumps(pw.steps, sort_keys=True) if pw.steps else None
        dedup_key = (pw.name, steps_json or "")
        if dedup_key in existing_templates:
            template = existing_templates[dedup_key]
        else:
            template = WorkoutTemplate(
                user_id=user_id,
                name=pw.name,
                description=generate_description_from_steps(steps_json, pw.sport_type),
                sport_type=pw.sport_type,
                steps=steps_json,
                created_at=now,
                updated_at=now,
            )
            session.add(template)
            await session.flush()
            existing_templates[dedup_key] = template

        # Pre-link to existing Garmin workout if name matches (prevents
        # duplicate on next sync — the delete+push cycle will replace it).
        matched_garmin_id = garmin_workout_by_name.get(pw.name.lower())
        sw = ScheduledWorkout(
            user_id=user_id,
            date=workout_date,
            workout_template_id=template.id,
            training_plan_id=plan_id,
            notes=pw.description or None,
            sync_status="modified" if matched_garmin_id else "pending",
            garmin_workout_id=matched_garmin_id,
            created_at=now,
            updated_at=now,
        )
        session.add(sw)
        new_sw_count += 1

    # Total = kept (unchanged + completed_locked + past_locked) + newly created
    kept_count = len(all_sws) - len(ids_to_delete)
    total_workout_count = max(0, kept_count) + new_sw_count

    plan.status = "active"
    plan.updated_at = now
    session.add(plan)
    await session.commit()

    return CommitResult(
        plan_id=plan.id,  # type: ignore[arg-type]
        name=plan.name,
        workout_count=total_workout_count,
        start_date=plan.start_date.isoformat(),
    )


async def delete_plan(
    session: AsyncSession,
    user_id: int,
    plan_id: int,
) -> None:
    """Delete a plan and all its ScheduledWorkouts. WorkoutTemplates are kept.

    Raises:
        ValueError: if plan not found or belongs to another user.
    """
    plan = await session.get(TrainingPlan, plan_id)
    if plan is None:
        raise ValueError(f"TrainingPlan {plan_id} not found")
    if plan.user_id != user_id:
        raise ValueError(f"TrainingPlan {plan_id} does not belong to user {user_id}")

    await session.execute(
        delete(ScheduledWorkout).where(
            ScheduledWorkout.training_plan_id == plan_id
        )
    )
    await session.delete(plan)
    await session.commit()
