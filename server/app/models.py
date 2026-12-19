"""MySQL schema as SQLAlchemy models. The Alembic migrations in
server/migrations/versions are the source of truth for the live schema;
keep the two in step.

Conventions:
  * every *_at column is a naive DATETIME in UTC (the connection forces
    time_zone='+00:00'); the browser converts to local time for display.
  * `day` columns are the employee laptop's *local* calendar date — that's
    the day the client counts its active/idle time against.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import (
    JSON, BigInteger, Date, DateTime, Float, ForeignKey, Index, Integer, SmallInteger, String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Status values
STATUS_ACTIVE, STATUS_IDLE, STATUS_OFF_HOURS = "active", "idle", "off_hours"
CLIENT_STATUSES = (STATUS_ACTIVE, STATUS_IDLE, STATUS_OFF_HOURS)

DEVICE_PENDING, DEVICE_ACTIVE, DEVICE_REVOKED = "pending", "active", "revoked"

CAPTURE_PENDING = "pending"            # created, waiting for the employee's next heartbeat
CAPTURE_DELIVERED = "delivered"        # sent to the client in a heartbeat reply
CAPTURE_CAPTURED = "captured"          # image uploaded and stored
CAPTURE_FAILED = "failed"              # client reported an error, or upload never arrived in time
CAPTURE_SKIPPED_PRIVATE = "skipped_private"  # a privacy-excluded window was focused
CAPTURE_OFFLINE = "offline"            # employee was offline when the admin clicked
CAPTURE_EXPIRED = "expired"            # no heartbeat picked it up before the timeout
CAPTURE_OPEN_STATES = (CAPTURE_PENDING, CAPTURE_DELIVERED)


class Base(DeclarativeBase):
    pass


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    password_changed_at: Mapped[datetime] = mapped_column(DateTime)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    admin: Mapped[AdminUser] = relationship()


class TrackerSettings(Base):
    """Single row (id = 1) — replaces tracker_settings.json."""
    __tablename__ = "tracker_settings"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    idle_threshold_seconds: Mapped[int] = mapped_column(Integer)
    work_start: Mapped[str] = mapped_column(String(5))   # "HH:MM", employee-local
    work_end: Mapped[str] = mapped_column(String(5))
    distraction_keywords: Mapped[list] = mapped_column(JSON)
    working_keywords: Mapped[list] = mapped_column(JSON)
    privacy_excluded_keywords: Mapped[list] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), index=True)   # not unique: identity is the device
    created_at: Mapped[datetime] = mapped_column(DateTime)
    current_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    current_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    current_day: Mapped[Optional[date]] = mapped_column(Date, nullable=True)   # laptop-local day of last heartbeat
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_capture_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    devices: Mapped[List["Device"]] = relationship(back_populates="employee")


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_uid: Mapped[str] = mapped_column(String(64), unique=True)      # client-generated install id
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)      # sha256 of the bearer token
    reported_name: Mapped[str] = mapped_column(String(120))               # name typed on the laptop
    status: Mapped[str] = mapped_column(String(16), index=True)           # pending / active / revoked
    employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    client_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    employee: Mapped[Optional[Employee]] = relationship(back_populates="devices")


class StatusHistory(Base):
    __tablename__ = "status_history"
    __table_args__ = (
        UniqueConstraint("device_id", "client_event_id", name="uq_history_device_event"),
        Index("ix_history_employee_time", "employee_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    device_id: Mapped[Optional[int]] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), nullable=True)
    client_event_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)  # NULL for imported legacy rows
    from_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class DailySummary(Base):
    """One row per employee per device per laptop-local day. Reports SUM
    across devices; device_id is NULL for imported legacy rows."""
    __tablename__ = "daily_summary"
    __table_args__ = (
        UniqueConstraint("employee_id", "device_id", "day", name="uq_daily_employee_device_day"),
        Index("ix_daily_day", "day"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    device_id: Mapped[Optional[int]] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), nullable=True)
    day: Mapped[date] = mapped_column(Date)
    active_seconds: Mapped[float] = mapped_column(Float, default=0)
    idle_seconds: Mapped[float] = mapped_column(Float, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class CaptureRequest(Base):
    __tablename__ = "capture_requests"
    __table_args__ = (Index("ix_capture_employee_status", "employee_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    device_id: Mapped[Optional[int]] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), nullable=True)
    requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    detail: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    screenshot_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("screenshots.id", ondelete="SET NULL", use_alter=True, name="fk_capture_screenshot"), nullable=True,
    )


class Screenshot(Base):
    """Metadata only — the image itself lives in Cloudinary."""
    __tablename__ = "screenshots"
    __table_args__ = (
        UniqueConstraint("device_id", "client_shot_id", name="uq_screenshot_device_shot"),
        Index("ix_screenshot_employee_time", "employee_id", "taken_at"),
        Index("ix_screenshot_taken", "taken_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    device_id: Mapped[Optional[int]] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), nullable=True)
    client_shot_id: Mapped[int] = mapped_column(BigInteger)
    capture_request_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime)
    cloudinary_public_id: Mapped[str] = mapped_column(String(255))
    cloudinary_url: Mapped[str] = mapped_column(String(512))
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    bytes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class ClientSyncState(Base):
    __tablename__ = "client_sync_state"

    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    last_totals_day: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
