"""Office Tracker web server — one service that replaces the old Render relay,
the desktop admin app and the admin receiver.

Run locally:   uvicorn server.app.main:app --reload --port 8000
On Render:     see render.yaml (migrations run before each start).
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, text

from .config import settings
from .db import engine, session_scope
from .models import AdminUser
from .routers import admin_api, client_api
from .security import hash_password, utcnow, validate_new_password
from .services import retention
from .services.tracker_config import get_settings_row

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("office_tracker")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
MAX_BODY_BYTES = settings.max_screenshot_bytes * 4 // 3 + 64 * 1024   # base64 screenshot + JSON envelope

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: https://res.cloudinary.com; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def bootstrap() -> None:
    """Creates the tracker settings row and — only while there are no admins
    at all — the first admin from INITIAL_ADMIN_EMAIL/INITIAL_ADMIN_PASSWORD.
    There is deliberately no hard-coded default login."""
    with session_scope() as db:
        get_settings_row(db)
        if db.scalar(select(func.count(AdminUser.id))):
            return
        email, password = settings.initial_admin_email.lower(), settings.initial_admin_password
        if not (email and password):
            log.warning("No admin account exists. Set INITIAL_ADMIN_EMAIL and INITIAL_ADMIN_PASSWORD, "
                        "or run: python -m server.scripts.create_admin")
            return
        validate_new_password(password)
        now = utcnow()
        db.add(AdminUser(email=email, password_hash=hash_password(password), created_at=now, password_changed_at=now))
        log.info("Created the first admin account (%s).", email)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        bootstrap()
    except Exception:  # noqa: BLE001 — keep serving /health so the problem is visible
        log.exception("Startup bootstrap failed (is the database reachable and migrated?)")
    task = asyncio.create_task(retention.retention_loop()) if settings.run_background_jobs else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Office Tracker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

if settings.cors_allowed_origins:
    # Off by default: the website is served from this same origin, so
    # browsers need no CORS at all. Only list origins you really need.
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_allowed_origins, allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Content-Type", "X-Requested-With"],
    )


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # HTTPS only: Render terminates TLS and forwards the original scheme.
    if settings.force_https and request.headers.get("x-forwarded-proto") == "http" and request.url.path != "/health":
        return RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)

    if request.method in ("POST", "PUT", "PATCH"):
        length = request.headers.get("content-length")
        if length is None and request.headers.get("transfer-encoding"):
            return JSONResponse({"detail": "Content-Length required"}, status_code=411)
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
            return JSONResponse({"detail": "Request body too large"}, status_code=413)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = CSP
    if settings.force_https:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path.startswith("/static/"):
        # Revalidate (cheap ETag check) so admins get new JS/CSS right after a deploy.
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(client_api.router)
app.include_router(admin_api.router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/health", include_in_schema=False)
def health() -> JSONResponse:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return JSONResponse({"ok": True, "db": "ok", "cloudinary": settings.cloudinary_configured})
    except Exception:  # noqa: BLE001
        log.exception("Health check: database unreachable")
        return JSONResponse({"ok": False, "db": "unreachable"}, status_code=503)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers={"Cache-Control": "no-cache"})
