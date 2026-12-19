#!/usr/bin/env python3
"""
Office Tracker — Employee Client
=================================

You type your name exactly once, on this machine's very first run. After
that the app launches itself at every Windows login, stays minimized, and
works out Active / Idle / Off Hours on its own from the clock and the
office hours the admin configures. There is no Start or Stop button.

What it does:
  - Watches for mouse/keyboard *activity* only — never keystroke content,
    never which key, never where you clicked.
  - Checks the title of the focused window against keyword lists the admin
    manages (distraction sites count as Idle; work apps are noted as the
    reason while Active).
  - Apps on the admin's "never track" list (WhatsApp by default) are never
    inspected, and no screenshot is ever taken while one is focused.
  - Only inspects anything between the configured office hours.
  - Takes a screenshot ONLY when the admin explicitly requests one from the
    website. There are no automatic screenshots. The image is uploaded right
    away and deleted from this machine once the upload succeeds.
  - Sends a heartbeat (status, reason, today's active/idle totals) every few
    seconds, and keeps a full local copy of everything it tracks in
    ~/.office_tracker_client/client_data.db, so nothing is lost while the
    server is unreachable (or asleep — the Render free tier spins down) or
    while this laptop is still waiting for the admin to approve it.

Everything this app reports is visible to you, live, in its own window
(open it from the taskbar): the status line and activity log show exactly
what was just sent, including every screenshot request.

Dependencies:
    pip install pynput Pillow

Run with:
    python client_app.py
"""

from __future__ import annotations

import base64
import ctypes
import datetime as dt
import json
import os
import platform
import random
import re
import sqlite3
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from tkinter import messagebox, scrolledtext, ttk
from typing import Iterator, List, Optional, Tuple

try:
    from pynput import keyboard, mouse
except ImportError:
    keyboard = None  # type: ignore[assignment]
    mouse = None  # type: ignore[assignment]

try:
    from PIL import ImageGrab
except ImportError:
    ImageGrab = None  # type: ignore[assignment]

# The ONLY deployment-specific value baked into the build: where the server
# lives. No access keys or passwords — each laptop gets its own token from
# the server and the admin approves it on the website. The environment
# variable override is for local testing.
DEFAULT_SERVER_URL = "https://office-tracker-web.onrender.com"
SERVER_URL = os.environ.get("OFFICE_TRACKER_SERVER_URL", DEFAULT_SERVER_URL).rstrip("/")
CLIENT_VERSION = "2.0.0"

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".office_tracker_client")
CONFIG_FILE = os.path.join(CONFIG_DIR, "client_config.json")
CLIENT_DB_FILE = os.path.join(CONFIG_DIR, "client_data.db")
UPLOAD_QUEUE_DIR = os.path.join(CONFIG_DIR, "upload_queue")

HEARTBEAT_EVERY_N_POLLS = 5        # heartbeat every 5 seconds
POLL_INTERVAL_MS = 1000
HTTP_TIMEOUT_SECONDS = 15          # long enough for a sleeping Render instance to start answering
UPLOAD_TIMEOUT_SECONDS = 30
SYNC_BATCH_SIZE = 500              # status events per upload request
SYNC_EVERY_N_HEARTBEATS = 12       # safety-net catch-up sync about once a minute
MAX_ACCOUNTED_GAP_SECONDS = 5      # don't credit sleep/hibernate gaps as active/idle time
BACKOFF_BASE_SECONDS = 5
BACKOFF_MAX_SECONDS = 300
PENDING_RETRY_SECONDS = 30         # how often to check whether the admin has approved us
REVOKED_RETRY_SECONDS = 300
JPEG_QUALITY = 80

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
}

STATUS_DISPLAY = {
    "active": ("Active", "#2f9e44"),
    "idle": ("Idle", "#e8590c"),
    "off_hours": ("Off Hours", "#1971c2"),
    "not_configured": ("Not set up yet", "#555555"),
}


# ---------------------------------------------------------------------- #
# Platform helpers
# ---------------------------------------------------------------------- #
def get_active_window_title() -> Optional[str]:
    """Best-effort fetch of the foreground window's title; never raises."""
    system = platform.system()
    try:
        if system == "Windows":
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return None
            buff = ctypes.create_unicode_buffer(length + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buff, length + 1)
            return buff.value or None

        if system == "Darwin":
            try:
                from AppKit import NSWorkspace
            except ImportError:
                return None
            active_app = NSWorkspace.sharedWorkspace().activeApplication()
            return active_app.get("NSApplicationName") if active_app else None

        if system == "Linux":
            try:
                from Xlib import display
            except ImportError:
                return None
            d = display.Display()
            root = d.screen().root
            net_active = d.intern_atom("_NET_ACTIVE_WINDOW")
            prop = root.get_full_property(net_active, 0)
            if prop is None or not prop.value:
                return None
            window = d.create_resource_object("window", prop.value[0])
            net_wm_name = d.intern_atom("_NET_WM_NAME")
            name_prop = window.get_full_property(net_wm_name, 0)
            if name_prop is not None and name_prop.value:
                value = name_prop.value
                return value.decode("utf-8") if isinstance(value, bytes) else value
            return window.get_wm_name()
    except Exception:
        return None
    return None


def match_keyword(title: Optional[str], keywords: List[str]) -> Optional[str]:
    if not title:
        return None
    lowered = title.lower()
    for kw in keywords:
        kw = kw.strip().lower()
        if kw and kw in lowered:
            return kw
    return None


def parse_hhmm_to_minutes(text: str) -> Optional[int]:
    try:
        hh, mm = text.strip().split(":")
        return int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        return None


def load_client_config() -> dict:
    """Only the employee's name is kept from older installs; any saved
    host/port/access key from the old relay setup is ignored."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                return {"name": str(json.load(fh).get("name", ""))}
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    return {"name": ""}


def save_client_config(cfg: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump({"name": cfg["name"]}, fh, indent=2)


def server_url_is_safe(url: str) -> bool:
    """HTTPS only — plain HTTP is allowed solely for a server on this machine."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")


AUTOSTART_APP_NAME = "OfficeTrackerClient"


def register_windows_autostart(app_name: str = AUTOSTART_APP_NAME) -> None:
    """Best-effort: add this app to HKCU\\...\\Run so it launches at login.

    Windows-only; silently does nothing elsewhere. Never raises — a failure
    here (e.g. restricted permissions) shouldn't stop the app from running,
    it just means the admin/IT should set up a Startup shortcut manually.
    """
    if platform.system() != "Windows":
        return
    try:
        import winreg
    except ImportError:
        return

    try:
        if getattr(sys, "frozen", False):
            # Running as a PyInstaller --windowed exe: point straight at it.
            command = f'"{sys.executable}"'
        else:
            # Running as a plain .py script: prefer pythonw.exe (no console).
            python_dir = os.path.dirname(sys.executable)
            pythonw = os.path.join(python_dir, "pythonw.exe")
            interpreter = pythonw if os.path.exists(pythonw) else sys.executable
            script_path = os.path.abspath(__file__)
            command = f'"{interpreter}" "{script_path}"'

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
        )
        try:
            existing, _ = winreg.QueryValueEx(key, app_name)
        except FileNotFoundError:
            existing = None
        if existing != command:
            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, command)
        winreg.CloseKey(key)
    except OSError:
        pass


def utc_now_iso() -> str:
    """Naive UTC ISO timestamp — the server stores every time in UTC."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


# ---------------------------------------------------------------------- #
# Local store — this machine's own full copy of everything it tracks
# ---------------------------------------------------------------------- #
class ClientStore:
    """SQLite database on the employee's machine: status history and daily
    active/idle totals (kept permanently, synced to the server by position),
    plus a short-lived queue of screenshots waiting to be uploaded.

    Every connection is short-lived and guarded by one lock, so the Tk
    thread (poll loop) and the background network threads can share it."""

    def __init__(self, path: str = CLIENT_DB_FILE) -> None:
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS status_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    reason TEXT
                );
                CREATE TABLE IF NOT EXISTS daily_totals (
                    day TEXT PRIMARY KEY,
                    active_seconds REAL DEFAULT 0,
                    idle_seconds REAL DEFAULT 0
                );
                -- Screenshots waiting for upload. AUTOINCREMENT so an id is
                -- never reused after a row is deleted: the server uses
                -- (device, id) to recognise a retried upload.
                CREATE TABLE IF NOT EXISTS upload_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capture_request_id INTEGER,
                    timestamp TEXT NOT NULL,
                    reason TEXT,
                    file_path TEXT NOT NULL
                );
                """
            )
            row = conn.execute("SELECT value FROM meta WHERE key = 'device_id'").fetchone()
            if row is None:
                self.device_uid = uuid.uuid4().hex
                conn.execute("INSERT INTO meta (key, value) VALUES ('device_id', ?)", (self.device_uid,))
            else:
                self.device_uid = row["value"]

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    # -- meta (device identity, token, cached config) --
    def get_meta(self, key: str) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: Optional[str]) -> None:
        with self._conn() as conn:
            if value is None:
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    def new_device_uid(self) -> str:
        """Only used if the server says this id is already registered but we
        lost its token — start over as a fresh registration."""
        self.device_uid = uuid.uuid4().hex
        self.set_meta("device_id", self.device_uid)
        return self.device_uid

    # -- status history and totals --
    def last_event(self) -> Optional[dict]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM status_events ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def record_event(self, from_status: str, to_status: str, reason: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO status_events (timestamp, from_status, to_status, reason) VALUES (?, ?, ?, ?)",
                (utc_now_iso(), from_status, to_status, reason),
            )

    def add_time(self, day: str, status: str, seconds: float) -> None:
        if seconds <= 0 or status not in ("active", "idle"):
            return
        active, idle = (seconds, 0.0) if status == "active" else (0.0, seconds)
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO daily_totals (day, active_seconds, idle_seconds) VALUES (?, ?, ?)
                   ON CONFLICT(day) DO UPDATE SET
                       active_seconds = active_seconds + excluded.active_seconds,
                       idle_seconds = idle_seconds + excluded.idle_seconds""",
                (day, active, idle),
            )

    def totals_for(self, day: str) -> Tuple[float, float]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT active_seconds, idle_seconds FROM daily_totals WHERE day = ?", (day,)
            ).fetchone()
        return (row["active_seconds"], row["idle_seconds"]) if row else (0.0, 0.0)

    def events_after(self, last_id: int, limit: int) -> List[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM status_events WHERE id > ? ORDER BY id LIMIT ?", (last_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def daily_totals_since(self, day: Optional[str]) -> List[dict]:
        """Inclusive of `day` itself — the server's last-known day may only
        have been partially synced, so it's always re-sent."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM daily_totals WHERE day >= ? ORDER BY day", (day or "",),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- screenshot upload queue --
    def queue_screenshot(self, capture_request_id: Optional[int], timestamp: str, reason: str, file_path: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO upload_queue (capture_request_id, timestamp, reason, file_path) VALUES (?, ?, ?, ?)",
                (capture_request_id, timestamp, reason, file_path),
            )
            return int(cur.lastrowid)

    def queued_screenshots(self) -> List[dict]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM upload_queue ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def drop_screenshot(self, shot: dict) -> None:
        """Called once the server has the image (or rejected it for good)."""
        with self._conn() as conn:
            conn.execute("DELETE FROM upload_queue WHERE id = ?", (shot["id"],))
        try:
            os.remove(shot["file_path"])
        except OSError:
            pass


# ---------------------------------------------------------------------- #
# Global mouse/keyboard activity watcher
# ---------------------------------------------------------------------- #
class ActivityMonitor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_active = dt.datetime.now()
        self._mouse_listener = None
        self._keyboard_listener = None

    def _touch(self, *_args, **_kwargs) -> None:
        with self._lock:
            self._last_active = dt.datetime.now()

    def start(self) -> None:
        if keyboard is None or mouse is None:
            raise RuntimeError("pynput is not installed. Run: pip install pynput")
        self._mouse_listener = mouse.Listener(
            on_move=self._touch, on_click=self._touch, on_scroll=self._touch
        )
        self._keyboard_listener = keyboard.Listener(on_press=self._touch)
        self._mouse_listener.start()
        self._keyboard_listener.start()

    def stop(self) -> None:
        if self._mouse_listener is not None:
            self._mouse_listener.stop()
            self._mouse_listener = None
        if self._keyboard_listener is not None:
            self._keyboard_listener.stop()
            self._keyboard_listener = None

    def seconds_since_active(self) -> float:
        with self._lock:
            return (dt.datetime.now() - self._last_active).total_seconds()


class ServerUnreachable(Exception):
    """Network error, timeout, or a 5xx while the server is starting up."""


# ---------------------------------------------------------------------- #
# Networking — no Tk here; runs on background threads and reports back
# through callbacks the UI provides (which must be thread-safe).
# ---------------------------------------------------------------------- #
class ServerLink:
    """Everything that talks to the server: registration, heartbeat,
    catch-up sync, screenshot capture/upload, and retry with backoff."""

    def __init__(self, store: ClientStore, get_state, on_log, on_connection) -> None:
        self.store = store
        self.get_state = get_state          # () -> (name, status, reason)
        self.on_log = on_log                # (text) -> None
        self.on_connection = on_connection  # (text, color) -> None
        self.config = self._load_cached_config()

        self._net_lock = threading.Lock()
        self._upload_lock = threading.Lock()
        self._failures = 0
        self._retry_at = 0.0
        self._last_state = ""
        self.needs_sync = True              # always reconcile once at startup
        self._heartbeats_since_sync = 0
        self._sync_error_logged = False

    # -- config cache: keeps the admin's office hours/keywords across restarts --
    def _load_cached_config(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        try:
            cfg.update(json.loads(self.store.get_meta("config") or "{}"))
        except (ValueError, TypeError):
            pass
        return cfg

    def _apply_config(self, cfg: dict) -> None:
        merged = dict(self.config)
        for key in DEFAULT_CONFIG:
            if key in cfg:
                merged[key] = cfg[key]
        merged["idle_threshold_seconds"] = int(merged["idle_threshold_seconds"])
        if merged != self.config:
            self.config = merged
            self.store.set_meta("config", json.dumps(merged))

    # -- HTTP --
    def _request(self, method: str, path: str, payload: Optional[dict] = None,
                 timeout: float = HTTP_TIMEOUT_SECONDS, auth: bool = True) -> Tuple[int, dict, dict]:
        """Returns (status, json body, headers) for any HTTP answer, including
        4xx. Raises ServerUnreachable for network errors and 5xx."""
        headers = {"Content-Type": "application/json", "User-Agent": f"OfficeTrackerClient/{CLIENT_VERSION}"}
        token = self.store.get_meta("device_token") if auth else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else b"{}"
        request = urllib.request.Request(SERVER_URL + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, _json_body(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            body = _json_body(exc.read())
            if exc.code >= 500:
                raise ServerUnreachable(f"server error {exc.code}") from exc
            return exc.code, body, dict(exc.headers or {})
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ServerUnreachable(str(getattr(exc, "reason", exc))) from exc

    # -- backoff --
    def ready(self) -> bool:
        return time.monotonic() >= self._retry_at

    def _backoff(self, seconds: Optional[float] = None) -> float:
        if seconds is None:
            self._failures += 1
            seconds = min(BACKOFF_BASE_SECONDS * 2 ** (self._failures - 1), BACKOFF_MAX_SECONDS)
            seconds *= random.uniform(0.8, 1.2)   # jitter so a whole office doesn't retry in lockstep
        self._retry_at = time.monotonic() + seconds
        return seconds

    def _ok(self) -> None:
        self._failures = 0
        self._retry_at = 0.0

    def _state(self, key: str, text: str, color: str, log: Optional[str] = None) -> None:
        self.on_connection(text, color)
        if log and key != self._last_state:
            self.on_log(log)
        self._last_state = key

    # -- main cycle, called every 5 s from a background thread --
    def cycle(self) -> None:
        if not self._net_lock.acquire(blocking=False):
            return   # previous cycle still running (e.g. waiting on a cold start)
        try:
            if not self.store.get_meta("device_token") and not self._register():
                return
            if not self._heartbeat():
                return
            self._heartbeats_since_sync += 1
            if self.needs_sync or self._heartbeats_since_sync >= SYNC_EVERY_N_HEARTBEATS:
                self.sync()
            if self.store.queued_screenshots():
                self.flush_uploads()
        except ServerUnreachable as exc:
            wait = self._backoff()
            self.needs_sync = True
            self._state("unreachable", f"Server unreachable — retrying in {int(wait)} s (data kept locally)", "#e03131",
                        log=f"Server unreachable ({exc}); data is kept locally and sent when it's back.")
        finally:
            self._net_lock.release()

    def _register(self) -> bool:
        name, _status, _reason = self.get_state()
        code, body, _ = self._request("POST", "/api/client/register", {
            "device_uid": self.store.device_uid, "name": name, "client_version": CLIENT_VERSION,
        }, auth=False)
        if code == 201 and body.get("device_token"):
            self.store.set_meta("device_token", body["device_token"])
            self._ok()
            self.on_log("Registered with the server. Waiting for the admin to approve this laptop.")
            return True
        if code == 409:
            self.store.new_device_uid()
            self._backoff(PENDING_RETRY_SECONDS)
            return False
        self._handle_http_error(code, body, "register")
        return False

    def _heartbeat(self) -> bool:
        name, status, reason = self.get_state()
        today = dt.date.today().isoformat()
        active, idle = self.store.totals_for(today)
        code, body, headers = self._request("POST", "/api/client/heartbeat", {
            "status": status, "reason": reason, "day": today,
            "today_active_seconds": round(active, 1), "today_idle_seconds": round(idle, 1),
            "client_version": CLIENT_VERSION,
        })
        if code != 200:
            self._handle_http_error(code, body, "heartbeat", headers)
            return False
        self._ok()
        self._apply_config(body.get("config") or {})
        self._state("connected", "Connected", "#2f9e44", log="Connected to the server.")
        if body.get("capture_now") and body.get("capture_request_id"):
            threading.Thread(target=self.capture, args=(int(body["capture_request_id"]),), daemon=True).start()
        return True

    def _handle_http_error(self, code: int, body: dict, what: str, headers: Optional[dict] = None) -> None:
        detail = str(body.get("detail", ""))
        self.needs_sync = True
        if code == 403 and detail == "pending_approval":
            self._backoff(PENDING_RETRY_SECONDS)
            self._state("pending", "Waiting for admin approval (data kept locally)", "#f08c00",
                        log="This laptop is waiting for the admin to approve it. Tracking continues locally.")
        elif code == 403:
            self._backoff(REVOKED_RETRY_SECONDS)
            self._state("revoked", "This laptop was revoked by the admin", "#e03131",
                        log="The admin has revoked this laptop; nothing is being sent.")
        elif code == 401:
            # The server doesn't know our token (e.g. the registration was
            # rejected): register again on the next cycle.
            self.store.set_meta("device_token", None)
            self._backoff(60)
            self._state("unknown", "Not registered — registering again", "#f08c00",
                        log="The server didn't recognise this laptop; registering again.")
        elif code == 429:
            retry = (headers or {}).get("Retry-After", "")
            self._backoff(float(retry) if retry.isdigit() else None)
            self._state("limited", "Rate limited — retrying", "#f08c00")
        else:
            self._backoff()
            self._state(f"http{code}", f"Server rejected {what} ({code})", "#e03131", log=f"Server rejected {what}: {code} {detail}")

    # -- catch-up sync --
    def sync(self) -> None:
        """Brings the server's copy of this laptop's data up to date:
          1. ask the server how far its data for this device goes;
          2. send only what comes after that point.
        The server stores synced rows idempotently, so an interrupted sync
        simply resumes from the server's new position next time."""
        self.needs_sync = False   # anything recorded while syncing sets it again
        self._heartbeats_since_sync = 0
        try:
            code, mark, headers = self._request("POST", "/api/client/sync/status")
            if code != 200:
                self._handle_http_error(code, mark, "sync", headers)
                return
            last_event_id = int(mark.get("last_event_id") or 0)
            last_totals_day = mark.get("last_totals_day")

            events_sent = 0
            totals = [
                {"day": t["day"], "active_seconds": round(t["active_seconds"], 1), "idle_seconds": round(t["idle_seconds"], 1)}
                for t in self.store.daily_totals_since(last_totals_day)
            ]
            while True:
                events = self.store.events_after(last_event_id, SYNC_BATCH_SIZE)
                if not events and not totals:
                    break
                payload = {
                    "events": [{"id": e["id"], "timestamp": e["timestamp"], "from_status": e["from_status"],
                                "to_status": e["to_status"], "reason": e["reason"] or ""}
                               for e in events if e["to_status"] in ("active", "idle", "off_hours")],
                    "daily_totals": totals,
                }
                code, reply, headers = self._request("POST", "/api/client/sync/upload", payload)
                if code != 200 or not reply.get("ok"):
                    self._handle_http_error(code, reply, "sync upload", headers)
                    return
                totals = []   # only needs sending once per sync
                if not events:
                    break
                events_sent += len(events)
                last_event_id = events[-1]["id"]
                if len(events) < SYNC_BATCH_SIZE:
                    break
        except ServerUnreachable:
            self.needs_sync = True
            raise
        self._sync_error_logged = False
        if events_sent:
            self.on_log(f"Synced with the server (it had data up to {mark.get('last_event_time') or 'nothing yet'}): "
                        f"sent {events_sent} status change(s).")

    # -- on-demand screenshots --
    def capture(self, request_id: int) -> None:
        """Runs on its own thread when a heartbeat reply carries capture_now.
        Never captures while a privacy-excluded window is focused."""
        try:
            title = get_active_window_title()
            if match_keyword(title, self.config.get("privacy_excluded_keywords", [])) is not None:
                self._report_capture(request_id, "skipped_private", "A private window was focused.")
                self.on_log("Admin requested a screenshot — skipped because a private window is focused.")
                return
            if ImageGrab is None:
                self._report_capture(request_id, "failed", "Pillow is not installed on this laptop.")
                self.on_log("Admin requested a screenshot — Pillow is not installed, so none was taken.")
                return

            timestamp = utc_now_iso()
            os.makedirs(UPLOAD_QUEUE_DIR, exist_ok=True)
            file_path = os.path.join(UPLOAD_QUEUE_DIR, f"{re.sub(r'[^0-9A-Za-z]', '', timestamp)}_{request_id}.jpg")
            try:
                ImageGrab.grab().convert("RGB").save(file_path, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            except Exception as exc:  # noqa: BLE001 — screen capture can fail many ways per-OS
                self._report_capture(request_id, "failed", f"Capture failed: {exc}"[:250])
                self.on_log(f"Admin requested a screenshot — capture failed: {exc}")
                return
            self.store.queue_screenshot(request_id, timestamp, "Manual (admin request)", file_path)
            self.on_log("Admin requested a screenshot — taken, uploading now.")
            self.flush_uploads()
        except ServerUnreachable as exc:
            self.on_log(f"Screenshot upload postponed ({exc}); it will be retried.")

    def _report_capture(self, request_id: int, result: str, detail: str) -> None:
        try:
            self._request("POST", f"/api/client/captures/{request_id}/result", {"result": result, "detail": detail})
        except ServerUnreachable:
            pass   # the request will simply time out on the server side

    def flush_uploads(self) -> None:
        """Uploads every queued screenshot. Each is deleted from this machine
        once the server has it (or rejects it as invalid). On a network
        error it stays queued and is retried on a later cycle."""
        if not self._upload_lock.acquire(blocking=False):
            return
        try:
            for shot in self.store.queued_screenshots():
                try:
                    with open(shot["file_path"], "rb") as fh:
                        image_b64 = base64.b64encode(fh.read()).decode("ascii")
                except OSError:
                    self.store.drop_screenshot(shot)   # file vanished; nothing to send
                    continue
                code, body, _ = self._request("POST", "/api/client/screenshots", {
                    "client_shot_id": shot["id"], "capture_request_id": shot["capture_request_id"],
                    "reason": shot["reason"] or "", "taken_at": shot["timestamp"], "image_base64": image_b64,
                }, timeout=UPLOAD_TIMEOUT_SECONDS)
                if code == 200:
                    self.store.drop_screenshot(shot)
                    self.on_log("Screenshot delivered to the admin and removed from this laptop.")
                elif code in (400, 404, 413, 422):
                    self.store.drop_screenshot(shot)   # will never be accepted; don't retry forever
                    self.on_log(f"Screenshot rejected by the server ({code}); discarded.")
                else:
                    break   # 401/403/429: try again on a later cycle
        finally:
            self._upload_lock.release()


def _json_body(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8") or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


# ---------------------------------------------------------------------- #
# Main app
# ---------------------------------------------------------------------- #
class ClientApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Office Tracker — Employee")
        self.geometry("560x480")
        self.minsize(500, 420)

        register_windows_autostart()

        self.monitor = ActivityMonitor()
        self.store = ClientStore()
        self.tracking = False
        self.employee_name = ""
        self.current_status = "not_configured"
        self.current_reason = ""
        self._poll_job: Optional[str] = None
        self._polls_since_heartbeat = 0
        self._last_poll_monotonic: Optional[float] = None

        self.link = ServerLink(
            self.store,
            get_state=lambda: (self.employee_name, self.current_status, self.current_reason),
            on_log=lambda text: self.after(0, self._log_event, text),
            on_connection=lambda text, color: self.after(0, self._set_connection_label, text, color),
        )

        saved = load_client_config()
        already_configured = bool(saved.get("name"))
        self._build_layout(saved, already_configured)

        if not server_url_is_safe(SERVER_URL):
            self._log_event(f"Refusing to use {SERVER_URL}: the server must use HTTPS.")
            self._set_connection_label("Server address is not HTTPS — nothing will be sent", "#e03131")

        if already_configured:
            # Returning machine: no setup needed, no button to press — just
            # start running, and don't grab focus/attention on login.
            self._launch_monitoring(saved["name"])
            self.after(300, self.iconify)

    # ------------------------------------------------------------------ #
    # UI
    # ------------------------------------------------------------------ #
    def _build_layout(self, saved: dict, already_configured: bool) -> None:
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)

        setup = ttk.LabelFrame(root, text="Setup", padding=10)
        setup.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        setup.columnconfigure(1, weight=1)

        ttk.Label(setup, text="Your name:").grid(row=0, column=0, sticky="e", pady=4)
        self.name_var = tk.StringVar(value=saved.get("name", ""))
        self.name_entry = ttk.Entry(setup, textvariable=self.name_var)
        self.name_entry.grid(row=0, column=1, sticky="ew", padx=(6, 0), pady=4)
        self.name_entry.bind("<Return>", lambda _e: self._begin_from_setup())

        self.setup_btn = ttk.Button(setup, text="Save & Begin", command=self._begin_from_setup)
        self.setup_btn.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))

        ttk.Label(
            root,
            text=(
                "This runs automatically between the office's configured hours — there's no "
                "manual start/stop. Screenshots are only taken when the admin requests one, "
                "never while a private app is focused, and each request is shown in the log below."
            ),
            font=("Segoe UI", 8), foreground="#666666", wraplength=520, justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(0, 10))

        status_frame = ttk.LabelFrame(root, text="Status", padding=10)
        status_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        status_frame.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(value="Not set up yet")
        self.status_label = tk.Label(
            status_frame, textvariable=self.status_var, font=("Segoe UI", 16, "bold"), fg="#555555",
        )
        self.status_label.grid(row=0, column=0, sticky="w")

        self.connection_var = tk.StringVar(value="Not connected")
        self.connection_label = tk.Label(
            status_frame, textvariable=self.connection_var, font=("Segoe UI", 9), fg="#868e96",
        )
        self.connection_label.grid(row=1, column=0, sticky="w", pady=(2, 0))

        log_frame = ttk.LabelFrame(root, text="Activity Log", padding=10)
        log_frame.grid(row=3, column=0, sticky="nsew")
        root.rowconfigure(3, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log_text = scrolledtext.ScrolledText(
            log_frame, height=10, wrap="word", state="disabled", font=("Consolas", 9),
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")

        if already_configured:
            self._lock_setup_fields()

    def _lock_setup_fields(self) -> None:
        self.name_entry.configure(state="disabled")
        self.setup_btn.grid_remove()

    def _log_event(self, text: str) -> None:
        timestamp = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {text}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_connection_label(self, text: str, color: str) -> None:
        self.connection_var.set(text)
        self.connection_label.configure(fg=color)

    # ------------------------------------------------------------------ #
    # Tracking lifecycle — autonomous, clock-driven, no user control
    # ------------------------------------------------------------------ #
    def _begin_from_setup(self) -> None:
        """One-time setup: only used the very first time this app runs on a
        machine. After this the app runs itself off the clock."""
        name = self.name_var.get().strip()
        if not name:
            messagebox.showwarning("Name required", "Please enter your name before continuing.")
            return
        if len(name) > 120:
            messagebox.showwarning("Name too long", "Please use at most 120 characters.")
            return
        if keyboard is None or mouse is None:
            messagebox.showerror("Missing dependency", "pynput is not installed. Run: pip install pynput")
            return

        save_client_config({"name": name})
        self._lock_setup_fields()
        self._launch_monitoring(name)

    def _launch_monitoring(self, name: str) -> None:
        """Starts the always-on background loop for as long as the app runs.
        What counts as Active/Idle/Off Hours is decided by the clock and the
        admin's settings, never by anything the employee clicks."""
        try:
            self.monitor.start()
        except RuntimeError as exc:
            messagebox.showerror("Missing dependency", str(exc))
            return

        self.employee_name = name
        self.tracking = True
        # Continue from the last status stored locally, so the first change
        # this session is recorded with the right "from" status ("-" on a
        # brand-new install).
        last = self.store.last_event()
        self.current_status = last["to_status"] if last else "-"
        self.current_reason = (last["reason"] or "") if last else ""
        self._polls_since_heartbeat = HEARTBEAT_EVERY_N_POLLS  # send one right away

        self._log_event(f"Running automatically as '{name}'. No manual start/stop — the clock decides.")
        self._poll()

    def _shutdown_monitoring(self) -> None:
        """Only called when the app process itself is ending (e.g. logging
        off or shutting down the laptop) — never as a user-facing 'stop'."""
        if not self.tracking:
            return
        self.tracking = False
        self.monitor.stop()
        if self._poll_job is not None:
            self.after_cancel(self._poll_job)
            self._poll_job = None
        self._log_event("Shutting down (laptop/session ending).")

    def _poll(self) -> None:
        if not self.tracking:
            return

        now = dt.datetime.now()
        config = self.link.config

        # Credit the time since the last poll to the status we were in during
        # it — counted here, locally, so it's accurate even while offline.
        now_monotonic = time.monotonic()
        if self._last_poll_monotonic is not None:
            elapsed = min(now_monotonic - self._last_poll_monotonic, MAX_ACCOUNTED_GAP_SECONDS)
            self.store.add_time(now.date().isoformat(), self.current_status, elapsed)
        self._last_poll_monotonic = now_monotonic

        current_minutes = now.hour * 60 + now.minute
        work_start = parse_hhmm_to_minutes(config["work_start"]) or 600
        work_end = parse_hhmm_to_minutes(config["work_end"]) or 1080
        within_hours = work_start <= current_minutes < work_end

        if not within_hours:
            new_status, new_reason = "off_hours", ""
        else:
            idle_for = self.monitor.seconds_since_active()
            inactivity_idle = idle_for >= config["idle_threshold_seconds"]

            title = get_active_window_title()
            if match_keyword(title, config["privacy_excluded_keywords"]) is not None:
                # Never inspected for distraction/working content.
                distraction_hit = working_hit = None
            else:
                distraction_hit = match_keyword(title, config["distraction_keywords"])
                working_hit = match_keyword(title, config["working_keywords"]) if not inactivity_idle else None

            if inactivity_idle or distraction_hit is not None:
                new_status = "idle"
                new_reason = f"Distraction: {distraction_hit}" if distraction_hit else "Inactivity"
            else:
                new_status = "active"
                new_reason = f"Working: {working_hit}" if working_hit else ""

        if new_status != self.current_status or new_reason != self.current_reason:
            label = STATUS_DISPLAY.get(new_status, (new_status, "#555555"))[0]
            suffix = f" ({new_reason})" if new_reason else ""
            self._log_event(f"Status -> {label}{suffix}")
            self.store.record_event(self.current_status, new_status, new_reason)
            self.link.needs_sync = True

        self.current_status, self.current_reason = new_status, new_reason
        self._update_status_label()

        self._polls_since_heartbeat += 1
        if self._polls_since_heartbeat >= HEARTBEAT_EVERY_N_POLLS and server_url_is_safe(SERVER_URL):
            self._polls_since_heartbeat = 0
            if self.link.ready():
                threading.Thread(target=self.link.cycle, daemon=True).start()

        self._poll_job = self.after(POLL_INTERVAL_MS, self._poll)

    def _update_status_label(self) -> None:
        text, color = STATUS_DISPLAY.get(self.current_status, ("Unknown", "#555555"))
        if self.current_status == "idle" and self.current_reason:
            text = f"Idle — {self.current_reason}"
        self.status_var.set(text)
        self.status_label.configure(fg=color)

    def on_close(self) -> None:
        if self.tracking:
            self._shutdown_monitoring()
        self.destroy()


def main() -> None:
    app = ClientApp()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()


if __name__ == "__main__":
    main()
