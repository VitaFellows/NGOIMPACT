from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.config import settings
from app.db import get_db
from app.deps import get_current_user
from app.models import SessionRecord, User
from app.ratelimit import enforce, rate_limit_by_ip, refuse_if_exhausted
from app.schemas import LoginIn, RegisterIn, TokenOut, UserOut
from app.security import PasswordHashingBusy, hash_password, hash_token, new_session_token, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])

# Every login attempt from one IP, successful or not.
LOGIN_IP_LIMIT, LOGIN_IP_WINDOW = 30, 60
# Failed logins for one email, from any IP. Once used up, that email is refused (429) until the
# window resets, even with the right password. Unknown emails are counted the same way, so the
# lockout itself does not reveal whether an account exists.
LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW = 10, 15 * 60
# Registrations from one IP. Also the only brake on probing the 409 below for registered emails.
REGISTER_IP_LIMIT, REGISTER_IP_WINDOW = 20, 60 * 60


def _user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_platform_admin=user.is_platform_admin,
    )


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit_by_ip("register", REGISTER_IP_LIMIT, REGISTER_IP_WINDOW))],
)
def register(payload: RegisterIn, db: Session = Depends(get_db)) -> UserOut:
    email = payload.email.lower()
    user = User(email=email, password_hash=_hash(payload.password), full_name=payload.full_name)
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        # Known gap: this tells any caller that the email has an account. Hiding it needs email
        # verification (a uniform "check your inbox" reply), which is not built yet. Until then
        # the per-IP limit on this route is the only mitigation.
        raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists")
    record_audit(db, action="user.registered", resource_type="user", resource_id=user.id, actor_user_id=user.id)
    db.commit()
    return _user_out(user)


@router.post(
    "/login",
    response_model=TokenOut,
    dependencies=[Depends(rate_limit_by_ip("login", LOGIN_IP_LIMIT, LOGIN_IP_WINDOW))],
)
def login(payload: LoginIn, db: Session = Depends(get_db)) -> TokenOut:
    email = payload.email.lower()
    # Checked before any password work, so a locked email costs no Argon2 time.
    refuse_if_exhausted("login_failures", email, LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW)
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not _verify(user.password_hash, payload.password):
        # Only failures count towards the per-email limit; a successful login uses none of it.
        enforce("login_failures", email, LOGIN_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW)
        # Same message for unknown email and wrong password, to avoid account enumeration.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Email or password is incorrect")
    token = new_session_token()
    db.add(
        SessionRecord(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours),
        )
    )
    record_audit(db, action="user.logged_in", resource_type="user", resource_id=user.id, actor_user_id=user.id)
    db.commit()
    return TokenOut(access_token=token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    authorization: str | None = Header(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    # The session that was just validated is revoked; other sessions for the user stay live.
    token_hash = hash_token(_bearer(authorization))
    record = db.scalar(select(SessionRecord).where(SessionRecord.token_hash == token_hash))
    if record is not None and record.revoked_at is None:
        record.revoked_at = datetime.now(UTC)
    record_audit(db, action="user.logged_out", resource_type="user", resource_id=user.id, actor_user_id=user.id)
    db.commit()


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> UserOut:
    return _user_out(user)


def _bearer(authorization: str | None) -> str:
    return (authorization or "").removeprefix("Bearer ").strip()


def _busy() -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The server is busy. Please try again in a moment.",
        headers={"Retry-After": "5"},
    )


def _hash(password: str) -> str:
    try:
        return hash_password(password)
    except PasswordHashingBusy:
        raise _busy() from None


def _verify(password_hash: str, password: str) -> bool:
    try:
        return verify_password(password_hash, password)
    except PasswordHashingBusy:
        raise _busy() from None
