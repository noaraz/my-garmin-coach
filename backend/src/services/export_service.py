from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from src.db.models import GarminActivity
from src.garmin.adapter_protocol import GarminAdapterError

if TYPE_CHECKING:
    from src.services.sync_orchestrator import SyncOrchestrator

logger = logging.getLogger(__name__)

_CONCURRENCY = 5


async def _fetch_activity_export(
    garmin: SyncOrchestrator,
    act: GarminActivity,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    """Fetch one activity's Garmin summary + laps as an export item.

    Best-effort: a Garmin failure yields the item with ``"error": "fetch_failed"``.
    Shared by the range export and the single-activity export.
    """
    base: dict[str, Any] = {
        "garmin_activity_id": act.garmin_activity_id,
        "name": act.name,
        "date": act.date.isoformat(),
        "activity_type": act.activity_type,
    }
    async with sem:
        try:
            summary, splits = await asyncio.gather(
                asyncio.to_thread(garmin.get_activity, act.garmin_activity_id),
                asyncio.to_thread(garmin.get_activity_splits, act.garmin_activity_id),
            )
        except GarminAdapterError as exc:
            logger.warning("Export: failed to fetch %s: %s", act.garmin_activity_id, exc)
            return {**base, "error": "fetch_failed"}
    return {**base, "summary": summary, "laps": splits}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


class ExportService:
    async def build_export(
        self,
        session: AsyncSession,
        user_id: int,
        garmin: SyncOrchestrator,
        start: date,
        end: date,
    ) -> dict[str, Any]:
        result = await session.execute(
            select(GarminActivity)
            .where(GarminActivity.user_id == user_id)
            .where(GarminActivity.date >= start)
            .where(GarminActivity.date <= end)
            .order_by(GarminActivity.date)
        )
        activities = result.scalars().all()
        await session.close()

        sem = asyncio.Semaphore(_CONCURRENCY)
        items = await asyncio.gather(
            *[_fetch_activity_export(garmin, a, sem) for a in activities]
        )

        return {
            "exported_at": _now_iso(),
            "date_range": {"start": start.isoformat(), "end": end.isoformat()},
            "activities": list(items),
        }

    async def build_activity_export(
        self,
        session: AsyncSession,
        user_id: int,
        garmin: SyncOrchestrator,
        activity_id: int,
    ) -> dict[str, Any] | None:
        """Export one activity in the range-export layout.

        Returns None when the activity is missing or not owned by ``user_id``
        (checked before any Garmin call).
        """
        act = await session.get(GarminActivity, activity_id)
        if act is None or act.user_id != user_id:
            return None
        await session.close()

        item = await _fetch_activity_export(garmin, act, asyncio.Semaphore(1))
        day = act.date.isoformat()
        return {
            "exported_at": _now_iso(),
            "date_range": {"start": day, "end": day},
            "activities": [item],
        }


export_service = ExportService()
