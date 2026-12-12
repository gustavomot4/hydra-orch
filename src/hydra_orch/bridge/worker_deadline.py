"""A bounded grace period for a worker whose owner can see its activity."""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

WorkerEvent = Callable[[str, dict], Awaitable[None]]


class WorkerDeadline:
    def __init__(self, emit: WorkerEvent, *, max_extra_seconds=300.0):
        self.emit = emit
        self.max_extra_seconds = max_extra_seconds
        self.started_at: float | None = None
        self.extra_seconds = 0.0
        self.grace = 0.0
        self.last_activity: float | None = None
        self.change = asyncio.Event()
        self.live = False
        self.source: str | None = None

    def extend(self, source='operator') -> bool:
        if not self.live or self.extra_seconds or not self.grace:
            return False
        self.extra_seconds = self.grace
        self.source = source
        self.change.set()
        return True

    def activity(self):
        self.last_activity = time.monotonic()

    async def wait(self, work: asyncio.Task, base_seconds: float):
        self.started_at = time.time()
        start = time.monotonic()
        self.grace = min(base_seconds / 2, self.max_extra_seconds)
        self.live = True
        near = min(60.0, base_seconds / 5)
        announced = False
        try:
            while True:
                total = base_seconds + self.extra_seconds
                await self.emit('worker.deadline', {
                    'started_at': self.started_at, 'deadline_at': self.started_at + total,
                    'can_extend': not self.extra_seconds and bool(self.grace),
                    'near_limit': announced, 'extension_source': self.source,
                })
                if self.change.is_set() and total != base_seconds + self.extra_seconds:
                    announced = False
                    continue
                self.change.clear()
                remaining = max(0, start + total - time.monotonic())
                wake = remaining if announced else max(0, remaining - near)
                changed = asyncio.create_task(self.change.wait())
                try:
                    done, _ = await asyncio.wait({work, changed}, timeout=wake, return_when=asyncio.FIRST_COMPLETED)
                    if work in done:
                        return work.result()
                    if changed in done:
                        announced = False
                        continue
                finally:
                    changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
                if total != base_seconds + self.extra_seconds:
                    announced = False
                    continue
                if not announced and time.monotonic() < start + total:
                    announced = True
                    continue
                if (self.last_activity is not None
                        and time.monotonic() - self.last_activity < min(120.0, base_seconds / 2)
                        and self.extend('progress')):
                    announced = False
                    continue
                raise asyncio.TimeoutError
        finally:
            self.live = False
