"""Pydantic models — every request body is validated against one of these."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEVICE_UID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

ClientStatus = Literal["active", "idle", "off_hours"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------- client
class RegisterIn(Strict):
    device_uid: str
    name: str = Field(min_length=1, max_length=120)
    client_version: Optional[str] = Field(default=None, max_length=32)

    @field_validator("device_uid")
    @classmethod
    def _uid(cls, v: str) -> str:
        if not _DEVICE_UID.match(v):
            raise ValueError("device_uid must be 16-64 characters of [A-Za-z0-9_-]")
        return v


class HeartbeatIn(Strict):
    status: ClientStatus
    reason: str = Field(default="", max_length=255)
    day: date
    today_active_seconds: float = Field(ge=0, le=86400)
    today_idle_seconds: float = Field(ge=0, le=86400)
    client_version: Optional[str] = Field(default=None, max_length=32)


class SyncEventIn(Strict):
    id: int = Field(gt=0)
    timestamp: datetime                      # UTC, naive ISO from the client
    from_status: Optional[str] = Field(default=None, max_length=16)
    to_status: ClientStatus
    reason: Optional[str] = Field(default="", max_length=255)


class DailyTotalIn(Strict):
    day: date
    active_seconds: float = Field(ge=0, le=86400)
    idle_seconds: float = Field(ge=0, le=86400)


class SyncUploadIn(Strict):
    events: List[SyncEventIn] = Field(default_factory=list, max_length=500)
    daily_totals: List[DailyTotalIn] = Field(default_factory=list, max_length=400)


class ScreenshotIn(Strict):
    client_shot_id: int = Field(gt=0)
    capture_request_id: Optional[int] = Field(default=None, gt=0)
    reason: str = Field(default="", max_length=255)
    taken_at: datetime                       # UTC
    image_base64: str = Field(min_length=16)


class CaptureResultIn(Strict):
    result: Literal["skipped_private", "failed"]
    detail: str = Field(default="", max_length=255)


# ---------------------------------------------------------------- admin
class LoginIn(Strict):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        if not _EMAIL.match(v):
            raise ValueError("not a valid email address")
        return v.lower()


class ChangePasswordIn(Strict):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class SettingsIn(Strict):
    idle_threshold_seconds: int = Field(ge=60, le=7200)
    work_start: str
    work_end: str
    distraction_keywords: List[str] = Field(max_length=200)
    working_keywords: List[str] = Field(max_length=200)
    privacy_excluded_keywords: List[str] = Field(max_length=200)

    @field_validator("work_start", "work_end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("must be HH:MM (24-hour)")
        return v

    @field_validator("distraction_keywords", "working_keywords", "privacy_excluded_keywords")
    @classmethod
    def _keywords(cls, v: List[str]) -> List[str]:
        cleaned: List[str] = []
        for kw in v:
            kw = kw.strip().lower()
            if len(kw) > 80:
                raise ValueError("keywords must be at most 80 characters")
            if kw and kw not in cleaned:
                cleaned.append(kw)
        return cleaned


class ApproveDeviceIn(Strict):
    employee_id: Optional[int] = Field(default=None, gt=0)   # None => create a new employee
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)


class RenameEmployeeIn(Strict):
    name: str = Field(min_length=1, max_length=120)
