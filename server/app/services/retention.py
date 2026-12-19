"""Deletes screenshots older than SCREENSHOT_RETENTION_DAYS — from
Cloudinary first, then the DB rows Cloudinary confirmed gone, so a failed
Cloudinary call never leaves an image without its metadata."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import session_scope
from ..models import Screenshot
from ..security import utcnow
from . import images

log = logging.getLogger("office_tracker.retention")

RETENTION_INTERVAL_SECONDS = 6 * 3600
BATCH = 500


def purge_old_screenshots(db: Session, days: int = 0) -> int:
    days = days or settings.screenshot_retention_days
    cutoff = utcnow() - timedelta(days=days)
    total = 0
    while True:
        rows = db.execute(
            select(Screenshot.id, Screenshot.cloudinary_public_id).where(Screenshot.taken_at < cutoff).limit(BATCH)
        ).all()
        if not rows:
            break
        gone = set(images.delete_images(pid for _, pid in rows))
        ids = [sid for sid, pid in rows if pid in gone]
        if ids:
            db.execute(delete(Screenshot).where(Screenshot.id.in_(ids)))
            db.commit()
            total += len(ids)
        if len(ids) < len(rows):
            log.warning("Cloudinary did not confirm %d deletions; will retry next run.", len(rows) - len(ids))
            break
    return total


async def retention_loop() -> None:
    while True:
        try:
            if settings.cloudinary_configured:
                with session_scope() as db:
                    removed = await asyncio.to_thread(purge_old_screenshots, db)
                if removed:
                    log.info("Retention removed %d screenshot(s).", removed)
        except Exception:  # noqa: BLE001 — the loop must survive transient DB/Cloudinary errors
            log.exception("Retention run failed")
        await asyncio.sleep(RETENTION_INTERVAL_SECONDS)
