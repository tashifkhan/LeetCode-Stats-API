"""Source cache with request deduplication, owner-safe leases and stale fallback."""
import asyncio
import hashlib
import json
import time
import uuid
from fastapi import HTTPException
from core.cache import command, get_json, set_json_if_newer, redis_enabled
from core.runtime import defer, once, remaining, state

RELEASE = "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0"
# Kept back from a deferred write so a failed one can still release its lease.
RELEASE_RESERVE = 0.2
FRESH_SECONDS = 300
STALE_SECONDS = 3600

async def _store(key, entry, ttl, owner):
    """Write once the response is out. The entry outlives the 10s lease, so the
    lease only has to be released when the write fails."""
    async def write():
        try:
            stored = await asyncio.wait_for(
                set_json_if_newer(key, entry, ttl), max(0.05, remaining() - RELEASE_RESERVE)
            )
        except Exception:  # includes the timeout; the store is optional
            stored = None
        if stored is None and owner:
            await command("eval", RELEASE, 1, key + ":lease", owner)

    await defer(write)


def _store_key(key):
    return "source:v1:" + hashlib.sha256(key.encode()).hexdigest()


async def forget(key, ttl=STALE_SECONDS):
    """Replace an entry with an empty one dated now.

    Deleting it would let a slower request, which fetched the data before it was
    withdrawn, put it back. The store keeps the newer of two entries, so that
    write now loses. Best effort: when the store is down the old entry stays
    until it expires.
    """
    key, entry = _store_key(key), {"at": time.time(), "data": None}
    await defer(lambda: set_json_if_newer(key, entry, ttl))


async def read_parts(key):
    """The parts kept under one key as ``{name: {"at": ..., "data": ...}}``.

    For data that is fetched in pieces, where each piece has its own age.
    """
    entry = await get_json(_store_key(key))
    parts = (entry or {}).get("data")
    return {
        name: part for name, part in (parts if isinstance(parts, dict) else {}).items()
        if time.time() - part["at"] < STALE_SECONDS
    }


async def write_parts(key, parts, at):
    """Store all parts at once. ``at`` is when the newest of them was asked for."""
    await _store(_store_key(key), {"at": at, "data": parts}, STALE_SECONDS, None)


async def source(key, producer, ttl=FRESH_SECONDS, stale_ttl=STALE_SECONDS):
    name, key = key, _store_key(key)
    async def load():
        cached = await get_json(key)
        if cached and cached.get('data') is None:
            cached = None  # withdrawn, see forget()
        if cached and time.time() - cached.get('at', 0) < ttl:
            return cached.get('data')
        owner = uuid.uuid4().hex
        locked = await command('set', key+':lease', owner, ex=10, nx=True) if redis_enabled() else None
        if redis_enabled() and not locked:
            if cached:
                current = state.get()
                if current: current.meta['source'] = {'status': 'stale', 'updatedAt': cached.get('at')}
                return cached.get('data')
            # Bounded coalescing. A failed cache must not cause an unbounded wait.
            for _ in range(3):
                await asyncio.sleep(.05)
                shared = await get_json(key)
                if shared and shared.get('data') is not None: return shared['data']
        # Dated from the start, so a slow answer never looks newer than a refusal
        # that arrived while it was on its way.
        started = time.time()
        try:
            data = await producer()
            await _store(key, {'at': started, 'data': data}, stale_ttl, owner if locked else None)
            locked = None
            return data
        except (HTTPException, TimeoutError) as exc:
            # A missing user or a calendar made private is an answer. Old data must not hide it.
            definite = isinstance(exc, HTTPException) and exc.status_code in (403, 404)
            if definite and (cached or exc.status_code == 403):
                # Nor may a later outage, or a slower request, bring it back. Unknown
                # users are common, so a 404 writes only when there is something to hide.
                await forget(name, stale_ttl)
            if cached and not definite:
                current = state.get()
                if current: current.meta['source'] = {'status': 'stale', 'updatedAt': cached.get('at')}
                return cached.get('data')
            raise
        finally:
            if locked: await command('eval', RELEASE, 1, key+':lease', owner)
    return await once(key, load)
