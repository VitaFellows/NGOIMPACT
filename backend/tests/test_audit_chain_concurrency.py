"""Concurrent audit writers keep one unbroken hash chain (F35).

record_audit reads the latest row_hash and inserts a row chained to it. Under READ
COMMITTED, two transactions doing that at once would both read the same previous hash and
fork the chain, and GET /admin/audit/verify would then report a break. record_audit
serializes the read and the insert with a transaction-scoped advisory lock, held until the
writer's transaction commits or rolls back.

audit_events is append-only and never truncated between tests, so each check is scoped
with since_seq to the rows written by the test itself (see test_audit_export_and_verify).
"""

import threading
import time
import uuid

from sqlalchemy import select

from app.audit import record_audit
from app.db import SessionLocal
from app.models import AuditEvent
from tests.helpers import PASSWORD, auth, login, make_platform_admin, user_token


def _admin(client) -> str:
    user_token(client, "ops@platform.org")
    make_platform_admin("ops@platform.org")
    return login(client, "ops@platform.org")


def _latest_seq() -> int:
    with SessionLocal() as db:
        return db.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc()).limit(1)) or 0


def _rows_after(seq: int) -> list[AuditEvent]:
    with SessionLocal() as db:
        return list(db.scalars(select(AuditEvent).where(AuditEvent.seq > seq).order_by(AuditEvent.seq)).all())


def _audit(db, action: str) -> None:
    record_audit(db, action=action, resource_type="test", resource_id=str(uuid.uuid4()), actor_user_id=None)


def _assert_one_chain(client, admin: str, since: int, expected_rows: int) -> None:
    rows = _rows_after(since)
    assert len(rows) >= expected_rows
    prev_hashes = [r.prev_hash for r in rows]
    assert len(set(prev_hashes)) == len(prev_hashes), "two rows chained to the same predecessor"
    for earlier, later in zip(rows, rows[1:]):
        assert later.prev_hash == earlier.row_hash

    result = client.get(f"/admin/audit/verify?since_seq={since + 1}", headers=auth(admin)).json()
    assert result["valid"] is True, result
    assert result["first_broken_seq"] is None
    assert result["checked"] == len(rows)


def test_a_second_writer_waits_until_the_first_commits(client):
    admin = _admin(client)
    since = _latest_seq()

    first = SessionLocal()
    _audit(first, "test.chain.first")  # holds the chain lock, not yet committed

    finished = threading.Event()
    errors: list[BaseException] = []

    def second_writer():
        try:
            with SessionLocal() as db:
                _audit(db, "test.chain.second")
                db.commit()
        except BaseException as exc:  # surfaced in the main thread below
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=second_writer)
    thread.start()
    try:
        # Without the lock the second writer reads the same previous hash and finishes at once.
        assert not finished.wait(0.5), "the second writer did not wait for the first transaction"
    finally:
        first.commit()
        first.close()
        thread.join(timeout=10)

    assert finished.is_set() and not errors, errors
    first_row, second_row = [r for r in _rows_after(since) if r.action.startswith("test.chain.")]
    assert first_row.action == "test.chain.first"
    assert second_row.prev_hash == first_row.row_hash
    _assert_one_chain(client, admin, since, expected_rows=2)


def test_a_rolled_back_writer_releases_the_lock(client):
    admin = _admin(client)
    since = _latest_seq()

    abandoned = SessionLocal()
    _audit(abandoned, "test.chain.rolled_back")
    abandoned.rollback()
    abandoned.close()

    with SessionLocal() as db:
        _audit(db, "test.chain.after_rollback")
        db.commit()

    actions = [r.action for r in _rows_after(since)]
    assert actions == ["test.chain.after_rollback"]
    _assert_one_chain(client, admin, since, expected_rows=1)


def test_concurrent_sessions_append_to_one_chain(client):
    admin = _admin(client)
    since = _latest_seq()
    writers = 6
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []

    def writer(n: int):
        try:
            with SessionLocal() as db:
                barrier.wait(timeout=10)
                _audit(db, f"test.chain.concurrent.{n}")
                # Hold the transaction open so that, without the lock, every writer would
                # read the previous hash before any of them committed.
                time.sleep(0.2)
                db.commit()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    _assert_one_chain(client, admin, since, expected_rows=writers)


def test_concurrent_audited_requests_keep_the_chain_valid(client):
    """The scenario in F35: simultaneous anonymous registrations, each writing an audit row."""
    admin = _admin(client)
    since = _latest_seq()
    requests = 8
    barrier = threading.Barrier(requests)
    statuses: list[int] = []
    errors: list[BaseException] = []

    def register(n: int):
        try:
            barrier.wait(timeout=10)
            r = client.post(
                "/auth/register",
                json={"email": f"racer{n}@example.org", "password": PASSWORD, "full_name": f"Racer {n}"},
            )
            statuses.append(r.status_code)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=register, args=(n,)) for n in range(requests)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, errors
    assert statuses == [201] * requests
    _assert_one_chain(client, admin, since, expected_rows=requests)
