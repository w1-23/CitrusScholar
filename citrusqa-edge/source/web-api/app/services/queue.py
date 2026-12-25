"""Concurrency guard for question answering.

Only a few answers run at once (GPU/model upstream friendly). A bounded queue
absorbs short spikes; beyond that the API answers 503 “系统繁忙” instead of
making every request slow.
"""

from __future__ import annotations

import asyncio

from ..config import Settings
from ..errors import ApiError


class AskQueue:
    def __init__(self, settings: Settings):
        self.limit = max(1, settings.concurrency_limit)
        self.queue_size = max(0, settings.queue_size)
        self.timeout = max(1.0, float(settings.queue_timeout))
        self._semaphore = asyncio.Semaphore(self.limit)
        self._waiting = 0
        self._active = 0
        self._served = 0
        self._rejected = 0
        self._lock = asyncio.Lock()

    @property
    def capacity(self) -> int:
        return self.limit + self.queue_size

    def snapshot(self) -> dict:
        return {
            "limit": self.limit,
            "queue_size": self.queue_size,
            "capacity": self.capacity,
            "active": self._active,
            "waiting": self._waiting,
            "served": self._served,
            "rejected": self._rejected,
        }

    def position(self) -> int:
        """Rough position in line for the caller about to enqueue."""
        return self._waiting + 1

    async def acquire(self) -> None:
        async with self._lock:
            if self._active + self._waiting >= self.capacity:
                self._rejected += 1
                raise ApiError("system_busy", "系统繁忙，请稍后再试", 503)
            self._waiting += 1
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=self.timeout)
        except (asyncio.TimeoutError, TimeoutError):
            async with self._lock:
                self._waiting -= 1
                self._rejected += 1
            raise ApiError("system_busy", "系统繁忙，请稍后再试", 503)
        except BaseException:
            async with self._lock:
                self._waiting -= 1
            raise
        async with self._lock:
            self._waiting -= 1
            self._active += 1
            self._served += 1

    def release(self) -> None:
        self._active = max(0, self._active - 1)
        self._semaphore.release()
