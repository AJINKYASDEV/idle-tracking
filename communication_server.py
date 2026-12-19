#!/usr/bin/env python3
"""
Office Tracker — Communication Server (Render relay)
=======================================================

WHAT CHANGED FROM THE ORIGINAL FILE, AND WHY
---------------------------------------------
The original communication_server.py wrote every heartbeat and screenshot
straight into a local SQLite database and a local screenshots folder. That
was correct for a server that IS the admin's own machine — but the brief
for this version is explicit: this file now runs on Render, and Render
must never be the permanent database or file store. Those two goals
cannot both be true of the same file, so the SQLite/screenshot-writing
code has been MOVED, unchanged in behavior, to a new companion file,
admin_receiver.py, which you run on the admin's own machine. This file
keeps the same admin-facing config defaults and the same client-facing
request/response shapes, but its own job is now purely to relay:

    employee client --HTTP--> this relay --WebSocket--> admin_receiver.py
                                                              |
                                                    writes locally (SQLite,
                                                    screenshots folder) —
                                                    exactly as the original
                                                    save_heartbeat() /
                                                    save_screenshot() did.

Nothing this file receives is written to disk here. Everything it holds
is in memory only, for as long as a single request is in flight (a
pending-acknowledgement future) or as a small convenience cache (the
admin's last-synced config, so a client's GET /api/config doesn't have
to round-trip to the admin every time). Restarting this process loses
that cache and any in-flight requests — which is intentional: this is a
relay, not a database.

Every modification from the original file is called out below rather
than left for you to diff:
  1. Framework: http.server -> aiohttp. Plain http.server has no
     WebSocket support, and a reliable outbound-persistent-connection
     admin channel with heartbeats/reconnection/acks is not something
     to hand-roll on raw sockets for something you intend to depend on.
     aiohttp gives both regular HTTP routes and a WebSocket route in one
     server, is a single well-maintained dependency, and runs fine on
     Render.
  2. SQLite/screenshot storage: REMOVED from this file, moved verbatim
     in behavior to admin_receiver.py. This file no longer imports
     sqlite3 or writes any file to disk.
  3. Hardcoded API_TOKEN: REMOVED. The spec explicitly disallows
     hardcoded secrets. Two separate tokens are now read from
     environment variables: OFFICE_TRACKER_CLIENT_TOKEN (checked
     against employee clients' X-API-Key header) and
     OFFICE_TRACKER_ADMIN_TOKEN (checked against the admin's WebSocket
     connection). The server refuses to start meaningfully — it will
     run but reject every request — if either is unset, rather than
     silently falling back to an insecure default.
  4. Added: message ids, delivery acknowledgement round-trip, a
     bounded wait with timeout so a temporarily-disconnected admin
     doesn't hang a client forever, per-IP rate limiting, a /health
     endpoint for Render's health checks, and single-admin-connection
     handling (a new admin connection replaces an old one instead of
     both being live at once).
  5. Preserved as-is in spirit: the request/response JSON shapes for
     POST /api/heartbeat, POST /api/screenshot, and GET /api/config are
     unchanged from the original file, so client_app.py's parsing logic
     barely has to change — only its target URL and one new header.

Deploying on Render:
  - Build command:   pip install -r requirements.txt
  - Start command:   python communication_server.py
  - Required env vars (set in Render's dashboard, never in code):
      OFFICE_TRACKER_CLIENT_TOKEN   — shared secret every employee client sends
      OFFICE_TRACKER_ADMIN_TOKEN    — secret only admin_receiver.py holds
    Render supplies PORT automatically; this file reads it directly.

Run locally for testing:
    OFFICE_TRACKER_CLIENT_TOKEN=devclient OFFICE_TRACKER_ADMIN_TOKEN=devadmin \
        python3 communication_server.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import uuid
from typing import Dict, Optional

from aiohttp import WSMsgType, web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("relay")

PORT = int(os.environ.get("PORT", "8877"))
CLIENT_TOKEN = os.environ.get("OFFICE_TRACKER_CLIENT_TOKEN", "")
ADMIN_TOKEN = os.environ.get("OFFICE_TRACKER_ADMIN_TOKEN", "")

ACK_TIMEOUT_SECONDS = 10
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_HEARTBEAT_MAX = 60     # per IP per window
RATE_LIMIT_SCREENSHOT_MAX = 20    # per IP per window
RATE_LIMIT_SYNC_MAX = 120         # per IP per window (a catch-up sync is several requests)
MAX_REQUEST_BYTES = 16 * 1024 * 1024  # base64 screenshots exceed aiohttp's 1 MB default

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


# ---------------------------------------------------------------------- #
# In-memory relay state — nothing here is ever written to disk
# ---------------------------------------------------------------------- #
class RelayState:
    def __init__(self) -> None:
        self.admin_ws: Optional[web.WebSocketResponse] = None
        self.pending_acks: Dict[str, asyncio.Future] = {}
        self.cached_config: dict = dict(DEFAULT_CONFIG)
        self._rate_buckets: Dict[str, list] = {}

    def check_rate_limit(self, key: str, max_per_window: int) -> bool:
        """True if allowed, False if this key should be rejected (429)."""
        now = time.monotonic()
        bucket = self._rate_buckets.setdefault(key, [])
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)
        if len(bucket) >= max_per_window:
            return False
        bucket.append(now)
        return True

    async def relay_to_admin(self, msg_type: str, payload: dict, timeout: float = ACK_TIMEOUT_SECONDS) -> dict:
        """Forwards a message to the connected admin and waits for its ack.
        Raises RuntimeError('no_admin') or asyncio.TimeoutError on failure."""
        if self.admin_ws is None or self.admin_ws.closed:
            raise RuntimeError("no_admin")

        message_id = uuid.uuid4().hex
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self.pending_acks[message_id] = future
        envelope = {"type": msg_type, "message_id": message_id, "payload": payload}
        try:
            await self.admin_ws.send_json(envelope)
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self.pending_acks.pop(message_id, None)

    def fail_all_pending(self, reason: str) -> None:
        """Called when the admin connection drops — don't make every
        in-flight client request wait out the full timeout for nothing."""
        for message_id, future in list(self.pending_acks.items()):
            if not future.done():
                future.set_exception(RuntimeError(reason))
        self.pending_acks.clear()


STATE = RelayState()


# ---------------------------------------------------------------------- #
# Auth helpers
# ---------------------------------------------------------------------- #
def client_authorized(request: web.Request) -> bool:
    if not CLIENT_TOKEN:
        return False  # fail closed if the operator never set the token
    return request.headers.get("X-API-Key", "") == CLIENT_TOKEN


def admin_authorized(request: web.Request) -> bool:
    if not ADMIN_TOKEN:
        return False
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip() == ADMIN_TOKEN
    return request.query.get("token", "") == ADMIN_TOKEN


# ---------------------------------------------------------------------- #
# Client-facing HTTP routes
# ---------------------------------------------------------------------- #
async def handle_heartbeat(request: web.Request) -> web.Response:
    if not client_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not STATE.check_rate_limit(f"hb:{request.remote}", RATE_LIMIT_HEARTBEAT_MAX):
        return web.json_response({"error": "rate limited"}, status=429)

    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return web.json_response({"error": "bad request"}, status=400)

    payload["client_ip"] = request.remote  # network layer's view, not the client's claim
    try:
        result = await STATE.relay_to_admin("heartbeat", payload)
        return web.json_response(result)
    except RuntimeError:
        # No admin connected right now. Return the last-known config so the
        # client can keep making local decisions, but flag that this
        # heartbeat wasn't actually delivered/stored anywhere.
        return web.json_response(
            {"config": STATE.cached_config, "capture_now": False, "delivered": False},
            status=200,
        )
    except asyncio.TimeoutError:
        return web.json_response({"error": "admin did not respond in time"}, status=504)


async def handle_screenshot(request: web.Request) -> web.Response:
    if not client_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not STATE.check_rate_limit(f"ss:{request.remote}", RATE_LIMIT_SCREENSHOT_MAX):
        return web.json_response({"error": "rate limited"}, status=429)

    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return web.json_response({"error": "bad request"}, status=400)

    # Validate the image data is at least well-formed base64 before relaying
    # a potentially large blob onward — fail fast rather than tie up the
    # admin connection with garbage.
    try:
        base64.b64decode(payload.get("image_base64", ""), validate=True)
    except (ValueError, TypeError):
        return web.json_response({"error": "bad image data"}, status=400)

    try:
        result = await STATE.relay_to_admin("screenshot", payload, timeout=20)
        return web.json_response(result)
    except RuntimeError:
        return web.json_response({"error": "admin not reachable, screenshot dropped"}, status=503)
    except asyncio.TimeoutError:
        return web.json_response({"error": "admin did not acknowledge in time"}, status=504)


async def _relay_sync_request(request: web.Request, msg_type: str) -> web.Response:
    """Shared by the two sync routes. Unlike heartbeats there's no useful
    fallback answer without the admin — the client keeps its data locally
    and retries — so a missing admin is a plain 503."""
    if not client_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if not STATE.check_rate_limit(f"sync:{request.remote}", RATE_LIMIT_SYNC_MAX):
        return web.json_response({"error": "rate limited"}, status=429)

    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return web.json_response({"error": "bad request"}, status=400)
    if not payload.get("device_id"):
        return web.json_response({"error": "device_id required"}, status=400)

    payload["client_ip"] = request.remote
    try:
        result = await STATE.relay_to_admin(msg_type, payload, timeout=20)
        return web.json_response(result)
    except RuntimeError:
        return web.json_response({"error": "admin not reachable"}, status=503)
    except asyncio.TimeoutError:
        return web.json_response({"error": "admin did not respond in time"}, status=504)


async def handle_sync_status(request: web.Request) -> web.Response:
    """Step 1 of a client sync: how far does the admin's data for this device go?"""
    return await _relay_sync_request(request, "sync_status")


async def handle_sync_upload(request: web.Request) -> web.Response:
    """Step 2 of a client sync: the rows after that point."""
    return await _relay_sync_request(request, "sync_upload")


async def handle_get_config(request: web.Request) -> web.Response:
    if not client_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    return web.json_response({"config": STATE.cached_config})


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "admin_connected": STATE.admin_ws is not None})


# ---------------------------------------------------------------------- #
# Admin-facing WebSocket route (outbound connection FROM admin_receiver.py)
# ---------------------------------------------------------------------- #
async def handle_admin_ws(request: web.Request) -> web.WebSocketResponse:
    if not admin_authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)

    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=16 * 1024 * 1024)
    await ws.prepare(request)

    if STATE.admin_ws is not None and not STATE.admin_ws.closed:
        log.info("New admin connection replacing an existing one.")
        await STATE.admin_ws.close(code=4000, message=b"replaced by new admin connection")
    STATE.admin_ws = ws
    log.info("Admin connected.")

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                msg_type = data.get("type")
                if msg_type == "ack":
                    message_id = data.get("message_id")
                    future = STATE.pending_acks.get(message_id)
                    if future is not None and not future.done():
                        future.set_result(data.get("payload", {}))
                elif msg_type == "config_sync":
                    new_config = data.get("config")
                    if isinstance(new_config, dict):
                        STATE.cached_config = new_config
                        log.info("Config cache updated from admin.")
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE, WSMsgType.CLOSING):
                break
    finally:
        if STATE.admin_ws is ws:
            STATE.admin_ws = None
            STATE.fail_all_pending("admin disconnected")
            log.info("Admin disconnected.")

    return ws


def build_app() -> web.Application:
    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.router.add_post("/api/heartbeat", handle_heartbeat)
    app.router.add_post("/api/screenshot", handle_screenshot)
    app.router.add_post("/api/sync/status", handle_sync_status)
    app.router.add_post("/api/sync/upload", handle_sync_upload)
    app.router.add_get("/api/config", handle_get_config)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ws/admin", handle_admin_ws)
    return app


def main() -> None:
    if not CLIENT_TOKEN:
        log.warning("OFFICE_TRACKER_CLIENT_TOKEN is not set — all client requests will be rejected (401).")
    if not ADMIN_TOKEN:
        log.warning("OFFICE_TRACKER_ADMIN_TOKEN is not set — the admin connection will be rejected (401).")
    log.info("Starting relay on 0.0.0.0:%s", PORT)
    web.run_app(build_app(), host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
