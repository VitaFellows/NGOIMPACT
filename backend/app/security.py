import hashlib
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

# argon2-cffi's defaults: Argon2id, time_cost=3, memory_cost=64 MiB, parallelism=4 (the RFC 9106
# low-memory profile). Do not lower them to save memory; bound concurrency instead (below).
_hasher = PasswordHasher()

# Every hash or verify holds about 64 MiB while it runs. Bound how many run at once, process-wide,
# so a burst of logins or registrations queues for a slot instead of exhausting memory. Callers
# wait up to HASH_WAIT_SECONDS for a slot rather than failing fast: a short burst is normal.
MAX_CONCURRENT_HASHES = 4
HASH_WAIT_SECONDS = 10.0
_hash_slots = threading.BoundedSemaphore(MAX_CONCURRENT_HASHES)


class PasswordHashingBusy(RuntimeError):
    """No hashing slot became free within HASH_WAIT_SECONDS. The caller should answer 503."""


@contextmanager
def _hash_slot() -> Iterator[None]:
    if not _hash_slots.acquire(timeout=HASH_WAIT_SECONDS):
        raise PasswordHashingBusy("Password hashing is saturated; try again shortly")
    try:
        yield
    finally:
        _hash_slots.release()


def hash_password(password: str) -> str:
    with _hash_slot():
        return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    with _hash_slot():
        try:
            return _hasher.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError):
            return False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    # Only the hash is stored, so a database read cannot be replayed as a login.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
