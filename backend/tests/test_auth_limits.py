"""Login and registration limits, and the bound on concurrent Argon2 work (F10, F11, F14)."""

import threading
import time

from app import ratelimit, security
from app.routers.auth import LOGIN_FAILURE_LIMIT, LOGIN_IP_LIMIT, REGISTER_IP_LIMIT
from tests.helpers import PASSWORD, auth, login, register

WRONG = "wrong-password-123"


def _login(client, email, password=PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def _fail(client, email, times):
    for _ in range(times):
        assert _login(client, email, WRONG).status_code == 401


def test_failed_logins_lock_the_email_even_with_the_right_password(client):
    register(client, "ada@example.org")
    _fail(client, "ada@example.org", LOGIN_FAILURE_LIMIT)
    r = _login(client, "ada@example.org")
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0


def test_successful_logins_do_not_use_up_the_failure_limit(client):
    register(client, "ada@example.org")
    _fail(client, "ada@example.org", LOGIN_FAILURE_LIMIT - 1)
    for _ in range(5):
        assert _login(client, "ada@example.org").status_code == 200
    # Only now is the limit reached: the successes above were not counted.
    _fail(client, "ada@example.org", 1)
    assert _login(client, "ada@example.org").status_code == 429


def test_lockout_is_per_email_and_case_insensitive(client):
    register(client, "ada@example.org")
    register(client, "bob@example.org")
    _fail(client, "Ada@Example.org", LOGIN_FAILURE_LIMIT)
    assert _login(client, "ada@example.org").status_code == 429
    assert login(client, "bob@example.org")


def test_unknown_email_is_locked_the_same_way_so_lockout_reveals_nothing(client):
    register(client, "ada@example.org")
    _fail(client, "ada@example.org", LOGIN_FAILURE_LIMIT)
    _fail(client, "ghost@example.org", LOGIN_FAILURE_LIMIT)
    known = _login(client, "ada@example.org", WRONG)
    unknown = _login(client, "ghost@example.org", WRONG)
    assert known.status_code == unknown.status_code == 429
    assert known.json() == unknown.json()


def test_lockout_lifts_when_the_window_resets(client, monkeypatch):
    clock = [time.monotonic()]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock[0])
    register(client, "ada@example.org")
    _fail(client, "ada@example.org", LOGIN_FAILURE_LIMIT)
    assert _login(client, "ada@example.org").status_code == 429
    # Step past the boundary: (t + 900) - t can round to 899.99... in floating point.
    clock[0] += 15 * 60 + 1
    assert _login(client, "ada@example.org").status_code == 200


def test_login_is_limited_per_ip(client):
    # Different unknown emails, so the per-email failure limit never applies.
    for i in range(LOGIN_IP_LIMIT):
        assert _login(client, f"ghost{i}@example.org", WRONG).status_code == 401
    assert _login(client, "someone-else@example.org", WRONG).status_code == 429


def test_register_is_limited_per_ip(client):
    for i in range(REGISTER_IP_LIMIT):
        register(client, f"user{i}@example.org")
    r = client.post("/auth/register", json={"email": "one-more@example.org", "password": PASSWORD, "full_name": "X"})
    assert r.status_code == 429


def test_logout_then_reuse_of_the_token_is_refused(client):
    register(client, "ada@example.org")
    token = login(client, "ada@example.org")
    assert client.post("/auth/logout", headers=auth(token)).status_code == 204
    # A second sign-out with the revoked token is refused; the frontend clears its copy anyway.
    assert client.post("/auth/logout", headers=auth(token)).status_code == 401


def test_password_hashing_runs_at_most_the_configured_number_at_once(monkeypatch):
    running, peak, lock = [0], [0], threading.Lock()

    class SlowHasher:
        def hash(self, password):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.05)
            with lock:
                running[0] -= 1
            return "hashed"

    monkeypatch.setattr(security, "_hasher", SlowHasher())
    threads = [threading.Thread(target=security.hash_password, args=("x" * 12,)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert 1 < peak[0] <= security.MAX_CONCURRENT_HASHES


def test_hashing_waits_for_a_free_slot_instead_of_failing_fast(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(security, "_hash_slots", slots)
    slots.acquire()
    threading.Timer(0.2, slots.release).start()
    assert security.verify_password(security._hasher.hash(PASSWORD), PASSWORD) is True


def test_login_answers_503_when_no_hashing_slot_frees_up_in_time(client, monkeypatch):
    register(client, "ada@example.org")
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(security, "_hash_slots", slots)
    monkeypatch.setattr(security, "HASH_WAIT_SECONDS", 0.05)
    r = _login(client, "ada@example.org")
    assert r.status_code == 503
    assert r.headers["Retry-After"]


def test_exhausted_checks_the_limit_without_counting_an_attempt():
    limiter = ratelimit.RateLimiter()
    for _ in range(5):
        assert limiter.exhausted("b", "k", 2, 60)[0] is False
    limiter.hit("b", "k", 2, 60)
    assert limiter.exhausted("b", "k", 2, 60)[0] is False
    limiter.hit("b", "k", 2, 60)
    exhausted, retry_after = limiter.exhausted("b", "k", 2, 60)
    assert exhausted is True and 0 < retry_after <= 60
