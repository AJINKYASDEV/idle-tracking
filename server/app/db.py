"""SQLAlchemy engine (pooled) and session helpers."""

from __future__ import annotations

import ssl
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings, settings


def database_url(cfg: Settings = settings) -> URL:
    return URL.create(
        "mysql+pymysql",
        username=cfg.db_user,
        password=cfg.db_password,
        host=cfg.db_host,
        port=cfg.db_port,
        database=cfg.db_name,
        query={"charset": "utf8mb4"},
    )


def _connect_args(cfg: Settings) -> dict:
    args: dict = {"init_command": "SET time_zone = '+00:00'"}  # every DATETIME is UTC
    if cfg.db_ssl:
        args["ssl"] = ssl.create_default_context(cafile=cfg.db_ssl_ca or None)
    return args


engine = create_engine(
    database_url(),
    connect_args=_connect_args(settings),
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_pool_size,
    pool_pre_ping=True,      # hosted MySQL drops idle connections; reconnect transparently
    pool_recycle=280,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request, committed by the handler."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """For background jobs and scripts: commit on success, roll back on error."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
