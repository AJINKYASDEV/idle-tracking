"""In-memory sliding-window rate limits.

Keyed by device (not IP) for client traffic, so a whole office behind one
NAT address isn't throttled as a single caller; a generous per-IP ceiling
still stops floods. In-memory is enough for the single Uvicorn worker this
service runs as (see render.yaml) — limits reset when the process restarts.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import HTTPException, status

from .config import settings


class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._last_sweep = time.monotonic()

    def allow(self, key: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= now - window_seconds:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            if now - self._last_sweep > 300:
                self._sweep(now)
            return True

    def _sweep(self, now: float) -> None:
        # Drop buckets whose newest hit is older than the longest window used.
        stale = [k for k, b in self._hits.items() if not b or b[-1] < now - 3600]
        for k in stale:
            del self._hits[k]
        self._last_sweep = now

    def check(self, key: str, limit: int, window_seconds: float) -> None:
        if not self.allow(key, limit, window_seconds):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "rate_limited", headers={"Retry-After": str(int(window_seconds))})

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()

# (limit, window seconds)
PER_IP = (settings.rate_limit_per_ip_per_minute, 60)
REGISTER_PER_IP = (30, 3600)
HEARTBEAT_PER_DEVICE = (30, 60)        # client sends 12/min
SYNC_PER_DEVICE = (120, 60)            # a catch-up sync is several requests
SCREENSHOT_PER_DEVICE = (12, 60)
LOGIN_PER_IP = (10, 300)
LOGIN_PER_EMAIL = (10, 900)
