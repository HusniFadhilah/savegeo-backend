"""JWT auth + password hashing for the admin panel.

Authenticates browser cookies and API tokens against durable account session
versions and current password fingerprints. Legacy tokens require a new login.
"""

from __future__ import annotations

import datetime as dt
import base64
import hashlib
import hmac
import os
import uuid
from typing import Literal, cast

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.client_ip import get_client_ip
from app.core.config import get_settings
from app.db.models.admin_user import AdminUser
from app.db.models.user import User
from app.db.session import get_db
from app.services import audit_journal

AppViewer = User | AdminUser

_bearer_scheme = HTTPBearer(auto_error=False)

ADMIN_SESSION_COOKIE = "savegeo_admin_session"
USER_SESSION_COOKIE = "savegeo_user_session"
ADMIN_VIEWER_DENIED_DETAIL = "Role viewer tidak memiliki akses ke dashboard admin"

# New passwords use stdlib scrypt, a memory-hard KDF that avoids bcrypt's
# silent 72-byte truncation. Existing bcrypt hashes remain verifiable so this
# migration does not invalidate deployed accounts; successful callers can be
# rehashed by the normal password-change/reset paths.
_BCRYPT_MAX_BYTES = 72
_SCRYPT_PREFIX = "scrypt$v1$"
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _password_bytes(plain: str) -> bytes:
    return plain.encode("utf-8")


def hash_password(plain: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        _password_bytes(plain), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DKLEN
    )
    encoded_salt = base64.urlsafe_b64encode(salt).decode("ascii").rstrip("=")
    encoded_digest = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{_SCRYPT_PREFIX}{encoded_salt}${encoded_digest}"


def verify_password(plain: str, hashed: str) -> bool:
    if hashed.startswith(_SCRYPT_PREFIX):
        try:
            _, version, encoded_salt, encoded_digest = hashed.split("$", 3)
            if version != "v1":
                return False
            salt = base64.urlsafe_b64decode(encoded_salt + "=" * (-len(encoded_salt) % 4))
            expected = base64.urlsafe_b64decode(encoded_digest + "=" * (-len(encoded_digest) % 4))
            actual = hashlib.scrypt(
                _password_bytes(plain), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=len(expected)
            )
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False

    # Backward-compatible verification for bcrypt hashes created before the
    # KDF migration. Keep the legacy truncation only on this compatibility path.
    raw = _password_bytes(plain)[:_BCRYPT_MAX_BYTES]
    try:
        return bcrypt.checkpw(raw, hashed.encode("utf-8"))
    except ValueError:
        return False


_DUMMY_PASSWORD_HASH = hash_password(uuid.uuid4().hex)


def verify_login_password(plain: str, account: User | AdminUser | None) -> bool:
    """Verify a login password with similar cost whether or not the account exists.

    Skipping the KDF for unknown usernames would let response timing reveal
    which usernames are registered.
    """
    if account is None or not account.is_active:
        verify_password(plain, _DUMMY_PASSWORD_HASH)
        return False
    return verify_password(plain, account.password_hash)


def create_access_token(admin: AdminUser, *, mfa_verified_at: int | None = None) -> str:
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": str(admin.id),
        "username": admin.username,
        "typ": "admin",
        "mfa_at": mfa_verified_at,
        **_session_claims(admin),
        "iat": now,
        "exp": now + dt.timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_user_access_token(user: User) -> str:
    """Same shape as `create_access_token`, but for public app-user accounts
    (Disaster Intelligence Dashboard). `typ: "user"` keeps the two token kinds
    from being interchangeable - see `get_current_admin`/`get_current_user`."""
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "typ": "user",
        **_session_claims(user),
        "iat": now,
        "exp": now + dt.timedelta(minutes=settings.access_token_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_password_reset_token(user: User) -> str:
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "typ": "user_password_reset",
        "purpose": "password_reset",
        **_session_claims(user),
        "iat": now,
        "exp": now + dt.timedelta(minutes=settings.password_reset_token_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_admin_password_reset_token(admin: AdminUser) -> str:
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": str(admin.id),
        "username": admin.username,
        "typ": "admin_password_reset",
        "purpose": "password_reset",
        **_session_claims(admin),
        "iat": now,
        "exp": now + dt.timedelta(minutes=settings.password_reset_token_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_password_reset_token(token: str) -> dict:
    payload = decode_access_token(token)
    if payload.get("typ") != "user_password_reset" or payload.get("purpose") != "password_reset":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password reset token")
    return payload


def decode_admin_password_reset_token(token: str) -> dict:
    payload = decode_access_token(token)
    if payload.get("typ") != "admin_password_reset" or payload.get("purpose") != "password_reset":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password reset token")
    return payload


def decode_access_token(token: str) -> dict:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "typ", "iat", "exp", "sv", "pwh", "jti"]},
        )
        if not isinstance(payload["sub"], str) or not payload["sub"].isdigit():
            raise ValueError("Invalid subject")
        if int(payload["sub"]) <= 0 or type(payload["sv"]) is not int or payload["sv"] < 0:
            raise ValueError("Invalid session claims")
        if not isinstance(payload["pwh"], str) or not isinstance(payload["jti"], str):
            raise ValueError("Invalid session claims")
        return payload
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
        ) from exc


def _password_fingerprint(account: User | AdminUser) -> str:
    # A keyed digest binds tokens to the current password without exposing its hash.
    return hmac.new(
        get_settings().jwt_secret_key.encode(), account.password_hash.encode(), hashlib.sha256
    ).hexdigest()


def _session_claims(account: User | AdminUser) -> dict:
    return {
        "sv": account.session_version or 0,
        "pwh": _password_fingerprint(account),
        "jti": uuid.uuid4().hex,
    }


def ensure_current_session(payload: dict, account: User | AdminUser) -> None:
    if (
        payload.get("sv") != (account.session_version or 0)
        or not hmac.compare_digest(payload.get("pwh", ""), _password_fingerprint(account))
    ):
        raise HTTPException(status_code=401, detail="Invalid or revoked session")


def requires_admin_mfa(admin: AdminUser) -> bool:
    privileged = bool(admin.is_superuser) or any(p.code.endswith(".write") for p in (admin.role.permissions if admin.role else []))
    if privileged and get_settings().privileged_mfa_required:
        return True
    override = getattr(admin, "mfa_required", None)
    # Enrollment and enforcement are separate: keeping an authenticator
    # enrolled does not force prompts unless the account policy requires it.
    return bool(override) if override is not None else False


def ensure_admin_mfa(payload: dict, admin: AdminUser) -> None:
    verified = payload.get("mfa_at")
    if requires_admin_mfa(admin) and (not admin.mfa_enabled or type(verified) is not int
                                     or verified > int(dt.datetime.now(dt.UTC).timestamp()) + 30):
        raise HTTPException(status_code=403, detail={"code": "mfa_required", "message": "Masuk kembali dan selesaikan verifikasi MFA."})
    admin._mfa_verified_at = verified  # ephemeral request context, never serialized


def require_recent_mfa(admin: AdminUser) -> None:
    if not requires_admin_mfa(admin):
        return
    verified = getattr(admin, "_mfa_verified_at", None)
    if type(verified) is not int or int(dt.datetime.now(dt.UTC).timestamp()) - verified > 300:
        raise HTTPException(status_code=403, detail={"code": "mfa_step_up_required", "message": "Verifikasi MFA ulang untuk tindakan sensitif ini."})


def revoke_account_sessions(db: Session, account: User | AdminUser) -> None:
    # Atomic database increment: durable across workers/restarts and concurrent logouts.
    model = type(account)
    # Never held back by the mandatory journal: closing a session must work even when auditing cannot.
    db.query(model).filter(model.id == account.id).execution_options(**{audit_journal.UNJOURNALLED: True}).update(
        {model.session_version: model.session_version + 1}, synchronize_session=False
    )
    db.commit()
    db.refresh(account)


def set_session_cookie(response: Response, name: str, token: str) -> None:
    settings = get_settings()
    same_site = cast(
        Literal["lax", "strict", "none"],
        settings.auth_cookie_samesite.lower(),
    )
    response.set_cookie(
        key=name,
        value=token,
        max_age=settings.access_token_expire_minutes * 60,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=same_site,
        path="/",
    )


def clear_session_cookie(response: Response, name: str) -> None:
    response.delete_cookie(key=name, path="/")


def _credential_or_cookie(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    *cookie_names: str,
) -> str | None:
    if credentials is not None:
        return credentials.credentials
    for cookie_name in cookie_names:
        value = request.cookies.get(cookie_name)
        if value:
            return value
    return None


def is_admin_panel_viewer(admin: AdminUser) -> bool:
    """Return whether an admin account is explicitly assigned the viewer role."""
    return bool(admin.role and admin.role.is_viewer)


def ensure_admin_panel_access(admin: AdminUser) -> AdminUser:
    """Block viewer accounts from every admin-panel endpoint."""
    if is_admin_panel_viewer(admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ADMIN_VIEWER_DENIED_DETAIL)
    return admin


def get_current_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> AdminUser:
    raw_token = _credential_or_cookie(request, credentials, ADMIN_SESSION_COOKIE)
    if raw_token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    payload = decode_access_token(raw_token)
    # Public account tokens can never authenticate as an admin.
    if payload.get("typ") != "admin":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")
    admin = db.get(AdminUser, int(payload["sub"]))
    if admin is None or not admin.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin account not found or inactive"
        )
    ensure_current_session(payload, admin)
    ensure_admin_mfa(payload, admin)
    request.state.audit_principal = ("admin", admin.id)
    audit_journal.bind_actor(db, admin.id, get_client_ip(request)[:45])
    return admin


def get_current_admin_panel(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> AdminUser:
    """Authentication dependency for admin-panel resources.

    Viewer admins keep their authenticated session so they can use the main
    application, but cannot call any endpoint that explicitly uses this gate.
    """
    return ensure_admin_panel_access(get_current_admin(request=request, credentials=credentials, db=db))


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Auth gate for the public Disaster Intelligence Dashboard. Mirrors
    `get_current_admin` exactly but resolves against `users`, and only ever
    accepts a token explicitly minted with `typ: "user"` - an admin token
    (typ "admin" or legacy typ-less) is rejected, not silently upgraded."""
    raw_token = _credential_or_cookie(request, credentials, USER_SESSION_COOKIE)
    if raw_token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    payload = decode_access_token(raw_token)
    if payload.get("typ") != "user":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")
    user = db.get(User, int(payload["sub"]))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="User account not found or inactive"
        )
    ensure_current_session(payload, user)
    request.state.audit_principal = ("user", user.id)
    return user


def get_current_disaster_viewer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User | AdminUser:
    """Auth gate for read-only Disaster Mapping views.

    The public disaster dashboard is still user-authenticated by default, but
    active admins should be able to inspect the same published disaster pages
    without creating a duplicate user account. This intentionally does not make
    user tokens valid for admin routes; it is scoped only to disaster viewer
    endpoints that explicitly depend on this function.
    """
    candidate_tokens: list[str] = []
    if credentials is not None:
        candidate_tokens.append(credentials.credentials)
    else:
        # A browser may carry both session cookies (for example after switching
        # between an admin and a viewer account). An expired user cookie must
        # not mask a still-valid admin session. URL query tokens are deliberately
        # unsupported: URLs can escape through access logs and browser history.
        for value in (
            request.cookies.get(USER_SESSION_COOKIE),
            request.cookies.get(ADMIN_SESSION_COOKIE),
        ):
            if value:
                candidate_tokens.append(value)
    if not candidate_tokens:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    for raw_token in candidate_tokens:
        try:
            payload = decode_access_token(raw_token)
            subject_id = int(payload["sub"])
        except (HTTPException, KeyError, TypeError, ValueError):
            continue

        token_type = payload.get("typ")
        if token_type == "user":
            user = db.get(User, subject_id)
            if user is not None and user.is_active:
                try:
                    ensure_current_session(payload, user)
                    request.state.audit_principal = ("user", user.id)
                    return user
                except HTTPException:
                    continue
        elif token_type == "admin":
            admin = db.get(AdminUser, subject_id)
            if admin is not None and admin.is_active:
                try:
                    ensure_current_session(payload, admin)
                    ensure_admin_mfa(payload, admin)
                    request.state.audit_principal = ("admin", admin.id)
                    return admin
                except HTTPException:
                    continue

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")


def get_current_app_viewer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
) -> AppViewer:
    """Authentication dependency for the protected SaveGeo application.

    Public users and active admins may use the analysis workspace, while the
    admin-only routes continue to depend on ``get_current_admin``. Keeping
    this as a named dependency makes the access policy explicit instead of
    relying only on the SPA route guard.
    """
    return get_current_disaster_viewer(request=request, credentials=credentials, db=db)


def require_permission(code: str):
    """Require explicit permission or an explicit superuser grant."""

    def _dependency(admin: AdminUser = Depends(get_current_admin_panel)) -> AdminUser:
        if not admin_has_permission(admin, code):
            raise HTTPException(status_code=403, detail=f"Missing permission: {code}")
        if code in {"secret.write", "credential.write", "config.write", "role.write", "roles.write", "user.write", "users.write", "model.write", "model.approve", "calibration.write", "carbon_calibration.write"}:
            require_recent_mfa(admin)
        return admin

    return _dependency


def admin_has_permission(admin: AdminUser, code: str) -> bool:
    """Missing roles deny access; only explicit superusers bypass permissions."""

    if bool(getattr(admin, "is_superuser", False)):
        return True
    return code in {p.code for p in (admin.role.permissions if admin.role else [])}

