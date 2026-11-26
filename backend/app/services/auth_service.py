import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AppError, Conflict, RateLimited, Unauthorized
from app.core.security import (
    DUMMY_HASH,
    create_access_token,
    generate_token,
    hash_password,
    hash_token,
    password_needs_rehash,
    utcnow,
    verify_password,
)
from app.models import (
    AuditLog,
    EmailVerificationToken,
    OAuthAccount,
    PasswordResetToken,
    RefreshToken,
    User,
)
from app.schemas.auth import UserOut

log = logging.getLogger("nexis.auth")


def audit(db: Session, owner_id: str | None, action: str, target_type: str | None = None,
          target_id: str | None = None, **meta) -> None:
    db.add(AuditLog(owner_id=owner_id, action=action, target_type=target_type, target_id=target_id, meta=meta))


def user_out(db: Session, user: User) -> UserOut:
    providers = list(db.scalars(select(OAuthAccount.provider).where(OAuthAccount.user_id == user.id)))
    return UserOut(id=user.id, email=user.email, full_name=user.full_name, email_verified=user.email_verified,
                   has_password=bool(user.password_hash), providers=providers, created_at=user.created_at)


def register(db: Session, full_name: str, email: str, password: str) -> User:
    if db.scalar(select(User.id).where(User.email == email)):
        raise Conflict("An account with this email already exists", code="email_taken")
    user = User(email=email, full_name=full_name, password_hash=hash_password(password))
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:  # concurrent signup race
        db.rollback()
        raise Conflict("An account with this email already exists", code="email_taken") from exc
    audit(db, user.id, "user.signup", "user", user.id)
    db.commit()
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email))
    # Always run a hash verification so response time does not reveal account existence.
    ok = verify_password(password, user.password_hash if user else DUMMY_HASH)
    if not user or not user.password_hash or not ok or not user.is_active:
        raise Unauthorized("Invalid email or password", code="invalid_credentials")
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = utcnow()
    audit(db, user.id, "user.login", "user", user.id)
    db.commit()
    return user


def _new_refresh(db: Session, user_id: str, family_id: str | None, ua: str | None) -> tuple[str, RefreshToken]:
    raw = generate_token(48)
    row = RefreshToken(user_id=user_id, token_hash=hash_token(raw), user_agent=(ua or "")[:255] or None,
                       expires_at=utcnow() + timedelta(days=get_settings().refresh_token_days))
    if family_id:
        row.family_id = family_id
    db.add(row)
    db.flush()
    return raw, row


def issue_session(db: Session, user: User, ua: str | None) -> tuple[str, str, str]:
    raw, _ = _new_refresh(db, user.id, None, ua)
    db.commit()
    return create_access_token(user.id), raw, generate_token(24)


def rotate_refresh(db: Session, raw: str | None, ua: str | None) -> tuple[User, str, str, str]:
    if not raw:
        raise Unauthorized("No refresh token", code="no_refresh")
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
    if row is None:
        raise Unauthorized("Invalid refresh token", code="invalid_refresh")
    if row.revoked_at is not None:
        # Reuse of a rotated/revoked token: assume theft and revoke the whole family.
        db.execute(update(RefreshToken).where(RefreshToken.family_id == row.family_id,
                                              RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
        audit(db, row.user_id, "session.reuse_detected", "refresh_token", row.id)
        db.commit()
        log.warning("Refresh token reuse detected for user %s", row.user_id)
        raise Unauthorized("Session is no longer valid", code="refresh_reuse")
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=utcnow().tzinfo)
    if expires <= utcnow():
        raise Unauthorized("Session expired", code="refresh_expired")
    user = db.get(User, row.user_id)
    if not user or not user.is_active:
        raise Unauthorized("Account not found or disabled")
    new_raw, new_row = _new_refresh(db, user.id, row.family_id, ua)
    row.revoked_at = utcnow()
    row.replaced_by_id = new_row.id
    db.commit()
    return user, create_access_token(user.id), new_raw, generate_token(24)


def revoke_refresh(db: Session, raw: str | None) -> None:
    if not raw:
        return
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
    if row:
        db.execute(update(RefreshToken).where(RefreshToken.family_id == row.family_id,
                                              RefreshToken.revoked_at.is_(None)).values(revoked_at=utcnow()))
        db.commit()


def revoke_all_sessions(db: Session, user_id: str, except_hash: str | None = None) -> None:
    stmt = update(RefreshToken).where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
    if except_hash:
        stmt = stmt.where(RefreshToken.token_hash != except_hash)
    db.execute(stmt.values(revoked_at=utcnow()))
    db.commit()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=utcnow().tzinfo)


def _consume(db: Session, model, row_id: str) -> bool:
    """Atomically mark a one-time token as used. False if somebody else consumed it first (race / double click)."""
    res = db.execute(update(model).where(model.id == row_id, model.used_at.is_(None)).values(used_at=utcnow()),
                     execution_options={"synchronize_session": False})
    return res.rowcount == 1


# ---------------- email verification ----------------
def verification_cooldown_remaining(db: Session, user: User) -> int:
    """Seconds the user must still wait before another verification email may be requested (0 = may send now)."""
    last = db.scalar(select(func.max(EmailVerificationToken.created_at)).where(EmailVerificationToken.user_id == user.id))
    if last is None:
        return 0
    wait = get_settings().email_resend_cooldown_seconds - (utcnow() - _aware(last)).total_seconds()
    return max(0, int(wait) + (1 if wait > 0 else 0))


def issue_verification_token(db: Session, user: User, *, enforce_cooldown: bool = False) -> str:
    """Create a fresh one-time verification token (raw value returned for the email; only its hash is stored).
    Older unused tokens are deleted, so only the newest link works."""
    if enforce_cooldown:
        remaining = verification_cooldown_remaining(db, user)
        if remaining:
            raise RateLimited(f"A verification email was just sent. Please wait {remaining} seconds before requesting another.",
                              code="resend_cooldown", details={"retry_after_seconds": remaining})
    raw = generate_token(32)
    db.execute(delete(EmailVerificationToken).where(EmailVerificationToken.user_id == user.id,
                                                    EmailVerificationToken.used_at.is_(None)))
    db.add(EmailVerificationToken(user_id=user.id, email=user.email, token_hash=hash_token(raw),
                                  expires_at=utcnow() + timedelta(hours=get_settings().email_verify_token_hours)))
    audit(db, user.id, "user.verification_requested", "user", user.id)
    db.commit()
    return raw


def verify_email(db: Session, raw: str) -> tuple[User, bool]:
    """Consume a verification token. Returns (user, already_verified). Raises AppError(invalid_verification_token)."""
    invalid = AppError("This verification link is invalid or has expired. Request a new one from Settings > Security.",
                       code="invalid_verification_token")
    row = db.scalar(select(EmailVerificationToken).where(EmailVerificationToken.token_hash == hash_token(raw)))
    if row is None:
        raise invalid
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        raise invalid
    if row.used_at is not None:
        # Same link opened twice (double click, mail scanner, StrictMode): harmless if the account is verified.
        if user.email_verified and user.email == row.email:
            return user, True
        raise invalid
    if _aware(row.expires_at) <= utcnow() or row.email != user.email:
        raise invalid
    if not _consume(db, EmailVerificationToken, row.id):
        db.rollback()
        db.refresh(user)
        if user.email_verified:
            return user, True
        raise invalid
    user.email_verified = True
    audit(db, user.id, "user.email_verified", "user", user.id)
    db.commit()
    return user, False


# ---------------- password reset ----------------
RESET_REQUESTS_PER_HOUR = 5


def create_reset_token(db: Session, email: str) -> tuple[User, str] | None:
    """Returns (user, raw_token) for an existing active account, else None. Callers must respond identically either way.
    Older unused links are invalidated, and a per-account hourly cap stops mailbox flooding."""
    user = db.scalar(select(User).where(User.email == email))
    if not user or not user.is_active:
        return None
    now = utcnow()
    recent = db.scalar(select(func.count()).select_from(PasswordResetToken).where(
        PasswordResetToken.user_id == user.id, PasswordResetToken.created_at > now - timedelta(hours=1)))
    if (recent or 0) >= RESET_REQUESTS_PER_HOUR:
        log.warning("Password reset throttled for user %s", user.id)
        return None
    db.execute(update(PasswordResetToken).where(PasswordResetToken.user_id == user.id,
                                                PasswordResetToken.used_at.is_(None)).values(used_at=now),
               execution_options={"synchronize_session": False})
    raw = generate_token(32)
    db.add(PasswordResetToken(user_id=user.id, token_hash=hash_token(raw),
                              expires_at=now + timedelta(minutes=get_settings().password_reset_token_minutes)))
    audit(db, user.id, "user.password_reset_requested", "user", user.id)
    db.commit()
    return user, raw


def reset_password(db: Session, raw: str, new_password: str) -> None:
    invalid = Unauthorized("Reset link is invalid or has expired", code="invalid_reset_token")
    row = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(raw)))
    if row is None or row.used_at is not None or _aware(row.expires_at) <= utcnow():
        raise invalid
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        raise invalid
    if not _consume(db, PasswordResetToken, row.id):
        db.rollback()
        raise invalid
    user.password_hash = hash_password(new_password)
    user.email_verified = True  # the link was delivered to the account's mailbox, so it proves control of it
    # every other outstanding reset link for this account dies with this one
    db.execute(update(PasswordResetToken).where(PasswordResetToken.user_id == user.id,
                                                PasswordResetToken.used_at.is_(None)).values(used_at=utcnow()),
               execution_options={"synchronize_session": False})
    audit(db, user.id, "user.password_reset", "user", user.id)
    db.commit()
    revoke_all_sessions(db, user.id)


def change_password(db: Session, user: User, current: str, new: str, keep_hash: str | None) -> None:
    if not user.password_hash:
        raise Conflict("This account has no password (signed in with Google).", code="no_password")
    if not verify_password(current, user.password_hash):
        raise Unauthorized("Current password is incorrect", code="invalid_credentials")
    user.password_hash = hash_password(new)
    audit(db, user.id, "user.password_changed", "user", user.id)
    db.commit()
    revoke_all_sessions(db, user.id, except_hash=keep_hash)