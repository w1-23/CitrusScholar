"""Deadline and stable, principal-scoped pagination for multi-source search."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from secrets import token_urlsafe
from time import monotonic
from typing import Any

import httpx

from ..errors import ApiError
from .free_search import ProviderFailure

BATCH_SECONDS = 12
CURSOR_SECONDS = 30 * 60
MAX_SNAPSHOTS = 128
MAX_SNAPSHOTS_PER_SCOPE = 8


def _discard_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


async def collect(calls: Mapping[str, Callable[[], Awaitable]], *, slots: asyncio.Semaphore) -> tuple[dict, dict]:
    async def run(call: Callable[[], Awaitable]):
        async with slots:
            return await call()

    tasks = {provider: asyncio.create_task(run(call)) for provider, call in calls.items()}
    if not tasks:
        return {}, {}
    done = set()
    try:
        done, _ = await asyncio.wait(tasks.values(), timeout=BATCH_SECONDS)
    finally:
        for task in tasks.values():
            if task not in done:
                task.cancel()
                task.add_done_callback(_discard_result)
    result, states = {}, {}
    for name, task in tasks.items():
        if task not in done:
            states[name] = {"status": "timeout", "reason": "batch_deadline"}
            continue
        try:
            result[name] = task.result()
        except asyncio.CancelledError:
            states[name] = {"status": "error", "reason": "provider_cancelled"}
        except ProviderFailure as exc:
            reason = "rate_limit" if exc.status_code == 429 and exc.category != "quota" else exc.category
            states[name] = {"status": "timeout" if exc.status_code == 504 else "error", "reason": reason}
        except httpx.TimeoutException:
            states[name] = {"status": "timeout", "reason": "provider_timeout"}
        except (ApiError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            states[name] = {"status": "error", "reason": "provider_error"}
    return result, states


@dataclass(slots=True)
class Snapshot:
    scope: tuple[str, str]
    parameters: dict
    payload: dict
    results: list[dict]
    page_size: int
    expires: float
    tokens: dict[int, str] = field(default_factory=dict)


class SearchPages:
    def __init__(self) -> None:
        self._snapshots: OrderedDict[str, Snapshot] = OrderedDict()
        self._tokens: dict[str, tuple[str, int]] = {}

    def _remove(self, key: str) -> None:
        for token in self._snapshots.pop(key).tokens.values():
            self._tokens.pop(token)

    def _expire(self, now: float) -> None:
        while self._snapshots and next(iter(self._snapshots.values())).expires <= now:
            self._remove(next(iter(self._snapshots)))

    def first(self, scope: tuple[str, str], parameters: dict, payload: dict, results: list[dict], page_size: int) -> dict:
        now = monotonic()
        snapshot = Snapshot(scope, parameters, payload, results, page_size, now + CURSOR_SECONDS)
        key = token_urlsafe(18)
        if len(results) > page_size:
            self._expire(now)
            owned = [existing for existing, item in self._snapshots.items() if item.scope[0] == scope[0]]
            if len(owned) >= MAX_SNAPSHOTS_PER_SCOPE:
                self._remove(owned[0])
            if len(self._snapshots) >= MAX_SNAPSHOTS:
                self._remove(next(iter(self._snapshots)))
            self._snapshots[key] = snapshot
        return self._page(key, snapshot, 0)

    def next(self, cursor: str, scope: tuple[str, str], supplied: dict[str, Any]) -> dict:
        self._expire(monotonic())
        entry = self._tokens.get(cursor)
        if entry is None:
            raise ApiError("invalid_cursor", "检索游标无效或已过期，请重新检索", 400)
        key, offset = entry
        snapshot = self._snapshots[key]
        if snapshot.scope != scope or any(snapshot.parameters.get(name) != value for name, value in supplied.items()):
            raise ApiError("invalid_cursor", "检索游标无效或已过期，请重新检索", 400)
        return self._page(key, snapshot, offset)

    def _page(self, key: str, snapshot: Snapshot, offset: int) -> dict:
        total = len(snapshot.results)
        results = snapshot.results[offset: offset + snapshot.page_size]
        next_offset = offset + len(results)
        token = None
        if next_offset < total:
            token = snapshot.tokens.get(next_offset)
            if token is None:
                token = token_urlsafe(24)
                snapshot.tokens[next_offset] = token
                self._tokens[token] = (key, next_offset)
        return {**snapshot.payload, "results": results, "total": total, "returned": len(results),
                "remaining": total - next_offset, "page_size": snapshot.page_size,
                "next_cursor": token, "has_more": token is not None}
