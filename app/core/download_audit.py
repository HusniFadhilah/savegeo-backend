"""Record every file a signed-in account downloads.

Any successful response with ``Content-Disposition: attachment`` is recorded
before its first byte is sent. If the record cannot be written, the file is not
sent. Files assembled in the browser never reach the server and are not covered.
"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.client_ip import get_client_ip
from app.db.models.audit_log import AuditLog
from app.db.session import get_db

logger = logging.getLogger(__name__)


def _record(scope, principal: tuple[str, int], disposition: str) -> None:
    app = scope.get("app")
    provider = getattr(app, "dependency_overrides", {}).get(get_db, get_db)
    kind, account_id = principal
    filename = re.search(r'filename="?([^";]+)', disposition)
    with contextmanager(provider)() as db:
        db.add(AuditLog(
            admin_user_id=account_id if kind == "admin" else None,
            action="download",
            resource_type="download",
            resource_id=scope["path"][:128],
            detail={"principal": f"{kind}:{account_id}", "filename": filename.group(1)[:200] if filename else None},
            ip_address=get_client_ip(Request(scope))[:45],
        ))
        db.commit()


class DownloadAuditMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Created here so the authentication dependencies write into the same dict.
        state = scope.setdefault("state", {})
        refused = False

        async def guarded(message) -> None:
            nonlocal refused
            if refused:
                return
            if message["type"] == "http.response.start" and message["status"] < 300:
                disposition = Headers(raw=message.get("headers", [])).get("content-disposition", "")
                principal = state.get("audit_principal")
                if principal and disposition.lower().startswith("attachment"):
                    try:
                        await run_in_threadpool(_record, scope, principal, disposition)
                    except Exception:  # noqa: BLE001 - whatever failed, the file must not leave unrecorded
                        logger.exception("download audit write failed")
                        refused = True
                        await JSONResponse(
                            {"detail": "Unduhan tidak dapat dicatat saat ini. Coba lagi nanti."}, status_code=503,
                        )(scope, receive, send)
                        return
            await send(message)

        await self.app(scope, receive, guarded)
