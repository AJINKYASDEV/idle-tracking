"""On-demand screenshot requests.

    admin clicks  -> pending   (or 'offline' straight away if the employee isn't reporting)
    heartbeat     -> delivered (reply carries capture_now + request id)
    client result -> captured | failed | skipped_private
    timeout       -> pending becomes expired; delivered becomes failed

One open (pending/delivered) request per employee at a time, plus a
cooldown between requests, so the button can't be used to spam a laptop.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    CAPTURE_CAPTURED, CAPTURE_DELIVERED, CAPTURE_EXPIRED, CAPTURE_FAILED, CAPTURE_OFFLINE, CAPTURE_OPEN_STATES,
    CAPTURE_PENDING, CaptureRequest, Device, Employee,
)
from ..security import utcnow


def is_online(employee: Employee, now: Optional[datetime] = None) -> bool:
    now = now or utcnow()
    return employee.last_seen_at is not None and (now - employee.last_seen_at).total_seconds() <= settings.offline_after_seconds


def expire_stale(db: Session, employee_id: Optional[int] = None) -> None:
    now = utcnow()
    cutoff = now - timedelta(seconds=settings.capture_timeout_seconds)
    scope = [CaptureRequest.employee_id == employee_id] if employee_id is not None else []
    db.execute(
        update(CaptureRequest)
        .where(CaptureRequest.status == CAPTURE_PENDING, CaptureRequest.requested_at < cutoff, *scope)
        .values(status=CAPTURE_EXPIRED, completed_at=now, detail="No heartbeat from the employee in time.")
    )
    db.execute(
        update(CaptureRequest)
        .where(CaptureRequest.status == CAPTURE_DELIVERED, CaptureRequest.delivered_at < cutoff, *scope)
        .values(status=CAPTURE_FAILED, completed_at=now, detail="The screenshot did not arrive in time.")
    )


def request_capture(db: Session, employee: Employee, admin_id: int) -> CaptureRequest:
    now = utcnow()
    expire_stale(db, employee.id)
    open_request = db.scalar(
        select(CaptureRequest).where(CaptureRequest.employee_id == employee.id, CaptureRequest.status.in_(CAPTURE_OPEN_STATES))
    )
    if open_request is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A capture request for this employee is already in progress.")
    if employee.last_capture_requested_at is not None:
        wait = settings.capture_cooldown_seconds - (now - employee.last_capture_requested_at).total_seconds()
        if wait > 0:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Please wait {int(wait) + 1} s before requesting again.")

    employee.last_capture_requested_at = now
    online = is_online(employee, now)
    req = CaptureRequest(
        employee_id=employee.id, requested_by=admin_id, requested_at=now,
        status=CAPTURE_PENDING if online else CAPTURE_OFFLINE,
        completed_at=None if online else now,
        detail=None if online else "Employee is offline.",
    )
    db.add(req)
    db.flush()
    return req


def claim_for_heartbeat(db: Session, device: Device) -> Optional[CaptureRequest]:
    """Hands the oldest pending request for this device's employee to this heartbeat."""
    expire_stale(db, device.employee_id)
    req = db.scalar(
        select(CaptureRequest)
        .where(CaptureRequest.employee_id == device.employee_id, CaptureRequest.status == CAPTURE_PENDING)
        .order_by(CaptureRequest.id)
        .with_for_update()
    )
    if req is None:
        return None
    req.status = CAPTURE_DELIVERED
    req.device_id = device.id
    req.delivered_at = utcnow()
    return req


def owned_request(db: Session, request_id: int, device: Device) -> CaptureRequest:
    req = db.get(CaptureRequest, request_id)
    if req is None or req.employee_id != device.employee_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown_capture_request")
    return req


def finish(req: CaptureRequest, new_status: str, detail: str = "", screenshot_id: Optional[int] = None) -> None:
    """A late upload still upgrades an expired/failed request to captured —
    the image is real, so the admin should see it attached."""
    if req.status == CAPTURE_CAPTURED:
        return
    if req.status not in CAPTURE_OPEN_STATES and new_status != CAPTURE_CAPTURED:
        return
    req.status = new_status
    req.detail = detail or None
    req.completed_at = utcnow()
    if screenshot_id is not None:
        req.screenshot_id = screenshot_id
