"""Forward geocoding via OpenStreetMap Nominatim.

Free, no API key -- but its usage policy asks for a real User-Agent, no more than one
request per second from the whole server, and caching of results. All three are enforced
here rather than left to callers:

  - Results are cached in process memory (bounded, with a TTL), keyed by the normalised
    query, so the same place typed twice reaches Nominatim once.
  - Every outbound request takes the next free one-second slot, shared across all callers.
    When the queue is already longer than a few seconds, the lookup gives up instead of
    piling up requests, and returns None like any other failed lookup.

A failed or ambiguous lookup returns None rather than raising, so it is never a reason to
block a profile save. Only answers Nominatim actually gave are cached; a network error or
a refused slot is not, so it is retried next time.
"""

import asyncio
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

import httpx

_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = "Imparency/1.0 (https://imparency.example; donation transparency platform)"

# Nominatim's policy: an absolute maximum of 1 request per second.
_MIN_INTERVAL_SECONDS = 1.0
# Give up rather than queue a request that would wait longer than this for its slot.
_MAX_WAIT_SECONDS = 10.0

_CACHE_MAX_ENTRIES = 2048
_FOUND_TTL_SECONDS = 24 * 3600
# "No such place" is cached too, but for less time: a new street or a typo fix may resolve later.
_NOT_FOUND_TTL_SECONDS = 3600


@dataclass
class GeoPoint:
    query: str
    lat: float
    lon: float
    display_name: str


class _TTLCache:
    """A small LRU cache whose entries also expire. Thread-safe."""

    def __init__(self, max_entries: int) -> None:
        self._max = max_entries
        self._lock = threading.Lock()
        # key -> (expires_at, value); value None records "Nominatim found nothing".
        self._entries: OrderedDict[str, tuple[float, tuple[float, float, str] | None]] = OrderedDict()

    def get(self, key: str) -> tuple[bool, tuple[float, float, str] | None]:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                del self._entries[key]
                return False, None
            self._entries.move_to_end(key)
            return True, value

    def put(self, key: str, value: tuple[float, float, str] | None, ttl: float) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + ttl, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_cache = _TTLCache(_CACHE_MAX_ENTRIES)
_slot_lock = threading.Lock()
_next_slot = 0.0


def _cache_key(query: str) -> str:
    return " ".join(query.split()).casefold()


def _reserve_slot() -> float | None:
    """Claim the next free upstream slot. Returns seconds to wait for it, or None when the
    queue is already too long. A plain lock and a timestamp, not an asyncio primitive, so it
    holds across event loops and threads."""
    global _next_slot
    with _slot_lock:
        now = time.monotonic()
        slot = max(now, _next_slot)
        wait = slot - now
        if wait > _MAX_WAIT_SECONDS:
            return None
        _next_slot = slot + _MIN_INTERVAL_SECONDS
        return wait


def reset_state() -> None:
    """Forget cached results and the upstream schedule (tests call this)."""
    global _next_slot
    _cache.clear()
    with _slot_lock:
        _next_slot = 0.0


async def _fetch(query: str) -> tuple[bool, tuple[float, float, str] | None]:
    """One Nominatim request. Returns (answered, result): answered is False when there was
    no usable answer at all (network error, bad response), so the caller does not cache it."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                _NOMINATIM_URL,
                params={"q": query, "format": "json", "limit": 1},
                headers={"User-Agent": _USER_AGENT},
            )
            resp.raise_for_status()
            results = resp.json()
    except (httpx.HTTPError, ValueError):
        return False, None
    if not isinstance(results, list):
        return False, None
    if not results:
        return True, None
    first = results[0]
    try:
        return True, (float(first["lat"]), float(first["lon"]), str(first.get("display_name") or query))
    except (KeyError, TypeError, ValueError):
        return False, None


async def geocode(query: str) -> GeoPoint | None:
    query = query.strip()
    if not query:
        return None
    key = _cache_key(query)

    hit, value = _cache.get(key)
    if not hit:
        wait = _reserve_slot()
        if wait is None:
            return None
        if wait > 0:
            await asyncio.sleep(wait)
        answered, value = await _fetch(query)
        if not answered:
            return None
        _cache.put(key, value, _FOUND_TTL_SECONDS if value is not None else _NOT_FOUND_TTL_SECONDS)

    if value is None:
        return None
    lat, lon, display_name = value
    # The caller's own wording is kept as `query`: profile saves key stored points by it.
    return GeoPoint(query=query, lat=lat, lon=lon, display_name=display_name)
