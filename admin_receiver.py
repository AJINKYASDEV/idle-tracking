#!/usr/bin/env python3
"""
Office Tracker — Admin Receiver (runs on the admin's own machine)
=====================================================================

This is the other half of the relay architecture in communication_server.py.
It holds ALL the real, permanent storage — the SQLite database and the
screenshots folder — exactly as the original single-file
communication_server.py did before this split. The only thing that
changed is how data arrives here: instead of employee laptops connecting
inbound to this machine (which requires port-forwarding, a static IP, or
everyone being on one LAN — none of which held true across your office's
4 separate networks), this script makes ONE outbound connection to the
relay running on Render and keeps it open. The relay forwards each
employee's heartbeat/screenshot down that connection; this script
processes it locally and sends an acknowledgement back up, which the
relay then hands back to the waiting employee client. No inbound port is
ever opened on this machine.

This also means the admin machine can be a laptop that sleeps, changes
WiFi, or sits behind any router/firewall/NAT — the connection is always
initiated FROM here, never TO here.

Preserved unchanged from the original communication_server.py: the
SQLite schema (employees, status_history, screenshots), save_heartbeat(),
save_screenshot(), load_config()/save_config(), sanitize_filename(). This
is deliberate — the brief was to relocate this logic, not rewrite it.

Added in this version: a capture_requests table (so the admin GUI's
"Capture Screenshot Now" button — which now runs in a different process
than this receiver — can queue a request that gets picked up here and
turned into a capture_now:true flag on that employee's next heartbeat
ack), and the WebSocket client loop with reconnection/backoff and
periodic local-config-change detection.

Configuration (environment variables):
    OFFICE_TRACKER_RELAY_URL    e.g. wss://your-app.onrender.com/ws/admin
    OFFICE_TRACKER_ADMIN_TOKEN  must match the relay's OFFICE_TRACKER_ADMIN_TOKEN

Run with:
    OFFICE_TRACKER_RELAY_URL=wss://your-app.onrender.com/ws/admin \
    OFFICE_TRACKER_ADMIN_TOKEN=<same secret as the relay> \
        python3 admin_receiver.py

Your existing Tkinter admin dashboard (admin_app.py) can keep reading
the same local SQLite database / config file this script writes —
that part of your setup does not need to change.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sqlite3
import threading
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

import aiohttp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("admin_receiver")

# ============================================================
# CONFIGURATION (unchanged paths from the original file)
# ============================================================

APP_DIR = os.path.join(os.path.expanduser("~"), ".office_tracker_admin")
DATABASE_FILE = os.path.join(APP_DIR, "tracker.db")
SCREENSHOT_DIR = os.path.join(APP_DIR, "screenshots")
CONFIG_FILE = os.path.join(APP_DIR, "tracker_settings.json")

RELAY_URL = os.environ.get("OFFICE_TRACKER_RELAY_URL", "")
ADMIN_TOKEN = os.environ.get("OFFICE_TRACKER_ADMIN_TOKEN", "")
RECEIVER_CONFIG_FILE = os.path.join(APP_DIR, "receiver_config.json")


def load_receiver_settings() -> None:
    """Fills in RELAY_URL/ADMIN_TOKEN from a saved local file if the
    environment variables weren't set — this matters when this script is
    run as a double-clicked .exe, which has no way to inherit variables
    from a terminal you set them in beforehand. Falls back to an
    interactive one-time prompt (this file is only meant to run with a
    console attached) and saves what you enter for next time, so this is
    only ever asked once per machine."""
    global RELAY_URL, ADMIN_TOKEN

    if RELAY_URL and ADMIN_TOKEN:
        return  # environment variables were set (e.g. running the .py directly) — use those

    os.makedirs(APP_DIR, exist_ok=True)
    saved = {}
    if os.path.exists(RECEIVER_CONFIG_FILE):
        try:
            with open(RECEIVER_CONFIG_FILE, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
        except (OSError, json.JSONDecodeError):
            saved = {}

    RELAY_URL = RELAY_URL or saved.get("relay_url", "")
    ADMIN_TOKEN = ADMIN_TOKEN or saved.get("admin_token", "")

    if RELAY_URL and ADMIN_TOKEN:
        return  # found in the saved file — nothing more to do

    print("First-time setup — these are saved locally so you won't be asked again.")
    if not RELAY_URL:
        RELAY_URL = input("Relay URL (e.g. wss://idle-tracking.onrender.com/ws/admin): ").strip()
    if not ADMIN_TOKEN:
        ADMIN_TOKEN = input("Admin token (must match OFFICE_TRACKER_ADMIN_TOKEN on Render): ").strip()

    with open(RECEIVER_CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump({"relay_url": RELAY_URL, "admin_token": ADMIN_TOKEN}, fh, indent=2)
    print(f"Saved to {RECEIVER_CONFIG_FILE} — future runs won't ask again.")

RECONNECT_MIN_DELAY = 2
RECONNECT_MAX_DELAY = 30
CONFIG_POLL_SECONDS = 5  # how often to notice local config edits made by the GUI
TICK_INTERVAL_SECONDS = 1
STALE_AFTER_SECONDS = 20  # no heartbeat this long -> stop accumulating active/idle time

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
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

DB_LOCK = threading.Lock()
CONFIG_LOCK = threading.Lock()


# ============================================================
# DATABASE (preserved from the original communication_server.py)
# ============================================================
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
            # New in this version: lets the (separate-process) Tkinter GUI
            # queue an on-demand capture request that this receiver picks up.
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
            conn.commit()
        finally:
            conn.close()
    _migrate_add_stats_day_column()


def _migrate_add_stats_day_column() -> None:
    """Added after the initial schema shipped: tracks which calendar day
    today_active_seconds/today_idle_seconds belong to, so the accounting
    ticker knows when to reset them. Wrapped so it's a no-op on a DB that
    already has the column (fresh installs get it from CREATE TABLE below;
    this only matters for a DB created before this column existed)."""
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute("ALTER TABLE employees ADD COLUMN stats_day TEXT")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
        finally:
            conn.close()


def utc_now_naive() -> datetime:
    """A naive (no tzinfo) UTC datetime — same value datetime.utcnow() gave,
    just via the non-deprecated API, so every stored/compared timestamp
    stays in the exact same format as before (no naive/aware mixing)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now() -> str:
    return utc_now_naive().isoformat(timespec="seconds")


def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip())
    return safe or "unknown"


def save_heartbeat(name: str, ip_address: str, status: str, reason: str) -> None:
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
                       (name, ip_address, current_status, current_reason, last_seen, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (name, ip_address, status, reason, timestamp, timestamp),
                )
                conn.execute(
                    """INSERT INTO status_history
                       (employee_name, ip_address, from_status, to_status, reason, timestamp)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (name, ip_address, "-", status, reason, timestamp),
                )
            else:
                old_status, old_reason = existing["current_status"], existing["current_reason"]
                if old_status != status or old_reason != reason:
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


def save_screenshot(name: str, reason: str, timestamp: str, image_base64: str) -> str:
    try:
        image_bytes = base64.b64decode(image_base64, validate=True)
    except (ValueError, TypeError):
        raise ValueError("Invalid screenshot data")

    safe_name = sanitize_filename(name)
    employee_folder = os.path.join(SCREENSHOT_DIR, safe_name)
    os.makedirs(employee_folder, exist_ok=True)
    safe_timestamp = re.sub(r"[^0-9A-Za-z_-]", "_", timestamp)
    file_path = os.path.join(employee_folder, f"{safe_timestamp}.png")

    with open(file_path, "wb") as fh:
        fh.write(image_bytes)

    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO screenshots (employee_name, reason, timestamp, file_path) VALUES (?, ?, ?, ?)",
                (name, reason, timestamp, file_path),
            )
            conn.commit()
        finally:
            conn.close()
    return file_path


def check_and_consume_capture_request(name: str) -> bool:
    """Returns True (and marks fulfilled) if the admin GUI queued an
    on-demand capture for this person since their last heartbeat."""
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


def tick_accounting() -> None:
    """Runs once a second. Accumulates today_active_seconds /
    today_idle_seconds for every employee currently checking in, and
    resets both to 0 the first time a new calendar day is seen — without
    this, the dashboard's 'Active Today' / 'Idle Today' columns would sit
    at 0 forever, since save_heartbeat() only records the *current*
    status, not time spent in it."""
    today = date.today().isoformat()
    now = utc_now_naive()
    with DB_LOCK:
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT id, current_status, last_seen, stats_day FROM employees"
            ).fetchall()
            for row in rows:
                if row["stats_day"] != today:
                    conn.execute(
                        "UPDATE employees SET today_active_seconds = 0, today_idle_seconds = 0, "
                        "stats_day = ? WHERE id = ?",
                        (today, row["id"]),
                    )
                try:
                    last_seen = datetime.fromisoformat(row["last_seen"])
                except (TypeError, ValueError):
                    continue
                if (now - last_seen).total_seconds() > STALE_AFTER_SECONDS:
                    continue  # no recent heartbeat — don't keep accumulating time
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


# ============================================================
# CONFIG (preserved from the original file)
# ============================================================
def load_config() -> Dict[str, Any]:
    with CONFIG_LOCK:
        if not os.path.exists(CONFIG_FILE):
            _write_config_locked(DEFAULT_CONFIG)
            return dict(DEFAULT_CONFIG)
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            _write_config_locked(DEFAULT_CONFIG)
            return dict(DEFAULT_CONFIG)


def save_config(config: Dict[str, Any]) -> None:
    with CONFIG_LOCK:
        _write_config_locked(config)


def _write_config_locked(config: Dict[str, Any]) -> None:
    """Caller must already hold CONFIG_LOCK. Split out so load_config()'s
    fallback-to-defaults path doesn't try to re-acquire the same
    non-reentrant lock it's already holding (that combination deadlocked
    in the original file this was ported from)."""
    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)


def config_file_mtime() -> float:
    try:
        return os.path.getmtime(CONFIG_FILE)
    except OSError:
        return 0.0


# ============================================================
# RELAY CONNECTION
# ============================================================
async def handle_relayed_message(ws: aiohttp.ClientWebSocketResponse, data: dict) -> None:
    message_id = data.get("message_id")
    msg_type = data.get("type")
    payload = data.get("payload", {})

    if msg_type == "heartbeat":
        name = str(payload.get("name", "Unknown")).strip()[:60] or "Unknown"
        status = str(payload.get("status", "active")).strip()
        reason = str(payload.get("reason", "")).strip()
        ip_address = str(payload.get("client_ip", ""))
        save_heartbeat(name, ip_address, status, reason)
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
            save_screenshot(name, reason, timestamp, payload.get("image_base64", ""))
            ack_payload = {"ok": True}
        except ValueError as exc:
            ack_payload = {"ok": False, "error": str(exc)}
        await ws.send_json({"type": "ack", "message_id": message_id, "payload": ack_payload})

    else:
        log.warning("Unknown relayed message type: %r", msg_type)


async def config_watcher(ws: aiohttp.ClientWebSocketResponse, stop_event: asyncio.Event) -> None:
    """Notices when the (separate-process) Tkinter GUI edits the config
    file on disk and pushes the update to the relay's cache."""
    last_mtime = config_file_mtime()
    while not stop_event.is_set():
        await asyncio.sleep(CONFIG_POLL_SECONDS)
        mtime = config_file_mtime()
        if mtime != last_mtime:
            last_mtime = mtime
            try:
                await ws.send_json({"type": "config_sync", "config": load_config()})
                log.info("Pushed updated local config to relay.")
            except ConnectionError:
                return


async def run_once() -> None:
    if not RELAY_URL:
        raise RuntimeError("OFFICE_TRACKER_RELAY_URL is not set.")
    if not ADMIN_TOKEN:
        raise RuntimeError("OFFICE_TRACKER_ADMIN_TOKEN is not set.")

    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(RELAY_URL, headers=headers, heartbeat=30) as ws:
            log.info("Connected to relay at %s", RELAY_URL)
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


async def main_loop() -> None:
    initialize_database()
    asyncio.create_task(accounting_ticker())  # runs continuously, independent of relay connection
    delay = RECONNECT_MIN_DELAY
    while True:
        try:
            await run_once()
            delay = RECONNECT_MIN_DELAY  # reset backoff after a clean connection
        except Exception as exc:  # noqa: BLE001 — this loop must never die
            log.warning("Relay connection lost or failed (%s). Reconnecting in %ss.", exc, delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_DELAY)


if __name__ == "__main__":
    load_receiver_settings()
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        pass