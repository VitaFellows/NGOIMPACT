"""Upload limits: body size before parsing, login before parsing, per-user rate, stored-file quotas.

The body-size tests send real multipart requests, with and without a Content-Length, and check
that nothing was parsed, spooled to temp disk or written to storage.
"""

import anyio
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from starlette import formparsers

from app.config import settings
from app.db import SessionLocal
from app.documents import storage as storage_module
from app.documents import upload_guard
from app.main import UPLOAD_ENVELOPE_ALLOWANCE
from app.models import Document, PanVerification, User
from app.storage_dep import get_storage
from tests.helpers import auth, login, make_platform_admin, user_token

BOUNDARY = "vita-test-boundary"
VALID_PAN = "ABCDE1234F"


def _pdf(tag: str, size: int = 200) -> bytes:
    """A distinct PDF-signed payload per tag, so the duplicate-file check does not interfere."""
    head = f"%PDF-1.7\n% {tag}\n".encode()
    return head + b"0" * max(0, size - len(head))


def _multipart(fields: dict[str, str], content: bytes, filename: str = "doc.pdf", mime: str = "application/pdf") -> bytes:
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode()
        + content
        + b"\r\n"
    )
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"
DOC_FIELDS = {"doc_type": "REGISTRATION", "title": "Registration certificate"}
PAN_FIELDS = {"pan_number": VALID_PAN}


def _ngo_owner(client, email="owner@ngo.org", name="Shanti Trust"):
    token = user_token(client, email)
    org = client.post("/orgs", json={"name": name, "org_type": "NGO"}, headers=auth(token)).json()["id"]
    return token, org


def _new_org(client, token, name):
    return client.post("/orgs", json={"name": name, "org_type": "NGO"}, headers=auth(token)).json()["id"]


def _upload_doc(client, token, org, content, doc_type="REGISTRATION"):
    return client.post(
        f"/orgs/{org}/documents",
        data={"doc_type": doc_type, "title": "Certificate"},
        files={"file": ("doc.pdf", content, "application/pdf")},
        headers=auth(token),
    )


def _upload_pan(client, token, content):
    return client.post(
        "/me/pan-verification",
        data={"pan_number": VALID_PAN},
        files={"file": ("pan.pdf", content, "application/pdf")},
        headers=auth(token),
    )


def _admin(client):
    user_token(client, "ops@platform.org")
    make_platform_admin("ops@platform.org")
    return login(client, "ops@platform.org")


def _stored_files(storage_dir) -> int:
    return sum(1 for p in storage_dir.rglob("*") if p.is_file())


def _row_count(model) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(model))


@pytest.fixture()
def spooled(monkeypatch):
    """Every temporary file Starlette's multipart parser creates for a file part."""
    created = []

    class Recording(formparsers.SpooledTemporaryFile):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", Recording)
    return created


def _asgi_post(app, path: str, chunks: list[bytes], headers: list[tuple[bytes, bytes]]):
    """POST straight to the ASGI app, one receive() message per chunk, no Content-Length.

    TestClient hands the app a streamed body as a single message, so this is how a test sees
    the middleware stop reading part-way through. Returns (status, chunks consumed).
    """
    consumed = 0
    messages = []

    async def receive():
        nonlocal consumed
        if consumed < len(chunks):
            consumed += 1
            return {"type": "http.request", "body": chunks[consumed - 1], "more_body": consumed < len(chunks)}
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), *headers],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    anyio.run(app, scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    return status, consumed


# --- request body size, before anything parses it ---------------------------------------------


def test_oversized_document_upload_with_content_length_is_refused_unread(client, storage_dir, spooled):
    token, org = _ngo_owner(client)
    limit = settings.max_upload_bytes + UPLOAD_ENVELOPE_ALLOWANCE
    body = _multipart(DOC_FIELDS, _pdf("too big", limit + 1))
    files_before = _stored_files(storage_dir)

    r = client.post(f"/orgs/{org}/documents", content=body, headers={"Content-Type": MULTIPART, **auth(token)})

    assert r.request.headers["content-length"] == str(len(body))
    assert r.status_code == 413, r.text
    assert "larger than" in r.json()["detail"]
    assert r.headers.get("x-request-id")
    assert spooled == [], "the body must not have been parsed or spooled"
    assert _stored_files(storage_dir) == files_before
    assert _row_count(Document) == 0


def test_oversized_pan_upload_is_refused_even_without_login(client, storage_dir, spooled):
    body = _multipart(PAN_FIELDS, _pdf("too big", settings.max_upload_bytes + UPLOAD_ENVELOPE_ALLOWANCE + 1))
    files_before = _stored_files(storage_dir)

    r = client.post("/me/pan-verification", content=body, headers={"Content-Type": MULTIPART})

    assert r.status_code == 413, r.text
    assert spooled == []
    assert _stored_files(storage_dir) == files_before
    assert _row_count(PanVerification) == 0


def test_chunked_oversized_upload_without_content_length_is_refused(client, storage_dir, spooled):
    token = user_token(client, "donor@example.com")
    body = _multipart(PAN_FIELDS, _pdf("too big", settings.max_upload_bytes + UPLOAD_ENVELOPE_ALLOWANCE + 1))
    files_before = _stored_files(storage_dir)

    r = client.post(
        "/me/pan-verification",
        content=(body[i : i + 65536] for i in range(0, len(body), 65536)),
        headers={"Content-Type": MULTIPART, **auth(token)},
    )

    assert "content-length" not in r.request.headers
    assert r.request.headers["transfer-encoding"] == "chunked"
    assert r.status_code == 413, r.text
    assert spooled == []
    assert _stored_files(storage_dir) == files_before
    assert _row_count(PanVerification) == 0


def test_streamed_upload_stops_being_read_at_the_limit(client, monkeypatch, storage_dir, spooled):
    """Chunk by chunk, with no Content-Length: reading stops just past the limit, nothing reaches disk."""
    monkeypatch.setattr(settings, "max_upload_bytes", 1000)
    token, org = _ngo_owner(client)
    limit = 1000 + UPLOAD_ENVELOPE_ALLOWANCE
    chunk = 16 * 1024
    body = _multipart(DOC_FIELDS, _pdf("streamed", 4 * 1024 * 1024))
    chunks = [body[i : i + chunk] for i in range(0, len(body), chunk)]
    files_before = _stored_files(storage_dir)

    status, consumed = _asgi_post(
        client.app,
        f"/orgs/{org}/documents",
        chunks,
        [(b"content-type", MULTIPART.encode()), (b"authorization", f"Bearer {token}".encode()), (b"transfer-encoding", b"chunked")],
    )

    assert status == 413
    assert consumed == limit // chunk + 1, f"read {consumed} of {len(chunks)} chunks"
    # The parser had started on the file part in memory; it never spilled to a temp file.
    assert all(not f._rolled for f in spooled)
    assert _stored_files(storage_dir) == files_before
    assert _row_count(Document) == 0


def test_invalid_content_length_is_refused(client, spooled):
    status, consumed = _asgi_post(
        client.app, "/me/pan-verification", [b"x"], [(b"content-type", MULTIPART.encode()), (b"content-length", b"-5")]
    )
    assert status == 400
    assert consumed == 0


def test_body_limit_also_covers_non_multipart_bodies(client):
    """One limit for every content type, so a form cannot be sent under another Content-Type to dodge it."""
    big = b'{"email": "a@b.org", "password": "' + b"x" * (settings.max_upload_bytes + UPLOAD_ENVELOPE_ALLOWANCE) + b'"}'
    r = client.post("/auth/login", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    r = client.post("/me/pan-verification", content=big, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_a_file_of_exactly_the_maximum_size_is_still_accepted(client, storage_dir):
    token, org = _ngo_owner(client)
    content = _pdf("max size", settings.max_upload_bytes)

    r = _upload_doc(client, token, org, content)

    assert r.status_code == 201, r.text
    assert r.json()["size_bytes"] == settings.max_upload_bytes
    with SessionLocal() as db:  # do not leave 10 MB behind in the test storage directory
        get_storage().delete(db.scalar(select(Document.storage_key).where(Document.id == r.json()["id"])))


# --- login and rate limit, before parsing --------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-real-session"}])
def test_upload_without_a_valid_session_is_refused_before_parsing(client, storage_dir, spooled, headers):
    token, org = _ngo_owner(client)
    files_before = _stored_files(storage_dir)

    for path, fields in ((f"/orgs/{org}/documents", DOC_FIELDS), ("/me/pan-verification", PAN_FIELDS)):
        r = client.post(path, content=_multipart(fields, _pdf("anon")), headers={"Content-Type": MULTIPART, **headers})
        assert r.status_code == 401, r.text

    assert spooled == [], "an anonymous body must never be parsed"
    assert _stored_files(storage_dir) == files_before
    # The same request with a session is parsed and stored: the fixture does see parsing.
    assert _upload_doc(client, token, org, _pdf("signed in")).status_code == 201
    assert len(spooled) == 1


def test_upload_rate_limit_is_per_user_and_shared_by_both_routes(client, monkeypatch, spooled):
    monkeypatch.setattr(upload_guard, "UPLOAD_RATE_LIMIT", 3)
    token, org = _ngo_owner(client)

    assert _upload_pan(client, token, _pdf("pan 1")).status_code == 201
    assert _upload_doc(client, token, org, _pdf("doc 1")).status_code == 201
    # Refused uploads count too: the limit is on attempts.
    assert _upload_doc(client, token, org, b"not a pdf").status_code == 422
    parsed = len(spooled)

    r = _upload_doc(client, token, org, _pdf("doc 2"))
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) > 0
    assert _upload_pan(client, token, _pdf("pan 2")).status_code == 429
    assert len(spooled) == parsed, "a throttled upload must not be parsed"

    # Another user has their own allowance.
    other = user_token(client, "donor@example.com")
    assert _upload_pan(client, other, _pdf("other pan")).status_code == 201
    # Reading is not throttled.
    assert client.get(f"/orgs/{org}/documents", headers=auth(token)).status_code == 200


# --- stored-file quotas --------------------------------------------------------------------------


def test_pan_submissions_waiting_for_review_are_capped_per_user(client, storage_dir):
    token = user_token(client, "donor@example.com")
    ids = []
    for i in range(upload_guard.PAN_PENDING_PER_USER):
        r = _upload_pan(client, token, _pdf(f"pan {i}"))
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    files_before = _stored_files(storage_dir)

    r = _upload_pan(client, token, _pdf("one too many"))
    assert r.status_code == 409, r.text
    assert "waiting for review" in r.json()["detail"]
    assert _stored_files(storage_dir) == files_before
    assert _row_count(PanVerification) == upload_guard.PAN_PENDING_PER_USER

    # Once a reviewer decides one, there is room again.
    admin = _admin(client)
    decided = client.post(
        f"/admin/pan-verifications/{ids[0]}/decisions",
        json={"decision": "REJECTED", "reason": "blurry scan"},
        headers=auth(admin),
    )
    assert decided.status_code == 201, decided.text
    assert _upload_pan(client, token, _pdf("retake")).status_code == 201


def test_documents_waiting_for_review_are_capped_per_org_and_type(client, storage_dir):
    token, org = _ngo_owner(client)
    ids = []
    for i in range(upload_guard.DOCUMENT_PENDING_PER_TYPE):
        r = _upload_doc(client, token, org, _pdf(f"reg {i}"))
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    files_before = _stored_files(storage_dir)

    r = _upload_doc(client, token, org, _pdf("reg extra"))
    assert r.status_code == 409, r.text
    assert "REGISTRATION documents waiting for review" in r.json()["detail"]
    assert _stored_files(storage_dir) == files_before

    # Other types have their own allowance; "Other" allows more.
    assert _upload_doc(client, token, org, _pdf("pan doc"), doc_type="PAN").status_code == 201
    for i in range(upload_guard.DOCUMENT_PENDING_OTHER):
        assert _upload_doc(client, token, org, _pdf(f"other {i}"), doc_type="OTHER").status_code == 201
    assert _upload_doc(client, token, org, _pdf("other extra"), doc_type="OTHER").status_code == 409

    # A decided document no longer counts.
    admin = _admin(client)
    decided = client.post(
        f"/admin/documents/{ids[0]}/decisions", json={"decision": "REJECTED", "reason": "unreadable"}, headers=auth(admin)
    )
    assert decided.status_code == 201, decided.text
    assert _upload_doc(client, token, org, _pdf("reg retake")).status_code == 201


def test_documents_waiting_for_review_are_capped_per_uploader_across_orgs(client, monkeypatch):
    monkeypatch.setattr(upload_guard, "DOCUMENT_PENDING_PER_UPLOADER", 2)
    token, org_a = _ngo_owner(client)
    org_b = _new_org(client, token, "Second Trust")

    assert _upload_doc(client, token, org_a, _pdf("a")).status_code == 201
    assert _upload_doc(client, token, org_b, _pdf("b")).status_code == 201
    r = _upload_doc(client, token, _new_org(client, token, "Third Trust"), _pdf("c"))
    assert r.status_code == 409, r.text
    assert "across your organizations" in r.json()["detail"]


def test_quota_count_is_taken_under_a_row_lock(client):
    """A second upload for the same user waits for the first to commit before it counts."""
    user_token(client, "donor@example.com")
    with SessionLocal() as db:
        user_id = db.scalar(select(User.id).where(User.email == "donor@example.com"))

    first = SessionLocal()
    second = SessionLocal()
    try:
        upload_guard.enforce_pan_quota(first, user_id)
        second.execute(text("SET lock_timeout = '300ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            upload_guard.enforce_pan_quota(second, user_id)
    finally:
        first.rollback()
        second.rollback()
        first.close()
        second.close()


def test_upload_is_refused_when_storage_is_nearly_full(client, monkeypatch, storage_dir):
    monkeypatch.setattr(storage_module, "MIN_FREE_BYTES", 1 << 62)
    token, org = _ngo_owner(client)
    files_before = _stored_files(storage_dir)

    r = _upload_pan(client, token, _pdf("pan"))
    assert r.status_code == 507, r.text
    assert "nearly full" in r.json()["detail"]
    assert _upload_doc(client, token, org, _pdf("doc")).status_code == 507
    assert _stored_files(storage_dir) == files_before
    assert _row_count(PanVerification) == 0
    assert _row_count(Document) == 0

