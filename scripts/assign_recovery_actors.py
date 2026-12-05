"""Apply the user's explicit recovery actor assignment in local development.

Requires an inspected pre-release backup. Gives only the designated reviewer a
dedicated copy of their existing role plus model.approve; no superuser grant.
It records delegation and invalidates that reviewer's old sessions if role changes.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.audit_model_recovery import digest, dump


def main():
    from app.core.config import get_settings
    from app.core.security import admin_has_permission
    from app.db.session import SessionLocal
    from app.db.models.admin_user import AdminUser
    from app.db.models.role import Permission, Role
    from app.db.models.audit_log import AuditLog
    settings = get_settings()
    if settings.app_env != "development":
        raise ValueError("This assignment is authorized for local development only")
    root = Path("var/model_recovery")
    backup = json.loads((root / "backups/latest.json").read_text())
    if not backup.get("pg_restore_list_pass") or digest(Path(backup["path"])) != backup["sha256"]:
        raise ValueError("Inspected backup is required before registry/role changes")
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Loopback DB only")
        names = {"importer": "UNDIP-LEN", "reserve_importer": "demo_admin", "evaluator": "super_admin",
                 "reviewer": "SavegeoGeospatial", "operator": "admin"}
        users = {role: db.query(AdminUser).filter_by(username=name).one() for role, name in names.items()}
        if any(not u.is_active for u in users.values()) or len({u.id for u in users.values()}) != len(users):
            raise ValueError("Assigned actors must be active distinct accounts")
        for role in ("importer", "reserve_importer", "evaluator"):
            if not admin_has_permission(users[role], "model.write"):
                raise ValueError(f"{role} lacks model.write")
        operator = users["operator"]
        if not admin_has_permission(operator, "users.write") or not admin_has_permission(operator, "model.approve"):
            raise ValueError("Assigned operator cannot manage the reviewer role and lifecycle")
        reviewer = users["reviewer"]
        prior_role = reviewer.role
        prior_role_id = reviewer.role_id
        changed = False
        if not admin_has_permission(reviewer, "model.approve"):
            if prior_role is None or prior_role.is_viewer:
                raise ValueError("A non-viewer scientific reviewer role is required")
            expected = {p.code for p in prior_role.permissions} | {"model.approve"}
            name = "geospatial_model_reviewer"
            role = db.query(Role).filter_by(name=name).one_or_none()
            if role is None:
                role = Role(name=name, description="Dedicated scientific model reviewer assigned by release owner",
                            is_default=False, is_viewer=False,
                            feature_permissions_configured=prior_role.feature_permissions_configured,
                            permissions=db.query(Permission).filter(Permission.code.in_(expected)).all())
                db.add(role)
                db.flush()
            if {p.code for p in role.permissions} != expected:
                raise ValueError("Reviewer role permissions differ from the approved minimal addition")
            if db.query(AdminUser).filter(AdminUser.role_id == role.id, AdminUser.id != reviewer.id).count():
                raise ValueError("Dedicated reviewer role is unexpectedly shared")
            reviewer.role = role
            reviewer.session_version += 1
            changed = True
        assignment = {role: {"id": u.id, "username": u.username} for role, u in users.items()}
        assignment.update(authorization="explicit user-assigned accounts; execution delegated to operator CLI",
                          independent_review_status="pending_real_reviewer_decision", backup_sha256=backup["sha256"],
                          reviewer_permission_added=changed, prior_reviewer_role_id=prior_role_id,
                          reviewer_role_id=reviewer.role.id)
        db.add(AuditLog(admin_user_id=operator.id, action="model.recovery.actor_assignment", resource_type="model_release",
                        resource_id="recovery-2026-12-04", detail=assignment))
        if changed:
            db.add(AuditLog(admin_user_id=operator.id, action="role.model_reviewer.assign", resource_type="admin_user",
                            resource_id=str(reviewer.id), detail={"previous_role_id": prior_role_id,
                                "role_id": reviewer.role.id, "added_permission": "model.approve", "sessions_invalidated": True,
                                "authorization": "explicit release owner assignment; no approval decision recorded"}))
        db.commit()
        dump(root / "actor_assignment.json", assignment)
        print(json.dumps(assignment))


if __name__ == "__main__":
    main()
