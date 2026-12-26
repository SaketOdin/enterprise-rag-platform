"""Cache, rate limiter and job queue - each with an in-memory and a Redis backend.

Redis implementations are what make the API tier *stateless*: any replica can serve
any request because shared state lives in Redis, which lets us scale horizontally
behind a load balancer.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Protocol

from redis.asyncio import Redis

from app.domain import IngestJob

# ----------------------------------------------------------------------------- cache


class Cache(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl: int) -> None: ...
    async def incr(self, key: str) -> int: ...


class MemoryCache:
    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> str | None:
        item = self._data.get(key)
        if not item or item[1] < time.monotonic():
            self._data.pop(key, None)
            return None
        return item[0]

    async def set(self, key: str, value: str, ttl: int) -> None:
        self._data[key] = (value, time.monotonic() + ttl)

    async def incr(self, key: str) -> int:
        value = int((await self.get(key)) or 0) + 1
        self._data[key] = (str(value), time.monotonic() + 10 * 365 * 86400)
        return value


class RedisCache:
    def __init__(self, redis: Redis) -> None:
        self._r = redis

    async def get(self, key: str) -> str | None:
        value = await self._r.get(key)
        return value.decode() if isinstance(value, bytes) else value

    async def set(self, key: str, value: str, ttl: int) -> None:
        await self._r.set(key, value, ex=ttl)

    async def incr(self, key: str) -> int:
        return int(await self._r.incr(key))


# ------------------------------------------------------------------------ rate limit


class RateLimiter(Protocol):
    async def allow(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        ...


class MemoryTokenBucket:
    def __init__(self, per_minute: int) -> None:
        self._capacity = float(per_minute)
        self._rate = per_minute / 60.0
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = asyncio.Lock()

    async def allow(self, key: str) -> tuple[bool, float]:
        async with self._lock:
            now = time.monotonic()
            tokens, last = self._buckets.get(key, (self._capacity, now))
            tokens = min(self._capacity, tokens + (now - last) * self._rate)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                return True, 0.0
            self._buckets[key] = (tokens, now)
            return False, (1 - tokens) / self._rate


# Atomic token bucket in Redis: the whole read-modify-write runs as one Lua script,
# so concurrent API replicas cannot race each other.
_TOKEN_BUCKET_LUA = """
local key, capacity, rate, now = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1]) or capacity
local ts = tonumber(state[2]) or now
tokens = math.min(capacity, tokens + (now - ts) * rate)
local allowed = 0
if tokens >= 1 then tokens = tokens - 1; allowed = 1 end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(capacity / rate) * 2)
return {allowed, tostring((1 - tokens) / rate)}
"""


class RedisTokenBucket:
    def __init__(self, redis: Redis, per_minute: int) -> None:
        self._r = redis
        self._capacity = per_minute
        self._rate = per_minute / 60.0
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def allow(self, key: str) -> tuple[bool, float]:
        allowed, retry = await self._script(
            keys=[f"ratelimit:{key}"], args=[self._capacity, self._rate, time.time()]
        )
        return bool(int(allowed)), max(0.0, float(retry))


# ----------------------------------------------------------------------------- queue


class JobQueue(Protocol):
    async def enqueue(self, job: IngestJob) -> None: ...
    async def consume(self, consumer: str, block_ms: int = 5000) -> tuple[str, IngestJob] | None: ...
    async def ack(self, message_id: str) -> None: ...
    async def touch(self, message_id: str, consumer: str) -> None:
        """Say that a slow job is still running, so no other worker takes it over."""
        ...

    async def dead_letter(self, job: IngestJob, error: str) -> None: ...


class MemoryQueue:
    def __init__(self) -> None:
        self._q: asyncio.Queue[IngestJob] = asyncio.Queue()
        self.dead: list[tuple[IngestJob, str]] = []

    async def enqueue(self, job: IngestJob) -> None:
        await self._q.put(job)

    async def consume(self, consumer: str, block_ms: int = 5000) -> tuple[str, IngestJob] | None:
        try:
            job = await asyncio.wait_for(self._q.get(), timeout=block_ms / 1000)
        except TimeoutError:
            return None
        return job.document_id, job

    async def ack(self, message_id: str) -> None:
        return None

    async def touch(self, message_id: str, consumer: str) -> None:
        return None

    async def dead_letter(self, job: IngestJob, error: str) -> None:
        self.dead.append((job, error))


class RedisStreamQueue:
    """Redis Streams with a consumer group: at-least-once delivery, horizontal
    scaling of workers, and a dead-letter stream for poison messages."""

    STREAM = "ingest:jobs"
    DLQ = "ingest:dead"
    GROUP = "ingest-workers"

    def __init__(self, redis: Redis) -> None:
        self._r = redis
        self._group_ready = False

    async def _ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            await self._r.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
        except Exception as exc:  # BUSYGROUP: already exists
            if "BUSYGROUP" not in str(exc):
                raise
        self._group_ready = True

    async def enqueue(self, job: IngestJob) -> None:
        await self._ensure_group()
        await self._r.xadd(self.STREAM, {"job": job.model_dump_json()}, maxlen=100_000)

    async def consume(self, consumer: str, block_ms: int = 5000) -> tuple[str, IngestJob] | None:
        await self._ensure_group()
        # First reclaim messages another (crashed) worker left un-acked for > 60s.
        # redis-py's response types are loose unions; treat raw replies as Any.
        claimed: Any = await self._r.xautoclaim(
            self.STREAM, self.GROUP, consumer, min_idle_time=60_000, count=1
        )
        messages: Any = claimed[1] if claimed and claimed[1] else None
        if not messages:
            resp: Any = await self._r.xreadgroup(
                self.GROUP, consumer, {self.STREAM: ">"}, count=1, block=block_ms
            )
            if not resp:
                return None
            messages = resp[0][1]
        msg_id, fields = messages[0]
        msg_id = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
        raw = fields.get(b"job") or fields.get("job")
        return msg_id, IngestJob.model_validate_json(raw)

    async def ack(self, message_id: str) -> None:
        await self._r.xack(self.STREAM, self.GROUP, message_id)

    async def touch(self, message_id: str, consumer: str) -> None:
        # Claiming our own message resets its idle time. JUSTID keeps the delivery count.
        await self._r.xclaim(
            self.STREAM, self.GROUP, consumer, min_idle_time=0, message_ids=[message_id], justid=True
        )

    async def dead_letter(self, job: IngestJob, error: str) -> None:
        await self._r.xadd(self.DLQ, {"job": job.model_dump_json(), "error": error[:2000]})
