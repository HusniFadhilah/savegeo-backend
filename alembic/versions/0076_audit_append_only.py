"""Make both audit tables append-only.

UPDATE, DELETE and TRUNCATE are rejected by triggers. The one exception is the
foreign key action that clears ``audit_logs.admin_user_id`` when an account is
deleted; the former id is then kept in ``detail``.

This stops the application, the runtime role and ordinary SQL sessions. It does
not stop the table owner or a superuser, who can drop or disable the triggers.
"""

from alembic import op


revision = "0076_audit_append_only"
down_revision = "0075_dmrv_core_rls"
branch_labels = None
depends_on = None


TABLES = ("audit_logs", "dmrv_audit_events")


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.savegeo_reject_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
        END $$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.savegeo_guard_audit_log_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.admin_user_id IS NOT NULL AND NEW.admin_user_id IS NULL
               AND NOT EXISTS (SELECT 1 FROM public.admin_users WHERE id = OLD.admin_user_id)
               AND ROW(NEW.id, NEW.action, NEW.resource_type, NEW.resource_id, NEW.detail, NEW.ip_address, NEW.created_at)
                   IS NOT DISTINCT FROM
                   ROW(OLD.id, OLD.action, OLD.resource_type, OLD.resource_id, OLD.detail, OLD.ip_address, OLD.created_at)
            THEN
                NEW.detail := COALESCE(OLD.detail, '{}'::jsonb)
                    || jsonb_build_object('actor_id_before_account_deletion', OLD.admin_user_id);
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'audit_logs is append-only' USING ERRCODE = 'insufficient_privilege';
        END $$
        """
    )
    for table, update_function in (("audit_logs", "savegeo_guard_audit_log_update"),
                                   ("dmrv_audit_events", "savegeo_reject_audit_change")):
        _drop_triggers(table)
        op.execute(f"CREATE TRIGGER tr_{table}_no_update BEFORE UPDATE ON public.{table} "
                   f"FOR EACH ROW EXECUTE FUNCTION public.{update_function}()")
        op.execute(f"CREATE TRIGGER tr_{table}_no_delete BEFORE DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.savegeo_reject_audit_change()")
        op.execute(f"CREATE TRIGGER tr_{table}_no_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.savegeo_reject_audit_change()")
        op.execute(
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'savegeo_runtime') "
            f"THEN REVOKE UPDATE, DELETE, TRUNCATE ON public.{table} FROM savegeo_runtime; END IF; END $$"
        )


def _drop_triggers(table):
    for kind in ("update", "delete", "truncate"):
        op.execute(f"DROP TRIGGER IF EXISTS tr_{table}_no_{kind} ON public.{table}")


def downgrade():
    # Revoked grants are not restored, for the same reason as in 0075.
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in TABLES:
        _drop_triggers(table)
    op.execute("DROP FUNCTION IF EXISTS public.savegeo_guard_audit_log_update()")
    op.execute("DROP FUNCTION IF EXISTS public.savegeo_reject_audit_change()")
