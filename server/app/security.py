"""Authentication for both audiences.

Admins: argon2id password hashes; a random session token in an HttpOnly,
SameSite=Strict cookie, stored server-side only as a SHA-256 hash (so
logout, password change and expiry really end a session). State-changing
admin requests must also carry the X-Requested-With header, which a
cross-site form or image can't send — a second CSRF guard besides SameSite.

Devices: each laptop gets its own random bearer token at registration,
stored only as a SHA-256 hash. The admin approves or revokes per device.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .models import DEVICE_ACTIVE, DEVICE_PENDING, AdminSession, AdminUser, Device

SESSION_COOKIE = "ot_session"
CSRF_HEADER = "x-requested-with"
MIN_PASSWORD_LENGTH = 10

_hasher = PasswordHasher()


def utcnow() -> datetime:
    # Whole seconds: MySQL DATETIME rounds fractions to the nearest second,
    # which could otherwise store a time up to 0.5 s in the future.
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def to_utc_naive(value: datetime) -> datetime:
    """Naive values are taken as UTC already; aware ones are converted."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


# A real hash to verify against when the email doesn't exist, so a login
# attempt takes the same time whether or not the account exists.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def authenticate_admin(db: Session, email: str, password: str) -> Optional[AdminUser]:
    admin = db.scalar(select(AdminUser).where(AdminUser.email == email.strip().lower()))
    if admin is None:
        verify_password(_DUMMY_HASH, password)
        return None
    if not verify_password(admin.password_hash, password):
        return None
    if _hasher.check_needs_rehash(admin.password_hash):
        admin.password_hash = hash_password(password)
    return admin


def validate_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > 256:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Password is too long.")


def start_session(db: Session, response: Response, admin: AdminUser, request: Request) -> None:
    token = new_token()
    now = utcnow()
    db.add(AdminSession(
        token_hash=sha256_hex(token), admin_id=admin.id, created_at=now,
        expires_at=now + timedelta(hours=settings.session_hours),
        ip_address=client_ip(request), user_agent=(request.headers.get("user-agent") or "")[:255],
    ))
    db.execute(delete(AdminSession).where(AdminSession.expires_at < now))  # opportunistic cleanup
    admin.last_login_at = now
    response.set_cookie(
        SESSION_COOKIE, token, max_age=settings.session_hours * 3600, httponly=True,
        secure=settings.cookie_secure, samesite="strict", path="/",
    )


def end_session(db: Session, request: Request, response: Response) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        db.execute(delete(AdminSession).where(AdminSession.token_hash == sha256_hex(token)))
    response.delete_cookie(SESSION_COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict")


def current_admin(request: Request, db: Session = Depends(get_db)) -> AdminUser:
    """Dependency for every admin API route."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not logged in.")
    session = db.scalar(select(AdminSession).where(AdminSession.token_hash == sha256_hex(token)))
    if session is None or session.expires_at < utcnow():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired.")
    return session.admin


def client_ip(request: Request) -> str:
    # Uvicorn runs with --proxy-headers on Render, so request.client is the
    # real caller rather than Render's load balancer.
    return request.client.host if request.client else ""


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing_token")
    return auth[7:].strip()


def current_device(request: Request, db: Session = Depends(get_db)) -> Device:
    """Dependency for client API routes that need an approved device."""
    device = db.scalar(select(Device).where(Device.token_hash == sha256_hex(_bearer_token(request))))
    if device is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown_device")
    if device.status == DEVICE_PENDING:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "pending_approval")
    if device.status != DEVICE_ACTIVE or device.employee_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "revoked")
    return device
