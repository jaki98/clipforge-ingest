"""Coda in memoria per il worker domestico YouTube.

Un solo processo Render: la coda non sopravvive al riavvio. I file caricati
finiscono nella cache su disco già usata da /cached.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

WORKER_ONLINE_SEC = float(os.environ.get("WORKER_ONLINE_SEC", "60"))
WORKER_POLL_SEC = float(os.environ.get("WORKER_POLL_SEC", "25"))


@dataclass
class WorkerJob:
    id: str
    url: str
    created_at: float = field(default_factory=time.time)
    status: str = "queued"  # queued | assigned | done | failed | abandoned
    title: Optional[str] = None
    duration: Optional[float] = None
    container: Optional[str] = None
    cache_name: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


class WorkerQueue:
    def __init__(self) -> None:
        self._jobs: dict[str, WorkerJob] = {}
        self._pending: asyncio.Queue[str] = asyncio.Queue()
        self._last_seen: Optional[float] = None
        self._jobs_done = 0
        self._jobs_failed = 0
        self._lock = asyncio.Lock()

    def touch(self) -> None:
        self._last_seen = time.time()

    def worker_online(self) -> bool:
        if any(job.status == "assigned" for job in self._jobs.values()):
            return True
        if self._last_seen is None:
            return False
        return (time.time() - self._last_seen) <= WORKER_ONLINE_SEC

    def status_payload(self) -> dict[str, Any]:
        last_seen = None
        if self._last_seen is not None:
            last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._last_seen))
        return {
            "online": self.worker_online(),
            "lastSeenAt": last_seen,
            "jobsDone": self._jobs_done,
            "jobsFailed": self._jobs_failed,
            "pendingJobs": self._pending.qsize(),
        }

    async def enqueue(self, url: str) -> WorkerJob:
        job = WorkerJob(id=uuid.uuid4().hex, url=url)
        async with self._lock:
            self._jobs[job.id] = job
        await self._pending.put(job.id)
        return job

    async def next_job(self, timeout: float) -> Optional[WorkerJob]:
        self.touch()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.touch()
                return None
            try:
                job_id = await asyncio.wait_for(self._pending.get(), timeout=remaining)
            except asyncio.TimeoutError:
                self.touch()
                return None
            async with self._lock:
                job = self._jobs.get(job_id)
                if job is None or job.status != "queued":
                    continue
                job.status = "assigned"
                self.touch()
                return job

    def get(self, job_id: str) -> Optional[WorkerJob]:
        return self._jobs.get(job_id)

    async def complete(
        self,
        job_id: str,
        *,
        cache_name: str,
        container: str,
        title: Optional[str],
        duration: Optional[float],
    ) -> WorkerJob:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status not in ("assigned", "queued"):
                raise RuntimeError(job.status)
            job.status = "done"
            job.cache_name = cache_name
            job.container = container
            job.title = title
            job.duration = duration
            self._jobs_done += 1
            job.done.set()
            self.touch()
            return job

    async def fail(self, job_id: str, code: str, message: str) -> WorkerJob:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status in ("done", "failed", "abandoned"):
                raise RuntimeError(job.status)
            job.status = "failed"
            job.error_code = code or "worker_failed"
            job.error_message = message or "Worker failed"
            self._jobs_failed += 1
            job.done.set()
            self.touch()
            return job

    async def abandon(self, job_id: str) -> None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in ("done", "failed", "abandoned"):
                return
            job.status = "abandoned"
            job.done.set()

    def prune(self, max_age_sec: int = 1800) -> None:
        now = time.time()
        stale = [job_id for job_id, job in self._jobs.items() if now - job.created_at > max_age_sec]
        for job_id in stale:
            self._jobs.pop(job_id, None)


worker_queue = WorkerQueue()


def worker_job_timeout_sec() -> float:
    try:
        value = float(os.environ.get("WORKER_JOB_TIMEOUT_SEC", "200"))
    except ValueError:
        value = 200.0
    return max(15.0, min(value, 260.0))


def youtube_timeout_sec() -> float:
    try:
        value = float(os.environ.get("YOUTUBE_TIMEOUT_SEC", "270"))
    except ValueError:
        value = 270.0
    return max(30.0, value)
