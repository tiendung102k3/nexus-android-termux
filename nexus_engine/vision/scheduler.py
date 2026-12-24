"""Shared multi-device Inference Scheduler with priority & per-tier trigger telemetry."""

from __future__ import annotations

import asyncio
import heapq
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(order=True)
class _QueuedJob:
    priority: int  # lower value = higher priority (0=active task, 1=interactive, 2=background)
    seq: int
    future: asyncio.Future[Any] = field(compare=False)
    fn: Callable[[], Awaitable[Any]] = field(compare=False)
    device_id: str = field(compare=False)
    tier: str = field(compare=False)


class InferenceScheduler:
    """Serializes/schedules heavy Tier 2/3/4 jobs across N devices without duplicating models in RAM."""

    def __init__(self, max_concurrency: int = 1, min_interval_ms: float = 0.0) -> None:
        self.max_concurrency = max(1, max_concurrency)
        self.min_interval_ms = min_interval_ms
        self._heap: list[_QueuedJob] = []
        self._seq = 0
        self._event = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._running = False
        self._last_device_ts: dict[str, float] = {}
        self.tier_counts: dict[str, int] = {"tier0": 0, "tier1": 0, "tier2": 0, "tier3": 0, "tier4": 0}
        self.completed_jobs = 0

    def record_tier(self, tier: str) -> None:
        self.tier_counts[tier] = self.tier_counts.get(tier, 0) + 1

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        for i in range(self.max_concurrency):
            self._workers.append(asyncio.create_task(self._worker(i)))

    async def stop(self) -> None:
        self._running = False
        self._event.set()
        for w in self._workers:
            w.cancel()
        for w in self._workers:
            try:
                await w
            except asyncio.CancelledError:
                pass
        self._workers.clear()

    async def submit(
        self,
        device_id: str,
        tier: str,
        fn: Callable[[], Awaitable[Any]],
        priority: int = 1,
    ) -> Any:
        if not self._running:
            await self.start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._seq += 1
        heapq.heappush(self._heap, _QueuedJob(priority=priority, seq=self._seq, future=fut, fn=fn, device_id=device_id, tier=tier))
        self._event.set()
        return await fut

    async def _worker(self, _worker_id: int) -> None:
        while self._running:
            if not self._heap:
                self._event.clear()
                await self._event.wait()
                continue
            job = heapq.heappop(self._heap)
            if job.future.cancelled():
                continue
            if self.min_interval_ms > 0.0:
                last = self._last_device_ts.get(job.device_id, 0.0)
                wait_s = (self.min_interval_ms / 1000.0) - (time.monotonic() - last)
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            try:
                result = await job.fn()
                self._last_device_ts[job.device_id] = time.monotonic()
                self.record_tier(job.tier)
                self.completed_jobs += 1
                if not job.future.done():
                    job.future.set_result(result)
            except Exception as exc:
                if not job.future.done():
                    job.future.set_exception(exc)

    def stats(self) -> dict[str, Any]:
        total = max(1, sum(self.tier_counts.values()))
        ratios = {k: round(v / total, 4) for k, v in self.tier_counts.items()}
        return {
            "max_concurrency": self.max_concurrency,
            "pending_jobs": len(self._heap),
            "completed_jobs": self.completed_jobs,
            "tier_counts": dict(self.tier_counts),
            "tier_ratios": ratios,
        }
