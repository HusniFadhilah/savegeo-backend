"""OBS-14: pins the 401/403 convention for crossed session kinds.

A user session is not an admin credential, so an admin endpoint answers 401
(authenticate as an admin), symmetrically with an admin session on a user
endpoint. 403 is reserved for an authenticated admin who lacks a permission.
"""
import datetime as dt
import uuid

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

from app.core.config import get_settings
from app.core.security import get_current_admin, get_current_user


def _token(kind: str) -> HTTPAuthorizationCredentials:
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": "1", "typ": kind, "sv": 0, "pwh": "x", "jti": uuid.uuid4().hex,
        "iat": now, "exp": now + dt.timedelta(minutes=5),
    }
    raw = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})


@pytest.mark.parametrize(
    ("dependency", "token_kind"),
    [(get_current_admin, "user"), (get_current_user, "admin")],
)
def test_crossed_session_kind_is_unauthenticated_not_forbidden(dependency, token_kind):
    with pytest.raises(HTTPException) as caught:
        dependency(request=_request(), credentials=_token(token_kind), db=None)
    assert caught.value.status_code == 401
    assert caught.value.detail == "Invalid token type"
