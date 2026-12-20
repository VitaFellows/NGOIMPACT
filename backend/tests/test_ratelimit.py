"""The shared in-process rate limiter (app/ratelimit.py)."""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import ratelimit
from app.ratelimit import RateLimiter, client_ip, enforce


def _request(peer: str = "10.0.0.9", forwarded: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


def test_allows_up_to_the_limit_then_refuses():
    limiter = RateLimiter()
    assert [limiter.hit("b", "k", 3, 60)[0] for _ in range(4)] == [True, True, True, False]


def test_keys_and_buckets_are_counted_separately():
    limiter = RateLimiter()
    assert limiter.hit("b", "k1", 1, 60)[0]
    assert limiter.hit("b", "k2", 1, 60)[0]
    assert limiter.hit("other", "k1", 1, 60)[0]
    assert not limiter.hit("b", "k1", 1, 60)[0]


def test_the_window_resets(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock[0])
    limiter = RateLimiter()
    assert limiter.hit("b", "k", 1, 60)[0]
    assert not limiter.hit("b", "k", 1, 60)[0]
    clock[0] += 60
    assert limiter.hit("b", "k", 1, 60)[0]


def test_enforce_raises_429_with_retry_after():
    ratelimit.limiter.reset()
    enforce("t", "k", 1, 30)
    with pytest.raises(HTTPException) as exc:
        enforce("t", "k", 1, 30)
    assert exc.value.status_code == 429
    assert 1 <= int(exc.value.headers["Retry-After"]) <= 31


def test_client_ip_ignores_forwarded_for_by_default(monkeypatch):
    monkeypatch.setattr(ratelimit.settings, "trusted_proxy_hops", 0)
    assert client_ip(_request("10.0.0.9", forwarded="1.2.3.4")) == "10.0.0.9"


def test_client_ip_reads_the_trusted_hop_from_the_right(monkeypatch):
    monkeypatch.setattr(ratelimit.settings, "trusted_proxy_hops", 1)
    # The client can prepend anything; only the entry the trusted proxy appended is used.
    assert client_ip(_request("10.0.0.9", forwarded="6.6.6.6, 1.2.3.4")) == "1.2.3.4"
    assert client_ip(_request("10.0.0.9")) == "10.0.0.9"
