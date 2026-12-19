#!/usr/bin/env python3
"""
Office Tracker — Admin (all-in-one)
======================================

This is admin_app.py and admin_receiver.py merged into a single process,
so it builds into a single .exe. The relay connection and SQLite storage
(previously admin_receiver.py) now run on a background thread; the
Tkinter dashboard runs on the main thread exactly as before, reading and
writing the same local files:

    ~/.office_tracker_admin/tracker.db
    ~/.office_tracker_admin/tracker_settings.json

First launch asks for two things via small dialogs, once, ever, on this
machine:
  - the relay URL (e.g. wss://idle-tracking.onrender.com/ws/admin)
  - the admin token (must match OFFICE_TRACKER_ADMIN_TOKEN on Render)
These are saved to ~/.office_tracker_admin/receiver_config.json. Delete
that file if you ever need to change them (a wrong relay URL saved by
mistake, or rotating the token) — it'll ask again next launch.

Separately, logging into the dashboard itself (admin@cubeage.com /
Cubeage@777 by default) is a LOCAL-ONLY gate unrelated to the relay —
change it via "Change Password" once you're in.

Run with:
    python admin_app.py
"""

from __future__ import annotations

import asyncio
import json
import hashlib
import os
import re
import shutil
import sqlite3
import threading
import tkinter as tk
from datetime import date, datetime, timedelta, timezone
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Dict, List, Optional

import aiohttp

APP_DIR = os.path.join(os.path.expanduser("~"), ".office_tracker_admin")
ADMIN_LOGIN_FILE = os.path.join(APP_DIR, "admin_config.json")     # local GUI login gate
RECEIVER_CONFIG_FILE = os.path.join(APP_DIR, "receiver_config.json")  # relay URL + admin token
DATABASE_FILE = os.path.join(APP_DIR, "tracker.db")
CONFIG_FILE = os.path.join(APP_DIR, "tracker_settings.json")

STALE_AFTER_SECONDS = 20
TICK_INTERVAL_SECONDS = 1
RECONNECT_MIN_DELAY = 2
RECONNECT_MAX_DELAY = 30
CONFIG_POLL_SECONDS = 5

DEFAULT_ADMIN_EMAIL = "admin@cubeage.com"
DEFAULT_ADMIN_PASSWORD = "Cubeage@777"
DEFAULT_CONFIG = {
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
    "capture_screenshot_on_distraction": True,
}

os.makedirs(APP_DIR, exist_ok=True)
os.makedirs(os.path.join(APP_DIR, "screenshots"), exist_ok=True)

DB_LOCK = threading.Lock()

# Set by the background relay thread, read by the Tkinter refresh loop —
# a plain bool assignment is atomic enough under the GIL for this.
RELAY_STATUS = {"connected": False, "last_error": ""}


# ---------------------------------------------------------------------- #
# Local dashboard login (unrelated to the relay's own auth)
# ---------------------------------------------------------------------- #
def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def load_admin_credentials() -> Dict[str, str]:
    if not os.path.exists(ADMIN_LOGIN_FILE):
        creds = {"email": DEFAULT_ADMIN_EMAIL, "password_hash": hash_password(DEFAULT_ADMIN_PASSWORD)}
        with open(ADMIN_LOGIN_FILE, "w", encoding="utf-8") as fh:
            json.dump(creds, fh, indent=2)
        return creds
    try:
        with open(ADMIN_LOGIN_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        creds = {"email": DEFAULT_ADMIN_EMAIL, "password_hash": hash_password(DEFAULT_ADMIN_PASSWORD)}
        save_admin_credentials(creds)
        return creds


def save_admin_credentials(creds: Dict[str, str]) -> None:
    with open(ADMIN_LOGIN_FILE, "w", encoding="utf-8") as fh:
        json.dump(creds, fh, indent=2)


# ---------------------------------------------------------------------- #
# Small stateless helpers
# ---------------------------------------------------------------------- #
def utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now() -> str:
    return utc_now_naive().isoformat(timespec="seconds")


def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip())
    return safe or "unknown"


def parse_hhmm(text: str, fallback: str) -> str:
    try:
        hh, mm = text.strip().split(":")
        hh_i, mm_i = int(hh), int(mm)
        if 0 <= hh_i <= 23 and 0 <= mm_i <= 59:
            return f"{hh_i:02d}:{mm_i:02d}"
    except (ValueError, AttributeError):
        pass
    return fallback


def format_hms(total_seconds: float) -> str:
    total_seconds = max(0, int(total_seconds))
    h, rem = divmod(total_seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# ---------------------------------------------------------------------- #
# Config file (shared between the relay thread and the GUI settings panel)
# ---------------------------------------------------------------------- #
def load_config() -> dict:
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        save_config(DEFAULT_CONFIG)
        return dict(DEFAULT_CONFIG)


def save_config(config: dict) -> None:
    tmp_path = CONFIG_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
    os.replace(tmp_path, CONFIG_FILE)


def config_file_mtime() -> float:
    try:
        return os.path.getmtime(CONFIG_FILE)
    except OSError:
        return 0.0


# ---------------------------------------------------------------------- #
# SQLite — the one real, permanent store, shared by the relay thread
# (writes) and the GUI (reads, plus capture-request writes)
# ---------------------------------------------------------------------- #
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def initialize_database() -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS employees (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    ip_address TEXT,
                    current_status TEXT,
                    current_reason TEXT,
                    last_seen TEXT,
                    today_active_seconds REAL DEFAULT 0,
                    today_idle_seconds REAL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS status_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_name TEXT NOT NULL,
                    ip_address TEXT,
                    from_status TEXT,
                    to_status TEXT,
                    reason TEXT,
                    timestamp TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS screenshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_name TEXT NOT NULL,
                    reason TEXT,
                    timestamp TEXT NOT NULL,
                    file_path TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_name TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    fulfilled INTEGER DEFAULT 0
                )
                """
            )
            # New: one row per employee per completed calendar day, saved
            # by tick_accounting() at the moment it detects a day rollover
            # (i.e. right before today_active_seconds/today_idle_seconds
            # get reset to 0) — this is what makes daily/weekly/monthly
            # reports possible; without it, history would be lost the
            # instant a new day starts.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_summary (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_name TEXT NOT NULL,
                    day TEXT NOT NULL,
                    active_seconds REAL DEFAULT 0,
                    idle_seconds REAL DEFAULT 0,
                    UNIQUE(employee_name, day)
                )
                """
            )
            # How far each client device's daily totals have been synced.
            # Status events and screenshots don't need this — their sync
            # position is read straight from the rows actually stored.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS client_sync_state (
                    device_id TEXT PRIMARY KEY,
                    employee_name TEXT,
                    last_totals_day TEXT,
                    last_sync_at TEXT
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
    _migrate_add_stats_day_column()
    _migrate_add_sync_columns()


def _migrate_add_stats_day_column() -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("ALTER TABLE employees ADD COLUMN stats_day TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
        finally:
            conn.close()


def _migrate_add_sync_columns() -> None:
    """Rows synced from a client's local store carry that device's id and
    the row's id on the client, so re-sent rows are ignored instead of
    duplicated. Legacy rows keep NULLs (which a UNIQUE index allows)."""
    with DB_LOCK:
        conn = get_db()
        try:
            for table, column, col_type in (
                ("status_history", "device_id", "TEXT"),
                ("status_history", "client_event_id", "INTEGER"),
                ("screenshots", "device_id", "TEXT"),
                ("screenshots", "client_shot_id", "INTEGER"),
            ):
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
                except sqlite3.OperationalError:
                    pass  # column already exists
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_history_device_event "
                "ON status_history(device_id, client_event_id)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_screenshots_device_shot "
                "ON screenshots(device_id, client_shot_id)"
            )
            conn.commit()
        finally:
            conn.close()


def save_heartbeat(name: str, ip_address: str, status: str, reason: str, record_history: bool = True) -> None:
    """record_history=False for clients that sync their own status history
    (they send device_id) — their transitions arrive via sync_upload with
    the client's own timestamps, so recording them here would duplicate."""
    timestamp = utc_now()
    with DB_LOCK:
        conn = get_db()
        try:
            existing = conn.execute(
                "SELECT current_status, current_reason FROM employees WHERE name = ?", (name,)
            ).fetchone()

            if existing is None:
                conn.execute(
                    """INSERT INTO employees
                       (name, ip_address, current_status, current_reason, last_seen, created_at, stats_day)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (name, ip_address, status, reason, timestamp, timestamp, date.today().isoformat()),
                )
                if record_history:
                    conn.execute(
                        """INSERT INTO status_history
                           (employee_name, ip_address, from_status, to_status, reason, timestamp)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (name, ip_address, "-", status, reason, timestamp),
                    )
            else:
                old_status, old_reason = existing["current_status"], existing["current_reason"]
                if record_history and (old_status != status or old_reason != reason):
                    conn.execute(
                        """INSERT INTO status_history
                           (employee_name, ip_address, from_status, to_status, reason, timestamp)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (name, ip_address, old_status, status, reason, timestamp),
                    )
                conn.execute(
                    """UPDATE employees SET ip_address = ?, current_status = ?,
                       current_reason = ?, last_seen = ? WHERE name = ?""",
                    (ip_address, status, reason, timestamp, name),
                )
            conn.commit()
        finally:
            conn.close()


def save_screenshot(
    name: str, reason: str, timestamp: str, image_base64: str,
    device_id: Optional[str] = None, client_shot_id: Optional[int] = None,
) -> str:
    import base64
    try:
        image_bytes = base64.b64decode(image_base64, validate=True)
    except (ValueError, TypeError):
        raise ValueError("Invalid screenshot data")

    if device_id and client_shot_id is not None:
        with DB_LOCK:
            conn = get_db()
            try:
                existing = conn.execute(
                    "SELECT file_path FROM screenshots WHERE device_id = ? AND client_shot_id = ?",
                    (device_id, client_shot_id),
                ).fetchone()
            finally:
                conn.close()
        if existing is not None:
            return existing["file_path"]  # re-sent after an interrupted sync — already stored

    safe_name = sanitize_filename(name)
    employee_folder = os.path.join(APP_DIR, "screenshots", safe_name)
    os.makedirs(employee_folder, exist_ok=True)
    safe_timestamp = re.sub(r"[^0-9A-Za-z_-]", "_", timestamp)
    suffix = f"_{client_shot_id}" if client_shot_id is not None else ""
    file_path = os.path.join(employee_folder, f"{safe_timestamp}{suffix}.png")

    with open(file_path, "wb") as fh:
        fh.write(image_bytes)

    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO screenshots
                   (employee_name, reason, timestamp, file_path, device_id, client_shot_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (name, reason, timestamp, file_path, device_id, client_shot_id),
            )
            conn.commit()
        finally:
            conn.close()
    return file_path


def get_sync_position(device_id: str) -> dict:
    """How far the admin's stored data for one client device goes. The
    client sends only what comes after this."""
    with DB_LOCK:
        conn = get_db()
        try:
            events = conn.execute(
                "SELECT MAX(client_event_id) AS last_id, MAX(timestamp) AS last_ts "
                "FROM status_history WHERE device_id = ?", (device_id,),
            ).fetchone()
            shots = conn.execute(
                "SELECT MAX(client_shot_id) AS last_id FROM screenshots WHERE device_id = ?", (device_id,),
            ).fetchone()
            state = conn.execute(
                "SELECT last_totals_day FROM client_sync_state WHERE device_id = ?", (device_id,),
            ).fetchone()
        finally:
            conn.close()
    return {
        "last_event_id": events["last_id"] or 0,
        "last_event_time": events["last_ts"],
        "last_screenshot_id": shots["last_id"] or 0,
        "last_totals_day": state["last_totals_day"] if state else None,
    }


def apply_client_today_totals(name: str, day: str, active_seconds: float, idle_seconds: float) -> None:
    """The client counts its own time locally (including while this admin
    was offline), so its numbers for today replace the live estimate the
    accounting ticker builds up between heartbeats."""
    if day != date.today().isoformat():
        return
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                "UPDATE employees SET today_active_seconds = ?, today_idle_seconds = ? "
                "WHERE name = ? AND stats_day = ?",
                (active_seconds, idle_seconds, name, day),
            )
            conn.commit()
        finally:
            conn.close()


def save_synced_data(name: str, device_id: str, ip_address: str, events: list, daily_totals: list) -> dict:
    """Stores rows a client sent from its local store. Idempotent: events
    already stored are ignored, and past days' totals keep the larger of
    the admin's and the client's figure."""
    today = date.today().isoformat()
    with DB_LOCK:
        conn = get_db()
        try:
            for ev in events:
                conn.execute(
                    """INSERT OR IGNORE INTO status_history
                       (employee_name, ip_address, from_status, to_status, reason, timestamp,
                        device_id, client_event_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        name, ip_address, str(ev.get("from_status") or "-"), str(ev.get("to_status") or ""),
                        str(ev.get("reason") or ""), str(ev.get("timestamp") or utc_now()),
                        device_id, int(ev["id"]),
                    ),
                )

            latest_day = None
            for totals in daily_totals:
                day = date.fromisoformat(str(totals.get("day"))).isoformat()
                active = float(totals.get("active_seconds") or 0)
                idle = float(totals.get("idle_seconds") or 0)
                if day == today:
                    # Today lives in the employees row until the day rolls over.
                    conn.execute(
                        "UPDATE employees SET today_active_seconds = ?, today_idle_seconds = ? "
                        "WHERE name = ? AND stats_day = ?",
                        (active, idle, name, day),
                    )
                else:
                    conn.execute(
                        """INSERT INTO daily_summary (employee_name, day, active_seconds, idle_seconds)
                           VALUES (?, ?, ?, ?)
                           ON CONFLICT(employee_name, day) DO UPDATE SET
                               active_seconds = MAX(active_seconds, excluded.active_seconds),
                               idle_seconds = MAX(idle_seconds, excluded.idle_seconds)""",
                        (name, day, active, idle),
                    )
                latest_day = max(latest_day or day, day)

            if latest_day is not None:
                conn.execute(
                    """INSERT INTO client_sync_state (device_id, employee_name, last_totals_day, last_sync_at)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(device_id) DO UPDATE SET
                           employee_name = excluded.employee_name,
                           last_totals_day = MAX(COALESCE(last_totals_day, ''), excluded.last_totals_day),
                           last_sync_at = excluded.last_sync_at""",
                    (device_id, name, latest_day, utc_now()),
                )
            conn.commit()
        finally:
            conn.close()
    return get_sync_position(device_id)


def check_and_consume_capture_request(name: str) -> bool:
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT id FROM capture_requests WHERE employee_name = ? AND fulfilled = 0 ORDER BY id LIMIT 1",
                (name,),
            ).fetchone()
            if row is None:
                return False
            conn.execute("UPDATE capture_requests SET fulfilled = 1 WHERE id = ?", (row["id"],))
            conn.commit()
            return True
        finally:
            conn.close()


def request_capture(name: str) -> None:
    """Called from the GUI when the admin clicks 'Capture Screenshot Now'."""
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO capture_requests (employee_name, requested_at, fulfilled) VALUES (?, ?, 0)",
                (name, utc_now()),
            )
            conn.commit()
        finally:
            conn.close()


def tick_accounting() -> None:
    """Runs once a second on the relay thread. Accumulates
    today_active_seconds/today_idle_seconds, and — new in this version —
    archives the completed day's totals into daily_summary the moment a
    day rollover is detected, before resetting the live counters to 0."""
    today = date.today().isoformat()
    now = utc_now_naive()
    with DB_LOCK:
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT id, name, current_status, last_seen, stats_day, "
                "today_active_seconds, today_idle_seconds FROM employees"
            ).fetchall()
            for row in rows:
                if row["stats_day"] and row["stats_day"] != today:
                    conn.execute(
                        """INSERT INTO daily_summary (employee_name, day, active_seconds, idle_seconds)
                           VALUES (?, ?, ?, ?)
                           ON CONFLICT(employee_name, day) DO UPDATE SET
                               active_seconds = MAX(active_seconds, excluded.active_seconds),
                               idle_seconds = MAX(idle_seconds, excluded.idle_seconds)""",
                        (row["name"], row["stats_day"], row["today_active_seconds"] or 0, row["today_idle_seconds"] or 0),
                    )
                    conn.execute(
                        "UPDATE employees SET today_active_seconds = 0, today_idle_seconds = 0, stats_day = ? WHERE id = ?",
                        (today, row["id"]),
                    )
                elif not row["stats_day"]:
                    conn.execute("UPDATE employees SET stats_day = ? WHERE id = ?", (today, row["id"]))

                try:
                    last_seen = datetime.fromisoformat(row["last_seen"])
                except (TypeError, ValueError):
                    continue
                if (now - last_seen).total_seconds() > STALE_AFTER_SECONDS:
                    continue
                if row["current_status"] == "active":
                    conn.execute(
                        "UPDATE employees SET today_active_seconds = today_active_seconds + ? WHERE id = ?",
                        (TICK_INTERVAL_SECONDS, row["id"]),
                    )
                elif row["current_status"] in ("idle", "distraction"):
                    conn.execute(
                        "UPDATE employees SET today_idle_seconds = today_idle_seconds + ? WHERE id = ?",
                        (TICK_INTERVAL_SECONDS, row["id"]),
                    )
            conn.commit()
        finally:
            conn.close()


async def accounting_ticker() -> None:
    while True:
        await asyncio.sleep(TICK_INTERVAL_SECONDS)
        tick_accounting()


# ---------------------------------------------------------------------- #
# Read helpers for the GUI
# ---------------------------------------------------------------------- #
def fetch_employees_snapshot() -> List[dict]:
    now = utc_now_naive()
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute("SELECT * FROM employees ORDER BY name COLLATE NOCASE").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    result = []
    for r in rows:
        try:
            last_seen_utc = datetime.fromisoformat(r["last_seen"])
        except (TypeError, ValueError):
            last_seen_utc = None
        stale = last_seen_utc is None or (now - last_seen_utc).total_seconds() > STALE_AFTER_SECONDS
        last_seen_local = (
            last_seen_utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
            if last_seen_utc is not None else None
        )
        result.append({
            "name": r["name"], "ip": r["ip_address"] or "", "status": r["current_status"] or "unknown",
            "reason": r["current_reason"] or "", "last_seen": last_seen_local,
            "today_active_seconds": r["today_active_seconds"] or 0,
            "today_idle_seconds": r["today_idle_seconds"] or 0,
            "stats_day": r["stats_day"], "stale": stale,
        })
    return result


def fetch_history_for(name: str, limit: int = 200) -> List[dict]:
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            # By timestamp, not id: rows synced after an outage are inserted
            # later than they happened.
            "SELECT * FROM status_history WHERE employee_name = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
            (name, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def fetch_screenshots_for(name: str, limit: int = 100) -> List[dict]:
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM screenshots WHERE employee_name = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
            (name, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def fetch_summary_range(start_date: date, end_date: date) -> List[dict]:
    """Per-employee active/idle totals across [start_date, end_date]
    inclusive — combines archived daily_summary rows with today's still-
    live counters when the range includes today."""
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            """SELECT employee_name, SUM(active_seconds) AS active, SUM(idle_seconds) AS idle
               FROM daily_summary WHERE day >= ? AND day <= ? GROUP BY employee_name""",
            (start_date.isoformat(), end_date.isoformat()),
        ).fetchall()
        totals: Dict[str, Dict[str, float]] = {
            r["employee_name"]: {"active": r["active"] or 0.0, "idle": r["idle"] or 0.0} for r in rows
        }

        today = date.today()
        if start_date <= today <= end_date:
            try:
                live_rows = conn.execute(
                    "SELECT name, today_active_seconds, today_idle_seconds, stats_day FROM employees"
                ).fetchall()
            except sqlite3.OperationalError:
                live_rows = []
            for r in live_rows:
                if r["stats_day"] == today.isoformat():
                    entry = totals.setdefault(r["name"], {"active": 0.0, "idle": 0.0})
                    entry["active"] += r["today_active_seconds"] or 0.0
                    entry["idle"] += r["today_idle_seconds"] or 0.0
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    return [
        {"name": name, "active_seconds": v["active"], "idle_seconds": v["idle"]}
        for name, v in sorted(totals.items(), key=lambda kv: kv[0].lower())
    ]


def fetch_daily_summary(target_date: Optional[date] = None) -> List[dict]:
    d = target_date or date.today()
    return fetch_summary_range(d, d)


def fetch_weekly_summary(reference_date: Optional[date] = None) -> List[dict]:
    d = reference_date or date.today()
    start = d - timedelta(days=d.weekday())  # Monday of this week
    return fetch_summary_range(start, d)


def fetch_monthly_summary(reference_date: Optional[date] = None) -> List[dict]:
    d = reference_date or date.today()
    start = d.replace(day=1)
    return fetch_summary_range(start, d)


def fetch_full_history() -> List[dict]:
    """Every employee's full recorded history, one row per (name, day) —
    every archived day from daily_summary, plus today's still-live
    counters for whoever has any (including someone tracked for the
    first time today, who won't have a daily_summary row yet). Unlike
    the Daily/Weekly/Monthly buttons (a single totals row per person for
    one period), this covers everyone's entire history at once, sorted
    by name then date, for a full audit trail rather than a snapshot."""
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT employee_name, day, active_seconds, idle_seconds FROM daily_summary"
        ).fetchall()
        combined: Dict[tuple, Dict[str, float]] = {
            (r["employee_name"], r["day"]): {"active": r["active_seconds"] or 0.0, "idle": r["idle_seconds"] or 0.0}
            for r in rows
        }

        today = date.today().isoformat()
        try:
            live_rows = conn.execute(
                "SELECT name, today_active_seconds, today_idle_seconds, stats_day FROM employees"
            ).fetchall()
        except sqlite3.OperationalError:
            live_rows = []
        for r in live_rows:
            day = r["stats_day"] or today
            key = (r["name"], day)
            entry = combined.setdefault(key, {"active": 0.0, "idle": 0.0})
            entry["active"] += r["today_active_seconds"] or 0.0
            entry["idle"] += r["today_idle_seconds"] or 0.0
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    return [
        {"name": name, "day": day, "active_seconds": v["active"], "idle_seconds": v["idle"]}
        for (name, day), v in sorted(combined.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1]))
    ]


def fetch_user_daily_breakdown(name: str, start_date: date, end_date: date) -> List[dict]:
    """Day-by-day totals for ONE employee across [start_date, end_date] —
    used when a specific person is selected for a Weekly/Monthly report,
    since a single aggregated number is less useful once you're already
    looking at one person; a per-day trend is the more useful 'deep' view."""
    try:
        conn = get_db()
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT day, active_seconds, idle_seconds FROM daily_summary "
            "WHERE employee_name = ? AND day >= ? AND day <= ?",
            (name, start_date.isoformat(), end_date.isoformat()),
        ).fetchall()
        by_day: Dict[str, Dict[str, float]] = {
            r["day"]: {"active": r["active_seconds"] or 0.0, "idle": r["idle_seconds"] or 0.0} for r in rows
        }

        today = date.today()
        if start_date <= today <= end_date:
            try:
                live = conn.execute(
                    "SELECT today_active_seconds, today_idle_seconds, stats_day FROM employees WHERE name = ?", (name,)
                ).fetchone()
            except sqlite3.OperationalError:
                live = None
            if live is not None and live["stats_day"] == today.isoformat():
                entry = by_day.setdefault(today.isoformat(), {"active": 0.0, "idle": 0.0})
                entry["active"] += live["today_active_seconds"] or 0.0
                entry["idle"] += live["today_idle_seconds"] or 0.0
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()

    return [{"day": day, "active_seconds": v["active"], "idle_seconds": v["idle"]} for day, v in sorted(by_day.items())]


def fetch_history_for_date(name: str, target_date: date, limit: int = 2000) -> List[dict]:
    """status_history rows for ONE employee on ONE calendar day, in local
    time (converted the same way 'Last Seen' already is elsewhere) — the
    'deep detail' view for a Daily report once a specific person is
    selected, since a single day's aggregate total is trivial to read
    straight off the dashboard and doesn't need a download."""
    rows = fetch_history_for(name, limit=limit)
    result = []
    for row in rows:
        try:
            ts_utc = datetime.fromisoformat(row["timestamp"])
        except (TypeError, ValueError, KeyError):
            continue
        ts_local = ts_utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        if ts_local.date() == target_date:
            result.append(row)
    return result


# ---------------------------------------------------------------------- #
# Relay connection (background thread) — same protocol as before
# ---------------------------------------------------------------------- #
def load_receiver_settings_gui(root: tk.Tk) -> Optional[dict]:
    """Returns {"relay_url":..., "admin_token":...}, asking via dialogs
    (once) if not already saved. Returns None if the person cancels."""
    if os.path.exists(RECEIVER_CONFIG_FILE):
        try:
            with open(RECEIVER_CONFIG_FILE, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            if saved.get("relay_url") and saved.get("admin_token"):
                return saved
        except (OSError, json.JSONDecodeError):
            pass

    relay_url = simpledialog.askstring(
        "One-time setup", "Relay URL (e.g. wss://idle-tracking.onrender.com/ws/admin):", parent=root,
    )
    if not relay_url:
        return None
    admin_token = simpledialog.askstring(
        "One-time setup", "Admin token (must match OFFICE_TRACKER_ADMIN_TOKEN on Render):",
        parent=root, show="*",
    )
    if not admin_token:
        return None

    settings = {"relay_url": relay_url.strip(), "admin_token": admin_token.strip()}
    with open(RECEIVER_CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2)
    return settings


async def handle_relayed_message(ws: aiohttp.ClientWebSocketResponse, data: dict) -> None:
    message_id = data.get("message_id")
    msg_type = data.get("type")
    payload = data.get("payload", {})

    if msg_type == "heartbeat":
        name = str(payload.get("name", "Unknown")).strip()[:60] or "Unknown"
        status = str(payload.get("status", "active")).strip()
        reason = str(payload.get("reason", "")).strip()
        ip_address = str(payload.get("client_ip", ""))
        device_id = str(payload.get("device_id") or "")
        save_heartbeat(name, ip_address, status, reason, record_history=not device_id)
        if device_id and payload.get("day"):
            try:
                apply_client_today_totals(
                    name, str(payload["day"]),
                    float(payload.get("today_active_seconds") or 0), float(payload.get("today_idle_seconds") or 0),
                )
            except (TypeError, ValueError):
                pass
        capture_now = check_and_consume_capture_request(name)
        await ws.send_json({
            "type": "ack", "message_id": message_id,
            "payload": {"config": load_config(), "capture_now": capture_now},
        })
    elif msg_type == "screenshot":
        name = str(payload.get("name", "Unknown")).strip()[:60] or "Unknown"
        reason = str(payload.get("reason", "")).strip()
        timestamp = str(payload.get("timestamp", utc_now())).strip()
        try:
            client_shot_id = payload.get("client_shot_id")
            save_screenshot(
                name, reason, timestamp, payload.get("image_base64", ""),
                device_id=str(payload.get("device_id") or "") or None,
                client_shot_id=int(client_shot_id) if client_shot_id is not None else None,
            )
            ack_payload = {"ok": True}
        except (ValueError, TypeError) as exc:
            ack_payload = {"ok": False, "error": str(exc)}
        await ws.send_json({"type": "ack", "message_id": message_id, "payload": ack_payload})
    elif msg_type == "sync_status":
        # Step 1 of a client sync: tell it how far our data for its device goes.
        device_id = str(payload.get("device_id") or "")
        await ws.send_json({"type": "ack", "message_id": message_id, "payload": get_sync_position(device_id)})
    elif msg_type == "sync_upload":
        # Step 2: store the rows it sent from after that point.
        name = str(payload.get("name", "Unknown")).strip()[:60] or "Unknown"
        try:
            position = save_synced_data(
                name, str(payload.get("device_id") or ""), str(payload.get("client_ip", "")),
                list(payload.get("events") or []), list(payload.get("daily_totals") or []),
            )
            ack_payload = {"ok": True, **position}
        except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
            ack_payload = {"ok": False, "error": f"bad sync data: {exc}"}
        await ws.send_json({"type": "ack", "message_id": message_id, "payload": ack_payload})


async def config_watcher(ws: aiohttp.ClientWebSocketResponse, stop_event: asyncio.Event) -> None:
    last_mtime = config_file_mtime()
    while not stop_event.is_set():
        await asyncio.sleep(CONFIG_POLL_SECONDS)
        mtime = config_file_mtime()
        if mtime != last_mtime:
            last_mtime = mtime
            try:
                await ws.send_json({"type": "config_sync", "config": load_config()})
            except ConnectionError:
                return


async def run_once(relay_url: str, admin_token: str) -> None:
    headers = {"Authorization": f"Bearer {admin_token}"}
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(relay_url, headers=headers, heartbeat=30) as ws:
            RELAY_STATUS["connected"] = True
            RELAY_STATUS["last_error"] = ""
            await ws.send_json({"type": "config_sync", "config": load_config()})

            stop_event = asyncio.Event()
            watcher_task = asyncio.create_task(config_watcher(ws, stop_event))
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except json.JSONDecodeError:
                            continue
                        await handle_relayed_message(ws, data)
                    elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                        break
            finally:
                stop_event.set()
                watcher_task.cancel()
                RELAY_STATUS["connected"] = False


async def relay_main_loop(relay_url: str, admin_token: str) -> None:
    initialize_database()
    asyncio.create_task(accounting_ticker())
    delay = RECONNECT_MIN_DELAY
    while True:
        try:
            await run_once(relay_url, admin_token)
            delay = RECONNECT_MIN_DELAY
        except Exception as exc:  # noqa: BLE001 — this loop must never die
            RELAY_STATUS["connected"] = False
            RELAY_STATUS["last_error"] = str(exc)
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_DELAY)


def start_relay_thread(relay_url: str, admin_token: str) -> None:
    def runner() -> None:
        asyncio.run(relay_main_loop(relay_url, admin_token))

    threading.Thread(target=runner, daemon=True).start()


# ---------------------------------------------------------------------- #
# GUI
# ---------------------------------------------------------------------- #
class LoginFrame(ttk.Frame):
    def __init__(self, parent: tk.Widget, credentials: Dict[str, str], on_success) -> None:
        super().__init__(parent, padding=30)
        self.credentials = credentials
        self.on_success = on_success

        card = ttk.Frame(self, padding=30, relief="groove")
        card.place(relx=0.5, rely=0.5, anchor="center")

        ttk.Label(card, text="Office Tracker — Admin", font=("Segoe UI", 15, "bold")).grid(
            row=0, column=0, columnspan=2, pady=(0, 20)
        )

        ttk.Label(card, text="Email:").grid(row=1, column=0, sticky="e", pady=6)
        self.email_var = tk.StringVar()
        ttk.Entry(card, textvariable=self.email_var, width=32).grid(row=1, column=1, pady=6)

        ttk.Label(card, text="Password:").grid(row=2, column=0, sticky="e", pady=6)
        self.password_var = tk.StringVar()
        pw_entry = ttk.Entry(card, textvariable=self.password_var, show="*", width=32)
        pw_entry.grid(row=2, column=1, pady=6)
        pw_entry.bind("<Return>", lambda _e: self._attempt_login())

        self.error_var = tk.StringVar()
        ttk.Label(card, textvariable=self.error_var, foreground="#c92a2a").grid(
            row=3, column=0, columnspan=2, pady=(4, 10)
        )
        ttk.Button(card, text="Log In", command=self._attempt_login).grid(row=4, column=0, columnspan=2)

    def _attempt_login(self) -> None:
        email = self.email_var.get().strip().lower()
        password = self.password_var.get()
        if email == self.credentials["email"].strip().lower() and hash_password(password) == self.credentials["password_hash"]:
            self.on_success()
        else:
            self.error_var.set("Incorrect email or password.")


class DashboardFrame(ttk.Frame):
    REFRESH_MS = 1000

    def __init__(self, parent: tk.Widget, on_logout, credentials: Dict[str, str]) -> None:
        super().__init__(parent, padding=12)
        self.on_logout = on_logout
        self.credentials = credentials
        self._refresh_job: Optional[str] = None
        self._build_layout()
        self._schedule_refresh()

    def _build_layout(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self._build_topbar(row=0)
        self._build_settings(row=1)
        self._build_users_table(row=2)

    def _build_topbar(self, row: int) -> None:
        bar = ttk.Frame(self)
        bar.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        bar.columnconfigure(1, weight=1)

        self.relay_status_var = tk.StringVar(value="Relay: connecting…")
        self.relay_status_label = ttk.Label(bar, textvariable=self.relay_status_var, font=("Segoe UI", 9, "bold"))
        self.relay_status_label.grid(row=0, column=0, sticky="w")

        ttk.Button(bar, text="Change Password", command=self._change_password).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(bar, text="Log Out", command=self._logout).grid(row=0, column=3)

        report_bar = ttk.Frame(self)
        report_bar.grid(row=row + 1, column=0, sticky="ew", pady=(4, 10))
        ttk.Label(report_bar, text="Download report:").pack(side="left", padx=(0, 8))
        ttk.Button(report_bar, text="Current Status", command=self._export_current_status).pack(side="left", padx=(0, 4))
        ttk.Button(report_bar, text="Daily", command=self._export_daily).pack(side="left", padx=(0, 4))
        ttk.Button(report_bar, text="Weekly", command=self._export_weekly).pack(side="left", padx=(0, 4))
        ttk.Button(report_bar, text="Monthly", command=self._export_monthly).pack(side="left", padx=(0, 4))
        ttk.Button(report_bar, text="Full History", command=self._export_full_history).pack(side="left", padx=(0, 12))
        self.report_scope_var = tk.StringVar(value="for: All Users")
        ttk.Label(report_bar, textvariable=self.report_scope_var, foreground="#666666", font=("Segoe UI", 9, "italic")).pack(side="left")

    def _selected_name(self) -> Optional[str]:
        selection = self.tree.selection()
        return selection[0] if selection else None

    def _update_report_scope_label(self) -> None:
        name = self._selected_name()
        self.report_scope_var.set(f"for: {name} (deep detail)" if name else "for: All Users")

    def _build_settings(self, row: int) -> None:
        frame = ttk.LabelFrame(self, text="Tracking Settings (applies to every connected user)", padding=10)
        frame.grid(row=row + 1, column=0, sticky="ew", pady=(0, 10))
        frame.columnconfigure(7, weight=1)

        cfg = load_config()

        ttk.Label(frame, text="Idle after (minutes):").grid(row=0, column=0, sticky="w")
        self.idle_minutes_var = tk.StringVar(value=str(cfg["idle_threshold_seconds"] // 60))
        ttk.Spinbox(frame, from_=1, to=120, width=5, textvariable=self.idle_minutes_var).grid(row=0, column=1, padx=(4, 16))

        ttk.Label(frame, text="Work hours:").grid(row=0, column=2, sticky="w")
        self.work_start_var = tk.StringVar(value=cfg["work_start"])
        ttk.Entry(frame, textvariable=self.work_start_var, width=6).grid(row=0, column=3, padx=(4, 2))
        ttk.Label(frame, text="to").grid(row=0, column=4)
        self.work_end_var = tk.StringVar(value=cfg["work_end"])
        ttk.Entry(frame, textvariable=self.work_end_var, width=6).grid(row=0, column=5, padx=(2, 16))
        ttk.Button(frame, text="Save Settings", command=self._save_settings).grid(row=0, column=6)

        ttk.Label(frame, text="Distraction keywords:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.keywords_var = tk.StringVar(value=", ".join(cfg["distraction_keywords"]))
        ttk.Entry(frame, textvariable=self.keywords_var).grid(row=1, column=1, columnspan=6, sticky="ew", pady=(8, 0))

        ttk.Label(frame, text="Working keywords:").grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.working_keywords_var = tk.StringVar(value=", ".join(cfg["working_keywords"]))
        ttk.Entry(frame, textvariable=self.working_keywords_var).grid(row=2, column=1, columnspan=6, sticky="ew", pady=(8, 0))

        ttk.Label(frame, text="Never track (privacy):").grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.privacy_keywords_var = tk.StringVar(value=", ".join(cfg["privacy_excluded_keywords"]))
        ttk.Entry(frame, textvariable=self.privacy_keywords_var).grid(row=3, column=1, columnspan=6, sticky="ew", pady=(8, 0))

        self.screenshot_enabled_var = tk.BooleanVar(value=cfg["capture_screenshot_on_distraction"])
        ttk.Checkbutton(
            frame, text="Capture a screenshot when distraction is detected (visible per-user in details)",
            variable=self.screenshot_enabled_var,
        ).grid(row=4, column=0, columnspan=7, sticky="w", pady=(8, 0))

    def _save_settings(self) -> None:
        cfg = load_config()
        try:
            minutes = max(1, int(self.idle_minutes_var.get()))
        except ValueError:
            minutes = cfg["idle_threshold_seconds"] // 60
        self.idle_minutes_var.set(str(minutes))
        work_start = parse_hhmm(self.work_start_var.get(), cfg["work_start"])
        work_end = parse_hhmm(self.work_end_var.get(), cfg["work_end"])
        self.work_start_var.set(work_start)
        self.work_end_var.set(work_end)

        cfg.update({
            "idle_threshold_seconds": minutes * 60, "work_start": work_start, "work_end": work_end,
            "distraction_keywords": [k.strip() for k in self.keywords_var.get().split(",") if k.strip()],
            "working_keywords": [k.strip() for k in self.working_keywords_var.get().split(",") if k.strip()],
            "privacy_excluded_keywords": [k.strip() for k in self.privacy_keywords_var.get().split(",") if k.strip()],
            "capture_screenshot_on_distraction": self.screenshot_enabled_var.get(),
        })
        save_config(cfg)
        messagebox.showinfo("Settings saved", "Pushed to the relay within a few seconds.")

    def _build_users_table(self, row: int) -> None:
        frame = ttk.LabelFrame(self, text="Team Status", padding=10)
        frame.grid(row=row + 1, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        columns = ("name", "ip", "status", "reason", "last_seen", "active", "idle")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings")
        headings = {
            "name": "Name", "ip": "IP Address", "status": "Status", "reason": "Reason",
            "last_seen": "Last Seen", "active": "Active Today", "idle": "Idle Today",
        }
        widths = {"name": 140, "ip": 120, "status": 110, "reason": 170, "last_seen": 110, "active": 100, "idle": 100}
        for col in columns:
            self.tree.heading(col, text=headings[col])
            self.tree.column(col, width=widths[col], anchor="w" if col == "reason" else "center")
        self.tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(frame, command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.tag_configure("active", foreground="#2f9e44")
        self.tree.tag_configure("idle", foreground="#e8590c")
        self.tree.tag_configure("offline", foreground="#868e96")
        self.tree.tag_configure("off_hours", foreground="#1971c2")

        self.tree.bind("<Double-1>", self._open_user_detail)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_report_scope_label())
        ttk.Label(
            frame, text="Double-click a row to view that person's history and screenshots.",
            font=("Segoe UI", 8), foreground="#666666",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

    def _open_user_detail(self, _event: tk.Event) -> None:
        selection = self.tree.selection()
        if selection:
            UserDetailWindow(self, selection[0])

    def _schedule_refresh(self) -> None:
        self._refresh_users_table()
        if RELAY_STATUS["connected"]:
            self.relay_status_var.set("Relay: connected")
            self.relay_status_label.configure(foreground="#2f9e44")
        else:
            suffix = f" ({RELAY_STATUS['last_error']})" if RELAY_STATUS["last_error"] else ""
            self.relay_status_var.set(f"Relay: reconnecting…{suffix}")
            self.relay_status_label.configure(foreground="#e8590c")
        self._refresh_job = self.after(self.REFRESH_MS, self._schedule_refresh)

    def _refresh_users_table(self) -> None:
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for row in fetch_employees_snapshot():
            if row["stale"]:
                display_status, tag = "Offline", "offline"
            elif row["status"] == "off_hours":
                display_status, tag = "Off Hours", "off_hours"
            elif row["status"] == "active":
                display_status, tag = "Active", "active"
            else:
                display_status, tag = "Idle", "idle"
            last_seen_str = row["last_seen"].strftime("%H:%M:%S") if row["last_seen"] else "-"
            self.tree.insert(
                "", "end", iid=row["name"],
                values=(
                    row["name"], row["ip"], display_status, row["reason"] or "-", last_seen_str,
                    format_hms(row["today_active_seconds"]), format_hms(row["today_idle_seconds"]),
                ),
                tags=(tag,),
            )
        for iid in selected:
            if self.tree.exists(iid):
                self.tree.selection_add(iid)

    def _change_password(self) -> None:
        old = simpledialog.askstring("Change Password", "Current password:", show="*", parent=self)
        if old is None:
            return
        if hash_password(old) != self.credentials["password_hash"]:
            messagebox.showerror("Change Password", "Current password is incorrect.")
            return
        new = simpledialog.askstring("Change Password", "New password:", show="*", parent=self)
        if not new:
            return
        confirm = simpledialog.askstring("Change Password", "Confirm new password:", show="*", parent=self)
        if new != confirm:
            messagebox.showerror("Change Password", "Passwords do not match.")
            return
        self.credentials["password_hash"] = hash_password(new)
        save_admin_credentials(self.credentials)
        messagebox.showinfo("Change Password", "Password updated.")

    def _export_current_status(self) -> None:
        name = self._selected_name()
        if name:
            self._export_current_status_for(name)
        else:
            self._export_current_status_all()

    def _export_current_status_all(self) -> None:
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")], initialfile="current_status.csv",
        )
        if not dest:
            return
        try:
            import csv as csv_module
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["name", "ip", "status", "reason", "last_seen", "active_today", "idle_today"])
                for row in fetch_employees_snapshot():
                    writer.writerow([
                        row["name"], row["ip"], row["status"], row["reason"],
                        row["last_seen"].isoformat(timespec="seconds") if row["last_seen"] else "",
                        format_hms(row["today_active_seconds"]), format_hms(row["today_idle_seconds"]),
                    ])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _export_current_status_for(self, name: str) -> None:
        row = next((r for r in fetch_employees_snapshot() if r["name"] == name), None)
        if row is None:
            messagebox.showerror("Not found", f"No current data for {name}.")
            return
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")], initialfile=f"{name}_current_status.csv",
        )
        if not dest:
            return
        try:
            import csv as csv_module
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["name", "ip", "status", "reason", "last_seen", "active_today", "idle_today"])
                writer.writerow([
                    row["name"], row["ip"], row["status"], row["reason"],
                    row["last_seen"].isoformat(timespec="seconds") if row["last_seen"] else "",
                    format_hms(row["today_active_seconds"]), format_hms(row["today_idle_seconds"]),
                ])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _export_summary(self, rows: List[dict], default_filename: str) -> None:
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")], initialfile=default_filename,
        )
        if not dest:
            return
        try:
            import csv as csv_module
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["name", "active_seconds", "idle_seconds", "active_hms", "idle_hms"])
                for row in rows:
                    writer.writerow([
                        row["name"], f"{row['active_seconds']:.0f}", f"{row['idle_seconds']:.0f}",
                        format_hms(row["active_seconds"]), format_hms(row["idle_seconds"]),
                    ])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _export_user_breakdown(self, name: str, label: str, start_date: date, end_date: date) -> None:
        rows = fetch_user_daily_breakdown(name, start_date, end_date)
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
            initialfile=f"{name}_{label}_{date.today().isoformat()}.csv",
        )
        if not dest:
            return
        try:
            import csv as csv_module
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["name", "date", "active_seconds", "idle_seconds", "active_hms", "idle_hms"])
                for row in rows:
                    writer.writerow([
                        name, row["day"], f"{row['active_seconds']:.0f}", f"{row['idle_seconds']:.0f}",
                        format_hms(row["active_seconds"]), format_hms(row["idle_seconds"]),
                    ])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _export_daily(self) -> None:
        name = self._selected_name()
        if name:
            rows = fetch_history_for_date(name, date.today())
            dest = filedialog.asksaveasfilename(
                defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
                initialfile=f"{name}_daily_{date.today().isoformat()}.csv",
            )
            if not dest:
                return
            try:
                import csv as csv_module
                with open(dest, "w", newline="", encoding="utf-8") as fh:
                    writer = csv_module.writer(fh)
                    writer.writerow(["timestamp", "from_status", "to_status", "reason"])
                    for row in rows:
                        writer.writerow([row.get("timestamp", ""), row.get("from_status", ""), row.get("to_status", ""), row.get("reason", "")])
                messagebox.showinfo("Export complete", f"Saved to:\n{dest}\n\n(Today's minute-by-minute status changes for {name} — a single day's total is trivial to read straight off the dashboard, so this gives the event-by-event detail instead.)")
            except OSError as exc:
                messagebox.showerror("Export failed", str(exc))
        else:
            self._export_summary(fetch_daily_summary(), f"daily_report_{date.today().isoformat()}.csv")

    def _export_weekly(self) -> None:
        name = self._selected_name()
        if name:
            d = date.today()
            start = d - timedelta(days=d.weekday())
            self._export_user_breakdown(name, "weekly", start, d)
        else:
            self._export_summary(fetch_weekly_summary(), f"weekly_report_{date.today().isoformat()}.csv")

    def _export_monthly(self) -> None:
        name = self._selected_name()
        if name:
            d = date.today()
            self._export_user_breakdown(name, "monthly", d.replace(day=1), d)
        else:
            self._export_summary(fetch_monthly_summary(), f"monthly_report_{date.today().isoformat()}.csv")

    def _export_full_history(self) -> None:
        name = self._selected_name()
        if name:
            rows = [r for r in fetch_full_history() if r["name"] == name]
            default_filename = f"{name}_full_history_{date.today().isoformat()}.csv"
        else:
            rows = fetch_full_history()
            default_filename = f"full_history_all_users_{date.today().isoformat()}.csv"
        dest = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")], initialfile=default_filename,
        )
        if not dest:
            return
        try:
            import csv as csv_module
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["name", "date", "active_seconds", "idle_seconds", "active_hms", "idle_hms"])
                for row in rows:
                    writer.writerow([
                        row["name"], row["day"], f"{row['active_seconds']:.0f}", f"{row['idle_seconds']:.0f}",
                        format_hms(row["active_seconds"]), format_hms(row["idle_seconds"]),
                    ])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _logout(self) -> None:
        if self._refresh_job is not None:
            self.after_cancel(self._refresh_job)
            self._refresh_job = None
        self.on_logout()


class UserDetailWindow(tk.Toplevel):
    REFRESH_MS = 2000

    def __init__(self, parent: tk.Widget, name: str) -> None:
        super().__init__(parent)
        self.name = name
        self.title(f"Details — {name}")
        self.geometry("820x650")
        self.minsize(680, 520)
        self._refresh_job: Optional[str] = None
        self._was_distracted = False
        self._build_layout()
        self._load_history()
        self._load_screenshots()
        self._refresh_live_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        if self._refresh_job is not None:
            self.after_cancel(self._refresh_job)
            self._refresh_job = None
        self.destroy()

    def _build_layout(self) -> None:
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        root.rowconfigure(4, weight=1)

        ttk.Label(root, text=f"{self.name}", font=("Segoe UI", 14, "bold")).grid(row=0, column=0, sticky="w", pady=(0, 4))

        live_row = ttk.Frame(root)
        live_row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(live_row, text="Current status:").pack(side="left")
        self.live_status_var = tk.StringVar(value="—")
        ttk.Label(live_row, textvariable=self.live_status_var, font=("Segoe UI", 10, "bold")).pack(side="left", padx=(4, 16))
        self.capture_btn = ttk.Button(live_row, text="Capture Screenshot Now", command=self._request_capture, state="disabled")
        self.capture_btn.pack(side="left")
        self.capture_status_var = tk.StringVar(value="")
        ttk.Label(live_row, textvariable=self.capture_status_var, foreground="#666666").pack(side="left", padx=(8, 0))

        history_frame = ttk.LabelFrame(root, text="Status History", padding=8)
        history_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        history_frame.columnconfigure(0, weight=1)
        history_frame.rowconfigure(0, weight=1)
        columns = ("timestamp", "from_status", "to_status", "reason")
        self.history_tree = ttk.Treeview(history_frame, columns=columns, show="headings", height=8)
        for col, label, width in (
            ("timestamp", "When", 160), ("from_status", "From", 90), ("to_status", "To", 90), ("reason", "Reason", 220),
        ):
            self.history_tree.heading(col, text=label)
            self.history_tree.column(col, width=width, anchor="w" if col == "reason" else "center")
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        hist_scroll = ttk.Scrollbar(history_frame, command=self.history_tree.yview)
        hist_scroll.grid(row=0, column=1, sticky="ns")
        self.history_tree.configure(yscrollcommand=hist_scroll.set)

        ttk.Button(root, text="Download Full History (CSV)", command=self._download_history).grid(row=3, column=0, sticky="w", pady=(0, 10))

        shots_frame = ttk.LabelFrame(root, text="Distraction Screenshots", padding=8)
        shots_frame.grid(row=4, column=0, sticky="nsew")
        shots_frame.columnconfigure(0, weight=1)
        shots_frame.rowconfigure(0, weight=1)
        self.shots_tree = ttk.Treeview(shots_frame, columns=("timestamp", "reason"), show="headings", height=8)
        self.shots_tree.heading("timestamp", text="When")
        self.shots_tree.heading("reason", text="Reason")
        self.shots_tree.column("timestamp", width=170, anchor="center")
        self.shots_tree.column("reason", width=250, anchor="w")
        self.shots_tree.grid(row=0, column=0, sticky="nsew")
        shots_scroll = ttk.Scrollbar(shots_frame, command=self.shots_tree.yview)
        shots_scroll.grid(row=0, column=1, sticky="ns")
        self.shots_tree.configure(yscrollcommand=shots_scroll.set)

        shots_btn_row = ttk.Frame(root)
        shots_btn_row.grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Button(shots_btn_row, text="View Selected", command=self._view_selected_screenshot).pack(side="left")
        ttk.Button(shots_btn_row, text="Download Selected", command=self._download_selected_screenshot).pack(side="left", padx=(8, 0))

    def _load_history(self) -> None:
        selected = self.history_tree.selection()
        self.history_tree.delete(*self.history_tree.get_children())
        for row in fetch_history_for(self.name):
            self.history_tree.insert(
                "", "end", iid=str(row.get("id")),
                values=(row.get("timestamp", ""), row.get("from_status", ""), row.get("to_status", ""), row.get("reason", "")),
            )
        for iid in selected:
            if self.history_tree.exists(iid):
                self.history_tree.selection_add(iid)

    def _download_history(self) -> None:
        import csv as csv_module
        dest = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV files", "*.csv")], initialfile=f"{self.name}_history.csv")
        if not dest:
            return
        try:
            with open(dest, "w", newline="", encoding="utf-8") as fh:
                writer = csv_module.writer(fh)
                writer.writerow(["timestamp", "from_status", "to_status", "reason"])
                for row in fetch_history_for(self.name, limit=100000):
                    writer.writerow([row.get("timestamp", ""), row.get("from_status", ""), row.get("to_status", ""), row.get("reason", "")])
            messagebox.showinfo("Export complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def _load_screenshots(self) -> None:
        selected = self.shots_tree.selection()
        self.shots_tree.delete(*self.shots_tree.get_children())
        self._screenshot_paths: Dict[str, str] = {}
        for row in fetch_screenshots_for(self.name):
            iid = str(row.get("id"))
            self._screenshot_paths[iid] = row.get("file_path", "")
            self.shots_tree.insert("", "end", iid=iid, values=(row.get("timestamp", ""), row.get("reason", "")))
        for iid in selected:
            if self.shots_tree.exists(iid):
                self.shots_tree.selection_add(iid)

    def _selected_screenshot_path(self) -> Optional[str]:
        selection = self.shots_tree.selection()
        if not selection:
            messagebox.showinfo("No selection", "Select a screenshot from the list first.")
            return None
        path = self._screenshot_paths.get(selection[0])
        if not path or not os.path.exists(path):
            messagebox.showerror("Not found", "That screenshot file could not be found on disk.")
            return None
        return path

    def _view_selected_screenshot(self) -> None:
        path = self._selected_screenshot_path()
        if not path:
            return
        try:
            image = tk.PhotoImage(file=path)
        except tk.TclError as exc:
            messagebox.showerror("Could not open image", str(exc))
            return
        viewer = tk.Toplevel(self)
        viewer.title(os.path.basename(path))
        max_w, max_h = 1000, 700
        canvas = tk.Canvas(viewer, width=min(image.width(), max_w), height=min(image.height(), max_h))
        canvas.grid(row=0, column=0, sticky="nsew")
        v_scroll = ttk.Scrollbar(viewer, orient="vertical", command=canvas.yview)
        v_scroll.grid(row=0, column=1, sticky="ns")
        h_scroll = ttk.Scrollbar(viewer, orient="horizontal", command=canvas.xview)
        h_scroll.grid(row=1, column=0, sticky="ew")
        canvas.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)
        canvas.create_image(0, 0, anchor="nw", image=image)
        canvas.configure(scrollregion=(0, 0, image.width(), image.height()))
        canvas.image = image
        viewer.rowconfigure(0, weight=1)
        viewer.columnconfigure(0, weight=1)

    def _download_selected_screenshot(self) -> None:
        path = self._selected_screenshot_path()
        if not path:
            return
        dest = filedialog.asksaveasfilename(defaultextension=".png", filetypes=[("PNG image", "*.png")], initialfile=os.path.basename(path))
        if not dest:
            return
        try:
            shutil.copyfile(path, dest)
            messagebox.showinfo("Download complete", f"Saved to:\n{dest}")
        except OSError as exc:
            messagebox.showerror("Download failed", str(exc))

    def _refresh_live_status(self) -> None:
        snapshot = next((r for r in fetch_employees_snapshot() if r["name"] == self.name), None)
        is_distracted = False
        if snapshot is None:
            self.live_status_var.set("No longer reporting")
        elif snapshot["stale"]:
            self.live_status_var.set("Offline")
        elif snapshot["status"] == "off_hours":
            self.live_status_var.set("Off Hours")
        elif snapshot["status"] == "active":
            self.live_status_var.set(f"Active{' — ' + snapshot['reason'] if snapshot['reason'] else ''}")
        else:
            self.live_status_var.set(f"Idle — {snapshot['reason'] or 'Inactivity'}")
            is_distracted = snapshot["reason"].startswith("Distraction:")

        self.capture_btn.configure(state="normal" if is_distracted else "disabled")
        if is_distracted and not self._was_distracted:
            self.capture_status_var.set("")
        self._was_distracted = is_distracted

        self._load_history()
        self._load_screenshots()
        self._refresh_job = self.after(self.REFRESH_MS, self._refresh_live_status)

    def _request_capture(self) -> None:
        request_capture(self.name)
        self.capture_status_var.set("Requested — will arrive once the relay reaches this person (~5-10s).")


class AdminApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.withdraw()  # hide the blank window while the one-time relay setup dialogs (if any) show
        self.title("Office Tracker — Admin")
        self.geometry("1000x760")
        self.minsize(880, 620)
        self.credentials = load_admin_credentials()

        settings = load_receiver_settings_gui(self)
        if settings is None:
            messagebox.showerror(
                "Setup required",
                "A relay URL and admin token are required to run. Restart this app to try again.",
            )
            self.destroy()
            return
        start_relay_thread(settings["relay_url"], settings["admin_token"])

        self.deiconify()
        self._container = ttk.Frame(self)
        self._container.pack(fill="both", expand=True)
        self._show_login()

    def _clear_container(self) -> None:
        for widget in self._container.winfo_children():
            widget.destroy()

    def _show_login(self) -> None:
        self._clear_container()
        LoginFrame(self._container, self.credentials, on_success=self._show_dashboard).pack(fill="both", expand=True)

    def _show_dashboard(self) -> None:
        self._clear_container()
        DashboardFrame(self._container, on_logout=self._show_login, credentials=self.credentials).pack(fill="both", expand=True)


def main() -> None:
    app = AdminApp()
    app.mainloop()


if __name__ == "__main__":
    main()