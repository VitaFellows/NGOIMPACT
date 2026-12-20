"""GET /geocode relays to the public Nominatim service, which allows the whole server one
request per second. The route needs a session and is rate limited; the service caches
answers and spaces out upstream requests."""

import asyncio

import pytest

from app.services import geocoding
from tests.helpers import auth, user_token


@pytest.fixture(autouse=True)
def _fresh_geocoder_state(monkeypatch):
    geocoding.reset_state()
    # Tests must not sleep a second per lookup; the spacing rule itself is tested directly.
    monkeypatch.setattr(geocoding, "_MIN_INTERVAL_SECONDS", 0.0)
    yield
    geocoding.reset_state()


def _counting_fetch(monkeypatch, answers: dict):
    calls: list[str] = []

    async def _fetch(query):
        calls.append(query)
        answer = answers.get(query.casefold(), "error")
        if answer == "error":
            return False, None
        return True, answer

    monkeypatch.setattr(geocoding, "_fetch", _fetch)
    return calls


def test_geocode_requires_a_session(client):
    assert client.get("/geocode", params={"q": "Mumbai"}).status_code == 401


def test_geocode_is_rate_limited_per_client(client):
    token = user_token(client, "donor@example.org")
    from app.routers.feed import GEOCODE_PER_IP_PER_MINUTE

    for _ in range(GEOCODE_PER_IP_PER_MINUTE):
        assert client.get("/geocode", params={"q": "Mumbai"}, headers=auth(token)).status_code == 200
    r = client.get("/geocode", params={"q": "Mumbai"}, headers=auth(token))
    assert r.status_code == 429
    assert r.headers.get("Retry-After")


def test_anonymous_calls_count_against_the_ip_limit_too(client):
    from app.routers.feed import GEOCODE_PER_IP_PER_MINUTE

    for _ in range(GEOCODE_PER_IP_PER_MINUTE):
        assert client.get("/geocode", params={"q": "x"}).status_code == 401
    assert client.get("/geocode", params={"q": "x"}).status_code == 429


def test_repeated_queries_reach_nominatim_once(monkeypatch):
    calls = _counting_fetch(monkeypatch, {"mumbai": (19.07, 72.87, "Mumbai, India")})

    first = asyncio.run(geocoding.geocode("Mumbai"))
    second = asyncio.run(geocoding.geocode("  mumbai "))

    assert calls == ["Mumbai"]
    assert (first.lat, first.lon) == (second.lat, second.lon) == (19.07, 72.87)
    # Each caller keeps its own wording: profile saves key stored points by it.
    assert first.query == "Mumbai" and second.query == "mumbai"


def test_a_place_nominatim_does_not_know_is_cached_as_not_found(monkeypatch):
    calls = _counting_fetch(monkeypatch, {"nowhereville": None})

    assert asyncio.run(geocoding.geocode("Nowhereville")) is None
    assert asyncio.run(geocoding.geocode("Nowhereville")) is None
    assert calls == ["Nowhereville"]


def test_a_failed_request_is_not_cached(monkeypatch):
    calls = _counting_fetch(monkeypatch, {})

    assert asyncio.run(geocoding.geocode("Pune")) is None
    assert asyncio.run(geocoding.geocode("Pune")) is None
    assert calls == ["Pune", "Pune"]


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(geocoding, "_cache", geocoding._TTLCache(max_entries=2))
    calls = _counting_fetch(monkeypatch, {"a": (1.0, 1.0, "A"), "b": (2.0, 2.0, "B"), "c": (3.0, 3.0, "C")})

    for q in ("a", "b", "c", "a"):
        asyncio.run(geocoding.geocode(q))
    # "a" was evicted when "c" arrived, so it is fetched again.
    assert calls == ["a", "b", "c", "a"]


def test_upstream_requests_are_spaced_and_refused_when_the_queue_is_long(monkeypatch):
    monkeypatch.setattr(geocoding, "_MIN_INTERVAL_SECONDS", 1.0)
    monkeypatch.setattr(geocoding, "_MAX_WAIT_SECONDS", 2.5)

    waits = [geocoding._reserve_slot() for _ in range(5)]

    assert waits[0] == pytest.approx(0.0, abs=0.05)
    assert waits[1] == pytest.approx(1.0, abs=0.05)
    assert waits[2] == pytest.approx(2.0, abs=0.05)
    # The next slot is three seconds out, past the allowed wait: give up instead of queueing.
    assert waits[3] is None and waits[4] is None


def test_a_refused_slot_returns_none_without_calling_nominatim(monkeypatch):
    calls = _counting_fetch(monkeypatch, {"delhi": (28.6, 77.2, "Delhi")})
    monkeypatch.setattr(geocoding, "_reserve_slot", lambda: None)

    assert asyncio.run(geocoding.geocode("Delhi")) is None
    assert calls == []
