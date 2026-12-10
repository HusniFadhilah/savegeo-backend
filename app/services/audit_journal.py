"""Write an audit row in the same transaction as every change an admin makes.

``audit_service.log_audit`` describes an action after it was committed and is
best-effort. This journal is the guarantee underneath it: once an admin is bound
to a session, every ORM insert, update and delete adds a row before the commit,
so a change that cannot be recorded is rolled back with it.

Rows carry table names, primary keys and changed field names, never values.
Raw ``text()`` statements and ``bulk_insert_mappings`` are not seen.
"""
from __future__ import annotations

from typing import cast

from sqlalchemy import event, insert, inspect
from sqlalchemy.orm import Session
from sqlalchemy.sql.schema import Table

from app.db.models.audit_log import AuditLog

_ACTOR = "audit_actor"
# Execution option for the few statements that must succeed even when they cannot be recorded.
UNJOURNALLED = "audit_unjournalled"
# The audit tables themselves, plus bookkeeping that holds no decision of the admin.
_SKIPPED = {"audit_logs", "dmrv_audit_events", "request_rate_buckets", "provider_cache"}


def bind_actor(db: Session, admin_id: int, ip_address: str | None = None) -> None:
    """Journal every later change made through ``db`` under this admin."""
    info = getattr(db, "info", None)
    if isinstance(info, dict):
        info[_ACTOR] = (admin_id, ip_address)


def _write(session: Session, action: str, table: str, resource_id: str | None, fields: list[str]) -> None:
    admin_id, ip_address = session.info[_ACTOR]
    session.connection().execute(insert(cast(Table, AuditLog.__table__)).values(
        admin_user_id=admin_id, action=action, resource_type=table[:64],
        resource_id=resource_id[:128] if resource_id else None,
        detail={"fields": fields} if fields else None, ip_address=ip_address,
    ))


@event.listens_for(Session, "after_flush")
def _journal_flush(session: Session, _flush_context) -> None:
    if _ACTOR not in session.info:
        return
    for verb, instances in (("insert", session.new), ("update", session.dirty), ("delete", session.deleted)):
        for instance in list(instances):
            state = inspect(instance)
            table = state.mapper.local_table.name
            if table in _SKIPPED:
                continue
            fields: list[str] = []
            if verb == "update":
                fields = sorted(attribute.key for attribute in state.attrs if attribute.history.has_changes())
                if not fields:
                    continue
            key = ",".join(str(part) for part in state.mapper.primary_key_from_instance(instance))
            _write(session, f"db.{verb}", table, key, fields)


@event.listens_for(Session, "do_orm_execute")
def _journal_statement(orm_execute_state) -> None:
    session = orm_execute_state.session
    if _ACTOR not in session.info or orm_execute_state.execution_options.get(UNJOURNALLED):
        return
    for verb in ("insert", "update", "delete"):
        if getattr(orm_execute_state, f"is_{verb}"):
            table = getattr(getattr(orm_execute_state.statement, "table", None), "name", None)
            if table and table not in _SKIPPED:
                _write(session, f"db.bulk_{verb}", table, None, [])
