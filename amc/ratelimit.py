"""Sliding-window rate limits per (bucket, client IP).

In memory by default (one API process). With REDIS_URL, a sorted set of request timestamps per key, so the limit
holds across several API processes or machines. Both answer "may this request go ahead?" and record it if so.
"""

import secrets
import time
from collections import defaultdict, deque

from .config import settings
from .jobs import redis_conn


class MemoryLimiter:
    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque] = defaultdict(deque)

    def allow(self, bucket: str, ip: str, n: int, window: int) -> bool:
        now = time.time()
        if len(self.hits) > 10_000:  # forget idle visitors so the table can't grow forever
            for key in [k for k, q in self.hits.items() if not q or q[-1] < now - 3600]:
                del self.hits[key]
        q = self.hits[(bucket, ip)]
        while q and q[0] < now - window:
            q.popleft()
        if len(q) >= n:
            return False
        q.append(now)
        return True

    def clear(self) -> None:
        self.hits.clear()


class RedisLimiter:
    def __init__(self, conn) -> None:
        self.r = conn

    def allow(self, bucket: str, ip: str, n: int, window: int) -> bool:
        key = f"amc:rl:{bucket}:{ip}"
        now = time.time()
        pipe = self.r.pipeline()  # MULTI/EXEC: trim, count and add in one round trip
        pipe.zremrangebyscore(key, 0, now - window)
        pipe.zcard(key)
        pipe.zadd(key, {f"{now}:{secrets.token_hex(4)}": now})
        pipe.expire(key, window)
        _, count, _, _ = pipe.execute()
        if count >= n:
            self.r.zremrangebyscore(key, now, now)  # don't count the refused request itself
            return False
        return True

    def clear(self) -> None:
        for key in self.r.scan_iter("amc:rl:*"):
            self.r.delete(key)


def make_limiter() -> MemoryLimiter | RedisLimiter:
    return RedisLimiter(redis_conn()) if settings.redis_url else MemoryLimiter()
