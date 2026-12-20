"""Limits on what one account can upload and keep stored (compliance documents, PAN proofs).

Three layers, cheapest first:
  1. app.main.BodySizeLimitMiddleware refuses an oversized request body before anything
     reads it, so nothing is spooled to temp disk.
  2. AuthenticatedUploadRoute checks the bearer session and the per-user upload rate before
     FastAPI parses the multipart body. FastAPI otherwise parses (and spools) the whole form
     before any dependency runs, so an anonymous caller could make the server store a body.
  3. The routes cap how many files can wait for review, counted under a row lock so that
     concurrent uploads cannot overshoot.

Why the caps count only files that are waiting for review: a file stops waiting only when a
platform reviewer decides it. The pending caps bound what an account can store without anyone
looking at it; everything else in storage has been through a human, so reviewer throughput
bounds it. Rejected files are kept because the review history refers to them.
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.deps import get_current_user
from app.documents.storage import LocalDocumentStorage, StorageFullError
from app.models import Document, DocumentType, Organization, PanVerification, ReviewStatus, User
from app.ratelimit import enforce

# Shared by PAN and compliance-document uploads. An NGO uploads four to six documents while
# onboarding, plus retries for a wrong file; 20 an hour leaves room for that and stops a loop.
UPLOAD_RATE_BUCKET = "upload"
UPLOAD_RATE_LIMIT = 20
UPLOAD_RATE_WINDOW_SECONDS = 3600

# A donor needs one PAN proof; a few pending allows replacing a blurry scan before review.
PAN_PENDING_PER_USER = 3
# Per organization and document type. Each type is one certificate, so three pending covers a
# corrected re-upload. "Other" collects several supporting files (annual report, audit, ...).
DOCUMENT_PENDING_PER_TYPE = 3
DOCUMENT_PENDING_OTHER = 5
# Across every organization the user uploads for. Any user can create an NGO organization, so
# per-organization caps alone would not bound one account. 20 is one organization's full set.
DOCUMENT_PENDING_PER_UPLOADER = 20


class AuthenticatedUploadRoute(APIRoute):
    """An APIRoute that authenticates and rate-limits the caller before the body is parsed.

    The endpoint still declares get_current_user for its own use; this only moves the
    refusal of anonymous and throttled callers ahead of FastAPI's form parsing.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            await run_in_threadpool(_authenticate_and_throttle, request.headers.get("authorization"))
            return await handler(request)

        return guarded


def _authenticate_and_throttle(authorization: str | None) -> None:
    with SessionLocal() as db:
        user_id = get_current_user(authorization=authorization, db=db).id
    enforce(UPLOAD_RATE_BUCKET, user_id, UPLOAD_RATE_LIMIT, UPLOAD_RATE_WINDOW_SECONDS)


def _lock(db: Session, model: type[User] | type[Organization], row_id: str) -> None:
    # FOR NO KEY UPDATE serializes uploads for this row without blocking inserts that only
    # reference it by foreign key (sessions, memberships, ...). Released at commit or rollback.
    db.execute(select(model.id).where(model.id == row_id).with_for_update(key_share=True))


def enforce_pan_quota(db: Session, user_id: str) -> None:
    """Refuse (409) a PAN upload while the user already has the maximum waiting for review."""
    _lock(db, User, user_id)
    pending = db.scalar(
        select(func.count())
        .select_from(PanVerification)
        .where(PanVerification.user_id == user_id, PanVerification.review_status == ReviewStatus.PENDING_REVIEW)
    )
    if pending >= PAN_PENDING_PER_USER:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"You already have {pending} PAN submissions waiting for review, the most allowed at once. "
            "You can upload another after a reviewer decides on one of them.",
        )


def enforce_document_quota(db: Session, user_id: str, org_id: str, doc_type: DocumentType) -> None:
    """Refuse (409) a document upload over the per-type or per-uploader pending caps."""
    # Always user first, then organization, so two uploads never wait on each other in a cycle.
    _lock(db, User, user_id)
    _lock(db, Organization, org_id)
    cap = DOCUMENT_PENDING_OTHER if doc_type is DocumentType.OTHER else DOCUMENT_PENDING_PER_TYPE
    of_type = db.scalar(
        select(func.count())
        .select_from(Document)
        .where(
            Document.org_id == org_id,
            Document.doc_type == doc_type,
            Document.review_status == ReviewStatus.PENDING_REVIEW,
        )
    )
    if of_type >= cap:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"This organization already has {of_type} {doc_type.value} documents waiting for review, "
            "the most allowed at once. You can upload another after a reviewer decides on one of them.",
        )
    by_uploader = db.scalar(
        select(func.count())
        .select_from(Document)
        .where(Document.uploaded_by_user_id == user_id, Document.review_status == ReviewStatus.PENDING_REVIEW)
    )
    if by_uploader >= DOCUMENT_PENDING_PER_UPLOADER:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"You already have {by_uploader} documents waiting for review across your organizations, "
            "the most allowed at once. You can upload more after a reviewer decides on some of them.",
        )


def store_or_refuse(storage: LocalDocumentStorage, content: bytes) -> str:
    """storage.put(content), or 507 when the storage volume is nearly full."""
    try:
        return storage.put(content)
    except StorageFullError:
        raise HTTPException(
            status.HTTP_507_INSUFFICIENT_STORAGE,
            "Uploads are paused because document storage is nearly full. Please try again later.",
        )
