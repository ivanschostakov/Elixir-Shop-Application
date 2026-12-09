"""Pace requests for one accounting credential across API and worker processes."""
import asyncio
import hashlib
import logging
from math import ceil
from time import monotonic

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .utils import moysklad_retry_after_seconds

logger = logging.getLogger(__name__)

# Positive: provider cooldown. Negative: normal spacing, or -1 for an access block.
_SLOT = """
if redis.call('exists', KEYS[3]) == 1 then return -1 end
local cooldown = redis.call('pttl', KEYS[1])
if cooldown > 0 then return cooldown end
if redis.call('set', KEYS[2], '1', 'px', ARGV[1], 'nx') then return 0 end
return -1 - math.max(1, redis.call('pttl', KEYS[2]))
"""
_EXTEND = """
if redis.call('pttl', KEYS[1]) < tonumber(ARGV[1]) then
    redis.call('set', KEYS[1], '1', 'px', ARGV[1])
end
return 0
"""
_BLOCK = """
return redis.call('setnx', KEYS[1], ARGV[1])
"""


class MoySkladRateLimited(httpx.HTTPStatusError):
    pass


class MoySkladAccessBlocked(httpx.HTTPStatusError):
    def __init__(self, request, response=None):
        if response is None:
            response = httpx.Response(403, request=request, json={"errors": [{"code": 1061}]})
        super().__init__("MoySklad 403/1061: API access blocked; manual release required",
                         request=request, response=response)


class _LimiterUnavailable(Exception):
    pass


AUTH_PAUSE_SECONDS = 300


def _is_access_block(response):
    try:
        payload = response.json()
    except ValueError:
        return False
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return isinstance(errors, list) and any(
        isinstance(error, dict) and str(error.get("code")) == "1061" for error in errors
    )


class PacedMoySkladClient(httpx.AsyncClient):
    interval = 0.15
    slot_wait = 3
    limiter_retry = 5

    def __init__(self, *, credential, redis_url=None, **kwargs):
        super().__init__(**kwargs)
        digest = hashlib.sha256(credential.encode()).hexdigest()[:24]
        self._key = f"moysklad:rate:{{{digest}}}"
        self._redis = Redis.from_url(redis_url, socket_connect_timeout=0.25, socket_timeout=0.25) if redis_url else None
        self._redis_retry_at = self._cooldown = self._next_slot = 0.
        self._pending_block = False
        self._slots = asyncio.Semaphore(2)

    async def _shared(self, script, keys, value):
        if self._redis is None:
            return 0
        if monotonic() < self._redis_retry_at:
            raise _LimiterUnavailable
        try:
            async with asyncio.timeout(0.4):
                return int(await self._redis.eval(script, len(keys), *keys, value))
        except (RedisError, OSError, TimeoutError):
            self._redis_retry_at = monotonic() + self.limiter_retry
            logger.warning("MoySklad shared limiter unavailable; deferring outgoing requests")
            raise _LimiterUnavailable from None

    async def _publish_block(self):
        if self._redis is None:
            return
        # No TTL: the operator releases the circuit only after the provider confirms access.
        fresh = await self._shared(_BLOCK, [self._key + ":blocked"], 1061)
        self._pending_block = False
        if fresh:
            logger.error("MoySklad API access blocked (403/1061); outgoing requests stopped for %s", self._key)

    async def _pause(self, delay):
        self._cooldown = max(self._cooldown, monotonic() + delay)
        try:
            await self._shared(_EXTEND, [self._key + ":pause"], ceil(delay * 1000))
        except _LimiterUnavailable:
            pass

    @staticmethod
    def _defer(request, delay):
        response = httpx.Response(429, headers={"Retry-After": str(max(1, ceil(delay)))}, request=request)
        raise MoySkladRateLimited("MoySklad 429 Too Many Requests: deferred", request=request, response=response)

    async def _acquire_slot(self, request):
        deadline = monotonic() + self.slot_wait
        while True:
            now = monotonic()
            if self._pending_block:
                try:
                    await self._publish_block()
                except _LimiterUnavailable:
                    pass  # Never use the remote API while a block has not been recorded.
                raise MoySkladAccessBlocked(request)
            if self._cooldown > now:
                self._defer(request, self._cooldown - now)
            if now >= deadline:
                self._defer(request, 1)
            if self._next_slot > now:
                await asyncio.sleep(self._next_slot - now)
                continue
            self._next_slot = now + self.interval
            try:
                delay_ms = await self._shared(_SLOT, [self._key + suffix for suffix in (":pause", ":slot", ":blocked")],
                                              ceil(self.interval * 1000))
            except _LimiterUnavailable:
                self._defer(request, self.limiter_retry)
            if delay_ms == -1:
                raise MoySkladAccessBlocked(request)
            if delay_ms > 0:
                self._cooldown = max(self._cooldown, monotonic() + delay_ms / 1000)
                self._defer(request, delay_ms / 1000)
            if delay_ms == 0:
                return
            await asyncio.sleep((-delay_ms - 1) / 1000)

    async def send(self, request, **kwargs):
        async with self._slots:
            await self._acquire_slot(request)
            response = await super().send(request, **kwargs)
            if response.status_code == 403:
                await response.aread()
                if _is_access_block(response):
                    self._pending_block = True
                    try:
                        await self._publish_block()
                    except _LimiterUnavailable:
                        pass
                    raise MoySkladAccessBlocked(request, response)
            if response.status_code == 401:
                # A rejected credential is not a confirmed provider block, but must not cause a retry storm.
                await self._pause(AUTH_PAUSE_SECONDS)
            if response.status_code != 429:
                return response
            await response.aclose()
            delay = moysklad_retry_after_seconds(response, default=0)
            delay = max(1, delay) if delay > 0 else 60
            await self._pause(delay)
            self._defer(request, delay)

    async def aclose(self):
        try:
            await super().aclose()
        finally:
            if self._redis is not None:
                await self._redis.aclose()
