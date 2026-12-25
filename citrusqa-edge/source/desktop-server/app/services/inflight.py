"""Share pending scoped work while keeping each caller's cancellation independent."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from copy import deepcopy
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(slots=True)
class Pending(Generic[T]):
    task: asyncio.Task[T]
    waiters: int = 0


class InFlight(Generic[T]):
    def __init__(self) -> None:
        self._pending: dict[tuple[str, Hashable], Pending[T]] = {}

    async def run(self, scope: str, parameters: Hashable, work: Callable[[], Awaitable[T]]) -> T:
        if not scope:
            return await work()

        key = (scope, parameters)
        pending = self._pending.get(key)
        if pending is None or pending.task.done():
            async def execute() -> T:
                return await work()

            task = asyncio.create_task(execute())
            task.add_done_callback(_consume_exception)
            pending = self._pending[key] = Pending(task)

        pending.waiters += 1
        try:
            # Callers can own separate snapshots even when they share the underlying work.
            return deepcopy(await asyncio.shield(pending.task))
        finally:
            pending.waiters -= 1
            if pending.waiters == 0:
                if self._pending.get(key) is pending:
                    del self._pending[key]
                if not pending.task.done():
                    pending.task.cancel()


def _consume_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()
