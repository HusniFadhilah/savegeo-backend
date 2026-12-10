"""Descriptive audit records written after an action. Best-effort: a failure here
never turns a finished action into a 500, and never locks anyone out at login.

The guarantee that an admin change cannot be saved unrecorded lives in
``app.services.audit_journal``; the append-only rule lives in the database.
"""
from __future__ import annotations

import logging

from fastapi import Request
from sqlalchemy.orm import Session

from app.core.client_ip import get_client_ip
from app.db.models.audit_log import AuditLog

logger = logging.getLogger(__name__)


def log_audit(
    db: Session,
    admin_user_id: int | None,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    detail: dict | None = None,
    ip_address: str | None = None,
) -> None:
    try:
        db.add(AuditLog(
            admin_user_id=admin_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            detail=detail,
            ip_address=ip_address,
        ))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("audit log write failed (non-fatal): %s", exc)
        db.rollback()


def log_auth_event(db: Session, request: Request, action: str, account_type: str, account_id: int | None) -> None:
    """Login, failed login and logout. An unknown account is recorded without what was typed,
    because people sometimes type a password into the username field."""
    log_audit(
        db,
        account_id if account_type == "admin_user" else None,
        action,
        account_type,
        resource_id=str(account_id) if account_id is not None else None,
        ip_address=get_client_ip(request)[:45],
    )
