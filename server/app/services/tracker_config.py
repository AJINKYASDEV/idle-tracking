"""Tracking configuration (single DB row) that every heartbeat reply carries."""

from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import TrackerSettings
from ..security import utcnow

DEFAULTS = {
    "idle_threshold_seconds": 300,
    "work_start": "10:00",
    "work_end": "18:00",
    "distraction_keywords": [
        "youtube", "facebook", "instagram", "twitter", "x.com", "tiktok",
        "reddit", "netflix", "twitch", "snapchat", "pinterest",
    ],
    "working_keywords": [
        "visual studio code", "pycharm", "github", "gitlab", "excel", "word",
        "google docs", "google sheets", "slack", "jira", "outlook", "terminal",
        "figma", "notion",
    ],
    "privacy_excluded_keywords": ["whatsapp"],
}
FIELDS = tuple(DEFAULTS)


def get_settings_row(db: Session) -> TrackerSettings:
    row = db.get(TrackerSettings, 1)
    if row is None:
        row = TrackerSettings(id=1, updated_at=utcnow(), **DEFAULTS)
        db.add(row)
        db.flush()
    return row


def as_client_config(row: TrackerSettings) -> dict:
    return {f: getattr(row, f) for f in FIELDS}
