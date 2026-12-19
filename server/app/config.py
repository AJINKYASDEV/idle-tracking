"""All configuration comes from environment variables — nothing secret
lives in source. See .env.example at the repo root for the full list."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    try:
        return int(raw) if raw else default
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # MySQL
    db_host: str = field(default_factory=lambda: _env("DB_HOST", "127.0.0.1"))
    db_port: int = field(default_factory=lambda: _env_int("DB_PORT", 3306))
    db_user: str = field(default_factory=lambda: _env("DB_USER"))
    db_password: str = field(default_factory=lambda: _env("DB_PASSWORD"))
    db_name: str = field(default_factory=lambda: _env("DB_NAME", "office_tracker"))
    db_ssl: bool = field(default_factory=lambda: _env_bool("DB_SSL", False))
    db_ssl_ca: str = field(default_factory=lambda: _env("DB_SSL_CA"))
    db_pool_size: int = field(default_factory=lambda: _env_int("DB_POOL_SIZE", 5))

    # Cloudinary
    cloudinary_cloud_name: str = field(default_factory=lambda: _env("CLOUDINARY_CLOUD_NAME"))
    cloudinary_api_key: str = field(default_factory=lambda: _env("CLOUDINARY_API_KEY"))
    cloudinary_api_secret: str = field(default_factory=lambda: _env("CLOUDINARY_API_SECRET"))
    cloudinary_folder: str = field(default_factory=lambda: _env("CLOUDINARY_FOLDER", "office-tracker"))

    # Behaviour
    screenshot_retention_days: int = field(default_factory=lambda: _env_int("SCREENSHOT_RETENTION_DAYS", 30))
    max_screenshot_bytes: int = field(default_factory=lambda: _env_int("MAX_SCREENSHOT_BYTES", 8 * 1024 * 1024))
    offline_after_seconds: int = field(default_factory=lambda: _env_int("OFFLINE_AFTER_SECONDS", 30))
    capture_timeout_seconds: int = field(default_factory=lambda: _env_int("CAPTURE_TIMEOUT_SECONDS", 60))
    capture_cooldown_seconds: int = field(default_factory=lambda: _env_int("CAPTURE_COOLDOWN_SECONDS", 30))
    session_hours: int = field(default_factory=lambda: _env_int("SESSION_HOURS", 12))
    rate_limit_per_ip_per_minute: int = field(default_factory=lambda: _env_int("RATE_LIMIT_PER_IP_PER_MINUTE", 3000))

    # Web security
    force_https: bool = field(default_factory=lambda: _env_bool("FORCE_HTTPS", True))
    cookie_secure: bool = field(default_factory=lambda: _env_bool("COOKIE_SECURE", True))
    cors_allowed_origins: List[str] = field(
        default_factory=lambda: [o.strip() for o in _env("CORS_ALLOWED_ORIGINS").split(",") if o.strip()]
    )

    # First admin bootstrap (only used while the admin_users table is empty)
    initial_admin_email: str = field(default_factory=lambda: _env("INITIAL_ADMIN_EMAIL"))
    initial_admin_password: str = field(default_factory=lambda: _env("INITIAL_ADMIN_PASSWORD"))

    # Background jobs (retention). Off in tests.
    run_background_jobs: bool = field(default_factory=lambda: _env_bool("RUN_BACKGROUND_JOBS", True))

    @property
    def cloudinary_configured(self) -> bool:
        return bool(self.cloudinary_cloud_name and self.cloudinary_api_key and self.cloudinary_api_secret)


settings = Settings()
