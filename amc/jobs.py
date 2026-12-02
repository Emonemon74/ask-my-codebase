"""Where indexing-job status lives.

Without Redis: a dict in the API process (jobs run in threads there). With REDIS_URL: a JSON value per job in
Redis, so the API can show progress written by a worker process. Each save refreshes `updated`; an active job
not saved for STALE_SECONDS is treated as dead (its worker crashed or was killed), so it can be started again.
"""

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from functools import cache

from .config import settings

ACTIVE = {"queued", "downloading", "chunking", "embedding"}
STALE_SECONDS = 600
TTL_SECONDS = 7 * 24 * 3600


@dataclass
class Job:
    id: str
    slug: str
    status: str = "queued"  # queued | downloading | chunking | embedding | ready | error
    message: str = ""
    done: int = 0
    total: int = 0
    started: float = field(default_factory=time.time)
    seconds: float | None = None
    updated: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


class MemoryJobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def get(self, rid: str) -> Job | None:
        return self._jobs.get(rid)

    def save(self, job: Job) -> None:
        job.updated = time.time()
        with self._lock:
            self._jobs[job.id] = job

    def delete(self, rid: str) -> None:
        with self._lock:
            self._jobs.pop(rid, None)


class RedisJobStore:
    def __init__(self, conn) -> None:
        self.r = conn

    @staticmethod
    def _key(rid: str) -> str:
        return f"amc:job:{rid}"

    def get(self, rid: str) -> Job | None:
        raw = self.r.get(self._key(rid))
        if raw is None:
            return None
        job = Job(**json.loads(raw))
        if job.status in ACTIVE and time.time() - job.updated > STALE_SECONDS:
            job.status, job.message = "error", "Indexing stopped unexpectedly (the worker went away). Try again."
        return job

    def save(self, job: Job) -> None:
        job.updated = time.time()
        self.r.set(self._key(job.id), json.dumps(job.to_dict()), ex=TTL_SECONDS)

    def delete(self, rid: str) -> None:
        self.r.delete(self._key(rid))


@cache
def redis_conn():
    """One Redis connection pool per process (only when REDIS_URL is set)."""
    from redis import Redis

    return Redis.from_url(settings.redis_url)


def make_store() -> MemoryJobStore | RedisJobStore:
    return RedisJobStore(redis_conn()) if settings.redis_url else MemoryJobStore()
