"""Public user auth for the Disaster Intelligence Dashboard - a separate
`users` table + token kind (`typ: "user"`) from admin auth, so a user token
can never reach an admin route and vice versa (see
`app/core/security.py::get_current_admin`/`get_current_user`). `login()`
mirrors `app/api/routes/admin.py`'s `login()` handler exactly, just against
`User`/`create_user_access_token` instead of `AdminUser`/`create_access_token`.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import auth_throttle
from app.core.config import get_settings
from app.core.security import (
    create_password_reset_token,
    create_user_access_token,
    USER_SESSION_COOKIE,
    clear_session_cookie,
    decode_password_reset_token,
    get_current_user,
    hash_password,
    set_session_cookie,
    verify_login_password,
    ensure_current_session,
    revoke_account_sessions,
)
from app.db.models.user import User
from app.db.session import get_db
from app.schemas.user import PasswordForgotRequest, PasswordResetRequest, UserLoginRequest, UserRegisterRequest
from app.schemas.profile import FullNameFields
from app.services import audit_service
from app.services.email_service import EmailDeliveryError, send_password_reset_email

router = APIRouter(prefix="/auth", tags=["user-auth"])
logger = logging.getLogger(__name__)

RESET_REQUEST_MESSAGE = (
    "Jika akun ditemukan, link reset password sudah dikirim ke email terdaftar."
)
REGISTRATION_CONFLICT_MESSAGE = "Username or email already exists"


@router.get("/config")
def auth_config():
    return {"registration_enabled": get_settings().allow_user_registration}


@router.post("/register")
def register(payload: UserRegisterRequest, response: Response, db: Session = Depends(get_db)):
    if not get_settings().allow_user_registration:
        raise HTTPException(status_code=404, detail="Registration is unavailable")
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if db.query(User).filter_by(username=payload.username).first():
        raise HTTPException(status_code=409, detail=REGISTRATION_CONFLICT_MESSAGE)
    if db.query(User).filter_by(email=payload.email).first():
        raise HTTPException(status_code=409, detail=REGISTRATION_CONFLICT_MESSAGE)

    user = User(
        username=payload.username,
        full_name=payload.full_name,
        email=payload.email,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        # The preflight queries improve the common case, but two requests can
        # still race between those checks and the INSERT. The database's
        # unique constraints remain authoritative, and that conflict should
        # be reported as a normal registration conflict rather than a 500.
        db.rollback()
        raise HTTPException(status_code=409, detail=REGISTRATION_CONFLICT_MESSAGE) from exc
    db.refresh(user)
    set_session_cookie(response, USER_SESSION_COOKIE, create_user_access_token(user))
    return {"user": user.to_dict()}


@router.post("/login")
def login(payload: UserLoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    auth_throttle.ensure_login_allowed(request, "user", payload.username)
    user = db.query(User).filter_by(username=payload.username).first()
    if user is None or not verify_login_password(payload.password, user):
        auth_throttle.record_login_failure(request, "user", payload.username)
        audit_service.log_auth_event(db, request, "auth.login_failed", "user", user.id if user else None)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    auth_throttle.record_login_success(request, "user", payload.username)
    user.last_login = datetime.now(UTC)
    db.commit()
    set_session_cookie(response, USER_SESSION_COOKIE, create_user_access_token(user))
    audit_service.log_auth_event(db, request, "auth.login", "user", user.id)
    return {"user": user.to_dict()}


@router.post("/logout")
def logout(request: Request, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    revoke_account_sessions(db, user)
    audit_service.log_auth_event(db, request, "auth.logout", "user", user.id)
    clear_session_cookie(response, USER_SESSION_COOKIE)
    return {"message": "Logout berhasil"}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return user.to_dict()


@router.put("/profile")
def update_profile(payload: FullNameFields, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if "full_name" in payload.model_fields_set:
        user.full_name = payload.full_name
    db.commit()
    db.refresh(user)
    return {"message": "Profil berhasil diperbarui", "user": user.to_dict()}


@router.post("/forgot-password")
def forgot_password(payload: PasswordForgotRequest, request: Request, db: Session = Depends(get_db)):
    identifier = payload.identifier.strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="Email atau username wajib diisi")
    auth_throttle.ensure_password_reset_request_allowed(request, "user", identifier)

    user = (
        db.query(User)
        .filter((User.email == identifier) | (User.username == identifier))
        .first()
    )
    if not user or not user.is_active:
        return {"message": RESET_REQUEST_MESSAGE}

    settings = get_settings()
    token = create_password_reset_token(user)
    reset_url = f"{settings.frontend_base_url.rstrip('/')}/reset-password#kind=user&token={token}"
    try:
        send_password_reset_email(
            user.email, user.username, reset_url,
            request_id=getattr(request.state, "request_id", None),
            db=db,
        )
    except EmailDeliveryError as exc:
        request_id = getattr(request.state, "request_id", "unknown")
        logger.warning(
            "User password reset email unavailable request_id=%s error_type=%s",
            request_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_reset_email_unavailable",
                "message": "Email pengaturan ulang belum dapat dikirim. Coba lagi nanti atau hubungi administrator.",
            },
        ) from exc

    return {"message": RESET_REQUEST_MESSAGE}


@router.post("/reset-password")
def reset_password(payload: PasswordResetRequest, db: Session = Depends(get_db)):
    if len(payload.password) < 8:
        raise HTTPException(status_code=400, detail="Password baru minimal 8 karakter")
    reset_payload = decode_password_reset_token(payload.token)
    user = db.get(User, int(reset_payload["sub"]))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Token reset password tidak valid")

    ensure_current_session(reset_payload, user)
    changed = db.query(User).filter(User.id == user.id, User.password_hash == user.password_hash).update(
        {User.password_hash: hash_password(payload.password)}, synchronize_session=False
    )
    if changed != 1:
        db.rollback()
        raise HTTPException(status_code=401, detail="Token reset password tidak valid")
    db.commit()
    return {"message": "Password berhasil diperbarui. Silakan login dengan password baru."}
