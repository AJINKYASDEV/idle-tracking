"""API used by the admin website (session cookie auth, see security.py)."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import (
    DEVICE_ACTIVE, DEVICE_PENDING, DEVICE_REVOKED, AdminSession, AdminUser, CaptureRequest, DailySummary, Device,
    Employee, Screenshot, StatusHistory,
)
from ..ratelimit import LOGIN_PER_EMAIL, LOGIN_PER_IP, limiter
from ..schemas import ApproveDeviceIn, ChangePasswordIn, LoginIn, RenameEmployeeIn, SettingsIn
from ..security import (
    CSRF_HEADER, authenticate_admin, client_ip, current_admin, end_session, hash_password, start_session, utcnow,
    validate_new_password, verify_password,
)
from ..services import captures, images, retention
from ..services.tracker_config import FIELDS, get_settings_row

def _require_fetch_header(request: Request) -> None:
    """CSRF guard for every state-changing admin call, including login and
    logout (which don't go through current_admin)."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "fetch":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing X-Requested-With header.")


router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(_require_fetch_header)])
Admin = Depends(current_admin)


def _iso(value: Optional[datetime]) -> Optional[str]:
    # Trailing "Z" so the browser parses it as UTC and shows local time.
    return value.isoformat(timespec="seconds") + "Z" if value else None


def _employee_or_404(db: Session, employee_id: int) -> Employee:
    employee = db.get(Employee, employee_id)
    if employee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    return employee


def _display_status(employee: Employee, now: datetime) -> str:
    if not captures.is_online(employee, now):
        return "offline"
    return employee.current_status or "unknown"


def _day_total(column):
    """Per (employee, day): the sum over that employee's devices, or the
    imported legacy figure (device_id NULL) if that is larger — so a day
    present in both the old system and a newly synced laptop is never
    counted twice."""
    devices = func.coalesce(func.sum(case((DailySummary.device_id.isnot(None), column))), 0)
    legacy = func.coalesce(func.max(case((DailySummary.device_id.is_(None), column))), 0)
    return func.greatest(devices, legacy)


def _totals_for(db: Session, keys: List[Tuple[int, date]]) -> Dict[Tuple[int, date], Tuple[float, float]]:
    """(employee_id, day) -> (active, idle), summed across that employee's devices."""
    keys = [k for k in keys if k[1] is not None]
    if not keys:
        return {}
    days = {d for _, d in keys}
    rows = db.execute(
        select(DailySummary.employee_id, DailySummary.day, _day_total(DailySummary.active_seconds),
               _day_total(DailySummary.idle_seconds))
        .where(DailySummary.day.in_(days), DailySummary.employee_id.in_({e for e, _ in keys}))
        .group_by(DailySummary.employee_id, DailySummary.day)
    ).all()
    return {(e, d): (float(a or 0), float(i or 0)) for e, d, a, i in rows}


def _employee_json(e: Employee, now: datetime, totals: Dict[Tuple[int, date], Tuple[float, float]]) -> dict:
    active, idle = totals.get((e.id, e.current_day), (0.0, 0.0))
    return {
        "id": e.id, "name": e.name, "status": _display_status(e, now), "reason": e.current_reason or "",
        "last_seen_at": _iso(e.last_seen_at), "last_ip": e.last_ip or "",
        "current_day": e.current_day.isoformat() if e.current_day else None,
        "day_active_seconds": active, "day_idle_seconds": idle,
    }


# ------------------------------------------------------------------ auth
@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    ip = client_ip(request)
    limiter.check(f"login-ip:{ip}", *LOGIN_PER_IP)
    limiter.check(f"login-email:{body.email}", *LOGIN_PER_EMAIL)
    admin = authenticate_admin(db, body.email, body.password)
    if admin is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect email or password.")
    start_session(db, response, admin, request)
    db.commit()
    return {"email": admin.email}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    end_session(db, request, response)
    db.commit()
    return {"ok": True}


@router.get("/me")
def me(admin: AdminUser = Admin) -> dict:
    return {"email": admin.email}


@router.post("/change-password")
def change_password(body: ChangePasswordIn, request: Request, response: Response, admin: AdminUser = Admin,
                    db: Session = Depends(get_db)) -> dict:
    limiter.check(f"pwchange:{admin.id}", 5, 900)
    if not verify_password(admin.password_hash, body.current_password):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect.")
    validate_new_password(body.new_password)
    admin.password_hash = hash_password(body.new_password)
    admin.password_changed_at = utcnow()
    # Sign out every session (including other browsers), then start a fresh one here.
    db.execute(delete(AdminSession).where(AdminSession.admin_id == admin.id))
    start_session(db, response, admin, request)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ dashboard / employees
@router.get("/employees")
def list_employees(_: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    now = utcnow()
    employees = db.scalars(select(Employee).order_by(Employee.name, Employee.id)).all()
    totals = _totals_for(db, [(e.id, e.current_day) for e in employees])
    pending = db.scalar(select(func.count(Device.id)).where(Device.status == DEVICE_PENDING)) or 0
    return {"employees": [_employee_json(e, now, totals) for e in employees], "pending_devices": pending,
            "server_time": _iso(now)}


@router.get("/employees/{employee_id}")
def employee_detail(employee_id: int, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    now = utcnow()
    e = _employee_or_404(db, employee_id)
    data = _employee_json(e, now, _totals_for(db, [(e.id, e.current_day)]))
    data["devices"] = [_device_json(d) for d in e.devices]
    return data


@router.patch("/employees/{employee_id}")
def rename_employee(employee_id: int, body: RenameEmployeeIn, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    e = _employee_or_404(db, employee_id)
    e.name = body.name
    db.commit()
    return {"ok": True}


@router.get("/employees/{employee_id}/history")
def employee_history(employee_id: int, limit: int = Query(200, ge=1, le=1000), before_id: Optional[int] = None,
                     _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    _employee_or_404(db, employee_id)
    q = select(StatusHistory).where(StatusHistory.employee_id == employee_id)
    if before_id:
        q = q.where(StatusHistory.id < before_id)
    rows = db.scalars(q.order_by(StatusHistory.occurred_at.desc(), StatusHistory.id.desc()).limit(limit)).all()
    return {"history": [
        {"id": r.id, "occurred_at": _iso(r.occurred_at), "from_status": r.from_status, "to_status": r.to_status,
         "reason": r.reason or ""} for r in rows
    ]}


@router.get("/employees/{employee_id}/daily")
def employee_daily(employee_id: int, start: date, end: date, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    _employee_or_404(db, employee_id)
    return {"days": _daily_rows(db, start, end, employee_id)}


@router.get("/employees/{employee_id}/screenshots")
def employee_screenshots(employee_id: int, limit: int = Query(60, ge=1, le=200), _: AdminUser = Admin,
                         db: Session = Depends(get_db)) -> dict:
    _employee_or_404(db, employee_id)
    rows = db.scalars(select(Screenshot).where(Screenshot.employee_id == employee_id)
                      .order_by(Screenshot.taken_at.desc(), Screenshot.id.desc()).limit(limit)).all()
    configured = settings.cloudinary_configured
    return {"screenshots": [
        {"id": s.id, "taken_at": _iso(s.taken_at), "reason": s.reason or "", "width": s.width, "height": s.height,
         "thumb_url": images.signed_url(s.cloudinary_public_id, thumbnail=True) if configured else None,
         "full_url": images.signed_url(s.cloudinary_public_id) if configured else None,
         "download_path": f"/api/admin/screenshots/{s.id}/download"}
        for s in rows
    ], "retention_days": settings.screenshot_retention_days}


@router.get("/screenshots/{screenshot_id}/download")
def download_screenshot(screenshot_id: int, _: AdminUser = Admin, db: Session = Depends(get_db)) -> RedirectResponse:
    shot = db.get(Screenshot, screenshot_id)
    if shot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Screenshot not found.")
    return RedirectResponse(images.signed_url(shot.cloudinary_public_id, download=True), status_code=302)


# ------------------------------------------------------------------ capture requests
def _capture_json(r: CaptureRequest) -> dict:
    return {"id": r.id, "status": r.status, "detail": r.detail or "", "requested_at": _iso(r.requested_at),
            "delivered_at": _iso(r.delivered_at), "completed_at": _iso(r.completed_at), "screenshot_id": r.screenshot_id}


@router.post("/employees/{employee_id}/capture", status_code=status.HTTP_201_CREATED)
def capture_now(employee_id: int, admin: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    employee = _employee_or_404(db, employee_id)
    req = captures.request_capture(db, employee, admin.id)
    db.commit()
    return _capture_json(req)


@router.get("/employees/{employee_id}/captures")
def list_captures(employee_id: int, limit: int = Query(10, ge=1, le=50), _: AdminUser = Admin,
                  db: Session = Depends(get_db)) -> dict:
    _employee_or_404(db, employee_id)
    captures.expire_stale(db, employee_id)
    db.commit()
    rows = db.scalars(select(CaptureRequest).where(CaptureRequest.employee_id == employee_id)
                      .order_by(CaptureRequest.requested_at.desc(), CaptureRequest.id.desc()).limit(limit)).all()
    return {"captures": [_capture_json(r) for r in rows], "timeout_seconds": settings.capture_timeout_seconds}


# ------------------------------------------------------------------ devices
def _device_json(d: Device) -> dict:
    return {"id": d.id, "device_uid": d.device_uid, "short_uid": d.device_uid[:8], "reported_name": d.reported_name,
            "status": d.status, "employee_id": d.employee_id, "employee_name": d.employee.name if d.employee else None,
            "client_version": d.client_version, "created_at": _iso(d.created_at), "approved_at": _iso(d.approved_at),
            "revoked_at": _iso(d.revoked_at), "last_seen_at": _iso(d.last_seen_at), "last_ip": d.last_ip or ""}


def _device_or_404(db: Session, device_id: int) -> Device:
    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found.")
    return device


@router.get("/devices")
def list_devices(_: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    rows = db.scalars(select(Device).order_by(Device.status != DEVICE_PENDING, Device.created_at.desc())).all()
    return {"devices": [_device_json(d) for d in rows]}


@router.post("/devices/{device_id}/approve")
def approve_device(device_id: int, body: ApproveDeviceIn, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    """Link to an existing employee (e.g. someone imported from the old
    system, or a reinstall) or create a new one — two people with the same
    name each get their own employee record."""
    device = _device_or_404(db, device_id)
    if body.employee_id is not None:
        employee = _employee_or_404(db, body.employee_id)
    elif device.employee_id is not None:
        employee = device.employee
    else:
        employee = Employee(name=body.name or device.reported_name, created_at=utcnow())
        db.add(employee)
        db.flush()
    device.employee_id = employee.id
    device.status = DEVICE_ACTIVE
    device.approved_at = utcnow()
    device.revoked_at = None
    db.commit()
    return _device_json(device)


@router.post("/devices/{device_id}/revoke")
def revoke_device(device_id: int, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    device = _device_or_404(db, device_id)
    device.status = DEVICE_REVOKED
    device.revoked_at = utcnow()
    db.commit()
    return _device_json(device)


@router.delete("/devices/{device_id}")
def reject_device(device_id: int, _: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    """Only pending (never-approved) registrations can be deleted; approved
    devices are revoked instead so their history keeps its device link."""
    device = _device_or_404(db, device_id)
    if device.status != DEVICE_PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only pending devices can be deleted; revoke this one instead.")
    db.delete(device)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ reports
def _csv_safe(value) -> str:
    """Prevents spreadsheet formula injection from employee-typed names/reasons."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv_response(filename: str, header: List[str], rows: List[list]) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_csv_safe(v) for v in row])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _daily_rows(db: Session, start: Optional[date], end: Optional[date], employee_id: Optional[int]) -> List[dict]:
    q = (select(DailySummary.employee_id, Employee.name, DailySummary.day, _day_total(DailySummary.active_seconds),
                _day_total(DailySummary.idle_seconds))
         .join(Employee, Employee.id == DailySummary.employee_id)
         .group_by(DailySummary.employee_id, Employee.name, DailySummary.day)
         .order_by(Employee.name, DailySummary.employee_id, DailySummary.day))
    if start:
        q = q.where(DailySummary.day >= start)
    if end:
        q = q.where(DailySummary.day <= end)
    if employee_id:
        q = q.where(DailySummary.employee_id == employee_id)
    return [{"employee_id": e, "name": n, "day": d.isoformat(), "active_seconds": float(a or 0),
             "idle_seconds": float(i or 0)} for e, n, d, a, i in db.execute(q).all()]


@router.get("/reports/summary")
def report_summary(start: Optional[date] = None, end: Optional[date] = None, employee_id: Optional[int] = None,
                   format: str = Query("json", pattern="^(json|csv)$"), _: AdminUser = Admin,
                   db: Session = Depends(get_db)):
    """Totals per employee over [start, end] (inclusive, laptop-local days).
    Daily/weekly/monthly are just ranges; omit both for full history."""
    totals: Dict[int, dict] = {}
    for r in _daily_rows(db, start, end, employee_id):
        t = totals.setdefault(r["employee_id"], {"employee_id": r["employee_id"], "name": r["name"], "days": 0,
                                                 "active_seconds": 0.0, "idle_seconds": 0.0})
        t["days"] += 1
        t["active_seconds"] += r["active_seconds"]
        t["idle_seconds"] += r["idle_seconds"]
    rows = list(totals.values())
    if format == "csv":
        label = f"{start or 'all'}_to_{end or 'all'}"
        return _csv_response(f"summary_{label}.csv",
                             ["employee_id", "name", "days", "active_seconds", "idle_seconds", "active_hms", "idle_hms"],
                             [[r["employee_id"], r["name"], r["days"], round(r["active_seconds"]), round(r["idle_seconds"]),
                               _hms(r["active_seconds"]), _hms(r["idle_seconds"])] for r in rows])
    return {"rows": rows}


@router.get("/reports/daily")
def report_daily(start: Optional[date] = None, end: Optional[date] = None, employee_id: Optional[int] = None,
                 format: str = Query("json", pattern="^(json|csv)$"), _: AdminUser = Admin,
                 db: Session = Depends(get_db)):
    """One row per employee per day — the full-history audit trail when no range is given."""
    rows = _daily_rows(db, start, end, employee_id)
    if format == "csv":
        label = f"{start or 'all'}_to_{end or 'all'}"
        return _csv_response(f"daily_{label}.csv",
                             ["employee_id", "name", "day", "active_seconds", "idle_seconds", "active_hms", "idle_hms"],
                             [[r["employee_id"], r["name"], r["day"], round(r["active_seconds"]), round(r["idle_seconds"]),
                               _hms(r["active_seconds"]), _hms(r["idle_seconds"])] for r in rows])
    return {"rows": rows}


@router.get("/reports/history")
def report_history(employee_id: int, start: Optional[date] = None, end: Optional[date] = None,
                   tz_offset_minutes: int = Query(0, ge=-900, le=900), _: AdminUser = Admin,
                   db: Session = Depends(get_db)) -> Response:
    """Status changes for one employee as CSV. start/end are the admin's local
    dates; tz_offset_minutes is the browser's Date.getTimezoneOffset()."""
    employee = _employee_or_404(db, employee_id)
    offset = timedelta(minutes=tz_offset_minutes)
    q = select(StatusHistory).where(StatusHistory.employee_id == employee_id)
    if start:
        q = q.where(StatusHistory.occurred_at >= datetime.combine(start, datetime.min.time()) + offset)
    if end:
        q = q.where(StatusHistory.occurred_at < datetime.combine(end + timedelta(days=1), datetime.min.time()) + offset)
    rows = db.scalars(q.order_by(StatusHistory.occurred_at, StatusHistory.id)).all()
    return _csv_response(
        f"history_{employee.id}_{start or 'all'}_to_{end or 'all'}.csv",
        ["occurred_at_utc", "occurred_at_local", "from_status", "to_status", "reason"],
        [[r.occurred_at.isoformat(timespec="seconds"), (r.occurred_at - offset).isoformat(timespec="seconds"),
          r.from_status, r.to_status, r.reason or ""] for r in rows],
    )


# ------------------------------------------------------------------ settings / maintenance
@router.get("/settings")
def get_settings(_: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    row = get_settings_row(db)
    db.commit()
    return {**{f: getattr(row, f) for f in FIELDS}, "updated_at": _iso(row.updated_at),
            "retention_days": settings.screenshot_retention_days}


@router.put("/settings")
def put_settings(body: SettingsIn, admin: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    row = get_settings_row(db)
    for f in FIELDS:
        setattr(row, f, getattr(body, f))
    row.updated_at = utcnow()
    row.updated_by = admin.id
    db.commit()
    return {**{f: getattr(row, f) for f in FIELDS}, "updated_at": _iso(row.updated_at)}


@router.post("/maintenance/retention")
def run_retention(_: AdminUser = Admin, db: Session = Depends(get_db)) -> dict:
    if not settings.cloudinary_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Cloudinary is not configured.")
    removed = retention.purge_old_screenshots(db)
    return {"removed": removed, "retention_days": settings.screenshot_retention_days}
