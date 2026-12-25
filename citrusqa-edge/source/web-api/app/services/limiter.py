"""In-process sliding-window rate limiting.

One uvicorn worker owns the whole product, so an in-memory limiter is enough.
Keys are namespaced (``ask:usr_…``, ``register:ip:…``) so limits never collide.
"""

from __future__ import annotations

import threading
import time
from collections import deque

from ..config import Settings
from ..errors import ApiError, rate_limited


class RateLimiter:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._failures: dict[str, tuple[int, float]] = {}

    # -------------------------------------------------------------- generic
    def hit(self, key: str, *, limit: int, window_seconds: int = 60) -> None:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and now - bucket[0] > window_seconds:
                bucket.popleft()
            if len(bucket) >= limit:
                raise rate_limited("请求过于频繁，请稍后再试")
            bucket.append(now)
            if len(self._hits) > 20_000:
                self._sweep(now)

    def _sweep(self, now: float) -> None:
        stale = [key for key, bucket in self._hits.items() if not bucket or now - bucket[-1] > 600]
        for key in stale:
            self._hits.pop(key, None)
        expired = [key for key, (_, at) in self._failures.items() if now - at > 900]
        for key in expired:
            self._failures.pop(key, None)

    # ------------------------------------------------------------ namespaces
    def ask(self, user_id: str) -> None:
        self.hit(f"ask:{user_id}", limit=self.settings.rate_limit_per_minute)

    def register_from(self, ip: str) -> None:
        self.hit(f"register:ip:{ip}", limit=self.settings.registration_per_hour, window_seconds=3600)

    def login_from(self, ip: str) -> None:
        self.hit(f"login:ip:{ip}", limit=max(10, self.settings.rate_limit_per_minute), window_seconds=60)

    # --------------------------------------------------------------- lockout
    def ensure_not_locked(self, email: str) -> None:
        now = time.monotonic()
        with self._lock:
            count, until = self._failures.get(email, (0, 0.0))
            if count >= 5 and until > now:
                raise ApiError("account_locked", "登录失败次数过多，请 10 分钟后再试", 429)

    def record_failure(self, email: str) -> None:
        now = time.monotonic()
        with self._lock:
            count, _ = self._failures.get(email, (0, 0.0))
            self._failures[email] = (count + 1, now + 600)

    def clear_failures(self, email: str) -> None:
        with self._lock:
            self._failures.pop(email, None)
