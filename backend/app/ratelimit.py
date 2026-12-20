"""In-process rate limiting. No external store, no new dependency.

Fixed-window counters keyed by (bucket, key), e.g. ("login", "<ip>") or ("geocode", "<ip>").
This is enough for the single-process deployment in render.yaml. When the API runs as more
than one process or instance, move the counters to a shared store (e.g. Redis) behind the same
`limiter.hit()` interface; the call sites do not change.

Usage:
    # as a route dependency, keyed by client IP
    @router.post("/login", dependencies=[Depends(rate_limit_by_ip("login", limit=20, window_seconds=60))])

    # inside a handler, keyed by anything (user id, email, org id)
    enforce("conversation_create", user.id, limit=10, window_seconds=3600)

Refusals are 429 with a Retry-After header.
"""

import threading
import time
from collections.abc import Callable

from fastapi import HTTPException, Request, status

from app.config import settings

# Bound on remembered keys; expired windows are pruned once this is exceeded.
_MAX_KEYS = 50_000


class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (bucket, key) -> (window start, count, window seconds)
        self._windows: dict[tuple[str, str], tuple[float, int, float]] = {}

    def hit(self, bucket: str, key: str, limit: int, window_seconds: float) -> tuple[bool, float]:
        """Count one attempt. Returns (allowed, seconds until the window resets)."""
        now = time.monotonic()
        with self._lock:
            start, count, _ = self._windows.get((bucket, key), (now, 0, window_seconds))
            if now - start >= window_seconds:
                start, count = now, 0
            retry_after = max(0.0, window_seconds - (now - start))
            if count >= limit:
                return False, retry_after
            self._windows[(bucket, key)] = (start, count + 1, window_seconds)
            if len(self._windows) > _MAX_KEYS:
                self._prune(now)
            return True, retry_after

    def exhausted(self, bucket: str, key: str, limit: int, window_seconds: float) -> tuple[bool, float]:
        """Whether `limit` is already used up for (bucket, key), without counting an attempt.

        For limits that count only some outcomes, such as failed logins: check this first, and
        call hit() only when the outcome should count. Returns (exhausted, seconds until reset).
        """
        now = time.monotonic()
        with self._lock:
            start, count, _ = self._windows.get((bucket, key), (now, 0, window_seconds))
        if now - start >= window_seconds:
            return False, 0.0
        return count >= limit, window_seconds - (now - start)

    def _prune(self, now: float) -> None:
        expired = [k for k, (start, _, window) in self._windows.items() if now - start >= window]
        for k in expired:
            del self._windows[k]

    def reset(self) -> None:
        """Forget every counter (tests call this between cases)."""
        with self._lock:
            self._windows.clear()


limiter = RateLimiter()


def client_ip(request: Request) -> str:
    """The caller's IP address.

    By default this is the TCP peer. Behind a proxy (Render's router, the Next.js /api rewrite)
    every request would then share the proxy's IP, so set VITA_TRUSTED_PROXY_HOPS to the number
    of proxies you control in front of the API: the address is then read from that position,
    counted from the right, in X-Forwarded-For. Entries left of the trusted ones are
    client-supplied and never used, so a spoofed header cannot pick its own key.
    """
    hops = settings.trusted_proxy_hops
    if hops > 0:
        forwarded = request.headers.get("x-forwarded-for", "")
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def enforce(bucket: str, key: str, limit: int, window_seconds: float) -> None:
    """Count one attempt for (bucket, key); raise 429 once `limit` is used up in the window."""
    allowed, retry_after = limiter.hit(bucket, key, limit, window_seconds)
    if not allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests. Please wait and try again.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


def refuse_if_exhausted(bucket: str, key: str, limit: int, window_seconds: float) -> None:
    """Raise 429 if (bucket, key) has used up `limit` in its window, without counting an attempt.

    Pair with enforce() on the outcomes that should count, e.g. check before a login and
    enforce() only when the password is wrong.
    """
    exhausted, retry_after = limiter.exhausted(bucket, key, limit, window_seconds)
    if exhausted:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests. Please wait and try again.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


def rate_limit_by_ip(bucket: str, limit: int, window_seconds: float) -> Callable[[Request], None]:
    """A route dependency that limits each client IP to `limit` requests per window."""

    def dependency(request: Request) -> None:
        enforce(bucket, client_ip(request), limit, window_seconds)

    return dependency
