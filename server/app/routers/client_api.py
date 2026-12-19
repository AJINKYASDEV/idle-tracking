"""API used by client_app.py on employee laptops.

Auth: `Authorization: Bearer <device token>` issued by /register. Until an
admin approves the device every other route answers 403 pending_approval,
and the client keeps its data locally until then.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import (
    CAPTURE_CAPTURED, CAPTURE_FAILED, CAPTURE_SKIPPED_PRIVATE, DEVICE_PENDING, ClientSyncState, DailySummary, Device,
    Employee, Screenshot, StatusHistory,
)
from ..ratelimit import (
    HEARTBEAT_PER_DEVICE, PER_IP, REGISTER_PER_IP, SCREENSHOT_PER_DEVICE, SYNC_PER_DEVICE, limiter,
)
from ..schemas import CaptureResultIn, DailyTotalIn, HeartbeatIn, RegisterIn, ScreenshotIn, SyncUploadIn
from ..security import client_ip, current_device, new_token, sha256_hex, to_utc_naive, utcnow
from ..services import captures, images
from ..services.tracker_config import as_client_config, get_settings_row


def _per_ip_limit(request: Request) -> None:
    limiter.check(f"ip:{client_ip(request)}", *PER_IP)


router = APIRouter(prefix="/api/client", tags=["client"], dependencies=[Depends(_per_ip_limit)])


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat(timespec="seconds") if value else None


def upsert_daily_totals(db: Session, employee_id: int, device_id: Optional[int], totals: Iterable[DailyTotalIn]) -> None:
    """GREATEST() merge: totals only ever grow for a given device and day, so
    an out-of-order or repeated upload can never lower a stored figure."""
    rows = [
        {"employee_id": employee_id, "device_id": device_id, "day": t.day, "active_seconds": t.active_seconds,
         "idle_seconds": t.idle_seconds, "updated_at": utcnow()}
        for t in totals
    ]
    if not rows:
        return
    stmt = mysql_insert(DailySummary).values(rows)
    stmt = stmt.on_duplicate_key_update(
        active_seconds=func.greatest(DailySummary.active_seconds, stmt.inserted.active_seconds),
        idle_seconds=func.greatest(DailySummary.idle_seconds, stmt.inserted.idle_seconds),
        updated_at=stmt.inserted.updated_at,
    )
    db.execute(stmt)


def sync_position(db: Session, device: Device) -> dict:
    last_id, last_time = db.execute(
        select(func.max(StatusHistory.client_event_id), func.max(StatusHistory.occurred_at))
        .where(StatusHistory.device_id == device.id)
    ).one()
    state = db.get(ClientSyncState, device.id)
    return {
        "last_event_id": last_id or 0,
        "last_event_time": _iso(last_time),
        "last_totals_day": state.last_totals_day.isoformat() if state and state.last_totals_day else None,
    }


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(body: RegisterIn, request: Request, db: Session = Depends(get_db)) -> dict:
    """First contact from a new install. The returned token only works once
    an admin approves the device on the website."""
    limiter.check(f"register:{client_ip(request)}", *REGISTER_PER_IP)
    if db.scalar(select(Device.id).where(Device.device_uid == body.device_uid)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "device_already_registered")
    token = new_token()
    db.add(Device(
        device_uid=body.device_uid, token_hash=sha256_hex(token), reported_name=body.name,
        status=DEVICE_PENDING, client_version=body.client_version, created_at=utcnow(), last_ip=client_ip(request),
    ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "device_already_registered")
    return {"device_token": token, "status": DEVICE_PENDING}


@router.post("/heartbeat")
def heartbeat(body: HeartbeatIn, request: Request, device: Device = Depends(current_device),
              db: Session = Depends(get_db)) -> dict:
    limiter.check(f"hb:{device.id}", *HEARTBEAT_PER_DEVICE)
    now, ip = utcnow(), client_ip(request)
    device.last_seen_at, device.last_ip = now, ip
    if body.client_version:
        device.client_version = body.client_version

    employee = db.get(Employee, device.employee_id)
    employee.current_status = body.status
    employee.current_reason = body.reason or None
    employee.current_day = body.day
    employee.last_seen_at, employee.last_ip = now, ip

    # Today's totals come from the laptop's own counter (it keeps counting
    # while offline), so no server-side ticking is needed.
    upsert_daily_totals(db, employee.id, device.id, [
        DailyTotalIn(day=body.day, active_seconds=body.today_active_seconds, idle_seconds=body.today_idle_seconds)
    ])
    req = captures.claim_for_heartbeat(db, device)
    config = as_client_config(get_settings_row(db))
    db.commit()
    return {
        "config": config,
        "capture_now": req is not None,
        "capture_request_id": req.id if req else None,
        "server_time": _iso(now),
    }


@router.post("/sync/status")
def sync_status(device: Device = Depends(current_device), db: Session = Depends(get_db)) -> dict:
    """Step 1 of a catch-up sync: how far does the server's data for this device go?"""
    limiter.check(f"sync:{device.id}", *SYNC_PER_DEVICE)
    return sync_position(db, device)


@router.post("/sync/upload")
def sync_upload(body: SyncUploadIn, request: Request, device: Device = Depends(current_device),
                db: Session = Depends(get_db)) -> dict:
    """Step 2: the rows after that point. Idempotent — events already stored
    (same device + client_event_id) are ignored, totals merge with GREATEST()."""
    limiter.check(f"sync:{device.id}", *SYNC_PER_DEVICE)
    ip = client_ip(request)
    if body.events:
        rows = [
            {"employee_id": device.employee_id, "device_id": device.id, "client_event_id": ev.id,
             "from_status": (ev.from_status or "-")[:16], "to_status": ev.to_status, "reason": ev.reason or None,
             "occurred_at": to_utc_naive(ev.timestamp), "ip_address": ip}
            for ev in body.events
        ]
        stmt = mysql_insert(StatusHistory).values(rows)
        db.execute(stmt.on_duplicate_key_update(id=StatusHistory.id))   # no-op on duplicates

    if body.daily_totals:
        upsert_daily_totals(db, device.employee_id, device.id, body.daily_totals)
        latest: date = max(t.day for t in body.daily_totals)
        stmt = mysql_insert(ClientSyncState).values(device_id=device.id, last_totals_day=latest, last_sync_at=utcnow())
        db.execute(stmt.on_duplicate_key_update(
            last_totals_day=func.greatest(func.coalesce(ClientSyncState.last_totals_day, stmt.inserted.last_totals_day),
                                          stmt.inserted.last_totals_day),
            last_sync_at=stmt.inserted.last_sync_at,
        ))
    db.commit()
    return {"ok": True, **sync_position(db, device)}


@router.post("/screenshots")
def upload_screenshot(body: ScreenshotIn, device: Device = Depends(current_device), db: Session = Depends(get_db)) -> dict:
    """Validates the image in memory and stores it in Cloudinary; only the
    metadata goes into MySQL. Re-sending the same client_shot_id is a no-op."""
    limiter.check(f"shot:{device.id}", *SCREENSHOT_PER_DEVICE)
    req = captures.owned_request(db, body.capture_request_id, device) if body.capture_request_id else None

    existing = db.scalar(select(Screenshot).where(Screenshot.device_id == device.id,
                                                  Screenshot.client_shot_id == body.client_shot_id))
    if existing is not None:
        if req is not None:
            captures.finish(req, CAPTURE_CAPTURED, screenshot_id=existing.id)
            db.commit()
        return {"ok": True, "screenshot_id": existing.id, "duplicate": True}

    try:
        data, _fmt, width, height = images.decode_and_validate(body.image_base64)
    except images.ImageRejected as exc:
        if req is not None:
            captures.finish(req, CAPTURE_FAILED, detail=f"Rejected: {exc}")
            db.commit()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"image_rejected: {exc}")

    now = utcnow()
    taken_at = to_utc_naive(body.taken_at)
    if taken_at > now + timedelta(minutes=5):   # don't trust a laptop clock that's far ahead
        taken_at = now
    employee = db.get(Employee, device.employee_id)
    try:
        stored = images.upload_screenshot(data, employee.id, employee.name, taken_at, device.device_uid, body.client_shot_id)
    except images.StorageUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))

    shot = Screenshot(
        employee_id=employee.id, device_id=device.id, client_shot_id=body.client_shot_id,
        capture_request_id=req.id if req else None, reason=body.reason or None, taken_at=taken_at,
        cloudinary_public_id=stored["public_id"], cloudinary_url=stored["url"],
        width=stored.get("width") or width, height=stored.get("height") or height, bytes=stored.get("bytes") or len(data),
        created_at=now,
    )
    db.add(shot)
    try:
        db.flush()
    except IntegrityError:   # a concurrent retry of the same shot won the race
        db.rollback()
        existing = db.scalar(select(Screenshot).where(Screenshot.device_id == device.id,
                                                      Screenshot.client_shot_id == body.client_shot_id))
        return {"ok": True, "screenshot_id": existing.id if existing else None, "duplicate": True}
    if req is not None:
        captures.finish(req, CAPTURE_CAPTURED, screenshot_id=shot.id)
    db.commit()
    return {"ok": True, "screenshot_id": shot.id}


@router.post("/captures/{request_id}/result")
def capture_result(request_id: int, body: CaptureResultIn, device: Device = Depends(current_device),
                   db: Session = Depends(get_db)) -> dict:
    """The client couldn't (or mustn't) capture: a privacy-excluded window
    was focused, or the capture itself failed."""
    req = captures.owned_request(db, request_id, device)
    new_status = CAPTURE_SKIPPED_PRIVATE if body.result == "skipped_private" else CAPTURE_FAILED
    detail = body.detail or ("A private window was focused." if new_status == CAPTURE_SKIPPED_PRIVATE else "")
    captures.finish(req, new_status, detail=detail)
    db.commit()
    return {"ok": True, "status": req.status}
