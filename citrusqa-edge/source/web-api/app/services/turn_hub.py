"""Detached, re-attachable SSE turns.

The model/runtime stream runs in a background task owned by the gateway, not by
an individual HTTP response. A browser refresh only closes its subscriber; the
model keeps running, the answer is persisted normally, and a later SSE request
can replay the buffered frames and continue with live output.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field


@dataclass
class TurnJob:
    submission_id: str
    owner_id: str
    conversation_id: str
    chunks: list[bytes] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    done: bool = False
    task: asyncio.Task | None = None


class TurnHub:
    """In-process registry of official submissions with at most one active job each."""

    def __init__(self, keep_finished_seconds: float = 120.0):
        self._jobs: dict[tuple[str, str], TurnJob] = {}
        self._keep_finished = max(0.0, keep_finished_seconds)

    def get(self, owner_id: str, submission_id: str, *, active_only: bool = True) -> TurnJob | None:
        job = self._jobs.get((owner_id, submission_id))
        if job is not None and active_only and job.done:
            return None
        return job

    def active_conversations(self, owner_id: str) -> set[str]:
        return {job.conversation_id for job in self._jobs.values() if job.owner_id == owner_id and not job.done}

    def start(
        self,
        *,
        owner_id: str,
        submission_id: str,
        conversation_id: str,
        factory: Callable[[], AsyncIterator[bytes]],
    ) -> TurnJob:
        key = (owner_id, submission_id)
        existing = self._jobs.get(key)
        if existing is not None and not existing.done:
            return existing
        job = TurnJob(submission_id=submission_id, owner_id=owner_id, conversation_id=conversation_id)
        self._jobs[key] = job

        async def runner() -> None:
            try:
                async for chunk in factory():
                    job.chunks.append(chunk)
                    job.changed.set()
            except BaseException:
                # Producer already converts expected failures into terminal SSE
                # frames. On cancellation/shutdown, wake followers so they close.
                pass
            finally:
                job.done = True
                job.changed.set()
                if self._keep_finished > 0:
                    asyncio.get_running_loop().call_later(self._keep_finished, self._expire, key, job)
                else:
                    self._jobs.pop(key, None)

        job.task = asyncio.create_task(runner(), name=f"webturn:{submission_id}")
        return job

    def _expire(self, key: tuple[str, str], job: TurnJob) -> None:
        if self._jobs.get(key) is job:
            self._jobs.pop(key, None)

    async def follow(self, job: TurnJob) -> AsyncIterator[bytes]:
        index = 0
        while True:
            while index < len(job.chunks):
                chunk = job.chunks[index]
                index += 1
                yield chunk
            if job.done:
                return
            job.changed.clear()
            await job.changed.wait()
