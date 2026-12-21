from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.api.dependencies import get_session
from src.api.routers.sync import _get_garmin_sync_service, get_optional_garmin_sync_service
from src.garmin.adapter_protocol import GarminAdapterError, GarminNotFoundError
from src.garmin.converters import speed_to_pace
from src.api.schemas import (
    CalendarResponse,
    GarminActivityRead,
    RescheduleUpdate,
    ScheduleCreate,
    ScheduledWorkoutRead,
    ScheduledWorkoutWithActivity,
)
from src.auth.dependencies import get_current_user
from src.auth.models import User
from src.db.models import GarminActivity, ScheduledWorkout
from src.garmin.token_persistence import persist_refreshed_token
from src.services.calendar_service import get_range, reschedule, schedule, unschedule
from src.services.export_service import export_service
from src.services.profile_service import get_or_create_profile
from src.services.sync_orchestrator import SyncOrchestrator

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/calendar", tags=["calendar"])


@router.post("", response_model=ScheduledWorkoutRead, status_code=201)
async def post_schedule(
    body: ScheduleCreate,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> ScheduledWorkoutRead:
    """Schedule a workout template on a specific date."""
    profile = await get_or_create_profile(session, user_id=current_user.id)
    try:
        sw = await schedule(session, body.template_id, body.date, profile)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return ScheduledWorkoutRead.model_validate(sw)


@router.get("", response_model=CalendarResponse)
async def get_calendar_range(
    start: date,
    end: date,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> CalendarResponse:
    """Return scheduled workouts and unplanned activities within the given date range."""
    workouts = await get_range(session, start, end, current_user.id)

    # Batch-load matched activities by matched_activity_id
    activity_ids = {w.matched_activity_id for w in workouts if w.matched_activity_id is not None}
    activities_map: dict[int, GarminActivity] = {}
    if activity_ids:
        result = await session.exec(
            select(GarminActivity).where(
                GarminActivity.id.in_(activity_ids)  # type: ignore[union-attr]
            )
        )
        activities_map = {a.id: a for a in result.all() if a.id is not None}  # type: ignore[union-attr]

    # Build ScheduledWorkoutWithActivity objects
    workout_responses = [
        ScheduledWorkoutWithActivity(
            **ScheduledWorkoutRead.model_validate(w).model_dump(),
            matched_activity_id=w.matched_activity_id,
            activity=GarminActivityRead.model_validate(activities_map[w.matched_activity_id])
            if w.matched_activity_id in activities_map
            else None,
        )
        for w in workouts
    ]

    # Query for unplanned activities (all GarminActivity in date range that are NOT matched to any workout)
    paired_activity_ids_result = await session.exec(
        select(ScheduledWorkout.matched_activity_id).where(
            ScheduledWorkout.matched_activity_id.is_not(None),  # type: ignore[union-attr]
            ScheduledWorkout.user_id == current_user.id,
        )
    )
    paired_activity_ids = set(paired_activity_ids_result.all())

    unplanned_result = await session.exec(
        select(GarminActivity).where(
            GarminActivity.user_id == current_user.id,
            GarminActivity.date >= start,
            GarminActivity.date <= end,
        )
    )
    unplanned_activities = [
        GarminActivityRead.model_validate(a)
        for a in unplanned_result.all()
        if a.id not in paired_activity_ids
    ]

    return CalendarResponse(
        workouts=workout_responses,
        unplanned_activities=unplanned_activities,
    )


@router.post("/{scheduled_id}/pair/{activity_id}", response_model=ScheduledWorkoutWithActivity)
async def pair_activity(
    scheduled_id: int,
    activity_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    garmin: SyncOrchestrator | None = Depends(get_optional_garmin_sync_service),
) -> ScheduledWorkoutWithActivity:
    """Manually pair a scheduled workout with a Garmin activity."""
    workout = await session.get(ScheduledWorkout, scheduled_id)
    if workout is None or workout.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Workout not found")

    activity = await session.get(GarminActivity, activity_id)
    if activity is None or activity.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Activity not found")

    if workout.matched_activity_id is not None:
        raise HTTPException(status_code=409, detail="Workout already paired")

    # Check if activity is already paired with another workout
    existing_pair = (
        await session.exec(
            select(ScheduledWorkout).where(
                ScheduledWorkout.matched_activity_id == activity_id,
                ScheduledWorkout.id != scheduled_id,
            )
        )
    ).first()
    if existing_pair is not None:
        raise HTTPException(status_code=409, detail="Activity is already paired with another workout")

    # Best-effort: clean up the Garmin scheduled workout so Garmin's own
    # calendar shows only the completed activity, not both plan and activity.
    garmin_id = workout.garmin_workout_id
    if garmin and garmin_id:
        try:
            garmin.delete_workout(garmin_id)
            workout.garmin_workout_id = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not delete Garmin workout %s on manual pair: %s", garmin_id, exc)

    workout.matched_activity_id = activity.id
    workout.completed = True
    workout.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(workout)
    await session.commit()
    await session.refresh(workout)

    # Persist any OAuth2 token refresh that occurred during the Garmin delete
    if garmin:
        await persist_refreshed_token(garmin, current_user.id, session)

    return ScheduledWorkoutWithActivity(
        **ScheduledWorkoutRead.model_validate(workout).model_dump(),
        matched_activity_id=workout.matched_activity_id,
        activity=GarminActivityRead.model_validate(activity),
    )


@router.post("/{scheduled_id}/unpair", response_model=ScheduledWorkoutWithActivity)
async def unpair_activity(
    scheduled_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> ScheduledWorkoutWithActivity:
    """Remove the pairing between a scheduled workout and its matched activity."""
    workout = await session.get(ScheduledWorkout, scheduled_id)
    if workout is None or workout.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Workout not found")

    if workout.matched_activity_id is None:
        raise HTTPException(status_code=400, detail="Workout is not paired")

    workout.matched_activity_id = None
    workout.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(workout)
    await session.commit()
    await session.refresh(workout)

    return ScheduledWorkoutWithActivity(
        **ScheduledWorkoutRead.model_validate(workout).model_dump(),
        matched_activity_id=None,
        activity=None,
    )


@router.patch("/{scheduled_id}", response_model=ScheduledWorkoutRead)
async def patch_reschedule(
    scheduled_id: int,
    body: RescheduleUpdate,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> ScheduledWorkoutRead:
    """Move a scheduled workout to a new date and/or update notes."""
    try:
        sw = await reschedule(session, scheduled_id, body.date, current_user.id, notes=body.notes)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return ScheduledWorkoutRead.model_validate(sw)


@router.delete("/{scheduled_id}", status_code=204)
async def delete_schedule(
    scheduled_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
    garmin: SyncOrchestrator | None = Depends(get_optional_garmin_sync_service),
) -> Response:
    """Delete a scheduled workout.

    If the workout was previously synced to Garmin, the corresponding Garmin
    workout is also deleted (best-effort — local deletion always succeeds even
    if the Garmin call fails).
    """
    try:
        await unschedule(
            session,
            scheduled_id,
            current_user.id,
            garmin_deleter=garmin.delete_workout if garmin is not None else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    # Persist any OAuth2 token refresh that occurred during the Garmin delete
    if garmin:
        await persist_refreshed_token(garmin, current_user.id, session)

    return Response(status_code=204)


@router.post("/activities/{activity_id}/refresh", response_model=GarminActivityRead)
async def refresh_activity(
    activity_id: int,
    session: AsyncSession = Depends(get_session),
    sync_service: SyncOrchestrator = Depends(_get_garmin_sync_service),
    current_user: User = Depends(get_current_user),
) -> GarminActivityRead:
    """Re-fetch a completed activity from Garmin to fix GPS drift or missing data."""
    activity = await session.get(GarminActivity, activity_id)
    if activity is None or activity.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Activity not found")

    try:
        raw = sync_service.get_activity(activity.garmin_activity_id)
    except GarminNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Activity no longer exists on Garmin Connect",
        ) from exc
    except GarminAdapterError as exc:
        logger.warning(
            "Garmin get_activity failed for %s: %s", activity.garmin_activity_id, exc
        )
        raise HTTPException(
            status_code=502,
            detail="Garmin is temporarily unavailable — please try again later",
        ) from exc

    # V1 single-activity responses wrap fields in summaryDTO; V2 may not.
    summary = raw.get("summaryDTO", raw)
    activity.distance_m = float(summary.get("distance", activity.distance_m))
    activity.duration_sec = float(summary.get("duration", activity.duration_sec))
    avg_speed = float(summary.get("averageSpeed", 0.0) or 0.0)
    activity.avg_pace_sec_per_km = (
        speed_to_pace(avg_speed) if avg_speed > 0 else activity.avg_pace_sec_per_km
    )
    activity.avg_hr = summary.get("averageHR", activity.avg_hr)
    activity.max_hr = summary.get("maxHR", activity.max_hr)
    activity.calories = summary.get("calories", activity.calories)
    activity.name = raw.get("activityName", activity.name)
    activity.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    session.add(activity)
    await session.commit()
    await persist_refreshed_token(sync_service, current_user.id, session)
    return GarminActivityRead.model_validate(activity)


@router.get("/activities/export")
async def export_activities(
    start: date = Query(..., description="Start date YYYY-MM-DD"),
    end: date = Query(..., description="End date YYYY-MM-DD"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    garmin: SyncOrchestrator = Depends(_get_garmin_sync_service),
) -> Response:
    """Export all activities in the given date range as a JSON file.

    Returns:
        JSON file download with activity summaries and lap data.
    """
    data = await export_service.build_export(
        session, current_user.id, garmin, start, end
    )
    content = json.dumps(data, default=str, indent=2)
    filename = f"garmin-export-{start}-{end}.json"
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/activities/{activity_id}/export")
async def export_activity(
    activity_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    garmin: SyncOrchestrator = Depends(_get_garmin_sync_service),
) -> Response:
    """Export one activity (summary + laps) as a JSON file, in the range-export layout."""
    data = await export_service.build_activity_export(
        session, current_user.id, garmin, activity_id
    )
    if data is None:
        raise HTTPException(status_code=404, detail="Activity not found")

    # Persist before any error: garth may have refreshed the token even if the fetch failed.
    await persist_refreshed_token(garmin, current_user.id, session)

    item = data["activities"][0]
    if "error" in item:
        raise HTTPException(
            status_code=502,
            detail="Garmin is temporarily unavailable — please try again later",
        )

    content = json.dumps(data, default=str, indent=2)
    filename = f"garmin-export-{item['date']}-{item['garmin_activity_id']}.json"
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
