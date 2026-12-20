import json
import logging
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings
from app.context import correlation_id
from app.db import engine
from app.routers import admin, admin_bootstrap, admin_intelligence, auth, campaigns, campaigns_public, conversations, csr_profiles, documents, donations, email_notifications, escalations, feed, inbox, notifications, onboarding, opportunities, orgs, pan_verification, payments, profiles, projects, proposals, public, social_receipts

log = logging.getLogger("vitainspire")

# Room for the multipart envelope around an uploaded file: boundaries, part headers and the
# small text fields (title, document type, PAN number). The file itself is held to
# settings.max_upload_bytes by the upload routes.
UPLOAD_ENVELOPE_ALLOWANCE = 64 * 1024


class _BodyTooLarge(HTTPException):
    """Raised from receive() when a streamed body passes the limit.

    An HTTPException so that FastAPI's form parsing re-raises it and the exception handler
    answers 413, instead of reporting a generic body-parsing error.
    """

    def __init__(self, limit: int) -> None:
        super().__init__(413, f"The request body is larger than the {limit:,}-byte limit")


class BodySizeLimitMiddleware:
    """Refuse a request body larger than an upload may be, before anything reads or spools it.

    FastAPI parses a multipart body, writing file parts to a temporary file, before it runs
    authentication or any route code, so the routes' own max_upload_bytes check comes too late
    to protect the temp disk. Every body is held to settings.max_upload_bytes plus
    UPLOAD_ENVELOPE_ALLOWANCE; no route accepts anything larger, and applying one limit to all
    content types means a form cannot slip past it under another Content-Type.

    - With a Content-Length over the limit, the request is answered 413 without reading it.
    - Without one (chunked), receive() is counted and the request fails with 413 as soon as
      the running total passes the limit.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = settings.max_upload_bytes + UPLOAD_ENVELOPE_ALLOWANCE
        declared = next((v for k, v in scope["headers"] if k == b"content-length"), None)
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                length = -1
            if length < 0:
                await _send_error(send, 400, "Invalid Content-Length header")
                return
            if length > limit:
                await _send_error(send, 413, _BodyTooLarge(limit).detail)
                return

        received = 0

        async def counted_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge(limit)
            return message

        response_started = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, tracked_send)
        except _BodyTooLarge as exc:
            # Normally answered by the exception handler; this covers a read outside a route.
            if response_started:
                raise
            await _send_error(send, 413, exc.detail)


async def _send_error(send: Send, status_code: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


def create_app() -> FastAPI:
    app = FastAPI(title="Imparency API", version="0.1.0")

    # Added before the correlation middleware, so it sits inside it: neither reads the body, and
    # this way the 413 raised from receive() is not wrapped by BaseHTTPMiddleware's task group
    # (which would turn it into a generic 400) and the response still carries x-request-id.
    app.add_middleware(BodySizeLimitMiddleware)

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        # Honour an upstream id if one is supplied; otherwise mint one. Stored for audit rows and logs.
        incoming = request.headers.get("x-request-id")
        cid = incoming if incoming and len(incoming) <= 64 else str(uuid.uuid4())
        token = correlation_id.set(cid)
        try:
            response = await call_next(request)
        finally:
            correlation_id.reset(token)
        response.headers["x-request-id"] = cid
        return response

    @app.exception_handler(RuntimeError)
    async def internal_error(request: Request, exc: RuntimeError):
        log.error("internal error cid=%s path=%s: %s", correlation_id.get(), request.url.path, exc)
        return JSONResponse({"detail": "Internal error", "request_id": correlation_id.get()}, status_code=500)

    @app.get("/health")
    def health() -> dict:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
        return {"status": "ok"}

    app.include_router(auth.router)
    app.include_router(orgs.router)
    app.include_router(profiles.router)
    app.include_router(csr_profiles.router)
    app.include_router(projects.router)
    app.include_router(onboarding.router)
    app.include_router(documents.router)
    app.include_router(pan_verification.router)
    app.include_router(donations.router)
    app.include_router(opportunities.router)
    app.include_router(opportunities.ngo_router)
    app.include_router(proposals.router)
    app.include_router(campaigns.router)
    app.include_router(campaigns_public.router)
    app.include_router(conversations.router)
    app.include_router(inbox.router)
    app.include_router(notifications.router)
    app.include_router(email_notifications.router)
    app.include_router(escalations.router)
    app.include_router(payments.router)
    app.include_router(social_receipts.router)
    app.include_router(social_receipts.router_receipts)
    app.include_router(public.router)
    app.include_router(feed.router)
    app.include_router(feed.geocode_router)
    app.include_router(admin.router)
    app.include_router(admin_bootstrap.router)
    app.include_router(admin_intelligence.router)
    return app


app = create_app()
